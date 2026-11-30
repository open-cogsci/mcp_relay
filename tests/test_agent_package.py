"""Smoke tests for the mcp_relay.agent package (no relay or Qt needed).

    pip install pytest
    pytest -q tests/
"""

import asyncio
import contextlib
import json
import os
import stat
import sys
import threading
import time
import pytest
from mcp_relay.agent import (Fatal, MCPServer, InProcessServerProvider,
                             RelayClient, StdioServerProvider, UrlServerProvider,
                             check_providers, load_state, parse_server_spec,
                             save_state, validate_server_list)


# -- registry / parsing ------------------------------------------------------


def test_parse_server_spec():
    name, argv = parse_server_spec(f"hello={sys.executable} hello_server.py")
    assert name == "hello"
    assert argv[0] == sys.executable
    for bad in ("noequals", "=python x.py", "hello=", "bad name=x", "relay=x"):
        with pytest.raises(ValueError):
            parse_server_spec(bad)


def test_check_providers_rejects_bad_names():
    for bad in ({"relay": object()}, {"bad name": object()}, {}):
        with pytest.raises(ValueError):
            check_providers(bad)
    providers = {"hello": object()}
    assert check_providers(providers) is providers
    # A provider whose .name doesn't match its registry key is rejected.
    with pytest.raises(ValueError):
        check_providers({"hello": StdioServerProvider("other", ["true"])})


def test_provider_constructors_validate_names():
    with pytest.raises(ValueError):
        StdioServerProvider("relay", ["true"])
    with pytest.raises(ValueError):
        InProcessServerProvider("bad name", lambda: None)
    with pytest.raises(ValueError):
        UrlServerProvider("ok", "ftp://x")


def test_validate_server_list():
    assert validate_server_list(["a", "b"]) == ["a", "b"]
    assert validate_server_list([]) == []
    for bad in ("x", [1], ["relay"], ["bad name"], ["a", "a"], None):
        with pytest.raises(ValueError):
            validate_server_list(bad)


# -- provider metadata: display_name / args_provider / args_description --------


def test_provider_metadata_defaults_and_overrides():
    p = StdioServerProvider("hello", ["true"])
    assert p.name == "hello" and p.display_name == "hello"
    assert p.argv == ["true"]

    q = UrlServerProvider("remote", "http://x/mcp", display_name="Remote server",
                          args_provider=lambda: None)
    assert q.display_name == "Remote server"
    assert q.url == "http://x/mcp"
    assert callable(q.args_provider)

    r = InProcessServerProvider("inproc", lambda: None, display_name="In process")
    assert r.display_name == "In process"


def test_stdio_args_provider_appends_argv_at_create():
    """create() resolves the start arguments lazily (first use) and caches
    them for every later session."""
    calls = []

    def args():
        calls.append(1)
        return ["/some/root"]

    p = StdioServerProvider("files", ["mcp-server-filesystem"], args_provider=args)
    assert p.argv == ["mcp-server-filesystem"]  # base argv is unchanged
    inst = p.create("sess", send=None, on_exit=lambda s: None)
    assert inst.argv == ["mcp-server-filesystem", "/some/root"]
    assert len(calls) == 1
    # ... and caches: further sessions reuse the args without calling again
    inst2 = p.create("sess2", send=None, on_exit=lambda s: None)
    assert inst2.argv == ["mcp-server-filesystem", "/some/root"]
    assert len(calls) == 1
    # a single string is wrapped; None means no extra args
    p2 = StdioServerProvider("s", ["cmd"], args_provider=lambda: "/root")
    assert p2.create("s1", None, lambda s: None).argv == ["cmd", "/root"]
    p3 = StdioServerProvider("n", ["cmd"], args_provider=lambda: None)
    assert p3.create("s2", None, lambda s: None).argv == ["cmd"]
    # a bad return type raises (the client turns this into a 'closed' frame)
    p4 = StdioServerProvider("bad", ["cmd"], args_provider=lambda: 42)
    with pytest.raises(TypeError):
        p4.create("s3", None, lambda s: None)


