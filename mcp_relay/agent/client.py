"""Relay client: dials OUT to the relay and bridges it to local MCP servers.

This is the generic, app-agnostic core of the desktop agent (the CLI in
agent.py and the Qt widget in widget.py are thin wrappers around it):

    LibreChat --HTTP--> relay <--WebSocket-- RelayClient --frames--> ServerProvider(s)

Never reconnects on its own: whenever the connection is lost -- the relay
closing it (e.g. close code 4001 because another agent connected, or 4401/
4403 because the device was rejected/revoked) or a network error -- the run
ends in the "fatal" state and raises Fatal, leaving the decision what to do
to the embedding app (the widget shows its "fatal" state, which mirrors the
disconnected state, and reconnects only when the user asks). The only clean
exit is stop(), which returns with state "offline". State changes are
reported through the optional ``on_state`` callback
("connecting" | "online" | "offline" | "fatal").
"""

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .protocol import MAX_MESSAGE, dumps, validate_server_list
from .servers import NeedsConfiguration, ServerProvider, check_providers

log = logging.getLogger("relay-agent")


class Fatal(Exception):
    """The connection run ended; the caller decides whether and how to retry."""


class RelayClient:
    def __init__(self, relay_url: str, token: str,
                 providers: dict[str, ServerProvider],
                 on_state: Callable[[str], None] | None = None):
        self.ws_url = re.sub(r"^http", "ws", relay_url.rstrip("/"), count=1) + "/agent/connect"
        self.token = token
        self.providers = check_providers(providers)
        self.on_state = on_state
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
        """Serve the relay until the connection ends; never reconnects.

        Any lost connection -- the relay closing it (e.g. close code 4001
        because another agent connected, or 4401/4403 because the device was
        rejected/revoked) or a network error -- ends the run: the state
        becomes "fatal" and a Fatal carrying a short, user-presentable
        reason is raised, leaving the decision to the embedding app (the
        widget shows its fatal state, which mirrors the disconnected one,
        and reconnects only when the user presses Connect). The only clean
        exit is stop(), which returns with state "offline".
        """
        self._stop_event = asyncio.Event()
        self._set_state("connecting")
        try:
            loss = await self._connect_once()
        except asyncio.CancelledError:
            raise  # loop teardown in progress, not a lost connection
        except InvalidStatus as exc:
            if exc.response.status_code in (401, 403):
                loss = ("The relay rejected this device's credentials "
                        "(revoked?). Pair again.")
            else:
                log.warning("relay answered HTTP %s", exc.response.status_code)
                loss = f"The relay answered with HTTP {exc.response.status_code}."
        except (OSError, ConnectionClosed, asyncio.TimeoutError) as exc:
            log.warning("connection problem: %s", exc or type(exc).__name__)
            loss = f"Connection to the relay was lost: {exc or type(exc).__name__}"
        except Exception:
            # Defensive: an unexpected error must not leave the caller
            # hanging in state "connecting" forever; it is a lost connection
            # too.
            log.exception("unexpected error in connection attempt")
            loss = "Connection to the relay was lost: see the log for details."
        if self._stop_event.is_set():
            # stop() won the race against the failing connection: clean exit
            self._set_state("offline")
            return
        self._set_state("fatal")
        raise Fatal(loss or "Connection to the relay was lost.")

    async def _connect_once(self) -> str | None:
        """One connection: dial, handshake, serve frames until it ends.

        Returns a short, user-presentable message saying why the connection
        was lost, or None when it was ended deliberately by stop().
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
                # The connection ended without the user asking for it: that
                # is a loss -- often the relay says why it closed (e.g. 4001
                # "another agent connected"), otherwise it was a network
                # error -- and the run must end fatally rather than
                # reconnect automatically.
                if ws.close_code is not None and ws.close_reason:
                    return (f"The relay closed the connection ({ws.close_code}: "
                            f"{ws.close_reason}).")
                if ws.close_code not in (None, 1000, 1001, 1006):
                    return f"The relay closed the connection (code {ws.close_code})."
                return "Connection to the relay was lost."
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
