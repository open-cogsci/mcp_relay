"""Provider/instance protocols shared by all local MCP server kinds, plus the
small helpers that convert between raw JSON-RPC dicts (what the relay
forwards) and the SDK's ``SessionMessage`` objects (what SDK streams carry).

A *provider* is registered under a name in the agent's "hello" frame. For
every relay session ("open" frame) the client asks the provider to *create*
one *instance*; each instance corresponds to exactly one MCP session on the
relay side, so no JSON-RPC id remapping is ever needed.

Beyond ``name``, providers may carry optional pieces of metadata that drive
the agent GUI (see ``mcp_relay.agent.widget.RelayWidget``):

* ``display_name`` -- human-readable label (the protocol ``name`` is limited
  to ``[A-Za-z0-9_.-]{1,64}`` by SERVER_NAME_RE).
* ``args_provider`` -- optional zero-argument callable returning start
  arguments for the server (see :func:`call_args_provider`). It is called
  *lazily*, when the first session is created (see
  :meth:`ProviderBase.resolve_args`), and the result is cached for every
  later session until :meth:`ProviderBase.invalidate_args` -- e.g. a
  folder-selection dialog runs once and its choice is reused.
* ``args_description`` -- optional callable formatting the *resolved* start
  arguments for display (e.g. ``lambda root: f"Access to {root}"``); the
  widget's Reconfigure row shows it next to the server.
* ``args_unresolved_description`` -- optional text for the widget's row while
  the start arguments are *not* resolved yet (e.g. "No folder specified
  yet"); when not given, the widget falls back to a generic hint.
* ``args_settings`` -- optional ``QSettings``-like object (``value``,
  ``setValue``, ``remove``, ``sync``) in which resolved start arguments are
  persisted under ``mcp_args/<name>``, so a previous choice survives an
  application restart without asking again.

Who may ask for the arguments
-----------------------------

An MCP client (LibreChat) connects to *every* configured server on startup
just to list its tools -- whether or not the user selected it. If a plain
connection attempt could trigger ``args_provider``, a folder dialog would pop
up uninvited, so it may not: a relay "open" frame for an unresolved server is
answered with a "closed" frame (:class:`NeedsConfiguration`) and the server
stays unconfigured. Only an explicit call to :meth:`ProviderBase.resolve_args`
-- what the widget's Configure button does, on the user's request -- asks.
"""

import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from mcp.shared.message import SessionMessage
from mcp_types import jsonrpc_message_adapter

log = logging.getLogger("relay-agent")

SendFrame = Callable[[dict], Awaitable[None]]  # send one frame to the relay
OnExit = Callable[[str], None]  # called when an instance exits on its own

# Optional metadata; anything registered as a provider may define these.
ArgsProvider = Callable[[], Any]  # returns start arguments for the server
ArgsDescription = Callable[[Any], str]  # formats resolved args for display


def to_session_message(msg: dict) -> SessionMessage:
    """Wrap a raw JSON-RPC dict in a SessionMessage for an SDK stream."""
    return SessionMessage(message=jsonrpc_message_adapter.validate_python(msg))


def session_message_to_dict(sm: SessionMessage) -> dict:
    """Serialize a SessionMessage back to a plain JSON-RPC dict for the relay."""
    return sm.message.model_dump(by_alias=True, mode="json", exclude_none=True)


def call_args_provider(provider: Any) -> Any:
    """Call a provider's optional ``args_provider`` and return its result.

    Called by :meth:`ProviderBase.resolve_args` -- lazily, when the first
    session is created, on the agent's worker thread. A provider whose
    arguments need GUI interaction should marshal the dialog through
    ``mcp_relay.agent.call_on_gui_thread`` (it runs the callable inline when
    already on the GUI thread). Raises whatever the callable raises: that
    one session then fails (the client sends a "closed" frame), the cache
    stays unresolved, and the next session asks anew.
    """
    fn = getattr(provider, "args_provider", None)
    if fn is None:
        return None
    return fn()


# The "closed" frame reason for NeedsConfiguration. Stable, so a client can
# recognize it: this server is fine, it only needs its settings chosen first.
NEEDS_CONFIGURATION_REASON = ("needs configuration: choose its settings in the "
                              "agent widget first")


class NeedsConfiguration(Exception):
    """A session was requested for a server whose start arguments are not
    resolved -- and asking for them needs the user, who has not asked for a
    dialog. Raised by :meth:`ProviderBase.resolve_args` with ``ask=False``
    (the client's path for a plain relay "open" frame); the client turns it
    into a "closed" frame for that session, so the chat sees an unavailable
    server rather than a half-started one. The widget's Configure button is
    the way out: it resolves the arguments on the user's explicit request."""

    reason = NEEDS_CONFIGURATION_REASON