def test_args_resolve_lazily_and_invalidate_args_asks_anew():
    """The lazy-args contract: nothing is asked at construction; ``create()``
    asks on first use and caches; ``invalidate_args()`` (the widget's
    Reconfigure button) makes the next use ask anew."""
    calls = []

    def args():
        calls.append(len(calls))
        return [f"/root-{len(calls)}"]

    p = StdioServerProvider("files", ["cmd"], args_provider=args)
    assert calls == []
    assert p.args_resolved is False
    assert p.create("s1", None, lambda s: None).argv == ["cmd", "/root-1"]
    assert p.create("s2", None, lambda s: None).argv == ["cmd", "/root-1"]
    assert calls == [0]  # asked once, cached for every later session
    p.invalidate_args()  # what Reconfigure does
    assert p.args_resolved is False
    assert p.create("s3", None, lambda s: None).argv == ["cmd", "/root-2"]
    assert calls == [0, 1]  # asked anew after the invalidation


def test_failed_args_resolution_keeps_cache_unresolved():
    """If args_provider raises (e.g. the user cancels the dialog) the failed
    session is closed by the client; the cache stays unresolved, so the next
    session asks again."""
    calls = []

    def args():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("user cancelled")
        return ["/ok"]

    p = StdioServerProvider("files", ["cmd"], args_provider=args)
    with pytest.raises(RuntimeError, match="cancelled"):
        p.create("s1", None, lambda s: None)  # the client sends a 'closed' frame
    assert p.args_resolved is False and p.resolved_args is None
    assert p.create("s2", None, lambda s: None).argv == ["cmd", "/ok"]
    assert len(calls) == 2


def test_args_description_metadata():
    """args_description formats the resolved start arguments for the widget's
    Reconfigure row; it is only ever called with resolved arguments, and
    resolved_args/args_resolved peek without ever asking."""
    p = StdioServerProvider("files", ["cmd"], args_provider=lambda: "/root",
                           args_description=lambda root: f"Access to {root}")
    assert callable(p.args_description) and not p.args_resolved
    assert p.resolved_args is None  # peek-only: never asks
    p.resolve_args()
    assert p.args_resolved and p.resolved_args == "/root"
    assert p.args_description(p.resolved_args) == "Access to /root"


def test_inprocess_args_provider_becomes_factory_args():
    seen = []

    def factory(root):
        seen.append(root)
        return MCPServer("t")

    p = InProcessServerProvider("fs", factory, args_provider=lambda: ["/root"])
    inst = p.create("sess", send=None, on_exit=lambda s: None)
    assert inst._args == ("/root",)
    # scalar and None are normalized too
    p2 = InProcessServerProvider("s", factory, args_provider=lambda: "/r")
    assert p2.create("x", None, lambda s: None)._args == ("/r",)
    p3 = InProcessServerProvider("n", factory)
    assert p3.create("y", None, lambda s: None)._args == ()


def test_url_args_provider_appends_path_or_headers():
    p = UrlServerProvider("r", "http://x/mcp", args_provider=lambda: ["team", "42"])
    inst = p.create("s", None, lambda s: None)
    assert inst.url == "http://x/mcp/team/42" and inst.headers == {}
    p2 = UrlServerProvider("r", "http://x/mcp/", args_provider=lambda: {"X-Token": "t"})
    inst2 = p2.create("s", None, lambda s: None)
    assert inst2.url == "http://x/mcp/" and inst2.headers == {"X-Token": "t"}
    p3 = UrlServerProvider("r", "http://x/mcp", headers={"A": "1"})
    inst3 = p3.create("s", None, lambda s: None)
    assert inst3.url == "http://x/mcp" and inst3.headers == {"A": "1"}


def test_close_server_sessions_stops_only_that_server():
    """close_server_sessions (the Reconfigure plumbing) pops and stops only
    the named server's sessions and cleans both indexes; the other servers'
    sessions are untouched, and a server with no live sessions is a no-op.
    Without a connection no 'closed' frames go out, but the instances are
    still stopped."""

    async def main() -> None:
        client = RelayClient("http://relay.test", "tok",
                             {"a": StdioServerProvider("a", ["true"]),
                              "b": StdioServerProvider("b", ["true"])})

        class FakeInst:
            def __init__(self):
                self.stopped = False

            async def stop(self):
                self.stopped = True

        ia, ib = FakeInst(), FakeInst()
        client.sessions.update({"s1": ia, "s2": ib})
        client.session_servers.update({"s1": "a", "s2": "b"})
        await client.close_server_sessions("a")
        assert "s1" not in client.sessions
        assert "s1" not in client.session_servers
        assert set(client.sessions) == {"s2"}  # the other server is untouched
        await asyncio.sleep(0.05)  # let the background stop task run
        assert ia.stopped and not ib.stopped
        await client.close_server_sessions("a")  # no live sessions: no-op
        assert set(client.sessions) == {"s2"}

    asyncio.run(main())


