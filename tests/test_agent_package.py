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
                             NEEDS_CONFIGURATION_REASON, NeedsConfiguration,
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
    """create() never asks for the start arguments itself (a session request
    may be the chat merely listing tools): an unresolved server is refused
    with NeedsConfiguration and args_provider is not run. Once the user has
    configured the server (resolve_args), every session reuses the cached
    arguments without asking again."""
    calls = []

    def args():
        calls.append(1)
        return ["/some/root"]

    p = StdioServerProvider("files", ["mcp-server-filesystem"], args_provider=args)
    assert p.argv == ["mcp-server-filesystem"]  # base argv is unchanged
    with pytest.raises(NeedsConfiguration):
        p.create("sess0", send=None, on_exit=lambda s: None)  # a bare probe
    assert calls == []  # nobody asked the user
    assert p.resolve_args() == ["/some/root"]  # the widget's Configure button
    assert len(calls) == 1
    inst = p.create("sess", send=None, on_exit=lambda s: None)
    assert inst.argv == ["mcp-server-filesystem", "/some/root"]
    # ... and caches: further sessions reuse the args without calling again
    inst2 = p.create("sess2", send=None, on_exit=lambda s: None)
    assert inst2.argv == ["mcp-server-filesystem", "/some/root"]
    assert len(calls) == 1
    # a single string is wrapped
    p2 = StdioServerProvider("s", ["cmd"], args_provider=lambda: "/root")
    p2.resolve_args()
    assert p2.create("s1", None, lambda s: None).argv == ["cmd", "/root"]
    # A None answer means "nothing configured" (e.g. the dialog was
    # cancelled): it resolves nothing, so sessions keep being refused until
    # the user configures the server for real. (A server that needs no
    # arguments should simply have no args_provider.)
    p3 = StdioServerProvider("n", ["cmd"], args_provider=lambda: None)
    assert p3.resolve_args() is None and p3.args_resolved is False
    with pytest.raises(NeedsConfiguration):
        p3.create("s2", None, lambda s: None)
    # a bad return type raises out of the explicit ask (the widget logs it)
    p4 = StdioServerProvider("bad", ["cmd"], args_provider=lambda: 42)
    with pytest.raises(TypeError):
        p4.resolve_args()
    assert p4.args_resolved is False


def test_args_resolve_on_request_and_invalidate_args_asks_anew():
    """The start-arguments contract: nothing is asked at construction, and a
    session (``create()``) never asks either -- it is refused while
    unresolved. Only ``resolve_args()`` (the widget's Configure button) asks;
    the answer is cached for every later session, and ``invalidate_args()``
    (Reconfigure) makes the next explicit ask anew."""
    calls = []

    def args():
        calls.append(len(calls))
        return [f"/root-{len(calls)}"]

    p = StdioServerProvider("files", ["cmd"], args_provider=args)
    assert calls == [] and p.args_resolved is False
    with pytest.raises(NeedsConfiguration):
        p.create("s1", None, lambda s: None)  # a session cannot ask
    assert calls == []
    assert p.resolve_args() == ["/root-1"]  # the user's explicit request
    assert p.create("s2", None, lambda s: None).argv == ["cmd", "/root-1"]
    assert p.create("s3", None, lambda s: None).argv == ["cmd", "/root-1"]
    assert calls == [0]  # asked once, cached for every later session
    p.invalidate_args()  # what Reconfigure does
    assert p.args_resolved is False
    with pytest.raises(NeedsConfiguration):
        p.create("s4", None, lambda s: None)  # unconfigured again: refused
    assert p.resolve_args() == ["/root-2"]
    assert calls == [0, 1]  # asked anew after the invalidation


