"""Offscreen Qt tests for RelayWidget and its embedded-chat browser.

    QT_QPA_PLATFORM=offscreen pytest -q tests/test_widget.py
"""

import json
import os
import time

import pytest

pytest.importorskip("qtpy")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qtpy.QtCore import Signal
from qtpy.QtWidgets import QApplication, QWidget

from mcp_relay.agent import (InProcessServerProvider, PairingError, RelayWidget,
                             StdioServerProvider, save_state)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


# -- the fake browser and helpers ----------------------------------------------


class _FakeChatBrowser(QWidget):
    """Drop-in stand-in for ChatBrowser with the same signal surface."""

    logged_in_changed = Signal(bool)
    pairing_code_detected = Signal(str)

    def __init__(self, parent=None, *, chat_url, profile_dir=None):
        super().__init__(parent)
        self.chat_url = chat_url
        self.profile_dir = profile_dir
        self.logged_in = False
        self.scanning = False
        self.logout_calls = 0  # logout() invocations that actually ran
        self.shutdown_called = False
        self.pairing_requests = 0  # request_pairing_code() invocations
        self.initial_url_loads = 0  # load_initial_url() invocations
        self._pairing_callbacks = []  # the widget's result handlers

    def load_initial_url(self) -> None:
        self.initial_url_loads += 1

    def set_scanning(self, scanning: bool) -> None:
        self.scanning = bool(scanning)

    def logout(self) -> None:
        """Mirror of the real one: a no-op unless logged in (and like the
        real one, the "logged out" signal arrives later, not in here)."""
        if self.logged_in:
            self.logout_calls += 1

    def shutdown(self) -> None:
        self.shutdown_called = True

    def request_pairing_code(self, callback) -> None:
        """Record the widget's automatic pairing request; the test answers it
        through answer_pairing_request (the real browser would call back with
        the bridge's JSON answer)."""
        self.pairing_requests += 1
        self._pairing_callbacks.append(callback)

    def answer_pairing_request(self, result) -> None:
        """Deliver the bridge's answer (a dict, or None like a page that is
        gone) to the oldest unanswered request."""
        callback = self._pairing_callbacks.pop(0)
        callback(json.dumps(result) if result is not None else None)

    def emit_login(self, logged_in: bool) -> None:
        self.logged_in = bool(logged_in)
        self.logged_in_changed.emit(logged_in)

    def emit_code(self, code: str) -> None:
        self.pairing_code_detected.emit(code)


@pytest.fixture(autouse=True)
def _fake_browser(monkeypatch):
    """Every RelayWidget constructed in these tests gets the fake browser:
    no Chromium instance, no network, and a known logged-in state."""
    import mcp_relay.agent.widget as widget_mod

    monkeypatch.setattr(widget_mod, "ChatBrowser", _FakeChatBrowser)


class _DictStore:
    """A minimal QSettings-like store (value / setValue / remove / sync)."""

    def __init__(self):
        self.data = {}

    def value(self, key, default=None):
        return self.data.get(key, default)

    def setValue(self, key, value):
        self.data[key] = value

    def remove(self, key):
        self.data.pop(key, None)

    def sync(self):
        pass


def _providers(files_args=None):
    """Two providers, one with start arguments (like a folder dialog)."""
    calls = []

    def pick_root():
        calls.append("/root")
        return "/root"

    providers = {
        "files": StdioServerProvider(
            "files", ["cmd"], display_name="Access Files and Folders",
            args_provider=pick_root,
            args_description=lambda root: f"Access to {root}"),
        "hello": InProcessServerProvider("hello", lambda: None,
                                         display_name="Execute Code"),
    }
    return providers, calls


def _browser_widget(qapp, tmp_path, monkeypatch, *, credentials=None,
                    auto_connect=True, logged_in_at_init=False,
                    providers=None, files_calls=None, auto_pair=True):
    """A RelayWidget whose ChatBrowser is the fake above (no Chromium).

    With ``logged_in_at_init`` the fake browser starts logged in, like one
    that restored its session from the persistent profile (the widget must
    auto-connect and the login signal must NOT re-fire)."""
    import mcp_relay.agent.widget as widget_mod

    if logged_in_at_init:
        class _LoggedInBrowser(_FakeChatBrowser):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.logged_in = True

        monkeypatch.setattr(widget_mod, "ChatBrowser", _LoggedInBrowser)
    if providers is None:
        providers, calls = _providers()
    else:
        calls = files_calls
    state_file = tmp_path / "creds.json"
    if credentials:
        save_state(state_file, credentials)
    w = RelayWidget(relay_url="http://relay.test", providers=providers,
                    state_file=state_file, auto_connect=auto_connect,
                    auto_pair=auto_pair)
    w._files_args = calls  # for tests that check the args_provider ran
    return w


def _pump(qapp, seconds=3.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.01)


# -- reconfigure rows (servers with start arguments) ---------------------------


