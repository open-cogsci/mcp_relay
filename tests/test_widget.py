"""Offscreen Qt tests for RelayWidget and its embedded-chat browser.

    QT_QPA_PLATFORM=offscreen pytest -q tests/test_widget.py
"""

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

    def set_scanning(self, scanning: bool) -> None:
        self.scanning = bool(scanning)

    def logout(self) -> None:
        """Mirror of the real one: a no-op unless logged in (and like the
        real one, the "logged out" signal arrives later, not in here)."""
        if self.logged_in:
            self.logout_calls += 1

    def shutdown(self) -> None:
        self.shutdown_called = True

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
                    providers=None, files_calls=None):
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
                    state_file=state_file, auto_connect=auto_connect)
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
    unresolved), and a Reconfigure button. Providers without an
    args_provider get no row."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        assert set(w._reconfigure_rows) == {"files"}  # 'hello' has no args
        row = w._reconfigure_rows["files"]
        assert row._name_label.text() == "Access Files and Folders"
        # unresolved: the generic first-use hint
        assert "first time it is used" in row._config_label.text()
        # resolve the args (as a first session would) and refresh: the
        # provider's own description of its configuration appears
        w._providers["files"].resolve_args()
        w._refresh()
        assert row._config_label.text() == "Access to /root"
        assert row._btn.text() == "Reconfigure"
    finally:
        w.close()
        w.deleteLater()


def test_reconfigure_forgets_args_for_the_next_use(qapp, tmp_path, monkeypatch):
    """The Reconfigure button invalidates the cached start arguments, so the
    server's next use asks them anew -- offline the invalidation alone
    applies, on the next connect."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    try:
        provider = w._providers["files"]
        provider.resolve_args()
        assert provider.resolved_args == "/root"
        w._reconfigure_rows["files"]._btn.click()
        assert provider.args_resolved is False  # forgotten
        provider.create("s1", None, lambda s: None)  # the next use
        assert w._files_args == ["/root", "/root"]  # asked anew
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
    assert ("another agent connected or because of a network error" in fatal)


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
        # the chat takes all remaining vertical space (the dock-sliver fix)
        assert w._layout.stretch(w._layout.indexOf(w._browser)) == 1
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


def test_browser_login_connects_and_logout_disconnects(qapp, tmp_path, monkeypatch):
    """Login connects the paired agent right away; logout is a deliberate
    disconnect (credentials kept, never a fatal state)."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials)
    try:
        assert w.state == "disconnected"  # the browser is not logged in yet
        w._browser.emit_login(True)
        assert w.state == "connecting" and w._thread is not None
        # logout -> deliberate disconnect (credentials kept, no fatal state)
        w._browser.emit_login(False)
        assert w.state == "disconnected"
        assert w._credentials is not None  # unpairing was NOT triggered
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


def test_disconnect_logs_the_browser_out_and_back(qapp, tmp_path, monkeypatch):
    """Disconnect and Disconnect & Unpair mirror into the browser: the chat
    is logged out too (the widget's logout lands as a POST, which the widget
    then sees through the normal detection path -- idempotent, no loop:
    the browser no-ops when already logged out)."""
    credentials = {"relay": "http://relay.test", "device_id": "dev1",
                   "device_token": "tok"}
    w = _browser_widget(qapp, tmp_path, monkeypatch, credentials=credentials)
    try:
        w._browser.emit_login(True)  # -> connecting/connected
        assert w._browser.logout_calls == 0
        # The user presses Disconnect: the agent stops AND the chat logs out
        w._on_connect_clicked()  # running -> Disconnect
        assert w.state == "disconnected"
        assert w._browser.logout_calls == 1
        # The controls stay visible until the logout lands (the real POST is
        # asynchronous) and hide once the browser reports the logged-out state
        assert w._controls_container.isVisibleTo(w)
        w._browser.emit_login(False)  # the logout POST landed
        assert not w._controls_container.isVisibleTo(w)
        # The browser's own logout does NOT log out again: no loop
        assert w._browser.logout_calls == 1
        # And a plain (browser-side) logout keeps the credentials
        assert w._credentials is not None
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


def test_close_shuts_the_browser_down(qapp, tmp_path, monkeypatch):
    """closeEvent tears the browser down (page before profile), so Chromium
    does not warn about a page outliving its profile."""
    w = _browser_widget(qapp, tmp_path, monkeypatch)
    w.close()
    assert w._browser.shutdown_called
