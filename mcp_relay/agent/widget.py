"""Reusable Qt widget for the relay agent.

App-agnostic: pass your server providers and a state file; the widget handles
pairing (code entry), connect/disconnect, unpairing and status.

    widget = RelayWidget(relay_url="https://relay.example.com",
                         providers={"opensesame": my_provider},
                         state_file="~/.config/myapp/relay-credentials.json")

``relay_url`` is deployment configuration (set once by the embedding app,
e.g. from a command-line flag); the user never sees or edits it.

Each provider may carry optional metadata (see ``mcp_relay.agent.servers``):
``display_name`` (human-readable; the protocol name stays in the relay URL),
``args_provider`` (callable returning start arguments, e.g. a folder-
selection dialog; it is called lazily, when the server is *first used*, and
the result is cached until reconfigured) and ``args_description`` (formats
the resolved arguments for the widget's Reconfigure row, whose text while
unresolved comes from the provider's ``args_unresolved_description``). A
session request from the chat never asks for the arguments itself -- the
chat connects to every server on startup -- so an unconfigured server is
refused until the user presses the row's Configure button.
Every provider is advertised to the relay from the start -- the chat's own
UI decides which servers it talks to, so the widget offers no per-server
toggles; servers configured with arguments get a Reconfigure row instead
(see :meth:`_on_reconfigure_clicked`), which asks for them anew on the
server's next use.

The agent runs on its own QThread with its own asyncio loop; all cross-thread
communication goes through Qt signals, so the widget is safe to use from the
GUI thread of any Qt application (OpenSesame, a tray app, ...). This module
requires qtpy + a Qt binding, but the rest of the package does not:
``mcp_relay.agent`` imports ``RelayWidget`` lazily, so the CLI agent works
in environments without Qt.

User-facing state machine (see ``RelayWidget.state`` / ``state_changed``)::

    disconnected --Connect--> connecting --online--> connected     (if paired)
    disconnected --Connect--> needs_pairing                         (if not paired)
    needs_pairing --Pair ok--> connecting --online--> connected
    needs_pairing --Cancel--> disconnected
    connected     --Disconnect--> disconnected
    connected     --Disconnect & Unpair--> disconnected (credentials removed)
    connected --transient loss--> connecting (retries for up to 10 s)
    connecting/connected --permanent loss/retry exhausted--> fatal
    fatal --Connect--> connecting

The three primary user states are DISCONNECTED / NEEDS_PAIRING / CONNECTED.
A transient loss after a successful connection reuses the "connecting" state
while the client retries for up to RECONNECT_WINDOW seconds; the chat stays
visible throughout. A permanent loss (including replacement by another
agent) or an exhausted retry window enters "fatal". The fatal state mirrors
"disconnected" -- Connect retries, Unpair works while paired -- except that
its status text explains what happened. While fatal, the chat is replaced in
place by a "please reconnect" notice (see RelayWidget._refresh): the browser
stays loaded, merely hidden, so the chat is exactly where it was once the
user reconnects.

Next to the manual flow above, the widget embeds the chat application itself
(LibreChat/SigmundAI) as a browser above its controls (``ChatBrowser``, see
browser.py). The chat then drives the state machine automatically:

    not logged in  -> controls hidden, only the chat is shown
    login          -> controls appear; Connect (paired) or NEEDS_PAIRING
    NEEDS_PAIRING  -> the chat is asked (through its pairing bridge) to
                     start a conversation that yields a code, scraped for
                     the code (XXXX-XXXX), and a detected code is entered
                     and redeemed automatically; manual entry is the
                     fallback
    Configure      -> the user chooses a server's start arguments (e.g. a
                     folder dialog); they are persisted. A session request
                     from the chat never asks on its own: an unconfigured
                     server is refused ("needs configuration") until then
    Reconfigure    -> forgets the arguments (and their persisted copy), asks
                     for new ones right away, and closes the server's live
                     sessions so the chat's next use picks them up
    logout         -> Disconnect & Unpair locally, controls hidden again
    Disconnect     -> agent stops; pairing and chat login are kept
    Disconnect & Unpair -> pairing is deleted and the chat is logged out
    transient loss -> the chat stays visible while the client retries
    permanent loss/retry exhausted -> the chat is replaced by a "please
                     reconnect" notice; Connect brings it back where it was
    Reload         -> returns the browser to its initial embedded chat URL,
                     without resetting pairing or the relay connection
    Hide controls  -> while connected, replaces the full controls with one
                     Show controls button; leaving the connected state always
                     restores the full controls, and compact mode is not
                     persisted across application restarts
"""
import asyncio
import json
import logging
import queue
import socket
import threading
import qtawesome as qta
from pathlib import Path

from qtpy.QtCore import (QMetaObject, QObject, QSize, Qt, QThread, QTimer,
                         Signal, Slot)
from qtpy.QtGui import QPalette
from qtpy.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLabel,
                            QLineEdit, QMessageBox, QPushButton, QSizePolicy,
                            QStackedWidget, QToolButton, QVBoxLayout, QWidget)

from .browser import ChatBrowser
from .client import Fatal, RelayClient
from .credentials import (DEFAULT_STATE_FILE, PairingError, delete_state,
                          load_state, redeem_pairing_code, save_state)

log = logging.getLogger("relay-agent")
ICONS = {
    'connect': 'mdi6.play',
    'disconnect': 'mdi6.stop',
    'unpair': 'mdi6.close',
    'reconfigure': 'mdi6.cog',
    'configure': 'mdi6.folder-cog',
    'reload': 'mdi6.refresh',
    'hide_controls': 'mdi6.window-minimize',
    'show_controls': 'mdi6.window-maximize'
}

# The remote chat application the relay connects to, as one marked-up link;
# defined once so every user-facing status text shows the same URL.
CHAT_LINK = '<a href="https://chat.sigmundai.eu">chat.sigmundai.eu</a>'

# The chat application embedded in the widget's browser, as a plain URL.
DEFAULT_CHAT_URL = "https://chat.sigmundai.eu"