def test_reconfigure_row_shows_name_description_and_button(qapp, tmp_path, monkeypatch):
    """A provider with an args_provider gets a row: display name, the
    args_description of the resolved arguments (or a first-use hint while
    unresolved), and a Reconfigure button -- which is only shown once the
    arguments are configured. Providers without an args_provider get no row."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        assert set(w._reconfigure_rows) == {"files"}  # 'hello' has no args
        row = w._reconfigure_rows["files"]
        assert row._name_label.text() == "Access Files and Folders"
        # unresolved: the generic first-use hint (full_text: the label may
        # elide), and a Configure button -- the only way to configure the
        # server, since a session request from the chat never asks.
        assert "first time it is used" in row._config_label.full_text()
        assert row._btn.text() == "Configure"
        assert not row._btn.isHidden()
        # configured (e.g. through Configure): the provider's own
        # description appears, and the button becomes Reconfigure
        w._providers["files"].resolve_args()
        w._refresh()
        assert row._config_label.full_text() == "Access to /root"
        assert row._btn.text() == "Reconfigure"
        assert not row._btn.isHidden()
    finally:
        w.close()
        w.deleteLater()


def test_reconfigure_row_uses_provider_unresolved_text(qapp, tmp_path, monkeypatch):
    """While unresolved, the row shows the provider's own
    args_unresolved_description when it has one, and the generic hint
    otherwise (see test_reconfigure_row_shows_name_description_and_button);
    the Configure button is offered either way."""
    provider = StdioServerProvider(
        "files", ["cmd"], display_name="Access Files and Folders",
        args_provider=lambda: "/root",
        args_description=lambda root: f"Access to {root}",
        args_unresolved_description="No folder specified yet")
    w = _browser_widget(qapp, tmp_path, monkeypatch,
                        providers={"files": provider}, files_calls=[])
    try:
        row = w._reconfigure_rows["files"]
        assert row._config_label.full_text() == "No folder specified yet"
        assert row._btn.text() == "Configure" and not row._btn.isHidden()
    finally:
        w.close()
        w.deleteLater()


def test_configure_button_asks_right_away_and_persists(qapp, tmp_path, monkeypatch):
    """Pressing Configure is the user's explicit request, so the folder dialog
    (args_provider) runs immediately, on the GUI thread -- not deferred to the
    chat's next session request. The row then shows the chosen configuration,
    the button becomes Reconfigure, and the arguments are persisted."""
    store_calls = []
    provider = StdioServerProvider(
        "files", ["cmd"], display_name="Access Files and Folders",
        args_provider=lambda: store_calls.append("asked") or "/chosen",
        args_description=lambda root: f"Access to {root}",
        args_unresolved_description="No folder specified yet",
        args_settings=_DictStore())
    w = _browser_widget(qapp, tmp_path, monkeypatch,
                        providers={"files": provider}, files_calls=[])
    try:
        row = w._reconfigure_rows["files"]
        assert row._btn.text() == "Configure" and store_calls == []
        row._btn.click()  # the dialog would pop up right here
        assert store_calls == ["asked"]  # asked immediately, once
        assert provider.args_resolved and provider.resolved_args == "/chosen"
        assert provider.args_settings.value("mcp_args/files") == "/chosen"
        assert row._config_label.full_text() == "Access to /chosen"
        assert row._btn.text() == "Reconfigure"
    finally:
        w.close()
        w.deleteLater()


def test_configure_cancelled_stays_unconfigured(qapp, tmp_path, monkeypatch):
    """Cancelling the dialog (args_provider raises) leaves the server
    unconfigured and the widget usable: the row still offers Configure, the
    arguments are not persisted, and sessions keep being refused."""
    from mcp_relay.agent import NeedsConfiguration

    def cancel():
        raise RuntimeError("no folder selected")

    store = _DictStore()
    provider = StdioServerProvider("files", ["cmd"], args_provider=cancel,
                                   args_unresolved_description="No folder specified yet",
                                   args_settings=store)
    w = _browser_widget(qapp, tmp_path, monkeypatch,
                        providers={"files": provider}, files_calls=[])
    try:
        row = w._reconfigure_rows["files"]
        row._btn.click()  # must not raise out of the click
        assert not provider.args_resolved and store.data == {}
        assert row._config_label.full_text() == "No folder specified yet"
        assert row._btn.text() == "Configure"
        with pytest.raises(NeedsConfiguration):
            provider.create("s", None, lambda s: None)
    finally:
        w.close()
        w.deleteLater()


def test_reconfigure_button_asks_for_new_args_immediately(qapp, tmp_path, monkeypatch):
    """Reconfigure on a configured server forgets the arguments (and their
    persisted copy) and asks for new ones right away, instead of leaving the
    server unconfigured until the chat's next session request."""
    answers = iter(["/first", "/second"])
    asked = []

    def args():
        asked.append(1)
        return next(answers)

    store = _DictStore()
    provider = StdioServerProvider("files", ["cmd"], args_provider=args,
                                   args_settings=store)
    w = _browser_widget(qapp, tmp_path, monkeypatch,
                        providers={"files": provider}, files_calls=[])
    try:
        provider.resolve_args()
        assert store.data == {"mcp_args/files": "/first"} and len(asked) == 1
        w._reconfigure_rows["files"]._btn.click()  # Reconfigure
        assert len(asked) == 2  # asked again, immediately
        assert provider.args_resolved and provider.resolved_args == "/second"
        assert store.data == {"mcp_args/files": "/second"}  # old copy replaced
    finally:
        w.close()
        w.deleteLater()


def test_reconfigure_row_updates_live_when_args_resolve(qapp, tmp_path, monkeypatch):
    """A probe resolves the arguments on the agent's worker thread; the
    widget is told through the provider's on_args_changed hook, and the row
    must update right away (no state change needed) -- also across threads,
    through the queued signal. Reconfigure then blanks it again."""
    import threading

    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        row = w._reconfigure_rows["files"]
        provider = w._providers["files"]
        assert provider.on_args_changed is not None  # wired by the widget
        t = threading.Thread(target=provider.resolve_args)  # like an agent probe
        t.start()
        t.join(5)
        assert not t.is_alive() and provider.args_resolved
        _pump(qapp, 0.2)  # deliver the queued signal
        assert row._config_label.full_text() == "Access to /root"
        assert not row._btn.isHidden()
        # Reconfigure forgets the arguments and asks anew; the test's
        # args_provider answers "/root" again, so the row ends up re-resolved.
        row._btn.click()
        assert provider.args_resolved and provider.resolved_args == "/root"
        assert row._config_label.full_text() == "Access to /root"
        assert row._btn.text() == "Reconfigure"
    finally:
        w.close()
        w.deleteLater()