def test_probe_never_asks_and_uses_a_stable_reason():
    """The reason LibreChat connects on startup: it lists every server's
    tools, selected or not. A probe of an unconfigured server must therefore
    never run args_provider (no folder dialog pops up uninvited); it is
    refused with NeedsConfiguration carrying a stable, recognizable reason."""
    from mcp_relay.agent import NEEDS_CONFIGURATION_REASON as reason

    def must_not_run():
        raise AssertionError("a probe must never ask the user for arguments")

    for make in (
        lambda: StdioServerProvider("files", ["cmd"], args_provider=must_not_run),
        lambda: InProcessServerProvider("fs", lambda root: None, args_provider=must_not_run),
        lambda: UrlServerProvider("remote", "http://x/mcp", args_provider=must_not_run),
    ):
        p = make()
        with pytest.raises(NeedsConfiguration) as info:
            p.create("s", None, lambda s: None)
        assert info.value.reason == reason
        assert info.value.reason.startswith("needs configuration")
        assert p.args_resolved is False


def test_plain_servers_need_no_configuration():
    """Regression: a provider WITHOUT an args_provider has nothing to
    configure. It must never be refused -- every plain server (hello, a
    remote passthrough, ...) kept working when the probe rule was added."""
    class Boom:
        def __init__(self, *a):
            raise AssertionError("resolve_args must not consult a provider that has none")

    p = StdioServerProvider("hello", ["true"])
    assert p.args_resolved is False  # never "resolved", and that is fine
    assert p.resolve_args(ask=False) is None
    assert p.create("s", None, lambda s: None).argv == ["true"]
    q = InProcessServerProvider("remote", lambda: None)
    assert q.create("s", None, lambda s: None)._args == ()


def test_failed_args_resolution_keeps_cache_unresolved():
    """If args_provider raises while the user configures the server (e.g. the
    folder dialog is cancelled) the server stays unconfigured: nothing is
    cached or persisted, sessions keep being refused, and the next Configure
    asks again."""
    calls = []

    def args():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("user cancelled")
        return ["/ok"]

    p = StdioServerProvider("files", ["cmd"], args_provider=args)
    with pytest.raises(RuntimeError, match="cancelled"):
        p.resolve_args()  # the widget catches this and logs it
    assert p.args_resolved is False and p.resolved_args is None
    with pytest.raises(NeedsConfiguration):
        p.create("s1", None, lambda s: None)  # still refused, nothing asked
    assert len(calls) == 1
    assert p.resolve_args() == ["/ok"]  # the user tries again and succeeds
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


def test_args_unresolved_description_metadata():
    """args_unresolved_description is optional provider metadata: None by
    default (the widget then shows its generic hint), a string when given."""
    p = StdioServerProvider("files", ["cmd"], args_provider=lambda: "/root")
    assert p.args_unresolved_description is None
    q = StdioServerProvider("files", ["cmd"], args_provider=lambda: "/root",
                            args_unresolved_description="No folder specified yet")
    assert q.args_unresolved_description == "No folder specified yet"


class _DictStore:
    """A minimal QSettings-like store (value / setValue / remove / sync)."""

    def __init__(self):
        self.data = {}
        self.syncs = 0

    def value(self, key, default=None):
        return self.data.get(key, default)

    def setValue(self, key, value):
        self.data[key] = value

    def remove(self, key):
        self.data.pop(key, None)

    def sync(self):
        self.syncs += 1


def test_args_are_persisted_in_args_settings():
    """Resolved start arguments are saved to args_settings under
    mcp_args/<name> (and synced right away), so a new provider for the same
    store -- i.e. after an application restart -- starts out already
    resolved and never asks again. invalidate_args (Reconfigure) removes
    the stored copy as well, so the next start asks anew."""
    calls = []

    def args():
        calls.append(1)
        return "/home/me/project"

    store = _DictStore()
    p = StdioServerProvider("files", ["cmd"], args_provider=args,
                           args_settings=store)
    assert not p.args_resolved  # nothing stored yet: the first use asks
    assert p.resolve_args() == "/home/me/project"
    assert store.data == {"mcp_args/files": "/home/me/project"}
    assert store.syncs >= 1

    # A fresh provider over the same store (= the next application start)
    # is seeded from it: resolved at construction, args_provider never called.
    q = StdioServerProvider("files", ["cmd"], args_provider=args,
                           args_settings=store)
    assert q.args_resolved and q.resolved_args == "/home/me/project"
    assert q.create("s", None, lambda s: None).argv == ["cmd", "/home/me/project"]
    assert calls == [1]

    # Reconfigure: the stored copy goes too, so a restart does not resurrect it.
    q.invalidate_args()
    assert not q.args_resolved and store.data == {}
    r = StdioServerProvider("files", ["cmd"], args_provider=args,
                           args_settings=store)
    assert not r.args_resolved