# Retry only transient interruptions of an established connection. Permanent
# relay decisions (notably 4001, replaced by another agent) never retry.
RECONNECT_WINDOW = 10.0

# The states the widget can be in. The three primary user states are
# "disconnected", "needs_pairing" and "connected"; the rest are auxiliary.
STATES = ("disconnected", "needs_pairing", "connecting", "connected", "fatal")

# The text shown on the status label for each state ("RelayWidget._status_text"
# appends the supported-servers sentence to the "connected" one). The "fatal"
# state mirrors the "disconnected" state except for its status text, which
# explains that the connection was lost; the agent never reconnects
# automatically after it (see the state machine above).
STATUS_TEXTS = {
    "disconnected": f"Not connected to {CHAT_LINK}",
    "needs_pairing": (f"Enable the get-pairing-code tool in {CHAT_LINK} "
                      f"and ask for a code"),
    "connecting": f"Connecting to {CHAT_LINK} …",
    "connected": f"Connected to {CHAT_LINK}",
    "fatal": (f"Connection to {CHAT_LINK} was lost. Press Connect to "
              f"reconnect."),
}

# The automatic pairing flow: when the widget needs a pairing code and the
# user is logged into the embedded chat, the widget asks the chat -- through
# the pairing bridge the LibreChat fork installs for embedded sessions (see
# ChatBrowser.request_pairing_code) -- to start a conversation that yields
# one: the chat selects its pairing MCP server and submits the request, and
# the widget scrapes and redeems the code as usual. Manual entry stays the
# fallback: an absent bridge (an older chat deployment), a transient refusal
# or a code that never arrives reverts the status text to the manual
# instructions, and the pairing box stays available throughout.
AUTO_PAIR_MAX_ATTEMPTS = 3
AUTO_PAIR_RETRY_DELAY_MS = 4000
AUTO_PAIR_GIVEUP_MS = 45_000
# Reasons worth a retry: right after login the bridge may simply not be
# mounted yet (the SPA is still loading), the composer may be mid-run, or
# the tools catalog still fetching.
AUTO_PAIR_RETRYABLE_REASONS = ("no-bridge", "busy", "catalog", "initializing",
                               "refused")
AUTO_PAIR_STATUS_TEXT = f"Asking {CHAT_LINK} for a pairing code …"

# The generic configuration text the Reconfigure row falls back to while a
# server's start arguments are unresolved, when the provider does not give
# an ``args_unresolved_description`` of its own.
DEFAULT_UNRESOLVED_TEXT = "Asks for its settings the first time it is used"


def _parse_bridge_result(text) -> dict | None:
    """The chat's pairing-bridge answer as a dict, or None when it never
    arrived or was not a JSON object (see ChatBrowser.request_pairing_code:
    the bridge answers with a JSON *string*, because plain objects do not
    survive the QWebEngine bridge)."""
    if not isinstance(text, str):
        return None
    try:
        result = json.loads(text)
    except ValueError:
        return None
    return result if isinstance(result, dict) else None


class _GuiDispatcher(QObject):
    """Marshals callables onto the GUI thread.

    Created once per process on the GUI thread. ``submit()`` is safe to call
    from any thread: it enqueues the callable and posts ``dispatch`` to this
    object via ``QMetaObject.invokeMethod(..., QueuedConnection)``, which Qt
    delivers in the dispatcher's (GUI) thread event loop. This is the correct
    cross-thread marshal -- ``QTimer.singleShot`` called from a worker would
    create the timer in that worker thread (no event loop) and never fire.
    """

    def __init__(self) -> None:
        super().__init__()  # must run on the GUI thread
        self._q: queue.Queue = queue.Queue()

    @Slot()
    def dispatch(self) -> None:
        while True:
            try:
                fn = self._q.get_nowait()
            except queue.Empty:
                return
            fn()

    def submit(self, fn) -> None:
        self._q.put(fn)
        QMetaObject.invokeMethod(self, "dispatch", Qt.ConnectionType.QueuedConnection)


_dispatcher: _GuiDispatcher | None = None


def _gui_dispatcher() -> _GuiDispatcher:
    """Return the process-wide dispatcher, creating it if needed.

    Safe to call from any thread: an object created in a plain Python thread
    reports that thread as its affinity, and ``moveToThread(app.thread())``
    (legal from any thread for an object without a parent) moves it to the GUI
    thread, so ``invokeMethod(..., QueuedConnection)`` is delivered there.
    """
    global _dispatcher
    app = QApplication.instance()
    if app is None:
        raise RuntimeError("call_on_gui_thread() needs a QApplication instance")
    if _dispatcher is not None and _dispatcher.thread() is app.thread():
        return _dispatcher
    disp = _GuiDispatcher()
    disp.moveToThread(app.thread())
    _dispatcher = disp
    return _dispatcher


def call_on_gui_thread(fn):
    """Run ``fn()`` on the GUI thread and block the calling thread until it returns.

    ``args_provider`` callables run on the agent's worker thread (when a
    session is created), so a dialog inside one must marshal through this
    helper; on the GUI thread itself it simply calls ``fn()`` inline::

        StdioServerProvider("files", [fs_bin],
                            args_provider=lambda: call_on_gui_thread(pick_folder))

    Works even before/without a RelayWidget, as long as a QApplication exists.
    Returns ``fn``'s result in the calling thread; re-raises whatever ``fn``
    raises there (e.g. "user cancelled"), which fails that one session.
    """
    app = QApplication.instance()
    if app is None:
        raise RuntimeError("call_on_gui_thread() needs a QApplication instance")
    if QThread.currentThread() is app.thread():
        return fn()  # already on the GUI thread: just run it
    dispatcher = _gui_dispatcher()  # created on/moved to the GUI thread; emit is queued
    result: dict = {}
    done = threading.Event()

    def wrapper() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:  # re-raised in the calling thread below
            result["error"] = exc
        finally:
            done.set()

    dispatcher.submit(wrapper)
    done.wait()
    if "error" in result:
        raise result["error"]
    return result.get("value")