def test_elided_label_truncates_in_the_middle_and_tips_the_full_text(qapp):
    """The configuration label middle-elides text that does not fit (both
    ends of a path stay visible), shows the full text as a tooltip while
    elided, and never insists on a width wider than its minimum -- so a long
    path cannot force the row (and the dock) to grow."""
    from mcp_relay.agent.widget import _ElidedLabel

    label = _ElidedLabel()
    text = "/home/someone/Documents/projects/a-rather-long-project-name/data"
    label.set_full_text(text)
    assert label.full_text() == text
    assert label.minimumSizeHint().width() <= _ElidedLabel._MIN_WIDTH
    # Not laid out yet: elided to the minimum width, the full text is the tip.
    shown = label.text()
    assert shown != text and "…" in shown
    assert shown.startswith("/home/") and shown.endswith("/data")
    assert label.toolTip() == text
    # Plenty of room: shown in full, no tooltip needed.
    label.show()
    label.resize(2000, label.sizeHint().height())
    _pump(qapp, 0.1)
    assert label.text() == text and label.toolTip() == ""
    # Shrinking below the text elides again.
    label.resize(200, label.sizeHint().height())
    _pump(qapp, 0.1)
    assert "…" in label.text() and label.toolTip() == text


def test_reconfigure_forgets_persisted_args(qapp, tmp_path, monkeypatch):
    """With an args store, Reconfigure also removes the persisted arguments,
    so a restart does not resurrect the forgotten configuration."""
    class DictStore:
        def __init__(self):
            self.data = {}

        def value(self, key, default=None):
            return self.data.get(key, default)

        def setValue(self, key, value):
            self.data[key] = value

        def remove(self, key):
            self.data.pop(key, None)

        def sync(self):
            pass

    store = DictStore()
    provider = StdioServerProvider(
        "files", ["cmd"], args_provider=lambda: "/root",
        args_settings=store, args_unresolved_description="No folder specified yet")
    w = _browser_widget(qapp, tmp_path, monkeypatch,
                        providers={"files": provider}, files_calls=[])
    try:
        provider.resolve_args()
        assert store.data == {"mcp_args/files": "/root"}
        # Reconfigure forgets the stored copy before asking anew (the
        # args_provider here answers "/root" again, so it is re-stored). No
        # args_description is given, so the row shows the raw arguments.
        w._reconfigure_rows["files"]._btn.click()
        assert store.data == {"mcp_args/files": "/root"}
        assert w._reconfigure_rows["files"]._config_label.full_text() == "/root"
    finally:
        w.close()
        w.deleteLater()


def test_reconfigure_leaves_no_stale_args_behind(qapp, tmp_path, monkeypatch):
    """After Reconfigure the previously configured arguments are really gone:
    the provider asks for them anew (here answered "/root" again by the test's
    args_provider) and no session can run on the old arguments."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        provider = w._providers["files"]
        provider.resolve_args()
        assert provider.resolved_args == "/root"
        w._reconfigure_rows["files"]._btn.click()
        assert w._files_args == ["/root", "/root"]  # asked anew, once more
        provider.create("s1", None, lambda s: None)  # runs on the new answer
    finally:
        w.close()
        w.deleteLater()


def test_connected_status_lists_supported_servers(qapp, tmp_path, monkeypatch):
    """The "connected" status text lists the display names of every
    registered provider (supported = the agent exposes them)."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._state = "connected"  # without a paired agent, directly
        text = w._status_text()
        assert text.startswith("Connected to ")
        assert "The following MCP servers are supported:" in text
        assert "Access Files and Folders" in text
        assert "Execute Code" in text
        # other states show no server list
        w._state = "disconnected"
        assert "supported" not in w._status_text()
    finally:
        w.close()
        w.deleteLater()


# -- reload and compact controls -------------------------------------------------


def test_reload_returns_to_initial_url_without_resetting_agent_state(
        qapp, tmp_path, monkeypatch):
    """Reload is browser navigation, not Disconnect, logout, or Unpair."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials)
    try:
        w._browser.emit_login(True)
        w._on_thread_state("online")
        w._providers["files"].resolve_args()
        w._set_state("fatal")
        assert not w._reload_btn.isEnabled()
        w._set_state("connected")
        assert w._reload_btn.isEnabled()

        w._reload_btn.click()
        assert w._browser.initial_url_loads == 1
        assert w.state == "connected"
        assert w._credentials == credentials
        assert w._browser.logged_in
        assert w._browser.logout_calls == 0
        assert w._providers["files"].args_resolved
        assert (tmp_path / "creds.json").exists()
    finally:
        w.close()
        w.deleteLater()


def test_compact_controls_only_while_connected_and_reset_on_state_change(
        qapp, tmp_path, monkeypatch):
    """Hide is offered only while connected; every other state is full again.

    Compact mode is deliberately session-local: leaving connected clears it,
    and a later reconnection requires another explicit Hide controls click.
    """
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        assert not w._show_controls_btn.isVisibleTo(w)
        assert not w._hide_controls_btn.isVisibleTo(w)  # logged out
        w._browser.emit_login(True)
        assert w.state == "needs_pairing"
        assert w._controls_container.isVisibleTo(w)
        assert not w._hide_controls_btn.isVisibleTo(w)
        assert w._reload_btn.isVisibleTo(w._controls_container)

        # A programmatic attempt cannot bypass the connected-state guard.
        w._on_hide_controls_clicked()
        assert not w._controls_hidden
        assert w._controls_container.isVisibleTo(w)

        w._set_state("connected")
        assert w._hide_controls_btn.isVisibleTo(w._controls_container)
        w._hide_controls_btn.click()
        assert w._controls_hidden
        assert not w._controls_container.isVisibleTo(w)
        assert w._show_controls_btn.isVisibleTo(w)
        assert w.state == "connected"  # hiding is purely presentational

        w._show_controls_btn.click()
        assert not w._controls_hidden
        assert w._controls_container.isVisibleTo(w)
        assert not w._show_controls_btn.isVisibleTo(w)
        assert w._hide_controls_btn.isVisibleTo(w._controls_container)

        w._hide_controls_btn.click()
        assert w._show_controls_btn.isVisibleTo(w)
        w._set_state("connecting")  # e.g. a transient connection retry
        assert not w._controls_hidden
        assert w._controls_container.isVisibleTo(w)
        assert not w._show_controls_btn.isVisibleTo(w)
        assert not w._hide_controls_btn.isVisibleTo(w)

        w._set_state("connected")
        assert w._controls_container.isVisibleTo(w)
        assert w._hide_controls_btn.isVisibleTo(w._controls_container)
        assert not w._show_controls_btn.isVisibleTo(w)
        assert not w._controls_hidden
    finally:
        w.close()
        w.deleteLater()


def test_compact_controls_reset_for_every_non_connected_state(
        qapp, tmp_path, monkeypatch):
    """Needs-pairing, disconnected, and fatal all restore full controls."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)
        for state in ("disconnected", "needs_pairing", "fatal"):
            w._set_state("connected")
            w._hide_controls_btn.click()
            assert w._show_controls_btn.isVisibleTo(w)
            w._set_state(state)
            assert not w._controls_hidden
            assert w._controls_container.isVisibleTo(w)
            assert not w._show_controls_btn.isVisibleTo(w)
            assert not w._hide_controls_btn.isVisibleTo(w)
    finally:
        w.close()
        w.deleteLater()