def test_args_none_is_not_persisted_and_failed_store_is_survived():
    """A None from args_provider means 'nothing configured' (e.g. the user
    cancelled the dialog): it is neither cached nor persisted, so the next
    use asks again. A store that raises must never break the session the
    arguments were resolved for: the in-memory cache still works."""
    calls = []

    def cancel():
        calls.append(1)
        return None

    store = _DictStore()
    p = StdioServerProvider("files", ["cmd"], args_provider=cancel,
                           args_settings=store)
    assert p.resolve_args() is None
    assert p.resolve_args() is None
    assert calls == [1, 1]  # asked again, every time
    assert not p.args_resolved and store.data == {}

    class BrokenStore(_DictStore):
        def setValue(self, key, value):
            raise OSError("disk full")

        def remove(self, key):
            raise OSError("disk full")

        def value(self, key, default=None):
            raise OSError("disk full")

    q = StdioServerProvider("files", ["cmd"], args_provider=lambda: "/ok",
                           args_settings=BrokenStore())  # reading fails: unresolved
    assert not q.args_resolved
    assert q.resolve_args() == "/ok"  # writing fails: still resolved in memory
    assert q.args_resolved and q.resolved_args == "/ok"
    q.invalidate_args()  # clearing fails: still invalidated in memory
    assert not q.args_resolved


def test_on_args_changed_reports_resolve_and_invalidate():
    """on_args_changed(name) fires when the arguments become resolved and when
    they are invalidated (the widget refreshes its row through it), but not
    for a None answer; an exception in the callback is logged, not raised."""
    events = []
    p = StdioServerProvider("files", ["cmd"], args_provider=lambda: None)
    p.on_args_changed = events.append
    assert p.resolve_args() is None and events == []  # nothing changed
    p2 = StdioServerProvider("files", ["cmd"], args_provider=lambda: "/root",
                            args_settings=_DictStore())
    p2.on_args_changed = events.append
    p2.resolve_args()
    p2.resolve_args()  # cached: no second notification
    assert events == ["files"]
    p2.invalidate_args()
    p2.invalidate_args()  # already unresolved: not reported again
    assert events == ["files", "files"]

    def boom(name):
        raise RuntimeError("widget is gone")

    p2.on_args_changed = boom
    p2.resolve_args()  # must not raise
    assert p2.args_resolved


def test_concurrent_first_use_asks_once():
    """Two sessions probing an unresolved server at the same time produce one
    args_provider call (one folder dialog), not two."""
    import threading

    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow_args():
        calls.append(1)
        entered.set()
        release.wait(5)
        return "/root"

    p = StdioServerProvider("files", ["cmd"], args_provider=slow_args)
    results = []
    threads = [threading.Thread(target=lambda: results.append(p.resolve_args()))
               for _ in range(2)]
    threads[0].start()
    entered.wait(5)
    threads[1].start()
    threads[1].join(0.2)  # blocked on the lock while the first call is pending
    assert not results
    release.set()
    for t in threads:
        t.join(5)
    assert calls == [1] and results == ["/root", "/root"]


def test_args_persist_in_real_qsettings(tmp_path):
    """End to end with a real QSettings store on disk: what one provider saves,
    a provider created afterwards reads back."""
    pytest.importorskip("qtpy.QtCore")
    from qtpy.QtCore import QSettings

    ini = tmp_path / "app.ini"
    calls = []

    def args():
        calls.append(1)
        return "/home/me/data"

    def store():
        s = QSettings(str(ini), QSettings.Format.IniFormat)
        s.sync()
        return s

    p = InProcessServerProvider("files", lambda root: None, args_provider=args,
                               args_settings=store())
    p.resolve_args()
    q = InProcessServerProvider("files", lambda root: None, args_provider=args,
                                args_settings=store())
    assert q.args_resolved and q.resolved_args == "/home/me/data"
    assert calls == [1]
    q.invalidate_args()
    r = InProcessServerProvider("files", lambda root: None, args_provider=args,
                                args_settings=store())
    assert not r.args_resolved