# -- client ----------------------------------------------------------------


def test_client_ws_url_and_server_names():
    c = RelayClient("http://localhost:8080/", "tok",
                    {"hello": StdioServerProvider("hello", ["true"])})
    assert c.ws_url == "ws://localhost:8080/agent/connect"
    assert c.server_names == ["hello"]


def test_client_open_frame_for_unknown_or_failing_server_sends_closed():
    """An 'open' for a server the agent does not expose, or whose
    args_provider raises, must produce a 'closed' frame for that session
    only -- never an exception.

    create() runs in a worker thread (asyncio.to_thread) so a blocking
    args_provider (e.g. a GUI dialog) cannot stall the agent's event loop.
    """

    async def main() -> None:
        sent = []
        loop_thread = threading.get_ident()
        create_threads = set()

        class FakeWs:
            async def send(self, raw: str) -> None:
                sent.append(json.loads(raw))

        def boom():
            raise RuntimeError("user cancelled the dialog")

        def slow():
            create_threads.add(threading.get_ident())
            time.sleep(0.05)  # would block the event loop if run inline
            return ["/root"]

        providers = {
            "boom": StdioServerProvider("boom", ["true"], args_provider=boom),
            "slow": StdioServerProvider("slow", ["true"], args_provider=slow),
        }
        c = RelayClient("http://x/", "tok", providers)
        ws = FakeWs()
        await c._handle(ws, {"type": "open", "session": "s1", "server": "boom"})
        await c._handle(ws, {"type": "open", "session": "s2", "server": "nope"})
        await c._handle(ws, {"type": "open", "session": "s3", "server": "slow"})
        closed = {(f["session"], f["reason"]) for f in sent if f.get("type") == "closed"}
        assert any(s == "s1" and "user cancelled" in r for s, r in closed)
        assert any(s == "s2" and "not available" in r for s, r in closed)
        # the slow args_provider really ran off the event-loop thread ...
        assert create_threads and loop_thread not in create_threads
        # ... and its args were used: 'slow' started (no closed frame for s3)
        assert not any(s == "s3" for s, _ in closed)
        assert "s3" in c.sessions
        await c._stop_all()

    asyncio.run(main())


def test_run_forever_goes_fatal_and_never_reconnects(monkeypatch):
    """Any lost connection must END run_forever rather than retry: state
    "fatal" plus a user-presentable Fatal, with exactly one connect attempt.

    Regression: run_forever used to be a backoff loop that swallowed every
    error (including Fatal), so a replaced agent kept silently reconnecting.
    """
    import mcp_relay.agent.client as client_mod

    attempts = []

    async def fake_connect(self):
        attempts.append(1)
        return "lost"

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)

    with pytest.raises(Fatal):
        asyncio.run(RelayClient("http://x/", "tok",
                                {"hello": StdioServerProvider("hello", ["true"])}).run_forever())
    assert len(attempts) == 1  # never reconnected


def test_stop_is_the_only_clean_exit(monkeypatch):
    """stop() must end run_forever normally (state "offline", no Fatal):
    a deliberate disconnect is not a lost connection."""
    import mcp_relay.agent.client as client_mod

    async def fake_connect_once(self):
        # Stands in for "serve frames until asked to stop".
        await self._stop_event.wait()
        return None

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once",
                        fake_connect_once)

    async def main() -> None:
        states = []
        client = RelayClient("http://x/", "tok",
                             {"hello": StdioServerProvider("hello", ["true"])},
                             on_state=states.append)
        run_task = asyncio.create_task(client.run_forever())
        await asyncio.sleep(0.01)  # let the run enter _connect_once
        await client.stop()
        await run_task  # returns cleanly instead of raising Fatal
        assert states == ["connecting", "offline"]

    asyncio.run(main())


# -- credentials -------------------------------------------------------------


def test_credentials_roundtrip(tmp_path):
    p = tmp_path / "sub" / "creds.json"
    save_state(p, {"relay": "http://x", "device_token": "t"})
    assert load_state(p)["device_token"] == "t"
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert load_state(tmp_path / "missing.json") is None