def test_compact_controls_start_full_and_expand_browser(qapp, tmp_path,
                                                         monkeypatch):
    """A new widget starts full, and compact mode gives the browser the space.

    The Show controls button spans the bottom row, rather than retaining the
    width of the former connection buttons.
    """
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w.show()
        w.resize(600, 700)
        w._browser.emit_login(True)
        w._set_state("connected")
        _pump(qapp, 0.2)
        assert not w._controls_hidden  # no persisted compact-mode preference
        full_browser_height = w._browser_stack.height()
        full_controls_height = w._controls_container.height()

        w._hide_controls_btn.click()
        _pump(qapp, 0.2)
        assert w._browser_stack.height() > full_browser_height
        assert w._show_controls_btn.width() == w._controls_container.width()
        # The button fills the layout's content row; the remaining width is
        # the layout's outer margin, not unused space in the row.
        margins = w._layout.contentsMargins()
        available_width = (w.width() - margins.left() - margins.right())
        assert w._show_controls_btn.width() == available_width
        assert w._show_controls_btn.text() == "Show controls"
        assert not w._reload_btn.text() and not w._hide_controls_btn.text()
        assert w._show_controls_btn.height() < full_controls_height

        w._show_controls_btn.click()
        _pump(qapp, 0.2)
        assert w._browser_stack.height() == full_browser_height
        assert w._controls_container.height() == full_controls_height
    finally:
        w.close()
        w.deleteLater()


# -- misc / unchanged ------------------------------------------------------------


def test_call_on_gui_thread_roundtrip(qapp):
    """A worker thread must be able to run a callable on the GUI thread and get
    its result/exception back -- this is what args_provider dialogs need.

    Regression: QTimer.singleShot from a worker thread never fires (the timer is
    created in the worker, which has no event loop), so the old implementation
    deadlocked the agent thread until the app crashed.
    """
    import threading

    from qtpy.QtCore import QEventLoop

    from mcp_relay.agent import call_on_gui_thread

    loop = QEventLoop()

    def pump_while_alive(t, timeout=5.0):
        deadline = time.time() + timeout
        while t.is_alive() and time.time() < deadline:
            loop.processEvents()
        t.join(5)
        assert not t.is_alive(), "call_on_gui_thread deadlocked the calling thread"

    results, errors = [], []

    def work():
        try:
            results.append(call_on_gui_thread(lambda: 40 + 2))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=work)
    t.start()
    pump_while_alive(t)
    assert results == [42] and not errors

    def work2():
        try:
            call_on_gui_thread(_boom)
        except RuntimeError as exc:
            errors.append(exc)

    def _boom():
        raise RuntimeError("cancelled")

    t2 = threading.Thread(target=work2)
    t2.start()
    pump_while_alive(t2)
    assert any("cancelled" in str(e) for e in errors)

    # calling from the GUI thread itself runs inline (no marshal needed)
    assert call_on_gui_thread(lambda: "inline-ok") == "inline-ok"


def test_status_texts_cover_every_state_and_embed_the_chat_link():
    """STATUS_TEXTS must hold exactly one base text per widget state, and every
    text must embed the one CHAT_LINK constant (defined once, so the URL
    cannot drift between messages)."""
    from mcp_relay.agent import widget as widget_mod

    assert set(widget_mod.STATUS_TEXTS) == set(widget_mod.STATES)
    assert all(widget_mod.CHAT_LINK in t
               for t in widget_mod.STATUS_TEXTS.values())
    fatal = widget_mod.STATUS_TEXTS["fatal"]
    assert fatal.startswith("Connection to ")
    assert "was lost" in fatal
    # The fatal state is the one with the "please reconnect" notice in the
    # browser's slot, so the status text points the user at Connect.
    assert "Press Connect to reconnect" in fatal