def test_inprocess_args_provider_becomes_factory_args():
    seen = []

    def factory(root):
        seen.append(root)
        return MCPServer("t")

    p = InProcessServerProvider("fs", factory, args_provider=lambda: ["/root"])
    with pytest.raises(NeedsConfiguration):  # a session never asks by itself
        p.create("sess", send=None, on_exit=lambda s: None)
    p.resolve_args()
    inst = p.create("sess", send=None, on_exit=lambda s: None)
    assert inst._args == ("/root",)
    # scalar and None are normalized too
    p2 = InProcessServerProvider("s", factory, args_provider=lambda: "/r")
    p2.resolve_args()
    assert p2.create("x", None, lambda s: None)._args == ("/r",)
    p3 = InProcessServerProvider("n", factory)
    assert p3.create("y", None, lambda s: None)._args == ()


def test_url_args_provider_appends_path_or_headers():
    p = UrlServerProvider("r", "http://x/mcp", args_provider=lambda: ["team", "42"])
    with pytest.raises(NeedsConfiguration):
        p.create("s", None, lambda s: None)
    p.resolve_args()
    inst = p.create("s", None, lambda s: None)
    assert inst.url == "http://x/mcp/team/42" and inst.headers == {}
    p2 = UrlServerProvider("r", "http://x/mcp/", args_provider=lambda: {"X-Token": "t"})
    p2.resolve_args()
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


def test_client_open_frame_for_unknown_or_unconfigured_server_sends_closed():
    """An 'open' frame must always end in either a started session or a
    'closed' frame for that session only -- never an exception, and never a
    dialog. Three cases: a server the agent does not expose ('not
    available'), an unconfigured server (the chat lists every server's tools
    on startup: refused with the stable 'needs configuration' reason, and
    args_provider is NOT run), and a configured server, which starts.

    create() runs in a worker thread (asyncio.to_thread) so a slow create (a
    subprocess, a remote handshake) cannot stall the agent's event loop.
    """

    async def main() -> None:
        sent = []
        loop_thread = threading.get_ident()
        create_threads = set()

        class FakeWs:
            async def send(self, raw: str) -> None:
                sent.append(json.loads(raw))

        asked = []

        def must_not_run_on_probe():
            asked.append(1)
            return ["/root"]

        class SlowProvider(InProcessServerProvider):
            """create() is what the client runs off the event-loop thread."""

            def create(self, session_id, send, on_exit):
                create_threads.add(threading.get_ident())
                time.sleep(0.05)  # would block the event loop if run inline
                return super().create(session_id, send, on_exit)

        providers = {
            "unconfigured": StdioServerProvider("unconfigured", ["true"],
                                                args_provider=must_not_run_on_probe),
            "ready": SlowProvider("ready", lambda root: _make_hello_server(),
                                  args_provider=lambda: ["/root"]),
        }
        providers["ready"].resolve_args()  # configured earlier by the user
        c = RelayClient("http://x/", "tok", providers)
        ws = FakeWs()
        await c._handle(ws, {"type": "open", "session": "s1", "server": "unconfigured"})
        await c._handle(ws, {"type": "open", "session": "s2", "server": "nope"})
        await c._handle(ws, {"type": "open", "session": "s3", "server": "ready"})
        closed = {(f["session"], f["reason"]) for f in sent if f.get("type") == "closed"}
        # the unconfigured server: refused with the stable reason, nobody asked
        assert any(s == "s1" and r == NEEDS_CONFIGURATION_REASON for s, r in closed)
        assert asked == []  # a probe never runs args_provider (no dialog)
        assert "s1" not in c.sessions
        assert any(s == "s2" and "not available" in r for s, r in closed)
        # the configured server really started, and off the event-loop thread
        assert create_threads and loop_thread not in create_threads
        assert not any(s == "s3" for s, _ in closed)
        assert "s3" in c.sessions
        await c._stop_all()

    asyncio.run(main())