# -- in-process server end to end (no network) --------------------------------


def _make_hello_server():
    server = MCPServer("hello-test")

    @server.tool()
    def hello_world(name: str = "world") -> str:
        """Say hello."""
        return f"Hello, {name}!"

    return server


def test_inprocess_server_roundtrip():
    """Drive an in-process MCP server exactly the way RelayClient would."""

    async def main() -> None:
        frames = []

        async def send(frame: dict) -> None:
            frames.append(frame)

        inst = InProcessServerProvider("hello", _make_hello_server).create(
            "sess1", send, on_exit=lambda sid: None)
        await inst.start()
        await inst.write({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "0"}}})
        await inst.write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await inst.write({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                          "params": {"name": "hello_world", "arguments": {"name": "relay"}}})
        for _ in range(200):  # wait up to ~10s for both responses
            await asyncio.sleep(0.05)
            ids = {f["data"].get("id") for f in frames
                   if f.get("type") == "message" and isinstance(f.get("data"), dict)}
            if {1, 2} <= ids:
                break
        await inst.stop()

        msgs = {f["data"]["id"]: f["data"] for f in frames
                if f.get("type") == "message" and isinstance(f.get("data"), dict)}
        assert 1 in msgs and "result" in msgs[1], msgs
        assert msgs[1]["result"]["serverInfo"]["name"] == "hello-test"
        assert 2 in msgs and "result" in msgs[2], msgs
        assert msgs[2]["result"]["content"][0]["text"] == "Hello, relay!"

    asyncio.run(main())


# -- regression: URL provider must not take down the agent ---------------------
# Before the dedicated-task rework, entering streamable_http_client in the
# WebSocket-loop task meant one unreachable remote cancelled the whole agent
# ("Attempted to exit cancel scope in a different task than it was entered in").


def test_url_instance_unreachable_remote_sends_closed_not_exception():
    """An unreachable remote must end its own session via a 'closed' frame, and
    start()/write()/stop() must never raise or cancel the caller's task."""

    async def main() -> None:
        frames = []
        exited = []

        async def send(frame: dict) -> None:
            frames.append(frame)

        # Port 1 is closed on any sane machine -> ConnectError on first POST.
        inst = UrlServerProvider("remote", "http://127.0.0.1:1/mcp").create(
            "sess-x", send, on_exit=exited.append)
        await inst.start()  # lazy connect: must NOT raise even though remote is down
        # Feed it the client's initialize, exactly like RelayClient._handle would.
        await inst.write({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "0"}}})
        # Wait for the transport to fail and report 'closed'.
        for _ in range(300):  # up to ~15s
            await asyncio.sleep(0.05)
            if any(f.get("type") == "closed" for f in frames):
                break
        await inst.stop()  # must be safe from this (the caller's) task
        assert exited == ["sess-x"], exited
        closed = [f for f in frames if f.get("type") == "closed"]
        assert closed and closed[0]["session"] == "sess-x", frames
        assert "127.0.0.1:1" in closed[0]["reason"], closed[0]

    asyncio.run(main())  # would raise RuntimeError/CancelledError before the fix


def test_url_instance_stop_from_another_task_and_while_cancelling():
    """stop() must work when called from a different task than start() (the
    relay's 'close' frame spawns a background task for it) and must not raise
    'exit cancel scope in a different task' or propagate CancelledError."""

    async def main() -> None:
        frames = []

        async def send(frame: dict) -> None:
            frames.append(frame)

        inst = UrlServerProvider("remote", "http://127.0.0.1:1/mcp").create(
            "sess-y", send, on_exit=lambda sid: None)
        await inst.start()
        await inst.write({"jsonrpc": "2.0", "id": 1, "method": "ping"})

        async def stopper():
            await asyncio.sleep(0.2)
            await inst.stop()  # from a different task than start()

        stop_task = asyncio.create_task(stopper())
        # Cancel the host task while the stopper is running, mimicking the
        # original crash where cleanup ran in a cancelled task.
        await asyncio.sleep(0.1)
        current = asyncio.current_task()
        current.cancel()
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass  # host is cancelled now; the shielded stop must still complete
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(stop_task), 10)
        # Second stop from the host task must be a harmless no-op.
        with contextlib.suppress(asyncio.CancelledError):
            await inst.stop()

    asyncio.run(main())