def test_lost_connection_ends_in_fatal_state_with_connect_and_unpair(qapp, tmp_path, monkeypatch):
    """End to end: a connection lost while the agent is online (e.g. the relay
    closing it because another agent connected) must leave the widget in the
    'fatal' state, which mirrors the disconnected state once the agent thread
    is gone: Connect as the primary button and Unpair (while paired) instead
    of the running buttons.

    Regression: the fatal state was entered while the thread was still alive,
    so the buttons kept showing Disconnect / Disconnect and Unpair -- and
    nothing ever recomputed them when the thread finished.
    """
    # Paired credentials and a relay address that is guaranteed unreachable
    # (port 1 is closed): the widget auto-connects and the connection to the
    # relay is lost immediately, exactly like another agent replacing this
    # one would make the relay close our connection.
    # The fake browser starts logged in (a restored session), so the widget
    # auto-connects at initialization.
    save_state(tmp_path / "creds.json", {"relay": "http://127.0.0.1:1",
                                         "device_id": "dev1",
                                         "device_token": "tok"})
    w = _browser_widget(qapp, tmp_path, monkeypatch,
                        credentials={"relay": "http://127.0.0.1:1",
                                     "device_id": "dev1",
                                     "device_token": "tok"},
                        auto_connect=True, logged_in_at_init=True,
                        providers={"hello": InProcessServerProvider(
                            "hello", lambda: None)})
    try:
        assert w.state == "connecting"
        assert w._connect_btn.text() == "Disconnect"  # an agent is running
        assert w._action_btn.text() == "Disconnect and Unpair"
        # Pump the event loop until the agent thread has died and its queued
        # signals (fatal, finished) were delivered on the GUI thread.
        deadline = time.time() + 20
        while w._thread is not None and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert w._thread is None, "agent thread did not finish"
        assert w.state == "fatal"
        assert "was lost" in w._status_text()
        # Mirroring "disconnected" also means flipping the buttons back.
        assert w._connect_btn.text() == "Connect"
        assert w._action_btn.text() == "Unpair"
        assert w._action_btn.isVisibleTo(w)
        # And Connect from the fatal state really starts a fresh agent.
        w._on_connect_clicked()
        assert w.state == "connecting" and w._thread is not None
    finally:
        w.close()
        w.deleteLater()


def test_browser_only_shown_while_logged_out(qapp, tmp_path, monkeypatch):
    """Logged out: only the chat is visible (controls hidden, no agent).
    Logged in: the controls appear; unpaired -> needs_pairing + scraping.
    Logged out again: agent disconnects, scraping stops."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        assert w._browser is not None
        assert not w._browser.logged_in
        assert not w._controls_container.isVisibleTo(w)  # only the chat
        assert w.state == "disconnected"
        assert not w._browser.scanning
        # the chat takes all remaining vertical space (the dock-sliver fix):
        # the browser lives in a stack, and the stack takes the stretch
        assert w._layout.stretch(w._layout.indexOf(w._browser_stack)) == 1
        assert w._browser_stack.widget(0) is w._browser
        # login -> controls appear; unpaired -> needs_pairing + scraping
        w._browser.emit_login(True)
        assert w._controls_container.isVisibleTo(w)
        assert w.state == "needs_pairing"
        assert w._browser.scanning
        assert w._pair_container.isVisibleTo(w)
        # logout -> controls hidden again, agent never started
        w._browser.emit_login(False)
        assert not w._controls_container.isVisibleTo(w)
        assert w.state == "disconnected"
        assert not w._browser.scanning
    finally:
        w.close()
        w.deleteLater()


def test_browser_login_connects_and_logout_unpairs(qapp, tmp_path, monkeypatch):
    """Login connects the paired agent; browser logout deletes local pairing."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials)
    try:
        assert w.state == "disconnected"  # the browser is not logged in yet
        w._browser.emit_login(True)
        assert w.state == "connecting" and w._thread is not None
        # Logout has local Disconnect & Unpair semantics.
        w._browser.emit_login(False)
        assert w.state == "disconnected"
        assert w._credentials is None
        assert not (tmp_path / "creds.json").exists()
        deadline = time.time() + 20
        while w._thread is not None and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert w._thread is None, "agent thread did not finish"
    finally:
        w.close()
        w.deleteLater()


def test_logged_in_browser_at_init_auto_connects(qapp, tmp_path, monkeypatch):
    """A browser that restored its login from the persistent profile connects
    the paired agent at widget initialization (no user interaction)."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials,
                        logged_in_at_init=True)
    try:
        assert w.state == "connecting" and w._thread is not None
    finally:
        w.close()
        w.deleteLater()


def test_detected_code_auto_fills_and_redeems(qapp, tmp_path, monkeypatch):
    """A pairing code scraped from the chat lands in the pairing box and is
    redeemed automatically; a successful redemption connects the agent."""
    import mcp_relay.agent.widget as widget_mod

    redeemed = []

    def fake_redeem(relay, code, device_name):
        redeemed.append((relay, code, device_name))
        return {"device_id": "dev_1", "device_token": "tok", "user_id": "u1"}

    monkeypatch.setattr(widget_mod, "redeem_pairing_code", fake_redeem)
    w = _browser_widget(qapp, tmp_path, monkeypatch)  # unpaired
    try:
        w._browser.emit_login(True)  # -> needs_pairing, scraping on
        assert w.state == "needs_pairing"
        w._browser.emit_code("K7QM-2XPD")
        assert w._code_edit.text() == "K7QM-2XPD"  # auto-filled
        _pump(qapp)  # redemption runs on a daemon thread
        assert redeemed == [("http://relay.test", "K7QM-2XPD", w._device_name)]
        # successful pairing connects right away
        deadline = time.time() + 5
        while w.state != "connecting" and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert w.state in ("connecting", "fatal")
    finally:
        w.close()
        w.deleteLater()


def test_detected_code_ignored_outside_needs_pairing(qapp, tmp_path, monkeypatch):
    """Codes are only picked up while a code is actually needed."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        assert w.state == "disconnected"  # not logged in: no pairing flow
        w._browser.emit_code("K7QM-2XPD")
        assert w._code_edit.text() == ""
        assert w.state == "disconnected"
    finally:
        w.close()
        w.deleteLater()