_UNRESOLVED = object()  # sentinel: start args not asked yet (None is a valid answer)

# Resolved start arguments are persisted under ``mcp_args/<server name>`` in
# the provider's optional ``args_settings`` store.
ARGS_KEY_PREFIX = "mcp_args"


def args_key(name: str) -> str:
    """The settings key under which a server's start arguments are stored."""
    return f"{ARGS_KEY_PREFIX}/{name}"


class ProviderBase:
    """Shared implementation of the optional provider metadata.

    Holds ``display_name`` (defaults to the protocol ``name``) and the optional
    ``args_provider`` / ``args_description`` callables. The three concrete
    providers inherit from this so the widget can treat them uniformly.

    Start arguments are resolved on the user's request (see
    :meth:`resolve_args` and the module docstring): a session for a server
    whose arguments are not yet resolved is refused with
    :class:`NeedsConfiguration` rather than started, because a session
    request may come from the chat merely listing its tools on startup, and
    that must never pop up a dialog. The widget's Configure button asks.

    When ``args_settings`` (a ``QSettings``-like store) is given, a stored
    value seeds the cache at construction, so a previous choice survives an
    application restart without asking again; newly resolved arguments are
    saved right away, and :meth:`invalidate_args` removes them again.
    """

    def __init__(self, name: str, display_name: str | None = None,
                 args_provider: ArgsProvider | None = None,
                 args_description: ArgsDescription | None = None,
                 args_unresolved_description: str | None = None,
                 args_settings=None):
        self._name = name
        self._display_name = display_name or name
        self._args_provider = args_provider
        self._args_description = args_description
        self._args_unresolved_description = args_unresolved_description
        self._args_settings = args_settings
        self._args_lock = threading.Lock()
        self._resolved_args = _UNRESOLVED
        # Optional callback ``fn(name)``, invoked whenever the resolved state
        # changes -- from whichever thread resolved or invalidated the
        # arguments (typically the agent's worker thread). The widget uses
        # it to refresh its Reconfigure row.
        self.on_args_changed: Callable[[str], None] | None = None
        self._load_persisted_args()

    # -- persistence ---------------------------------------------------------

    def _load_persisted_args(self) -> None:
        """Seed the cache from ``args_settings`` when it holds a value.

        A missing key leaves the arguments unresolved (so the first use asks
        for them); a store that fails to answer is logged and otherwise
        ignored.
        """
        if self._args_settings is None:
            return
        try:
            stored = self._args_settings.value(args_key(self._name))
        except Exception:
            log.exception("[%s] could not read persisted start arguments", self._name)
            return
        if stored is not None:
            self._resolved_args = stored

    def _save_persisted_args(self) -> None:
        """Persist the resolved arguments (called with the lock held)."""
        if self._args_settings is None:
            return
        try:
            self._args_settings.setValue(args_key(self._name), self._resolved_args)
            self._args_settings.sync()
        except Exception:
            # Persistence is best-effort: a failing store must not break the
            # session the arguments were just resolved for.
            log.exception("[%s] could not persist start arguments", self._name)

    def _clear_persisted_args(self) -> None:
        """Remove the persisted arguments (called with the lock held)."""
        if self._args_settings is None:
            return
        try:
            self._args_settings.remove(args_key(self._name))
            self._args_settings.sync()
        except Exception:
            log.exception("[%s] could not clear persisted start arguments", self._name)

    # -- metadata ------------------------------------------------------------

    @property
    def name(self) -> str:
        """Protocol name: the URL path (/mcp/<name>) on the relay."""
        return self._name

    @property
    def display_name(self) -> str:
        """Human-readable name for the GUI; defaults to ``name``."""
        return self._display_name

    @property
    def args_provider(self) -> ArgsProvider | None:
        return self._args_provider

    @property
    def args_description(self) -> ArgsDescription | None:
        """Formats the resolved start arguments for display (the widget's
        Reconfigure row); None means the widget shows the raw arguments."""
        return self._args_description

    @property
    def args_unresolved_description(self) -> str | None:
        """Text for the widget's Reconfigure row while the start arguments
        are unresolved; None means the widget shows a generic hint."""
        return self._args_unresolved_description

    @property
    def args_settings(self):
        """The store resolved start arguments are persisted in (or None)."""
        return self._args_settings

    @property
    def args_resolved(self) -> bool:
        """Whether start arguments are currently resolved (peek-only, never asks)."""
        return self._resolved_args is not _UNRESOLVED

    @property
    def resolved_args(self) -> Any:
        """The resolved start arguments, or None when not resolved yet.

        Peek-only: unlike :meth:`resolve_args` this never calls the
        ``args_provider`` (the GUI thread polls it to refresh the
        Reconfigure row); use :attr:`args_resolved` to tell an unresolved
        state apart from arguments that genuinely resolved to None.
        """
        return None if self._resolved_args is _UNRESOLVED else self._resolved_args

    def resolve_args(self, ask: bool = True) -> Any:
        """Return the start arguments, asking ``args_provider`` for them once if
        they were not resolved yet (or were invalidated) -- unless ``ask`` is
        False, in which case an unresolved server raises
        :class:`NeedsConfiguration` instead (see the module docstring: a mere
        connection attempt must never pop up a dialog).

        With ``ask=True`` this is safe to call from any thread: a GUI dialog
        inside ``args_provider`` should marshal through ``call_on_gui_thread``.
        If the callable raises (e.g. the user cancelled), the cache stays
        unresolved and the exception propagates to the caller. A ``None``
        result is likewise not cached or persisted: it means "nothing
        configured", so the next request asks again.

        Each provider's ``create()`` calls this with ``ask=False`` -- the
        relay's "open" frame is a plain connection attempt (the chat lists
        every server's tools on startup) and must not ask. A provider without
        an ``args_provider`` has nothing to configure and simply gets None.
        The widget calls this with ``ask=True`` when the user presses Configure. The lock
        serializes concurrent asks, so two requests arriving together
        produce one dialog, not two.
        """
        with self._args_lock:
            if self._resolved_args is _UNRESOLVED:
                if self._args_provider is None:
                    return None  # nothing to configure: a plain server needs no arguments
                if not ask:
                    raise NeedsConfiguration(self._name)
                args = call_args_provider(self)
                if args is None:
                    return None
                # Validate before caching: a malformed answer must not be
                # stored (and shown as "configured") only for every session
                # to fail on it later. Raises TypeError; nothing is cached.
                self._resolved_args = self._validate_args(args)
                self._save_persisted_args()
                changed = True
            else:
                changed = False
            result = self._resolved_args
        if changed:
            self._notify_args_changed()
        return result

    def _validate_args(self, args: Any) -> Any:
        """Check an ``args_provider`` answer before it is cached; return the
        form to store. The base class accepts anything (each provider knows
        what it can use); subclasses override this to refuse, with a
        ``TypeError``, an answer they cannot use -- before it is persisted
        and shown as configured."""
        return args

    def invalidate_args(self) -> None:
        """Drop the cached start arguments; the next :meth:`resolve_args`
        (i.e. the next session) asks the ``args_provider`` anew.

        The persisted copy is removed as well, so the server is back in its
        genuinely unconfigured state (across restarts too). This is what the
        widget's Reconfigure button does, next to closing the server's live
        sessions (see RelayClient.close_server_sessions) so the chat
        reconnects and re-asks immediately.
        """
        with self._args_lock:
            was_resolved = self._resolved_args is not _UNRESOLVED
            self._resolved_args = _UNRESOLVED
            self._clear_persisted_args()
        if was_resolved:
            self._notify_args_changed()

    def _notify_args_changed(self) -> None:
        """Tell the widget (through ``on_args_changed``) that the resolved
        state changed. An exception in the callback is logged, never raised
        into the caller: a session must not fail because a row could not be
        refreshed."""
        if self.on_args_changed is None:
            return
        try:
            self.on_args_changed(self._name)
        except Exception:
            log.exception("[%s] on_args_changed callback failed", self._name)


class LocalServerInstance(Protocol):
    """One live MCP server instance (= one relay session).

    Lifecycle: start() once, write() for every relay "message" frame,
    stop() on relay "close" or on disconnect.
    """

    async def start(self) -> None: ...
    async def write(self, msg: dict) -> None: ...
    async def stop(self) -> None: ...


class ServerProvider(Protocol):
    """Factory for per-session instances, advertised under ``name``.

    Optional attributes (checked with getattr, so plain provider objects
    without them keep working): ``display_name: str``,
    ``args_provider: ArgsProvider | None``, ``args_description:
    ArgsDescription | None``, ``args_unresolved_description: str | None``
    and, on ProviderBase, the ``resolve_args()`` / ``invalidate_args()`` /
    ``args_resolved`` / ``resolved_args`` members behind the lazily resolved
    start arguments.
    """

    @property
    def name(self) -> str: ...

    def create(self, session_id: str, send: SendFrame,
               on_exit: OnExit) -> LocalServerInstance: ...
