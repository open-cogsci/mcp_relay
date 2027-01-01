"""Embedded chat browser (LibreChat/SigmundAI) for the relay agent widget.

The RelayWidget shows the chat above its controls; this module is the browser
that ties the two together. It is the thing the user logs into (the full OIDC
flow runs inside it), and it reports what the widget needs to automate the
flow:

* login state, via ``logged_in_changed(bool)`` — layered, conservative
  detection (every layer only ever *sets* the state it is sure about):

    - a POST to an ``*/auth/logout`` route is intercepted: the definitive,
      immediate logout event (also covers the identity-provider-initiated
      variant, ``/auth/logout/external``);
    - the chat page's URL arbitrates: a chat-origin URL that is not one of
      the known login routes means logged in. Off-origin pages (the OIDC
      redirect through the identity provider) leave the state unchanged,
      so the redirect dance cannot flicker it;
    - auth cookies (``refreshToken`` / ``openid_*``) are a hard gate on top
      of the URL rule: without any auth cookie nobody can be logged in (this
      also kills the brief "/" flicker before the chat's SPA redirects an
      anonymous visitor to its login page). Cookie events merely *schedule*
      a re-evaluation — a rotation on token refresh must not look like a
      logout — and cookies alone (on an unknown page) never decide.

* pairing codes, via ``pairing_code_detected(str)`` — while scanning (the
  widget scans exactly in its "needs_pairing" state) the page text is polled
  for the ``XXXX-XXXX`` pairing-code format (see :mod:`mcp_relay.codes`).
  A candidate is reported once it is stable across polls (chat responses
  stream in token by token) and differs from the last reported one. Codes
  are single-use and a new code voids the previous one, so the newest code
  (the last one in the page) wins.

* pairing requests, via :meth:`request_pairing_code` -- the reverse
  direction: rather than wait for the user to ask the chat for a code, the
  widget can ask the chat itself, through the pairing bridge the LibreChat
  fork installs for embedded sessions (see the ``?embed=relay`` marker
  added to the initial URL below).

The sync works in the other direction too, so the browser and the widget's
controls stay roughly in lockstep: :meth:`ChatBrowser.logout` logs the chat
out from the widget side (the user pressed Disconnect or Unpair). It first
mints a bearer token through the cookie-based refresh endpoint (the logout
route demands one, and only the chat's own client holds it in memory), then
POSTs the logout and follows the redirect the reply asks for — the identity
provider's end-session dance included — falling back to the chat's login
page. That POST lands in the interceptor, so the widget learns of the
logout through the normal detection path; while the dance runs, login
hints are suppressed (``_logging_out``) so the token refresh cannot be
mistaken for a login.

The browser uses a persistent, per-application Chromium profile (cookies and
localStorage survive restarts, so the user stays logged in), stored under
``profile_dir``. Embedding applications should pass their own directory:
Chromium locks the profile directory, so two applications cannot share one
while both run.

Size hints: ``QWebEngineView``'s own ``sizeHint()`` is *invalid* (0x0) with a
plain Preferred policy, so a hosting dock or splitter that sizes itself from
the content's hint (``QDockWidget`` propagates it into its initial size, and
``QMainWindow`` uses it for the initial dock split) would open the chat as a
sliver. The browser therefore states its own hints
(:attr:`ChatBrowser.HINT_SIZE` / :attr:`ChatBrowser.MINIMUM_SIZE_HINT`) and
an Expanding/Expanding size policy, so any layout -- with or without a
stretch factor -- gives it the leftover space; the embedding app can always
resize explicitly.

Import-order note: ``QtWebEngineWidgets`` requires ``AA_ShareOpenGLContexts``
to be set (or itself imported) before a QCoreApplication is created. This
module sets the attribute as early as it can; when the embedding application
created its QApplication first the import still succeeds (verified with
PyQt6 6.12), the attribute is simply set too late to be fully effective —
which only matters when several browser components are alive at once.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from qtpy.QtCore import (QCoreApplication, QSize, Qt, QTimer, QUrl, QUrlQuery,
                         Signal)

# Must happen before QtWebEngineWidgets is imported (see module docstring).
if not QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts):
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
from qtpy import QtWebEngineWidgets  # noqa: F401  (satisfies the import check)
from qtpy.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                  QWebEngineUrlRequestInterceptor)
from qtpy.QtWebEngineWidgets import QWebEngineView
from qtpy.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from ..codes import CODE_ALPHABET

log = logging.getLogger("relay-agent")

DEFAULT_PROFILE_DIR = Path.home() / ".config" / "mcp-relay-agent" / "browser-profile"

# The chat's own logout, performed from the widget side (see
# ChatBrowser.logout). Double braces: the template is str.format-ed with the
# chat's base URL. Absolute URLs on purpose, so the dance also works while
# the page is still off-origin (mid identity-provider redirect).
LOGOUT_JS = """(async () => {{
  const base = {base!r};
  let headers = {{}};
  try {{
    const r = await fetch(base + '/api/auth/refresh',
                          {{method: 'POST', credentials: 'same-origin'}});
    if (r.ok) {{
      const d = await r.json().catch(() => null);
      if (d && typeof d.token === 'string')
        headers = {{'Authorization': 'Bearer ' + d.token}};
    }}
  }} catch (err) {{ /* no session left: the logout below is a no-op */ }}
  let redirect = null;
  try {{
    const r2 = await fetch(base + '/api/auth/logout',
                           {{method: 'POST', credentials: 'same-origin', headers}});
    if (r2.ok) {{
      const d2 = await r2.json().catch(() => null);
      if (d2 && typeof d2.redirect === 'string' && d2.redirect)
        redirect = d2.redirect;
    }}
  }} catch (err) {{ /* offline: still land on the login page */ }}
  window.location.replace(redirect || (base + '/login'));
}})()"""

# The query parameter marking the embedded widget's session, and its value:
# the chat's pairing bridge (window.__sigmundRequestPairing, see the
# LibreChat fork's EmbeddedPairing) is installed only when it sees this.
EMBED_PARAM = "embed"
EMBED_VALUE = "relay"

# Ask the chat's pairing bridge to start a conversation that yields a pairing
# code (it selects the pairing MCP server, then submits the request). The
# answer is stringified on the JavaScript side: runJavaScript awaits the
# returned promise, but only primitives survive the bridge back into Python
# (plain objects arrive as empty dicts), so the JSON string is the contract.
REQUEST_PAIRING_JS = """(() => {
  const api = window.__sigmundRequestPairing;
  if (typeof api !== 'function')
    return JSON.stringify({ok: false, reason: 'no-bridge'});
  return Promise.resolve()
    .then(api)
    .then((r) => JSON.stringify(r || {ok: false, reason: 'empty'}))
    .catch((e) => JSON.stringify(
      {ok: false, reason: 'error', message: String(e && e.message || e)}));
})()"""

# All XXXX-XXXX-shaped sequences the relay's pairing codes can have, with the
# dash exactly where the server puts it. Case-insensitive: the chat may render
# the code in any case and the server normalizes anyway.
_CODE_RE = re.compile(
    rf"\b([{CODE_ALPHABET}]{{4}})-([{CODE_ALPHABET}]{{4}})\b", re.IGNORECASE)


def extract_pairing_codes(text: str) -> list[str]:
    """All pairing codes in ``text``, normalized and in document order.

    Document order puts the newest code last (chat messages append downward),
    so the caller takes the last match: a fresh code voids all earlier ones.
    """
    if not text:
        return []
    return [f"{a.upper()}-{b.upper()}" for a, b in _CODE_RE.findall(text)]


class _LogoutInterceptor(QWebEngineUrlRequestInterceptor):
    """Emits ``logout_requested`` when the page POSTs to an auth/logout route."""

    logout_requested = Signal()

    def interceptRequest(self, info) -> None:
        path = info.requestUrl().path()
        # The chat's own logout, and the identity-provider-initiated one
        # (the /external-logout landing page POSTs to .../logout/external).
        if path.endswith(("/auth/logout", "/auth/logout/external")):
            self.logout_requested.emit()



class ChatBrowser(QWidget):
    """Embedded chat with login-state detection and pairing-code scraping.

    Signals (all emitted on the GUI thread):

    - ``logged_in_changed(bool)`` — the debounced login state changed. Until
      the first chat-origin page is seen, the state stays False (conservative).
    - ``pairing_code_detected(str)`` — a stable, new pairing code appeared in
      the page while scanning (see :meth:`set_scanning`).
    """

    logged_in_changed = Signal(bool)
    pairing_code_detected = Signal(str)

    # Chat-origin paths that mean "not logged in" (LibreChat's public routes;
    # an unauthenticated SPA load redirects itself to /login).
    LOGIN_PATH_PREFIXES = ("/login", "/register", "/forgot-password",
                           "/reset-password", "/setup")
    # Cookies whose presence/absence hints at the login state (never decides:
    # they only schedule a re-evaluation of the URL rule). Covers local auth
    # (refreshToken) and the OpenID marker cookies the fork sets.
    AUTH_COOKIE_NAMES = (b"refreshToken", b"openid_user_id",
                         b"openid_access_token")
    DEBOUNCE_MS = 400  # cookie events are batched before re-evaluating
    SCRAPE_INTERVAL_MS = 700  # pairing-code poll interval while scanning
    STABLE_SCRAPES = 2  # a code must survive this many polls to be reported
    # How long login hints stay suppressed after a logout: long enough for
    # the identity provider's end-session redirect dance to finish.
    LOGOUT_GRACE_MS = 5000
    # The chat's preferred and minimum sizes (see the "Size hints" note in
    # the module docstring): QWebEngineView's own hints are invalid (0x0), so
    # a host that sizes itself from its content's hints -- a QDockWidget, or
    # QMainWindow's initial dock split -- would open the chat as a sliver.
    # These are hints only: the layout's stretch factor still lets the
    # browser take all remaining space, and the embedding app can resize
    # explicitly. Class attributes, so an embedding app can tune them
    # (``ChatBrowser.HINT_SIZE = QSize(...)``) without subclassing.
    HINT_SIZE = QSize(480, 560)
    MINIMUM_SIZE_HINT = QSize(240, 240)

    def __init__(self, parent=None, *, chat_url: str, profile_dir=None):
        super().__init__(parent)
        # QWebEngineView's own size hints are invalid (0x0); state ours and
        # claim the leftover space in any layout (see the module docstring).
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Expanding)
        policy.setVerticalPolicy(QSizePolicy.Policy.Expanding)
        self.setSizePolicy(policy)
        self._base = QUrl(chat_url)
        if not self._base.isValid():
            raise ValueError(f"invalid chat_url: {chat_url!r}")
        # -- persistent, per-application Chromium profile --------------------
        profile_dir = Path(profile_dir) if profile_dir else DEFAULT_PROFILE_DIR
        storage, cache = profile_dir / "storage", profile_dir / "cache"
        storage.mkdir(parents=True, exist_ok=True)
        cache.mkdir(parents=True, exist_ok=True)
        self._profile = QWebEngineProfile("sigmund-chat", self)
        self._profile.setPersistentStoragePath(str(storage))
        self._profile.setCachePath(str(cache))
        self._profile.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.AllowPersistentCookies)
        # A POST to /auth/logout is the definitive logout event.
        self._interceptor = _LogoutInterceptor(self)
        self._profile.setUrlRequestInterceptor(self._interceptor)
        self._interceptor.logout_requested.connect(self._on_logout_post)
        # LibreChat file downloads simply land in the default download folder.
        self._profile.downloadRequested.connect(
            lambda download: download.accept())
        # -- the page itself ---------------------------------------------------
        self._view = QWebEngineView(self)
        # The page is parented to the profile so profile teardown is clean
        # (a page outliving its profile prints warnings at shutdown).
        self._page = QWebEnginePage(self._profile, self._profile)
        self._view.setPage(self._page)
        self._page.urlChanged.connect(self._on_url_changed)
        self._page.loadFinished.connect(self._on_load_finished)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._view)
        # -- state (all created before any signal below can fire) ----------------
        self._auth_cookies: set[bytes] = set()  # auth cookie names seen
        self._logged_in = False
        self._chat_path: str | None = None  # last seen chat-origin path
        self._chat_url_active = False  # current page is on the chat origin
        self._logout_pending = False  # a logout POST was seen; ignore "True" hints
        self._logging_out = False  # a widget-initiated logout() is running
        self._recheck = QTimer(self)
        self._recheck.setSingleShot(True)
        self._recheck.setInterval(self.DEBOUNCE_MS)
        self._recheck.timeout.connect(self._recompute_login_state)
        self._scrape_timer = QTimer(self)
        self._scrape_timer.setInterval(self.SCRAPE_INTERVAL_MS)
        self._scrape_timer.timeout.connect(self._scrape_once)
        self._scanning = False
        self._pending_code: str | None = None
        self._pending_count = 0
        self._last_stable: str | None = None
        # -- cookie hints ------------------------------------------------------
        cookies = self._profile.cookieStore()
        cookies.cookieAdded.connect(self._on_cookie_added)
        cookies.cookieRemoved.connect(self._on_cookie_removed)
        cookies.loadAllCookies()  # populate the hints from the persistent profile
        # Mark the session as embedded: the chat gates its pairing bridge on
        # this parameter (latching it into sessionStorage on first load, so it
        # survives the login redirects and SPA navigation). The base URL
        # (self._base) stays clean, so the origin checks are unaffected.
        entry = QUrl(chat_url)
        query = QUrlQuery(entry)
        if query.queryItemValue(EMBED_PARAM) != EMBED_VALUE:
            query.addQueryItem(EMBED_PARAM, EMBED_VALUE)
            entry.setQuery(query)
        # Keep the complete entry URL, including the embedding marker, so the
        # widget can return to it without losing the pairing bridge.
        self._initial_url = QUrl(entry)
        self._view.load(self._initial_url)

    # -- navigation -----------------------------------------------------------

    def load_initial_url(self) -> None:
        """Navigate back to the initial embedded chat URL.

        This is deliberately not QWebEngineView.reload(), which would reload
        the current URL instead. The page and persistent profile are retained:
        no cookies, storage, login, pairing, or relay state are reset here.
        """
        if self._view is not None:
            self._view.load(self._initial_url)

    # -- sizing -------------------------------------------------------------

    def sizeHint(self) -> QSize:
        """The chat's preferred size (see the module docstring's size-hints note)."""
        return QSize(self.HINT_SIZE)

    def minimumSizeHint(self) -> QSize:
        """The floor: below this the chat is not usable."""
        return QSize(self.MINIMUM_SIZE_HINT)

    # -- login detection -------------------------------------------------------

    @property
    def logged_in(self) -> bool:
        """The current login state (False until the first chat page is seen)."""
        return self._logged_in

    def _is_chat_origin(self, url: QUrl) -> bool:
        def authority(u: QUrl) -> tuple:
            port = u.port()
            if port == -1:
                port = {"http": 80, "https": 443}.get(u.scheme())
            return (u.scheme(), u.host(), port)

        return authority(url) == authority(self._base)

    def _on_url_changed(self, url: QUrl) -> None:
        self._chat_url_active = self._is_chat_origin(url)
        if self._chat_url_active:
            self._chat_path = url.path()
        self._recompute_login_state()

    def _on_load_finished(self, ok: bool) -> None:
        url = self._page.url()
        self._chat_url_active = self._is_chat_origin(url)
        if self._chat_url_active:
            # The SPA re-routes client-side (e.g. / -> /login when the session
            # is gone), which urlChanged also reports; loadFinished is the
            # second, redundant chance to catch it.
            self._chat_path = url.path()
        self._recompute_login_state()

    def _recompute_login_state(self) -> None:
        """Apply URL and cookie rules without reevaluating a stale chat path.

        Off-origin identity-provider pages leave the state untouched. On a
        chat-origin page, absence of every auth cookie means logged out;
        returning early here used to leave a stale True state behind.
        """
        if not self._chat_url_active or self._chat_path is None:
            return  # no current chat page: keep the conservative state
        has_auth_cookie = any(name in self._auth_cookies
                              for name in self.AUTH_COOKIE_NAMES)
        logged_in = has_auth_cookie and not any(
            self._chat_path == p or self._chat_path.startswith(p)
            for p in self.LOGIN_PATH_PREFIXES)
        if logged_in and (self._logout_pending or self._logging_out):
            return  # a logout was seen (or is being performed): ignore login
                    # hints until a fresh login re-adds an auth cookie
        if logged_in != self._logged_in:
            self._logged_in = logged_in
            if not logged_in:
                self._logging_out = False  # the page confirmed the logout
            log.info("chat login state -> %s", logged_in)
            self.logged_in_changed.emit(logged_in)

    def _on_logout_post(self) -> None:
        """The chat logged itself out: definitive and immediate."""
        self._logging_out = False  # a widget-initiated logout() reached its POST
        if not self._logout_pending:
            self._logout_pending = True
            QTimer.singleShot(self.LOGOUT_GRACE_MS, self._end_logout_pending)
        # Always emit: the widget may hold pairing credentials even when the
        # browser's cached login state was already False.
        self._logged_in = False
        log.info("chat login state -> False (logout POST)")
        self.logged_in_changed.emit(False)

    def _end_logout_pending(self) -> None:
        # Deliberately NO recompute here: after the end-session dance the
        # browser may sit off-origin (e.g. the identity provider's own login
        # page), so _chat_path is stale and the URL rule would RESURRECT the
        # logged-in state. A genuine re-login re-enables the True direction
        # through _on_cookie_added, which schedules its own re-evaluation.
        self._logout_pending = False

    def _on_cookie_added(self, cookie) -> None:
        name = bytes(cookie.name())
        if name in self.AUTH_COOKIE_NAMES:
            self._auth_cookies.add(name)
            self._logout_pending = False  # a fresh login supersedes a logout
            self._recheck.start()

    def _on_cookie_removed(self, cookie) -> None:
        name = bytes(cookie.name())
        if name in self.AUTH_COOKIE_NAMES:
            # Could be a logout — or a token rotation; the debounced URL rule
            # arbitrates, so this is only a hint to re-check.
            self._auth_cookies.discard(name)
            self._recheck.start()

    # -- user-initiated logout ------------------------------------------------

    def logout(self) -> None:
        """Log the chat out from the widget side (a user pressed Disconnect or
        Unpair): mirror what the chat's own logout button does.

        The logout route demands a bearer token, which only the chat's client
        holds in memory, so the script first mints a fresh one through the
        cookie-based refresh endpoint; it then POSTs the logout and follows
        the redirect the reply asks for (the identity provider's end-session
        flow), falling back to the chat's login page. The POST also lands in
        _LogoutInterceptor, so the widget learns of the logout through the
        normal detection path. No-op when already logged out (or torn down).
        """
        if not self._logged_in or self._page is None:
            return
        self._logging_out = True  # the token refresh must not look like a login
        QTimer.singleShot(self.LOGOUT_GRACE_MS, self._end_logging_out)
        self._page.runJavaScript(
            LOGOUT_JS.format(base=self._base.toString().rstrip("/")))

    def _end_logging_out(self) -> None:
        # Like _end_logout_pending: no recompute, for the same reason (a stale
        # chat path must not resurrect a logged-out state).
        self._logging_out = False

    def request_pairing_code(self, callback) -> None:
        """Ask the embedded chat to start a conversation that yields a
        pairing code.

        The chat's pairing bridge (``window.__sigmundRequestPairing``, which
        the LibreChat fork installs for embedded sessions -- see the
        ``?embed=relay`` marker added to the initial URL) selects the pairing
        MCP server for the current conversation and submits a request, like
        the user would have. ``callback`` runs on the GUI thread with the
        bridge's answer as a JSON *string* (plain objects do not survive the
        QWebEngine bridge; see ``REQUEST_PAIRING_JS``): ``'{"ok": true}'``
        when the conversation was started, ``'{"ok": false, "reason": …}'``
        when it refused, or ``None`` when the page is gone or the script
        never settled -- the caller keeps its own deadline.
        """
        if self._page is None:
            callback(None)
            return
        self._page.runJavaScript(REQUEST_PAIRING_JS, callback)

    def shutdown(self) -> None:
        """Stop the timers and tear the browser down in the order Chromium
        wants: the page before its profile (a page outliving its profile
        prints warnings at shutdown). Call once, from the embedding widget's
        close event; re-entrant safe."""
        if self._page is None:
            return
        self._recheck.stop()
        self._scrape_timer.stop()
        view, page, profile = self._view, self._page, self._profile
        self._view = self._page = self._profile = None
        self._interceptor = None
        page.deleteLater()
        view.deleteLater()
        profile.deleteLater()

    # -- pairing-code scraping ---------------------------------------------------

    def set_scanning(self, scanning: bool) -> None:
        """Start/stop watching the page text for pairing codes.

        Restarting resets the stability tracking, so a code that was already
        reported can be reported again after a re-scan (the widget dedupes
        redemption attempts itself; the browser only throttles per scan).
        """
        scanning = bool(scanning)
        if scanning == self._scanning:
            return
        self._scanning = scanning
        self._pending_code, self._pending_count = None, 0
        self._last_stable = None
        if scanning:
            self._scrape_timer.start()
        else:
            self._scrape_timer.stop()

    def _scrape_once(self) -> None:
        if self._scanning:
            self._page.runJavaScript(
                "document.body ? document.body.innerText : ''",
                self._on_scrape_text)

    def _on_scrape_text(self, text) -> None:
        """One poll of the page text: report the newest stable code."""
        if not self._scanning or not isinstance(text, str):
            return
        codes = extract_pairing_codes(text)
        candidate = codes[-1] if codes else None  # newest wins (document order)
        if candidate is not None and candidate == self._pending_code:
            self._pending_count += 1  # stable across polls: streaming finished
        else:
            self._pending_code, self._pending_count = candidate, 1
        if (candidate is not None
                and self._pending_count >= self.STABLE_SCRAPES
                and candidate != self._last_stable):
            self._last_stable = candidate
            log.info("pairing code detected in the chat: %s", candidate)
            self.pairing_code_detected.emit(candidate)