def test_failed_auto_redeem_stays_quiet_and_allows_retry(qapp, tmp_path, monkeypatch):
    """An automatically redeemed code that fails (e.g. stale, left over in an
    older chat message) must not pop up a modal: the flow stays open, the code
    stays in the box, and a fresh code is redeemed automatically."""
    import mcp_relay.agent.widget as widget_mod

    calls = []

    def flaky_redeem(relay, code, device_name):
        calls.append(code)
        if len(calls) == 1:
            raise PairingError("unknown code")
        return {"device_id": "dev_1", "device_token": "tok", "user_id": "u1"}

    monkeypatch.setattr(widget_mod, "redeem_pairing_code", flaky_redeem)
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)
        w._browser.emit_code("K7QM-2XPD")
        _pump(qapp, 1.0)
        assert calls == ["K7QM-2XPD"]
        assert w.state == "needs_pairing"  # failure keeps the flow open
        assert w._code_edit.text() == "K7QM-2XPD"  # kept for a manual retry
        # a fresh code (a new chat message) is redeemed automatically
        w._browser.emit_code("AB2C-3DE4")
        _pump(qapp, 1.0)
        assert calls == ["K7QM-2XPD", "AB2C-3DE4"]
        deadline = time.time() + 5
        while w.state != "connecting" and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert w.state in ("connecting", "fatal")
    finally:
        w.close()
        w.deleteLater()


# -- the automatic pairing request ---------------------------------------


def _fake_redeem(monkeypatch, redeemed):
    """A successful pairing-code redemption that records its calls."""
    import mcp_relay.agent.widget as widget_mod

    def fake_redeem(relay, code, device_name):
        redeemed.append((relay, code, device_name))
        return {"device_id": "dev_1", "device_token": "tok", "user_id": "u1"}

    monkeypatch.setattr(widget_mod, "redeem_pairing_code", fake_redeem)


def test_needs_pairing_asks_the_chat_for_a_code(qapp, tmp_path, monkeypatch):
    """Logged in and unpaired: the widget asks the chat (through its pairing
    bridge) to start a conversation that yields a code, the status text says
    so while it waits, and the code that appears is redeemed as usual."""
    redeemed = []
    _fake_redeem(monkeypatch, redeemed)
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)  # -> needs_pairing
        assert w._browser.pairing_requests == 1  # asked right away
        assert w._status_text().startswith("Asking ")
        w._browser.answer_pairing_request({"ok": True})
        # the code the conversation yields is scraped and redeemed as usual
        w._browser.emit_code("K7QM-2XPD")
        _pump(qapp)
        assert redeemed == [("http://relay.test", "K7QM-2XPD", w._device_name)]
        deadline = time.time() + 5
        while w.state != "connecting" and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert w.state in ("connecting", "fatal")
    finally:
        w.close()
        w.deleteLater()


def test_auto_pair_retries_transient_reasons_then_falls_back(
        qapp, tmp_path, monkeypatch):
    """A transient refusal (the SPA still loading right after login: no
    bridge yet, the tools catalog still fetching) is retried within the
    episode's budget; once the budget is spent the status text reverts to
    the manual instructions."""
    import mcp_relay.agent.widget as widget_mod

    monkeypatch.setattr(widget_mod, "AUTO_PAIR_RETRY_DELAY_MS", 10)
    monkeypatch.setattr(widget_mod, "AUTO_PAIR_MAX_ATTEMPTS", 2)
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)
        # transient: the tools catalog was still fetching right after login
        w._browser.answer_pairing_request({"ok": False, "reason": "catalog"})
        _pump(qapp, 1.0)  # the retry delay passes
        assert w._browser.pairing_requests == 2  # one retry inside the budget
        # a non-retryable answer ends the episode: manual instructions back
        w._browser.answer_pairing_request({"ok": False, "reason": "no-server"})
        assert "Enable the get-pairing-code tool" in w._status_text()
        assert w._pair_container.isVisibleTo(w)  # manual entry stays available
    finally:
        w.close()
        w.deleteLater()


def test_auto_pair_gives_up_when_no_code_arrives(qapp, tmp_path, monkeypatch):
    """The conversation started but no code arrived in time: the status text
    reverts to the manual instructions while the scrape keeps watching -- a
    late code is still redeemed automatically."""
    redeemed = []
    _fake_redeem(monkeypatch, redeemed)
    monkeypatch.setattr("mcp_relay.agent.widget.AUTO_PAIR_GIVEUP_MS", 30)
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)
        w._browser.answer_pairing_request({"ok": True})
        _pump(qapp, 1.0)
        assert "Enable the get-pairing-code tool" in w._status_text()
        assert w._browser.scanning  # the scrape never stopped
        w._browser.emit_code("K7QM-2XPD")  # the late code still redeems
        _pump(qapp)
        assert redeemed == [("http://relay.test", "K7QM-2XPD", w._device_name)]
    finally:
        w.close()
        w.deleteLater()


def test_auto_pair_can_be_disabled(qapp, tmp_path, monkeypatch):
    """auto_pair=False keeps the manual flow: no request to the chat, the
    plain needs_pairing instructions from the start."""
    w = _browser_widget(qapp, tmp_path, monkeypatch, auto_pair=False)
    try:
        w._browser.emit_login(True)
        assert w.state == "needs_pairing"
        assert w._browser.pairing_requests == 0
        assert "Enable the get-pairing-code tool" in w._status_text()
    finally:
        w.close()
        w.deleteLater()


def test_extract_pairing_codes_document_order_and_alphabet():
    """The scraper regex: server alphabet (no 0/O/1/I/L), the XXXX-XXXX
    shape, case-insensitive, document order (newest code last)."""
    from mcp_relay.agent.browser import extract_pairing_codes

    assert extract_pairing_codes("Your pairing code is K7QM-2XPD.") == ["K7QM-2XPD"]
    # document order: the newest code (bottom of the chat) comes last
    assert extract_pairing_codes("old AB2C-3DE4 new K7QM-2XPD") == \
        ["AB2C-3DE4", "K7QM-2XPD"]
    # case-insensitive, punctuation-tolerant
    assert extract_pairing_codes("(k7qm-2xpd)!") == ["K7QM-2XPD"]
    # the alphabet excludes 0, O, 1, I and L; no dash means no code
    assert extract_pairing_codes("A0B1-C2D3") == []
    assert extract_pairing_codes("K7QM2XPD") == []
    # a half-streamed code does not match yet
    assert extract_pairing_codes("K7QM-2XP") == []
    assert extract_pairing_codes("") == []