class _AgentThread(QThread):
    """Runs RelayClient.run_forever() on a dedicated asyncio loop."""

    state_changed = Signal(str)
    log_message = Signal(str)

    def __init__(self, client: RelayClient, parent=None):
        super().__init__(parent)
        self._client = client
        self._loop: asyncio.AbstractEventLoop | None = None

    def run(self) -> None:
        try:
            asyncio.run(self._main())
        except Exception:
            # Never let an unexpected error kill the thread silently:
            # report it, keep the widget usable.
            log.exception("agent thread crashed")
            self.log_message.emit("Agent thread crashed unexpectedly; see log.")
            self.state_changed.emit("failed")

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._client.on_state = self.state_changed.emit
        try:
            await self._client.run_forever()
        except Fatal as exc:
            self.log_message.emit(f"Fatal: {exc}")
            self.state_changed.emit("fatal")
        except asyncio.CancelledError:
            raise
        except BaseException:
            # Defensive: run_forever should not raise, but if it does we
            # must not let it propagate out of the thread (which on some
            # Qt builds aborts the process).
            log.exception("unexpected error in agent loop")
            self.log_message.emit("Unexpected agent error; see log.")
            self.state_changed.emit("failed")

    def stop_client(self) -> None:
        """Ask the agent to stop; safe even if the thread already exited
        (e.g. the user clicks Disconnect just as a lost connection ends the
        thread) -- then there is nothing left to stop."""
        if self._loop is not None and self.isRunning():
            try:
                asyncio.run_coroutine_threadsafe(self._client.stop(), self._loop)
            except RuntimeError:
                pass  # the loop was closed as the thread exited: nothing to stop


class _ElidedLabel(QLabel):
    """A single-line label that middle-elides its text to the available width.

    Middle elision keeps both ends of the text visible, which suits paths
    (the folder name at the end, the home directory at the start). The
    untruncated text is shown as a tooltip while it is elided. The label
    keeps a small minimum size, so a long path never forces the row (and
    with it the dock) to grow; instead the text yields.

    The elision is recomputed on every resize and again on every paint: the
    paint is what makes it exact, because by then the layout has settled on
    the final width (a setText() from inside resizeEvent can itself trigger
    another layout pass, so the width seen there is not always final).
    """

    _MIN_WIDTH = 120  # the widest the label insists on being

    def __init__(self, parent=None):
        super().__init__(parent)
        self._full_text = ""
        self._elided = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setToolTipDuration(10000)

    def set_full_text(self, text: str) -> None:
        """Set the text; it is elided to the current width on the fly."""
        text = "" if text is None else str(text)
        if text != self._full_text:
            self._full_text = text
            self._update_elide()

    def full_text(self) -> str:
        """The untruncated text (whatever was passed to ``set_full_text``)."""
        return self._full_text

    def is_elided(self) -> bool:
        """Whether the shown text is a truncated form of the full text."""
        return self._elided != self._full_text

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        # Keep a short, fixed minimum width: the rest of the text elides
        # instead of widening the widget.
        return QSize(min(hint.width(), self._MIN_WIDTH), hint.height())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_elide()

    def paintEvent(self, event) -> None:
        # The geometry is final by now: recompute so the painted text always
        # matches the actual width.
        self._update_elide()
        super().paintEvent(event)

    def _available_width(self) -> int:
        """The width to elide against: the real one once the widget has been
        shown, otherwise a sensible stand-in (an unshown widget still has
        Qt's default 640x480 geometry, which says nothing about the layout)."""
        if not self.isVisible():
            return self._MIN_WIDTH
        return max(self.contentsRect().width(), self._MIN_WIDTH)

    def _update_elide(self) -> None:
        metrics = self.fontMetrics()
        elided = metrics.elidedText(self._full_text, Qt.TextElideMode.ElideMiddle,
                                    self._available_width())
        self._elided = elided
        # Only touch the text when it changes: setText() from inside a paint
        # or resize would otherwise schedule redundant repaints/layout passes.
        if QLabel.text(self) != elided:
            QLabel.setText(self, elided)
        self.setToolTip("" if not self.is_elided() else self._full_text)


class _ReconfigureRow(QWidget):
    """One row for a server that takes start arguments: the server's display
    name with its current configuration in small print, and a button that is
    the user's way to choose those arguments -- "Configure" while they are
    not resolved yet (asks for them right away), "Reconfigure" once they are
    (forgets them and asks anew; see RelayWidget._on_reconfigure_clicked).

    The button is always shown: while unresolved it is the only way to
    configure the server, because a session request from the chat (which
    lists every server's tools on startup) never asks the user itself.

    The configuration line is the provider's own description of its state:
    ``args_description`` of the resolved arguments once configured, or
    ``args_unresolved_description`` while not -- falling back to
    DEFAULT_UNRESOLVED_TEXT when the provider gives none. The text is
    middle-elided when it does not fit, with the full text as tooltip.
    Built from stock widgets; the small print uses muted styling.
    """

    reconfigure_clicked = Signal(str)  # the provider's protocol name

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.name = name  # the provider's protocol name (the row's key)
        self._config = ""  # the small-print configuration text
        self._name_label = QLabel(self)
        self._config_label = _ElidedLabel(self)
        self._config_label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        font = self._config_label.font()
        pt = font.pointSizeF()
        if pt > 0:
            font.setPointSizeF(max(7.0, pt * 0.85))
        elif font.pixelSize() > 0:
            font.setPixelSize(max(9, int(font.pixelSize() * 0.85)))
        self._config_label.setFont(font)
        self._btn = QPushButton()
        self._btn.setIcon(qta.icon(ICONS['configure']))
        self._btn.clicked.connect(lambda: self.reconfigure_clicked.emit(self.name))
        sub = QVBoxLayout()
        sub.setContentsMargins(0, 0, 0, 0)
        sub.setSpacing(0)
        sub.addWidget(self._name_label)
        sub.addWidget(self._config_label)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addLayout(sub, 1)
        row.addWidget(self._btn)

    def refresh_from(self, provider) -> None:
        """Update the row's texts and the button from the provider's state.

        The small print describes the current configuration: the provider's
        own description of its resolved arguments, or its unresolved text
        (the generic hint when it gives none). The button reads "Configure"
        while unresolved and "Reconfigure" once resolved.
        """
        self._name_label.setText(getattr(provider, "display_name", None)
                                 or self.name)
        if getattr(provider, "args_resolved", False):
            args = provider.resolved_args
            describe = getattr(provider, "args_description", None)
            config = describe(args) if callable(describe) else str(args)
        else:
            config = (getattr(provider, "args_unresolved_description", None)
                      or DEFAULT_UNRESOLVED_TEXT)
        if config != self._config:
            self._config = config
            self._config_label.set_full_text(config)
            self._config_label.setVisible(bool(config))
        resolved = bool(getattr(provider, "args_resolved", False))
        label = "Reconfigure" if resolved else "Configure"
        if self._btn.text() != label:
            self._btn.setText(label)
            self._btn.setIcon(qta.icon(ICONS['reconfigure' if resolved else 'configure']))
        self._btn.setVisible(True)


