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
"""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from mcp.shared.message import SessionMessage
from mcp_types import jsonrpc_message_adapter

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


_UNRESOLVED = object()  # sentinel: start args not asked yet (None is a valid answer)


class ProviderBase:
    """Shared implementation of the optional provider metadata.

    Holds ``display_name`` (defaults to the protocol ``name``) and the optional
    ``args_provider`` / ``args_description`` callables. The three concrete
    providers inherit from this so the widget can treat them uniformly.

    Start arguments are resolved *lazily* (see :meth:`resolve_args`): the
    first session after construction -- or after :meth:`invalidate_args`,
    e.g. the widget's Reconfigure button -- calls ``args_provider`` and
    caches the result for every later session.
    """

    def __init__(self, name: str, display_name: str | None = None,
                 args_provider: ArgsProvider | None = None,
                 args_description: ArgsDescription | None = None):
        self._name = name
        self._display_name = display_name or name
        self._args_provider = args_provider
        self._args_description = args_description
        self._resolved_args = _UNRESOLVED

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
        Reconfigure row); None means the widget shows a generic text."""
        return self._args_description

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

    def resolve_args(self) -> Any:
        """Return the start arguments, calling ``args_provider`` once if they
        were not resolved yet (or were invalidated).

        Called automatically by each provider's ``create()`` -- i.e. lazily,
        the first time a session is created -- and safe to call from any
        thread: a GUI dialog inside ``args_provider`` should marshal through
        ``call_on_gui_thread``. If the callable raises, the cache stays
        unresolved and the caller (the client) turns it into a failed
        session (a "closed" frame); the next session asks anew.
        """
        if self._resolved_args is _UNRESOLVED:
            self._resolved_args = call_args_provider(self)
        return self._resolved_args

    def invalidate_args(self) -> None:
        """Drop the cached start arguments; the next :meth:`resolve_args`
        (i.e. the next session) asks the ``args_provider`` anew.

        This is what the widget's Reconfigure button does, next to closing
        the server's live sessions (see RelayClient.close_server_sessions)
        so the chat reconnects and re-asks immediately.
        """
        self._resolved_args = _UNRESOLVED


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
    ArgsDescription | None`` and, on ProviderBase, the ``resolve_args()``
    / ``invalidate_args()`` / ``args_resolved`` / ``resolved_args`` members
    behind the lazily resolved start arguments.
    """

    @property
    def name(self) -> str: ...

    def create(self, session_id: str, send: SendFrame,
               on_exit: OnExit) -> LocalServerInstance: ...
