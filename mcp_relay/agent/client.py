"""Relay client: dials OUT to the relay and bridges it to local MCP servers.

This is the generic, app-agnostic core of the desktop agent (the CLI in
agent.py and the Qt widget in widget.py are thin wrappers around it):

    LibreChat --HTTP--> relay <--WebSocket-- RelayClient --frames--> ServerProvider(s)

By default, the client never reconnects on its own: a lost connection ends
in the "fatal" state and raises Fatal. The Qt widget opts into a short retry
window for transient transport failures. Permanent relay decisions -- close
code 4001 because another agent connected, or 4401/4403 because the device
was rejected/revoked -- always end the run immediately, without a retry. The
only clean exit is stop(), which returns with state "offline". State changes
are reported through the optional ``on_state`` callback
("connecting" | "online" | "offline" | "fatal").
"""

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .protocol import MAX_MESSAGE, dumps, validate_server_list
from .servers import NeedsConfiguration, ServerProvider, check_providers

log = logging.getLogger("relay-agent")


class Fatal(Exception):
    """The connection run ended; the caller decides whether and how to retry."""


@dataclass(frozen=True)
class _ConnectionLoss:
    """A user-presentable loss reason and whether retrying is safe."""

    reason: str
    retryable: bool


def _close_loss(close_code: int | None,
                close_reason: str | None) -> _ConnectionLoss:
    """Classify a WebSocket closure without hiding its close code.

    Only an absent/abnormal closure is considered a transient transport
    failure. Relay decision codes (especially 4001, replaced by another
    agent), normal closures, and unknown explicit codes are permanent.
    """
    if close_code is not None and close_reason:
        reason = (f"The relay closed the connection ({close_code}: "
                  f"{close_reason}).")
    elif close_code not in (None, 1000, 1001, 1006):
        reason = f"The relay closed the connection (code {close_code})."
    else:
        reason = "Connection to the relay was lost."
    return _ConnectionLoss(reason, close_code in (None, 1006))


def _http_loss(status_code: int) -> _ConnectionLoss:
    """Classify an HTTP response received during the WebSocket handshake."""
    if status_code in (401, 403):
        return _ConnectionLoss(
            "The relay rejected this device's credentials (revoked?). "
            "Pair again.", False)
    reason = f"The relay answered with HTTP {status_code}."
    retryable = status_code in (408, 425, 429) or status_code >= 500
    return _ConnectionLoss(reason, retryable)