class RelayWidget(QWidget):
    """Pair / connect / unpair widget for one relay agent.

    ``relay_url`` is fixed at construction (config, not user input). The
    pairing-code row is only shown while the state is "needs_pairing".

    The chat at ``chat_url`` (default: SigmundAI) is shown above the controls
    and drives the flow automatically: while its user is not logged into the
    chat, only the chat is visible; on login the controls appear and the
    agent connects (or moves to "needs_pairing"), pairing codes appearing in
    the chat are entered and redeemed automatically, and on logout the agent
    disconnects and local pairing is deleted. Disconnect keeps pairing and
    the chat login; Disconnect & Unpair deletes pairing and logs out the chat.
    Every provider is advertised from
    construction; providers configured with ``args_provider`` get a
    Reconfigure row (see :meth:`_on_reconfigure_clicked`).
    ``browser_profile_dir`` selects the browser profile, where cookies persist
    so the login survives restarts; give every embedding application its own
    directory, because Chromium locks it while running. ``auto_pair`` (on by
    default) disables the automatic pairing request for embedding
    applications that want manual code entry only.

    While connected, Hide controls switches to a compact view containing only
    a full-width Show controls button. This is session-local: every state
    other than ``connected`` restores the full controls, reconnecting does not
    restore compact mode automatically, and application restarts start with
    the full controls.

    Emits ``state_changed(str)`` with one of ``STATES`` whenever the
    user-facing state changes; read the current one via ``.state``.
    """

    state_changed = Signal(str)
    pair_done = Signal(bool, str)  # notification after GUI-thread acceptance
    _pair_result = Signal(int, bool, object)  # generation, ok, data/error
    switch_to_sigmund_2 = Signal()
    # Emitted from whichever thread resolved a provider's start arguments
    # (typically the agent's worker thread, during a probe); the connection
    # to the GUI-thread slot is queued automatically.
    _args_changed = Signal(str)

    def __init__(self, parent=None, *, relay_url: str, providers: dict,
                 state_file=DEFAULT_STATE_FILE, device_name: str | None = None,
                 auto_connect: bool = True, auto_pair: bool = True,
                 chat_url: str = DEFAULT_CHAT_URL,
                 browser_profile_dir=None):
        super().__init__(parent)
        if not relay_url:
            raise ValueError("relay_url is required (the relay's base URL; "
                             "deployment config, not user input)")
        if not providers:
            raise ValueError("providers must map server names to ServerProvider instances")
        self._relay_url = relay_url.rstrip("/")
        self._providers = dict(providers)
        self._state_file = Path(state_file)
        self._device_name = device_name or socket.gethostname()
        self._auto_connect = bool(auto_connect)
        self._auto_pair = bool(auto_pair)
        # The automatic pairing flow (see the module docstring): one episode
        # per stay in needs_pairing, at most AUTO_PAIR_MAX_ATTEMPTS requests.
        self._auto_pair_phase = "idle"  # idle / asking / manual
        self._auto_pair_attempts = 0
        self._auto_pair_deadline = QTimer(self)
        self._auto_pair_deadline.setSingleShot(True)
        self._auto_pair_deadline.timeout.connect(self._on_auto_pair_giveup)
        self._chat_url = chat_url
        self._browser_profile_dir = browser_profile_dir
        self._thread: _AgentThread | None = None
        self._credentials: dict | None = None
        self._state = "disconnected"
        # Compact controls are deliberately not persisted. _refresh() clears
        # this flag whenever the widget is not in the connected state.
        self._controls_hidden = False
        self._stop_requested = False
        self._pairing_in_flight = False  # a pairing redemption is running
        self._auto_pairing = False  # the current redemption was auto-detected
        self._session_generation = 0  # invalidates callbacks from older sessions
        self._build_ui()
        self._pair_result.connect(self._on_pair_done)
        self._credentials = load_state(self._state_file)
        self._refresh()
        # Connect right away when the browser restored a logged-in session
        # from its persistent profile; otherwise the login transition
        # connects (see _on_browser_login_changed).
        if self._credentials and self._auto_connect and self._browser.logged_in:
            self.connect_agent()

    # -- state -----------------------------------------------------------

    @property
    def state(self) -> str:
        """One of STATES: disconnected / needs_pairing / connecting /
        connected / fatal."""
        return self._state

    def _set_state(self, state: str) -> None:
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        if state == self._state:
            self._refresh()
            return
        leaving_pairing = (self._state == "needs_pairing"
                           and state != "needs_pairing")
        self._state = state
        # A pairing episode starts when the state enters needs_pairing and
        # ends when it leaves: each episode gets a fresh automatic request
        # (Connect after Cancel retries; a redeemed code never re-asks).
        if leaving_pairing:
            self._end_auto_pair()
        if state == "needs_pairing":
            self._auto_pair_phase = "idle"
            self._auto_pair_attempts = 0
        self._refresh()
        self.state_changed.emit(state)

    # -- UI --------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setWindowTitle("MCP relay")
        self._layout = QVBoxLayout(self)
        self._layout.setSpacing(10)

        # Always visible, also while the user is not logged into the chat:
        # the way back to the previous Sigmund version.
        self._switch_version_button = QPushButton("Switch back to Sigmund 2")
        self._switch_version_button.setFlat(True)
        font_size = self._switch_version_button.font().pointSize() * 0.8
        self._switch_version_button.setStyleSheet(f"font-size: {font_size}pt; text-decoration: underline;")
        self._switch_version_button.clicked.connect(self.switch_to_sigmund_2.emit)
        self._layout.addWidget(self._switch_version_button)

        # The embedded chat, created up front (its signals drive the state
        # machine). It lives in a stack together with a "please reconnect"
        # notice, which replaces it in place while the connection is lost
        # (see _refresh): the stack -- not the browser -- takes the stretch
        # factor, so the slot keeps the chat's size hints whichever page is
        # shown, and nothing jumps around when the connection is lost or
        # restored. The hidden page is only hidden: the browser stays loaded
        # (page, cookies, login), so the chat is exactly where it was once
        # the user reconnects. Like the browser itself, the stack claims the
        # leftover space in any layout (also inside a dock, which sizes
        # itself from the content's size hints; see browser.py).
        self._browser = ChatBrowser(self, chat_url=self._chat_url,
                                    profile_dir=self._browser_profile_dir)
        self._browser.logged_in_changed.connect(self._on_browser_login_changed)
        self._browser.pairing_code_detected.connect(self._on_browser_pairing_code)
        self._browser_stack = QStackedWidget(self)
        self._browser_stack.setFrameShape(QFrame.Shape.NoFrame)
        self._browser_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._browser_stack.addWidget(self._browser)  # index 0: the chat
        self._reconnect_page = self._build_reconnect_page()
        self._browser_stack.addWidget(self._reconnect_page)  # index 1: notice
        self._layout.addWidget(self._browser_stack, 1)

        # The widget's own controls, grouped in one container so they can be
        # hidden as a whole while the user is not logged into the chat or has
        # selected compact controls (see _update_controls_visibility).
        self._controls_container = QWidget()
        controls = QVBoxLayout(self._controls_container)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(10)

        self._status_label = QLabel()
        self._status_label.setTextFormat(Qt.RichText)
        self._status_label.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self._status_label.setWordWrap(True)
        self._status_label.setOpenExternalLinks(True)
        controls.addWidget(self._status_label)

        # One row per provider that takes start arguments: the server's
        # display name, its current configuration in small print (the
        # provider's own args_description of the resolved arguments, or its
        # unresolved text), and a Configure / Reconfigure button -- the
        # user's explicit request, the only thing that may ask for the
        # arguments. Providers without an args_provider get no row.
        self._reconfigure_rows: dict[str, _ReconfigureRow] = {}
        for name, provider in self._providers.items():
            if getattr(provider, "args_provider", None) is None:
                continue
            row = _ReconfigureRow(name, self)
            row.reconfigure_clicked.connect(self._on_reconfigure_clicked)
            self._reconfigure_rows[name] = row
            controls.addWidget(row)
        # A probe resolves a provider's arguments on the agent's worker
        # thread (e.g. after a folder dialog): the provider reports it
        # through on_args_changed, which is routed to the GUI thread as a
        # queued signal so the row updates without waiting for a state change.
        self._args_changed.connect(self._on_args_changed)
        for name, row in self._reconfigure_rows.items():
            self._providers[name].on_args_changed = self._args_changed.emit

        # Pairing input, wrapped in a container so it can be shown only
        # when the user actually needs to enter a pairing code.
        self._pair_container = QWidget()
        pair_row = QHBoxLayout(self._pair_container)
        pair_row.setContentsMargins(0, 0, 0, 0)
        self._code_edit = QLineEdit()
        self._code_edit.setPlaceholderText("XXXX-XXXX")
        self._code_edit.returnPressed.connect(self._on_pair_clicked)
        self._pair_btn = QPushButton("Pair")
        self._pair_btn.clicked.connect(self._on_pair_clicked)
        pair_row.addWidget(self._code_edit, 1)
        pair_row.addWidget(self._pair_btn)
        controls.addWidget(self._pair_container)

        btn_row = QHBoxLayout()
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.clicked.connect(self._on_connect_clicked)
        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.clicked.connect(self.disconnect_agent)
        self._action_btn = QPushButton()
        self._action_btn.clicked.connect(self._on_action_clicked)
        btn_row.addWidget(self._connect_btn)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._action_btn)
        btn_row.addStretch(1)

        self._reload_btn = QToolButton()
        self._reload_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._reload_btn.setIcon(qta.icon(ICONS['reload']))
        self._reload_btn.setToolTip("Reload chat")
        self._reload_btn.setAccessibleName("Reload chat")
        self._reload_btn.clicked.connect(self._on_reload_clicked)
        btn_row.addWidget(self._reload_btn)

        self._hide_controls_btn = QToolButton()
        self._hide_controls_btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._hide_controls_btn.setIcon(qta.icon(ICONS['hide_controls']))
        self._hide_controls_btn.setToolTip("Hide controls")
        self._hide_controls_btn.setAccessibleName("Hide controls")
        self._hide_controls_btn.clicked.connect(self._on_hide_controls_clicked)
        btn_row.addWidget(self._hide_controls_btn)
        controls.addLayout(btn_row)
        controls.addStretch()

        self._layout.addWidget(self._controls_container)

        # A sibling of the full controls, rather than a child: hiding the
        # latter must leave this single compact-mode button available.
        self._show_controls_btn = QPushButton("Show controls")
        self._show_controls_btn.setIcon(qta.icon(ICONS['show_controls']))
        self._show_controls_btn.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._show_controls_btn.clicked.connect(self._on_show_controls_clicked)
        self._layout.addWidget(self._show_controls_btn)

    def _build_reconnect_page(self) -> QWidget:
        """The page that stands in for the chat while the connection is lost:
        a single, centered, muted line of text in the browser's slot.

        Shown instead of the browser in the "fatal" state (see _refresh).
        It has no size hints of its own, so it never affects the stack's
        (the browser's) size hints -- the slot keeps its size whether the
        chat or this notice is shown.
        """
        page = QWidget(self._browser_stack)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addStretch()
        label = QLabel(
            f"The connection to {CHAT_LINK} was lost. "
            f"Press Connect to reconnect.", page)
        label.setTextFormat(Qt.RichText)
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        font = label.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 1.2)
        label.setFont(font)
        layout.addWidget(label)
        layout.addStretch()
        return page

    def _supported_servers_text(self) -> str:
        """The supported-servers sentence for the "connected" status text:
        the display names of all registered providers, in registration order.

        "Supported" means the agent exposes them: every provider is always
        advertised, and the chat decides which servers it talks to.
        """
        names = [getattr(p, "display_name", None) or n
                 for n, p in self._providers.items()]
        return f"The following MCP servers are supported: {', '.join(names)}"

    def _status_text(self) -> str:
        if (self._state == "needs_pairing"
                and self._auto_pair_phase == "asking"):
            return AUTO_PAIR_STATUS_TEXT
        text = STATUS_TEXTS[self._state]
        if self._state == "connected":
            text = f"{text}. {self._supported_servers_text()}"
        return text

    def _refresh(self) -> None:
        state = self._state
        paired = bool(self._credentials)
        running = self._thread is not None
        self._status_label.setText(self._status_text())

        # While the connection is lost, the chat is replaced in place by the
        # "please reconnect" notice: the chat itself is still logged in and
        # would look alive, but its tools are not connected anymore. The
        # notice occupies the browser's slot (same size, see _build_ui) and
        # the browser is only hidden, so Connect brings it back where it was.
        # In every other state -- including "disconnected" (the user logged
        # out or pressed Disconnect) and "needs_pairing" (the chat is
        # scraped for a code) -- the chat stays visible.
        self._browser_stack.setCurrentWidget(
            self._reconnect_page if state == "fatal" else self._browser)

        # Compact mode exists only during one continuous stay in the connected
        # state. In particular, a transient retry and a later reconnection
        # both start again with the full controls.
        if state != "connected":
            self._controls_hidden = False
        self._update_controls_visibility()
        # In the fatal state the browser is hidden behind the reconnect notice,
        # so reloading it would appear to do nothing. Connect remains the way
        # back to the visible chat in that state.
        self._reload_btn.setEnabled(state != "fatal")
        self._reload_btn.setToolTip(
            "Reload chat" if state != "fatal"
            else "Reconnect before reloading the chat")
        # The chat is scraped for pairing codes exactly while one is needed.
        self._browser.set_scanning(state == "needs_pairing")
        # The reconfigure rows reflect the providers' current configuration.
        for row in self._reconfigure_rows.values():
            row.refresh_from(self._providers[row.name])

        # pairing input is only visible when a code is actually needed
        self._pair_container.setVisible(state == "needs_pairing")
        self._code_edit.setEnabled(not running)
        self._pair_btn.setEnabled(not running)

        # primary button: Connect (disconnected/fatal) or Disconnect (running);
        # hidden in needs_pairing where Pair/Cancel are the actions
        self._connect_btn.setVisible(state != "needs_pairing")
        self._connect_btn.setText("Disconnect" if running else "Connect")
        self._connect_btn.setIcon(
            qta.icon(ICONS['disconnect'] if running else ICONS['connect']))
        self._connect_btn.setEnabled(True)
        self._cancel_btn.setVisible(state == "needs_pairing")

        # secondary action: while running -> "Disconnect & Unpair";
        # when disconnected/fatal and paired -> plain "Unpair"
        self._action_btn.setIcon(qta.icon(ICONS['unpair']))
        if running:
            self._action_btn.setText("Disconnect and Unpair")
            self._action_btn.setVisible(True)
            self._action_btn.setEnabled(True)
        elif paired and state in ("disconnected", "fatal"):
            self._action_btn.setText("Unpair")
            self._action_btn.setVisible(True)
            self._action_btn.setEnabled(True)
        else:
            self._action_btn.setVisible(False)
        # The automatic pairing flow arms once per pairing episode (reset in
        # _set_state) and only while the user is logged into the chat.
        if (state == "needs_pairing" and self._auto_pair
                and self._browser.logged_in
                and self._auto_pair_phase == "idle"):
            self._start_auto_pair()

    def _update_controls_visibility(self) -> None:
        """Apply login state and the session-local compact-controls choice.

        Logged-out behavior is unchanged: neither controls container is shown.
        Compact mode is possible only while connected; every other state uses
        the full controls (and _refresh() clears the compact-mode flag).
        """
        logged_in = self._browser.logged_in
        connected = self._state == "connected"
        compact = logged_in and connected and self._controls_hidden
        self._controls_container.setVisible(logged_in and not compact)
        self._show_controls_btn.setVisible(compact)
        self._hide_controls_btn.setVisible(
            logged_in and connected and not compact)

    def _on_reload_clicked(self) -> None:
        """Return only the browser to its initial URL; keep the agent state."""
        self._browser.load_initial_url()

    def _on_hide_controls_clicked(self) -> None:
        """Enter compact mode, but only during an established connection."""
        if self._state != "connected":
            return
        self._controls_hidden = True
        self._update_controls_visibility()

    def _on_show_controls_clicked(self) -> None:
        """Leave compact mode without changing the connection or browser."""
        self._controls_hidden = False
        self._update_controls_visibility()

    def _on_args_changed(self, name: str) -> None:
        """A provider's start arguments were resolved or invalidated (usually
        on the agent's worker thread; delivered here as a queued signal):
        refresh its row right away instead of waiting for the next state
        change."""
        row = self._reconfigure_rows.get(name)
        if row is not None and name in self._providers:
            row.refresh_from(self._providers[name])

    def _append_log(self, text: str) -> None:
        log.info(text)

    # -- automatic pairing ---------------------------------------------------

    def _end_auto_pair(self) -> None:
        """End the pairing episode (the widget left needs_pairing): stop the
        deadline; the next episode re-arms through _set_state."""
        self._auto_pair_deadline.stop()
        self._auto_pair_phase = "idle"
        self._auto_pair_attempts = 0

    def _start_auto_pair(self) -> None:
        """Ask the embedded chat for a code in the current session."""
        self._auto_pair_phase = "asking"
        self._auto_pair_attempts += 1
        self._status_label.setText(self._status_text())
        self._append_log("Asking the chat for a pairing code …")
        generation = self._session_generation
        self._browser.request_pairing_code(
            lambda text: self._on_auto_pair_result(generation, text))

    def _on_auto_pair_result(self, generation, text) -> None:
        if (generation != self._session_generation
                or self._state != "needs_pairing"):
            return  # logout, cancellation, or a newer login superseded this
        result = _parse_bridge_result(text)
        ok = isinstance(result, dict) and result.get("ok") is True
        reason = (result.get("reason") if isinstance(result, dict) else None) \
            or "no-bridge"
        if ok:
            self._auto_pair_deadline.start(AUTO_PAIR_GIVEUP_MS)
            self._append_log("The chat is generating a pairing code …")
            return
        self._append_log(f"The chat could not start the pairing request ({reason}).")
        if (reason in AUTO_PAIR_RETRYABLE_REASONS
                and self._auto_pair_attempts < AUTO_PAIR_MAX_ATTEMPTS):
            QTimer.singleShot(AUTO_PAIR_RETRY_DELAY_MS,
                              lambda g=generation: self._auto_pair_retry(g))
            return
        self._auto_pair_phase = "manual"
        self._status_label.setText(self._status_text())

    def _auto_pair_retry(self, generation=None) -> None:
        if generation is None:
            generation = self._session_generation
        if (generation == self._session_generation
                and self._state == "needs_pairing"
                and self._auto_pair_phase == "asking"
                and self._auto_pair_attempts < AUTO_PAIR_MAX_ATTEMPTS):
            self._start_auto_pair()

    def _on_auto_pair_giveup(self) -> None:
        if self._state == "needs_pairing" and self._auto_pair_phase == "asking":
            self._auto_pair_phase = "manual"
            self._append_log("No pairing code arrived; enter one manually.")
            self._status_label.setText(self._status_text())

    # -- reconfiguring servers that take start arguments ------------------

    def _on_reconfigure_clicked(self, name: str) -> None:
        """The user pressed the server's Configure / Reconfigure button: the
        one place where the agent may ask for start arguments, because the
        user asked for it.

        While unresolved ("Configure"): ask right away -- e.g. the folder
        dialog appears immediately, on the GUI thread, instead of being
        deferred to the chat's next session request, which may never come.
        The arguments are persisted, so this is a one-time step.

        Once resolved ("Reconfigure"): forget the arguments (and their
        persisted copy), ask for new ones right away, and close the server's
        live sessions so the chat's next use opens a fresh session with the
        new arguments. If the user cancels the dialog the server stays
        unconfigured (Configure returns); the chat then simply cannot use it
        until it is configured again.

        Closing the sessions also fails any pending requests with a
        "reconfigured" reason, so the chat recovers immediately instead of
        waiting for the next tool call to fail. Offline there is nothing to
        close; the new arguments are picked up on the next connect.
        """
        provider = self._providers[name]
        if getattr(provider, "args_resolved", False):
            provider.invalidate_args()
            self._close_server_sessions(name)
        self._append_log(f"Configuring {getattr(provider, 'display_name', name)}")
        try:
            # We are on the GUI thread, so a dialog inside args_provider
            # runs inline (call_on_gui_thread is a no-op here).
            provider.resolve_args()
        except Exception as exc:
            # Cancelled, or the arguments were refused: stay unconfigured.
            self._append_log(f"Configuration of {name!r} not completed: {exc}")
        self._refresh()

    def _close_server_sessions(self, name: str) -> None:
        """Close a server's live sessions on the agent's loop (a no-op offline)."""
        thread = self._thread
        loop = getattr(thread, "_loop", None) if thread is not None else None
        if loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    thread._client.close_server_sessions(name), loop)
            except RuntimeError:
                pass  # loop not running (yet/anymore): args apply on next connect
        thread = self._thread
        loop = getattr(thread, "_loop", None) if thread is not None else None
        if loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(
                    thread._client.close_server_sessions(name), loop)
            except RuntimeError:
                pass  # loop not running (yet/anymore): args apply on next connect

    def call_on_gui_thread(self, fn):
        """Widget-bound alias of the module-level :func:`call_on_gui_thread`.

        ``args_provider`` callables run on the agent's worker thread (when a
        session is created), so dialogs must marshal through this helper,
        e.g.::

            args_provider=lambda: call_on_gui_thread(pick_folder_dialog)

        On the GUI thread it just calls ``fn()`` inline. Raises whatever ``fn``
        raises; that one session fails (a "closed" frame) and the next one
        asks anew.
        """
        return call_on_gui_thread(fn)

    # -- user actions ------------------------------------------------------

    def _on_connect_clicked(self) -> None:
        if self._thread is not None:
            self.disconnect_agent()
        else:
            self.connect_agent()

    def _on_action_clicked(self) -> None:
        self._unpair()

    def connect_agent(self) -> None:
        """Connect with the stored pairing, or ask for a new one."""
        if self._thread is not None:
            return
        if not self._credentials:
            self._set_state("needs_pairing")
            self._code_edit.setFocus()
            return
        client = RelayClient(
            self._relay_url, self._credentials["device_token"], self._providers,
            reconnect_window=RECONNECT_WINDOW)
        thread = _AgentThread(client, self)
        thread.state_changed.connect(self._on_thread_state)
        thread.log_message.connect(self._append_log)
        thread.finished.connect(lambda t=thread: self._on_thread_finished(t))
        self._thread = thread
        self._stop_requested = False
        self._set_state("connecting")
        thread.start()

    def _invalidate_async_work(self) -> None:
        """Stop the agent and invalidate callbacks from the previous session."""
        self._session_generation += 1
        self._stop_requested = True
        self._stop_thread()
        self._end_auto_pair()
        self._pairing_in_flight = False
        self._auto_pairing = False

    def _clear_pairing(self) -> None:
        """Local Disconnect & Unpair, without calling back into the browser."""
        self._invalidate_async_work()
        delete_state(self._state_file)
        self._credentials = None
        self._code_edit.clear()
        self._set_state("disconnected")

    def disconnect_agent(self, *, logout_browser: bool = False) -> None:
        """Disconnect but keep pairing; the chat stays logged in by default."""
        self._invalidate_async_work()
        self._set_state("disconnected")
        if logout_browser:
            self._browser.logout()

    def _unpair(self, confirm: bool = True) -> None:
        """Delete local pairing and log out the embedded chat."""
        if not self._credentials:
            return
        if confirm:
            reply = QMessageBox.question(
                self, "Unpair",
                "Disconnect from the relay and remove the stored credentials "
                "for this device? You will need a new pairing code to connect again.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if reply != QMessageBox.Yes:
                return
        was_logged_in = self._browser.logged_in
        self._clear_pairing()
        if was_logged_in:
            self._browser.logout()

    def _on_pair_clicked(self) -> None:
        if self._pairing_in_flight:
            return
        code = self._code_edit.text().strip()
        if not code:
            QMessageBox.warning(self, "Pair", "Enter the pairing code.")
            return
        generation = self._session_generation
        self._pairing_in_flight = True
        self._pair_btn.setEnabled(False)
        self._append_log(f"Redeeming pairing code at {self._relay_url} …")

        def work() -> None:
            try:
                data = redeem_pairing_code(
                    self._relay_url, code, self._device_name)
            except PairingError as exc:
                self._pair_result.emit(generation, False, str(exc))
            else:
                # Workers never write files or connect. The GUI thread accepts
                # the result only in the same login/logout generation.
                self._pair_result.emit(generation, True, data)

        threading.Thread(target=work, daemon=True).start()

    def _on_pair_done(self, generation, ok, result) -> None:
        if generation != self._session_generation:
            self._append_log("Ignoring a pairing result from an older session")
            return
        self._pairing_in_flight = False
        self._pair_btn.setEnabled(True)
        if not ok:
            message = str(result)
            self._append_log(message)
            self.pair_done.emit(False, message)
            if self._auto_pairing:
                self._auto_pairing = False
                if (self._auto_pair and self._state == "needs_pairing"
                        and self._auto_pair_phase == "asking"
                        and self._auto_pair_attempts < AUTO_PAIR_MAX_ATTEMPTS):
                    QTimer.singleShot(
                        AUTO_PAIR_RETRY_DELAY_MS,
                        lambda g=generation: self._auto_pair_retry(g))
            else:
                QMessageBox.warning(self, "Pairing failed", message)
            return
        if not isinstance(result, dict):
            self._append_log("Ignoring a malformed pairing response")
            return
        device_id = result.get("device_id")
        token = result.get("device_token")
        if (not isinstance(device_id, str) or not device_id
                or not isinstance(token, str) or not token):
            self._append_log("Pairing response is missing device credentials")
            return
        credentials = {"relay": self._relay_url, "device_id": device_id,
                       "device_token": token}
        try:
            save_state(self._state_file, credentials)
        except OSError as exc:
            self._append_log(f"Could not save pairing credentials: {exc}")
            QMessageBox.warning(self, "Pairing failed",
                                f"Could not save pairing credentials: {exc}")
            return
        self._credentials = credentials
        self._auto_pairing = False
        self._code_edit.clear()
        message = f"Paired as {device_id}."
        self._append_log(message)
        self.pair_done.emit(True, message)
        if self._state in ("needs_pairing", "disconnected"):
            self.connect_agent()

    # -- embedded chat browser ----------------------------------------------

    def _on_browser_login_changed(self, logged_in: bool) -> None:
        """Login connects if enabled; browser logout locally unpairs."""
        if not logged_in:
            # The browser initiated this event, so do not call browser.logout().
            # Cleanup also applies with auto_connect disabled: that option
            # controls connections, not stale credential retention.
            self._clear_pairing()
            self._refresh()
            return
        self._invalidate_async_work()  # ignore callbacks from the previous login
        self._refresh()
        if self._auto_connect:
            self.connect_agent()

    def _on_browser_pairing_code(self, code: str) -> None:
        if self._state != "needs_pairing" or self._thread is not None:
            return
        self._auto_pair_deadline.stop()
        self._code_edit.setText(code)
        self._append_log(f"Pairing code detected in the chat: {code}")
        self._auto_pairing = True
        self._on_pair_clicked()

    # -- thread plumbing ----------------------------------------------------

    def _on_thread_state(self, state: str) -> None:
        """Map RelayClient states onto the user-facing state machine."""
        if self._stop_requested:
            return  # deliberate disconnect: ignore late signals
        if state == "online":
            self._set_state("connected")
        elif state == "connecting":
            # "connected" -> "connecting" is an automatic retry after a
            # transient loss. _refresh() keeps the browser visible in this
            # state, unlike in "fatal".
            if self._state in ("disconnected", "needs_pairing", "connected"):
                self._set_state("connecting")
        elif state == "fatal":
            # The connection was lost and the agent does not reconnect: show
            # the fatal state (which mirrors disconnected except for its
            # status text) until the user presses Connect (or Unpair).
            self._set_state("fatal")
        elif state == "failed":
            self._append_log("Agent thread failed")

    def _on_thread_finished(self, thread: _AgentThread) -> None:
        if self._thread is thread:
            self._thread = None
        if self._state == "fatal":
            # A lost connection ended the thread: keep the fatal state (its
            # status text explains why), but the buttons were last refreshed
            # while the thread was still alive -- now that it is gone they
            # must mirror "disconnected" again: Connect as the primary
            # button and plain Unpair (while paired).
            self._refresh()
        else:
            # The thread ended without a lost connection (e.g. after a
            # deliberate stop): go back to the plain disconnected state.
            self._set_state("disconnected")
        self._stop_requested = False

    def _stop_thread(self) -> None:
        if self._thread is not None:
            self._thread.stop_client()
            self._thread.wait(5000)
            self._thread = None

    def closeEvent(self, event) -> None:
        self._stop_thread()
        self._browser.shutdown()  # page before profile, as Chromium wants
        super().closeEvent(event)