def test_load_initial_url_preserves_embed_marker():
    """Reload targets the original embedded entry URL, not the current page.

    Use a fake view so this checks navigation semantics without Chromium or a
    network connection. In particular, losing embed=relay would disable the
    pairing bridge after a reload.
    """
    from types import SimpleNamespace

    from qtpy.QtCore import QUrl
    from mcp_relay.agent.browser import ChatBrowser, EMBED_PARAM, EMBED_VALUE

    class View:
        def __init__(self):
            self.urls = []

        def load(self, url):
            self.urls.append(QUrl(url))

    initial_url = QUrl("https://chat.example.test/?embed=relay")
    browser = SimpleNamespace(_view=View(), _initial_url=initial_url)
    ChatBrowser.load_initial_url(browser)
    assert browser._view.urls == [initial_url]
    assert browser._view.urls[0].query() == f"{EMBED_PARAM}={EMBED_VALUE}"

    browser._view = None  # safe after ChatBrowser.shutdown()
    ChatBrowser.load_initial_url(browser)


def test_browser_states_sane_size_hints():
    """ChatBrowser must state usable size hints and an Expanding policy:
    QWebEngineView's own hints are invalid (0x0), which made hosts that size
    themselves from their content's hints -- a QDockWidget, or QMainWindow's
    initial dock split -- open the chat as a sliver."""
    from qtpy.QtCore import QSize
    from mcp_relay.agent.browser import ChatBrowser

    hint, minimum = ChatBrowser.HINT_SIZE, ChatBrowser.MINIMUM_SIZE_HINT
    assert isinstance(hint, QSize) and hint.isValid()
    assert isinstance(minimum, QSize) and minimum.isValid()
    assert hint.width() >= minimum.width() >= 0
    assert hint.height() >= minimum.height() > 0


def test_disconnect_keeps_pairing_and_chat_login(qapp, tmp_path, monkeypatch):
    """Disconnect is not Unpair: pairing and chat login are preserved."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials)
    try:
        w._browser.emit_login(True)  # -> connecting/connected
        assert w._browser.logout_calls == 0
        # The user presses Disconnect: only the agent stops.
        w._on_connect_clicked()  # running -> Disconnect
        assert w.state == "disconnected"
        assert w._browser.logout_calls == 0
        assert w._browser.logged_in
        assert w._credentials is not None
        assert (tmp_path / "creds.json").exists()
        assert w._controls_container.isVisibleTo(w)
        # A subsequent browser logout deletes the retained pairing.
        w._browser.emit_login(False)
        assert w._credentials is None
        assert not (tmp_path / "creds.json").exists()
        assert not w._controls_container.isVisibleTo(w)
    finally:
        w.close()
        w.deleteLater()


def test_unpair_also_logs_the_browser_out(qapp, tmp_path, monkeypatch):
    """Disconnect & Unpair removes the credentials and logs the chat out."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials)
    try:
        w._browser.emit_login(True)
        w._unpair(confirm=False)
        assert w._browser.logout_calls == 1
        assert w._credentials is None
        assert w.state == "disconnected"
    finally:
        w.close()
        w.deleteLater()


def test_logout_unpairs_even_when_auto_connect_is_disabled(
        qapp, tmp_path, monkeypatch):
    """auto_connect controls connections, not logout credential cleanup."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    state_file = tmp_path / "creds.json"
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials,
                        auto_connect=False, auto_pair=False)
    try:
        w._browser.emit_login(True)
        assert w._thread is None and state_file.exists()
        w._browser.emit_login(False)
        assert w._credentials is None and not state_file.exists()
    finally:
        w.close()
        w.deleteLater()


def test_pairing_result_from_previous_session_is_ignored(
        qapp, tmp_path, monkeypatch):
    """A late result cannot recreate credentials after logout/login."""
    state_file = tmp_path / "creds.json"
    w = _browser_widget(qapp, tmp_path, monkeypatch, auto_pair=False)
    try:
        w._browser.emit_login(True)
        old_generation = w._session_generation
        w._browser.emit_login(False)
        w._browser.emit_login(True)
        w._on_pair_done(old_generation, True, {
            "device_id": "dev_old", "device_token": "tok_old"})
        assert w._credentials is None and not state_file.exists()
    finally:
        w.close()
        w.deleteLater()


def test_current_pairing_result_is_saved_without_identity_lookup(
        qapp, tmp_path, monkeypatch):
    state_file = tmp_path / "creds.json"
    w = _browser_widget(qapp, tmp_path, monkeypatch, auto_pair=False)
    try:
        w._browser.emit_login(True)
        monkeypatch.setattr(w, "connect_agent", lambda: None)
        w._on_pair_done(w._session_generation, True, {
            "device_id": "dev_new", "device_token": "tok_new"})
        saved = json.loads(state_file.read_text())
        assert saved == {"relay": "http://relay.test", "device_id": "dev_new",
                         "device_token": "tok_new"}
        assert w._credentials == saved
    finally:
        w.close()
        w.deleteLater()


def test_auto_pair_result_from_previous_session_is_ignored(
        qapp, tmp_path, monkeypatch):
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)
        old_generation = w._session_generation
        w._browser.emit_login(False)
        w._browser.emit_login(True)
        phase = w._auto_pair_phase
        w._on_auto_pair_result(old_generation, json.dumps({
            "ok": False, "reason": "no-server"}))
        assert w._auto_pair_phase == phase
    finally:
        w.close()
        w.deleteLater()


def test_browser_cookie_loss_and_off_origin_navigation():
    from types import SimpleNamespace
    from mcp_relay.agent.browser import ChatBrowser

    class Events:
        def __init__(self):
            self.values = []
        def emit(self, value):
            self.values.append(value)

    browser = SimpleNamespace(
        AUTH_COOKIE_NAMES=ChatBrowser.AUTH_COOKIE_NAMES,
        LOGIN_PATH_PREFIXES=ChatBrowser.LOGIN_PATH_PREFIXES,
        _chat_url_active=True, _chat_path="/c/new", _logged_in=True,
        _auth_cookies=set(), _logout_pending=False, _logging_out=False,
        logged_in_changed=Events())
    ChatBrowser._recompute_login_state(browser)
    assert browser._logged_in is False
    assert browser.logged_in_changed.values == [False]
    # Off-origin IdP pages leave state alone instead of using a stale path.
    browser._logged_in = True
    browser._chat_url_active = False
    browser._auth_cookies = {b"refreshToken"}
    ChatBrowser._recompute_login_state(browser)
    assert browser._logged_in is True
    assert browser.logged_in_changed.values == [False]


def test_close_shuts_the_browser_down(qapp, tmp_path, monkeypatch):
    """closeEvent tears the browser down (page before profile), so Chromium
    does not warn about a page outliving its profile."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    w.close()
    assert w._browser.shutdown_called