class RelayClient:
    # Backoff used only when the embedding app enables reconnect_window.
    # Instance attributes can be shortened by tests.
    retry_initial_delay = 1.0
    retry_max_delay = 5.0

    def __init__(self, relay_url: str, token: str,
                 providers: dict[str, ServerProvider],
                 on_state: Callable[[str], None] | None = None,
                 reconnect_window: float | None = None):
        self.ws_url = re.sub(r"^http", "ws", relay_url.rstrip("/"), count=1) + "/agent/connect"
        self.token = token
        self.providers = check_providers(providers)
        self.on_state = on_state
        # None or zero preserves the original single-attempt behavior. The
        # widget enables a short window for transient connectivity failures.
        self.reconnect_window = reconnect_window
        self._state: str | None = None
        self.sessions: dict[str, object] = {}  # session id -> LocalServerInstance
        # Which server a session belongs to, so reconfiguration can close
        # just one server's sessions (see close_server_sessions).
        self.session_servers: dict[str, str] = {}  # session id -> provider name
        self._background: set[asyncio.Task] = set()
        self._stop_event: asyncio.Event | None = None
        self._ws = None

    @property
    def server_names(self) -> list[str]:
        """Names of the registered providers, in registration order."""
        return list(self.providers.keys())

    async def close_server_sessions(self, name: str) -> None:
        """Close every live session of one server (e.g. the user pressed the
        widget's Reconfigure button for it).

        Each instance is stopped in the background (shielded, like _stop_all)
        and a "closed" frame is sent for its session, so the relay errors out
        the chat's pending requests at once; the chat's next use of the
        server opens a fresh session, which asks the (now invalidated) start
        arguments anew. Safe to schedule from another thread via
        asyncio.run_coroutine_threadsafe on the client's loop; a no-op when
        there is no such server or no live sessions.
        """
        sids = [sid for sid, server in self.session_servers.items()
                if server == name]
        if not sids:
            return
        ws = self._ws
        for sid in sids:
            instance = self.sessions.pop(sid, None)
            self.session_servers.pop(sid, None)
            if instance is None:
                continue
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.send(dumps({"type": "closed", "session": sid,
                                         "reason": "server is being reconfigured"}))
            task = asyncio.create_task(self._stop_instance(instance))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        log.info("closed %s live session(s) of server %r for reconfiguration",
                 len(sids), name)

    async def _stop_instance(self, instance) -> None:
        """Stop one instance in the background; never raises (see _stop_all)."""
        try:
            await asyncio.wait_for(asyncio.shield(instance.stop()), 15)
        except Exception:
            log.exception("error while stopping session instance %s",
                          getattr(instance, "sid", "?")[:8])

    # -- lifecycle ---------------------------------------------------------

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        log.info("state -> %s", state)
        if self.on_state is not None:
            try:
                self.on_state(state)
            except Exception:
                log.exception("on_state callback failed")

    async def stop(self) -> None:
        """Ask run_forever() to return. Safe to schedule from another thread via
        asyncio.run_coroutine_threadsafe(client.stop(), loop)."""
        if self._stop_event is not None:
            self._stop_event.set()
        ws, self._ws = self._ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def run_forever(self) -> None:
        """Serve the relay until stopped or until a connection loss is final.

        With the default ``reconnect_window=None``, every loss is final. If a
        window is enabled, transient losses *after a successful connection*
        are retried with interruptible exponential backoff until that window
        expires. Each successful reconnection starts a fresh window for a
        subsequent outage. Initial connection failures and permanent relay
        decisions are never retried. A final loss raises Fatal; stop() returns
        cleanly with state "offline".
        """
        self._stop_event = asyncio.Event()
        self._state = None
        self._set_state("connecting")
        loop = asyncio.get_running_loop()
        retry_deadline: float | None = None
        retry_delay = self.retry_initial_delay

        while True:
            try:
                loss = await self._connect_once()
            except asyncio.CancelledError:
                raise  # loop teardown in progress, not a lost connection
            except InvalidStatus as exc:
                loss = _http_loss(exc.response.status_code)
                log.warning("relay answered HTTP %s", exc.response.status_code)
            except ConnectionClosed as exc:
                close = exc.rcvd or exc.sent
                loss = _close_loss(close.code if close else None,
                                   close.reason if close else None)
            except (OSError, asyncio.TimeoutError) as exc:
                log.warning("connection problem: %s", exc or type(exc).__name__)
                loss = _ConnectionLoss(
                    f"Connection to the relay was lost: "
                    f"{exc or type(exc).__name__}", True)
            except Exception:
                # Unexpected/local errors are not safe to retry blindly.
                log.exception("unexpected error in connection attempt")
                loss = _ConnectionLoss(
                    "Connection to the relay was lost: see the log for "
                    "details.", False)

            if loss is None or self._stop_event.is_set():
                # stop() won the race against the failing connection.
                self._set_state("offline")
                return

            now = loop.time()
            if (loss.retryable and self.reconnect_window
                    and self._state == "online"):
                # Only interruptions of an established connection are retried.
                # A successful reconnection starts a fresh window; subsequent
                # failures while "connecting" share the original deadline.
                retry_deadline = now + self.reconnect_window
                retry_delay = self.retry_initial_delay

            remaining = (retry_deadline - now
                         if loss.retryable and retry_deadline is not None
                         else 0)
            if remaining <= 0:
                self._set_state("fatal")
                raise Fatal(loss.reason)

            # Report the interruption before sleeping, so the widget leaves
            # "connected" immediately but keeps its browser visible.
            self._set_state("connecting")
            delay = min(retry_delay, remaining)
            log.info("connection lost; retrying in %.1f seconds (%.1f seconds "
                     "left)", delay, remaining)
            try:
                await asyncio.wait_for(self._stop_event.wait(), delay)
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                self._set_state("offline")
                return
            retry_delay = min(retry_delay * 2, self.retry_max_delay)

    async def _connect_once(self) -> _ConnectionLoss | None:
        """Dial, handshake, and serve frames until this connection ends.

        Return a classified loss, or None when stop() ended the connection.
        """
        log.info("connecting to %s", self.ws_url)
        async with connect(
            self.ws_url,
            additional_headers={"Authorization": f"Bearer {self.token}"},
            max_size=MAX_MESSAGE,
            open_timeout=15,
        ) as ws:
            self._ws = ws
            try:
                names = self.server_names
                validate_server_list(names)  # fail fast on a bad registry, before hello
                await ws.send(dumps({"type": "hello", "servers": names}))
                welcome = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if welcome.get("type") != "welcome":
                    raise ConnectionError(f"unexpected reply from relay: {welcome}")
                self._set_state("online")
                log.info("connected; paired to user %r; exposing: %s",
                         welcome.get("user_id"), ", ".join(self.server_names))
                async for raw in ws:
                    try:
                        await self._handle(ws, json.loads(raw))
                    except asyncio.CancelledError:
                        raise  # shutdown in progress: run the shielded cleanup below
                    except Exception:
                        log.exception("error while handling a frame from the relay")
            except ConnectionClosed:
                pass
            finally:
                self._ws = None
                await self._stop_all()
            if not self._stop_event.is_set():
                # Preserve the close code: in particular, 4001 means that
                # another agent took over and must never be retried.
                return _close_loss(ws.close_code, ws.close_reason)
        return None  # stop() ended the connection: a clean exit, not a loss

    # -- frame handling ------------------------------------------------------

    async def _handle(self, ws, frame: dict) -> None:
        kind, sid = frame.get("type"), frame.get("session")

        async def send(f: dict) -> None:
            await ws.send(dumps(f))

        if kind == "open":
            name = frame.get("server")
            provider = self.providers.get(name)
            if provider is None:
                await send({"type": "closed", "session": sid,
                            "reason": f"server {name!r} is not available on this agent"})
                return
            try:
                # create() never asks the user for start arguments: a plain
                # "open" (the chat lists every server's tools on startup,
                # selected or not) raises NeedsConfiguration for an
                # unconfigured server instead of popping up a dialog -- see
                # ProviderBase.resolve_args. It may still block briefly (a
                # subprocess or a remote handshake), so it runs in a worker
                # thread: this loop keeps serving pings and other frames.
                instance = await asyncio.to_thread(
                    provider.create, sid, send, lambda s: self.sessions.pop(s, None))
                await instance.start()  # started before the next frame (the 'initialize') is handled
            except NeedsConfiguration as exc:
                # Not an error: the server is fine, it only needs its settings
                # chosen first (the widget's Configure button does that). Tell
                # the chat with a stable reason it can recognize.
                log.info("[%s] server %r needs configuration before it can be used",
                         str(sid)[:8], name)
                await send({"type": "closed", "session": sid, "reason": exc.reason})
                return
            except Exception as exc:
                log.warning("[%s] could not start server %r: %s", str(sid)[:8], name, exc)
                await send({"type": "closed", "session": sid, "reason": f"could not start server: {exc}"})
                return
            self.sessions[sid] = instance
            self.session_servers[sid] = name
        elif kind == "message":
            instance = self.sessions.get(sid)
            if instance is not None and isinstance(frame.get("data"), dict):
                await instance.write(frame["data"])
        elif kind == "close":
            instance = self.sessions.pop(sid, None)
            self.session_servers.pop(sid, None)
            if instance is not None:
                task = asyncio.create_task(instance.stop())
                self._background.add(task)
                task.add_done_callback(self._background.discard)

    async def _stop_all(self) -> None:
        """Stop every live session instance.

        Shielded: this runs from a `finally` while the surrounding task may be
        cancelled (e.g. a session transport failure tearing the connection
        down). Without the shield the first `await` would re-raise CancelledError
        and leave instances running; with it they are always cleaned up. A
        per-instance timeout keeps one wedged instance from blocking the rest.
        """
        instances, self.sessions = list(self.sessions.values()), {}
        self.session_servers.clear()
        if not instances:
            return

        async def stop_one(inst) -> None:
            try:
                await asyncio.wait_for(asyncio.shield(inst.stop()), 15)
            except Exception:
                log.exception("error while stopping session instance %s",
                              getattr(inst, "sid", "?")[:8])

        # shield so cancellation of THIS task doesn't abort the cleanups: the
        # gather keeps running in the background and every instance is stopped
        try:
            await asyncio.shield(asyncio.gather(*(stop_one(i) for i in instances)))
        except asyncio.CancelledError:
            pass  # we are being cancelled (e.g. teardown after a failure); the
                  # shielded cleanups above still complete in the background
        except Exception:
            log.exception("error while stopping session instances")
