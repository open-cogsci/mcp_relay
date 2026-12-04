"""Stdio subprocess provider: one child process per relay session.

This is the classic MCP deployment: the "server" is any executable that
speaks MCP over stdio (`python my_server.py`, `uvx some-server`,
`node_modules/.bin/mcp-server-filesystem ...`, ...).
"""

import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil

from ..protocol import MAX_MESSAGE, RESERVED_SERVER_NAMES, SERVER_NAME_RE, dumps
from .base import OnExit, ProviderBase, SendFrame

log = logging.getLogger("relay-agent")


class LocalServer:
    """One local stdio MCP server process (= one relay session)."""

    def __init__(self, name: str, argv: list[str], session_id: str, send: SendFrame, on_exit: OnExit):
        self.name, self.argv, self.sid = name, argv, session_id
        self._send, self._on_exit = send, on_exit
        self._stopping = False
        self.proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        # `limit` is the max size of one stdout line = one JSON-RPC message.
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_MESSAGE,
        )
        log.info("[%s] started %s (pid %s)", self.sid[:8], self.name, self.proc.pid)
        self._task = asyncio.create_task(self._supervise())

    async def write(self, msg: dict) -> None:
        """Relay -> MCP server (stdio framing: one JSON message per line)."""
        assert self.proc and self.proc.stdin
        try:
            self.proc.stdin.write(dumps(msg).encode() + b"\n")
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            log.warning("[%s] server stdin closed", self.sid[:8])

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            try:
                line = await self.proc.stdout.readline()
            except ValueError:
                log.error("[%s] dropped an oversized message from the server", self.sid[:8])
                continue
            if not line:
                return
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                log.warning("[%s] non-JSON on stdout (ignored): %.200r", self.sid[:8], line)
                continue
            try:
                await self._send({"type": "message", "session": self.sid, "data": msg})
            except Exception:
                return  # relay connection is gone

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        async for line in self.proc.stderr:
            log.info("[%s] %s stderr: %s", self.sid[:8], self.name, line.decode(errors="replace").rstrip())

    async def _supervise(self) -> None:
        assert self.proc
        stderr_task = asyncio.create_task(self._read_stderr())
        await self._read_stdout()
        code = await self.proc.wait()
        await stderr_task
        self._on_exit(self.sid)
        if not self._stopping:
            log.warning("[%s] %s exited with code %s", self.sid[:8], self.name, code)
            with contextlib.suppress(Exception):
                await self._send({"type": "closed", "session": self.sid,
                                  "reason": f"MCP server process exited with code {code}"})

    async def stop(self) -> None:
        """Standard stdio shutdown: close stdin, then SIGTERM, then SIGKILL."""
        self._stopping = True
        if not self.proc or self.proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            self.proc.stdin.close()
        for action in (None, self.proc.terminate, self.proc.kill):
            if action:
                with contextlib.suppress(ProcessLookupError):
                    action()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
                break
            except asyncio.TimeoutError:
                continue
        if self._task:
            with contextlib.suppress(Exception):
                await self._task
        log.info("[%s] stopped %s", self.sid[:8], self.name)


class StdioServerProvider(ProviderBase):
    """Expose a stdio command under a server name.

    ``argv`` is the base command. When ``args_provider`` is given it is called
    lazily, when the first session is created (see ProviderBase), and the
    returned list of strings (or a single string) is *appended* to ``argv`` --
    e.g. ``mcp-server-filesystem <root>`` where ``<root>`` comes from a
    folder-selection dialog. The result is cached until
    :meth:`ProviderBase.invalidate_args` (the widget's Reconfigure button),
    so every session starts with the same arguments until the user
    reconfigures, and persisted in ``args_settings`` when one is given.
    Returning ``None``/``[]`` uses ``argv`` as is; raising (e.g. the user
    cancelled the dialog) fails that one session, and the next asks anew.
    """

    def __init__(self, name: str, argv: list[str], *,
                 display_name: str | None = None, args_provider=None,
                 args_description=None, args_unresolved_description=None,
                 args_settings=None):
        if not SERVER_NAME_RE.match(name) or name in RESERVED_SERVER_NAMES:
            raise ValueError(f"Invalid or reserved server name: {name!r}")
        super().__init__(name, display_name, args_provider, args_description,
                         args_unresolved_description, args_settings)
        self._argv = list(argv)

    @property
    def argv(self) -> list[str]:
        """The base command, without any args_provider-supplied arguments."""
        return list(self._argv)

    def create(self, session_id: str, send: SendFrame, on_exit: OnExit) -> LocalServer:
        argv = self._argv + self._resolve_args()
        return LocalServer(self._name, argv, session_id, send, on_exit)

    def _resolve_args(self) -> list[str]:
        # A relay "open" frame must never ask the user for arguments (see
        # ProviderBase.resolve_args): unresolved ones raise NeedsConfiguration.
        # The answer was validated when it was accepted (_validate_args).
        extra = self.resolve_args(ask=False)
        if extra is None:
            return []
        return [extra] if isinstance(extra, str) else [str(a) for a in extra]

    def _validate_args(self, args) -> list[str]:
        """Accept None, a string or a list/tuple of strings (what can go on a
        command line); anything else is a TypeError, raised when the user
        configures the server rather than at every later session."""
        if args is None or isinstance(args, str):
            return args
        if isinstance(args, (list, tuple)) and all(isinstance(a, str) for a in args):
            return [str(a) for a in args]
        raise TypeError(
            f"args_provider for server {self._name!r} must return None, a string or a "
            f"list of strings, got {type(args).__name__}")


def parse_server_spec(spec: str) -> tuple[str, list[str]]:
    """Parse a 'NAME=COMMAND' CLI spec into (name, argv). Raises ValueError."""
    name, sep, command = spec.partition("=")
    if not sep or not name or not command.strip():
        raise ValueError(f"Invalid --server {spec!r}; expected NAME=COMMAND")
    if not SERVER_NAME_RE.match(name) or name in RESERVED_SERVER_NAMES:
        raise ValueError(f"Invalid or reserved server name {name!r}")
    if os.name == "nt":  # keep backslashes in Windows paths
        argv = [t.strip('"') for t in shlex.split(command, posix=False)]
    else:
        argv = shlex.split(command)
    if shutil.which(argv[0]) is None:
        raise ValueError(f"Command not found for server {name!r}: {argv[0]}")
    return name, argv