# -- transient connection recovery -------------------------------------------


def test_transient_retry_keeps_browser_visible(qapp, tmp_path, monkeypatch):
    """An established connection that drops enters connecting, not fatal.

    The embedded chat remains visible throughout the retry window; only a
    permanent failure or an exhausted window shows the reconnect notice.
    """
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials,
                        auto_pair=False)
    try:
        w._browser.emit_login(True)
        w._on_thread_state("online")
        assert w.state == "connected"
        assert w._browser_stack.currentWidget() is w._browser

        w._on_thread_state("connecting")  # client started its retry backoff
        assert w.state == "connecting"
        assert w._browser_stack.currentWidget() is w._browser
        assert not w._reconnect_page.isVisibleTo(w._browser_stack)
        assert w._connect_btn.text() == "Disconnect"  # retries can be cancelled

        w._on_thread_state("online")
        assert w.state == "connected"
        assert w._browser_stack.currentWidget() is w._browser
    finally:
        w.close()
        w.deleteLater()


def test_widget_enables_ten_second_reconnect_window(qapp, tmp_path,
                                                     monkeypatch):
    import mcp_relay.agent.widget as widget_mod

    seen = {}
    real_client = widget_mod.RelayClient

    class RecordingClient(real_client):
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(widget_mod, "RelayClient", RecordingClient)
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials,
                        auto_pair=False)
    try:
        w._browser.emit_login(True)
        assert seen["reconnect_window"] == 10.0
    finally:
        w.close()
        w.deleteLater()


# -- the "please reconnect" notice (a lost connection) ----------------------


def test_fatal_state_shows_reconnect_page_not_the_chat(qapp, tmp_path, monkeypatch):
    """A lost connection (state "fatal") must replace the chat in place with
    the "please reconnect" notice -- the chat is still logged in and would
    look alive, but its tools are gone. The browser is only hidden, not
    torn down: Connect brings it back exactly where it was."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w._browser.emit_login(True)  # logged in, unpaired -> needs_pairing
        assert w._browser_stack.currentWidget() is w._browser
        w._set_state("fatal")
        assert w._browser_stack.currentWidget() is w._reconnect_page
        assert w._browser.isHidden()  # only hidden: still loaded, not deleted
        assert w._browser.isVisibleTo(w._browser_stack) is False
        # The notice is the page that is actually visible.
        assert not w._reconnect_page.isHidden()
        # The browser was NOT torn down (it stays loaded for the reconnect).
        assert not w._browser.shutdown_called
        # Leaving the fatal state (here: Connect) brings the chat back.
        w._on_connect_clicked()  # unpaired -> needs_pairing, no agent thread
        assert w.state == "needs_pairing"
        assert w._browser_stack.currentWidget() is w._browser
    finally:
        w.close()
        w.deleteLater()


def test_reconnect_page_only_in_fatal_state(qapp, tmp_path, monkeypatch):
    """Every state except "fatal" shows the chat: also "disconnected" (the
    user logged out or pressed Disconnect) and "needs_pairing" (the chat is
    scraped for a pairing code, so it must stay visible)."""
    from mcp_relay.agent.widget import STATES

    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        for state in STATES:
            w._set_state(state)
            expected = (w._reconnect_page if state == "fatal"
                        else w._browser)
            assert w._browser_stack.currentWidget() is expected, state
            # and the other page is the hidden one
            other = (w._browser if state == "fatal" else w._reconnect_page)
            assert other.isHidden(), state
    finally:
        w.close()
        w.deleteLater()


def test_reconnect_page_keeps_the_browser_geometry(qapp, tmp_path, monkeypatch):
    """The anti-layout-jump regression: the notice must occupy exactly the
    chat's slot. The browser's size hints belong to the stack, so neither its
    size hints nor its geometry change when the chat is swapped for the
    notice -- the widget (and the dock it lives in) keeps its size."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        w.show()
        w.resize(600, 700)
        _pump(qapp, 0.3)
        stack = w._browser_stack
        before = (stack.geometry(), stack.sizeHint(), stack.minimumSizeHint())
        w._set_state("fatal")
        _pump(qapp, 0.3)
        after = (stack.geometry(), stack.sizeHint(), stack.minimumSizeHint())
        assert after == before
        # The chat fills the stack while it is the current page, and the
        # notice fills it just the same.
        assert stack.geometry().height() > 0
        w._set_state("disconnected")
        _pump(qapp, 0.3)
        assert (stack.geometry(), stack.sizeHint(),
                stack.minimumSizeHint()) == before
    finally:
        w.close()
        w.deleteLater()