def test_run_forever_goes_fatal_and_never_reconnects(monkeypatch):
    """By default, a lost connection must END run_forever rather than retry:
    state "fatal" plus a user-presentable Fatal, with one connect attempt.

    Regression: run_forever used to be a backoff loop that swallowed every
    error (including Fatal), so a replaced agent kept silently reconnecting.
    """
    import mcp_relay.agent.client as client_mod

    attempts = []

    async def fake_connect(self):
        attempts.append(1)
        return client_mod._ConnectionLoss("lost", True)

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)

    with pytest.raises(Fatal):
        asyncio.run(RelayClient("http://x/", "tok",
                                {"hello": StdioServerProvider("hello", ["true"])}).run_forever())
    assert len(attempts) == 1  # never reconnected


def _retry_client(states=None, window=10.0):
    """A widget-configured client with short, deterministic test backoff."""
    client = RelayClient(
        "http://x/", "tok", {"hello": StdioServerProvider("hello", ["true"])},
        on_state=states.append if states is not None else None,
        reconnect_window=window)
    client.retry_initial_delay = 0.01
    client.retry_max_delay = 0.02
    return client


def test_transient_loss_retries_and_recovers_after_online(monkeypatch):
    """The widget's opt-in policy retries an established connection."""
    import mcp_relay.agent.client as client_mod

    attempts = 0

    async def fake_connect(self):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            self._set_state("online")
            return client_mod._close_loss(1006, "")
        self._set_state("online")
        await self._stop_event.wait()
        return None

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)

    async def main():
        states = []
        client = _retry_client(states)
        task = asyncio.create_task(client.run_forever())
        for _ in range(100):
            await asyncio.sleep(0.005)
            if attempts >= 2:
                break
        assert attempts >= 2
        await client.stop()
        await task
        assert states == ["connecting", "online", "connecting", "online",
                          "offline"]

    asyncio.run(main())


def test_initial_connection_failure_is_not_retried(monkeypatch):
    """Enabling recovery must not change initial pairing/connection flows."""
    import mcp_relay.agent.client as client_mod

    attempts = []

    async def fake_connect(self):
        attempts.append(1)
        return client_mod._ConnectionLoss("offline", True)

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)
    with pytest.raises(Fatal, match="offline"):
        asyncio.run(_retry_client().run_forever())
    assert len(attempts) == 1


@pytest.mark.parametrize("code", [4001, 4400, 4401, 4403])
def test_permanent_relay_close_is_not_retried(monkeypatch, code):
    """Takeover, bad hello, and rejected/revoked devices fail immediately."""
    import mcp_relay.agent.client as client_mod

    attempts = []

    async def fake_connect(self):
        attempts.append(1)
        self._set_state("online")
        return client_mod._close_loss(code, "permanent")

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)
    with pytest.raises(Fatal, match=str(code)):
        asyncio.run(_retry_client().run_forever())
    assert len(attempts) == 1


def test_transient_retry_window_expires(monkeypatch):
    """Repeated abnormal closures eventually use the existing Fatal path."""
    import mcp_relay.agent.client as client_mod

    attempts = []

    async def fake_connect(self):
        attempts.append(1)
        if len(attempts) == 1:
            self._set_state("online")  # only the initial connection succeeds
        return client_mod._close_loss(1006, "")

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)
    with pytest.raises(Fatal, match="lost"):
        asyncio.run(_retry_client(window=0.035).run_forever())
    assert 2 <= len(attempts) <= 4


def test_stop_interrupts_retry_backoff(monkeypatch):
    """Disconnect/logout does not have to wait for the backoff to finish."""
    import mcp_relay.agent.client as client_mod

    attempts = 0

    async def fake_connect(self):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            self._set_state("online")
        return client_mod._close_loss(1006, "")

    monkeypatch.setattr(client_mod.RelayClient, "_connect_once", fake_connect)

    async def main():
        states = []
        client = _retry_client(states)
        client.retry_initial_delay = 60
        task = asyncio.create_task(client.run_forever())
        for _ in range(100):
            await asyncio.sleep(0.005)
            if "connecting" in states[1:]:
                break
        await asyncio.wait_for(client.stop(), 0.2)
        await asyncio.wait_for(task, 0.2)
        assert states[-1] == "offline"

    asyncio.run(main())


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
