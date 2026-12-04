#!/usr/bin/env python
"""Standalone Qt example for mcp_relay.agent.

Launches one relay agent that exposes three MCP servers, one of each kind:

  hello   in-process dummy MCP server (a hello_world tool), runs inside this process
  files   stdio subprocess: node_modules/.bin/mcp-server-filesystem <fs-root>
  remote  URL passthrough to a streamable-HTTP MCP server

For 'remote' the example self-hosts a demo MCP server over streamable HTTP on a
local port (see start_demo_remote_server), so the example works out of the box.
Use --remote-url to point at any other streamable-HTTP MCP endpoint instead.

The example also demonstrates the provider metadata:

* every provider has a human-readable ``display_name``; all of them are
  advertised to the relay from the start -- the chat's own UI decides which
  servers it talks to, so the widget offers no per-server toggles,
* ``files`` takes its root directory from an ``args_provider``: pressing the
  widget's Configure button pops up the folder dialog, and the choice is
  cached and persisted through ``args_settings`` (a QSettings store), so it
  survives restarting the application. A connection from the chat never asks
  for the arguments itself (the chat lists every server's tools on startup):
  until Configure has been pressed, the server is refused with a "needs
  configuration" reason, and ``args_unresolved_description`` is what the
  widget shows meanwhile. Reconfigure forgets the arguments and asks anew.

Usage:

  1. Run the relay somewhere reachable:  python server.py --host 0.0.0.0 --port 8080
  2. Get a pairing code (chat tool get_pairing_code on /mcp/relay).
  3. python example_qt_app.py --relay http://localhost:8080 --fs-root .
     Log into the chat in the embedded browser (or enter the code in the
     widget) and connect.

LibreChat (or any MCP client) can then reach the servers through the relay
at /mcp/hello, /mcp/files and /mcp/remote.
"""

import argparse
import os
import sys
import threading
from pathlib import Path

from mcp_relay.agent import (MCPServer, InProcessServerProvider, RelayWidget,
                             StdioServerProvider, UrlServerProvider,
                             call_on_gui_thread)

REPO_DIR = Path(__file__).resolve().parent


class HelloServer(MCPServer):
    """A dummy in-process MCP server with one tool, to see the plumbing work."""

    def __init__(self):
        super().__init__("hello")
        self._calls = 0

        @self.tool()
        def hello_world(name: str = "world") -> str:
            """Say hello. Reports which machine and process the tool ran in, proving
            the call really executed where expected."""
            import platform
            import socket

            self._calls += 1
            return (f"Hello, {name}! This ran in pid {os.getpid()} on "
                    f"{socket.gethostname()} ({platform.system()}).")


def make_hello_server():
    """Build the demo 'hello' server (fresh instance per session)."""
    return HelloServer()


def start_demo_remote_server(port: int) -> None:
    """Serve the hello MCP server over streamable HTTP on 127.0.0.1:<port> in a
    daemon thread, for the 'remote' provider to proxy to."""
    import uvicorn

    app = make_hello_server().streamable_http_app(streamable_http_path="/mcp")
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    thread = threading.Thread(target=uvicorn.Server(config).run, daemon=True,
                              name="demo-remote-mcp")
    thread.start()
    print(f"Demo remote MCP server listening on http://127.0.0.1:{port}/mcp")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--relay", default="http://localhost:8080", help="relay base URL")
    p.add_argument("--state-file", default=None,
                   help="credential file (default: ~/.config/mcp-relay-agent/credentials.json)")
    p.add_argument("--fs-root", default=os.getcwd(),
                   help="default directory for the 'files' server's folder dialog")
    p.add_argument("--remote-url", default=None,
                   help="streamable-HTTP MCP endpoint exposed as 'remote' "
                        "(default: self-hosted demo server on --demo-port)")
    p.add_argument("--demo-port", type=int, default=9876,
                   help="port for the self-hosted demo remote server")
    p.add_argument("--chat-url", default="http://localhost:3080",
                   help="chat application embedded in the widget's browser")
    p.add_argument("--browser-profile", default=None,
                   help="directory for the browser profile (default: per-user shared)")
    args = p.parse_args()

    remote_url = args.remote_url
    if remote_url is None:
        start_demo_remote_server(args.demo_port)
        remote_url = f"http://127.0.0.1:{args.demo_port}/mcp"

    fs_bin = REPO_DIR / "node_modules" / ".bin" / "mcp-server-filesystem"
    if fs_bin.exists():
        files_argv = [str(fs_bin)]
    else:
        files_argv = ["npx", "-y", "@modelcontextprotocol/server-filesystem"]

    from qtpy.QtWidgets import QApplication, QFileDialog

    app = QApplication(sys.argv)
    kwargs = {}
    if args.state_file:
        kwargs["state_file"] = args.state_file

    def pick_fs_root() -> str:
        """Ask the user which folder the 'files' server may access.

        Runs on the GUI thread: the args_provider below is invoked on the
        agent's worker thread when a session is created, and
        call_on_gui_thread marshals the dialog there. Raising here (cancel)
        fails just that one session; the next one asks anew.
        """
        path = QFileDialog.getExistingDirectory(
            None, "Choose the folder the 'files' MCP server may access",
            args.fs_root)
        if not path:
            raise RuntimeError("no folder selected; session cancelled")
        return path

    # Where the 'files' server's chosen root is persisted, so the choice
    # survives restarting this application. Any QSettings-like store works.
    from qtpy.QtCore import QSettings
    args_settings = QSettings("mcp-relay", "example-qt-app")

    providers = {
        "hello": InProcessServerProvider("hello", make_hello_server,
                                         display_name="Hello (in-process)"),
        # The filesystem server needs a root path, supplied by the folder
        # dialog above the first time the chat uses the server; the
        # Reconfigure row forgets it (and its persisted copy) so the next
        # use asks anew.
        "files": StdioServerProvider(
            "files", files_argv, display_name="Files (folder)",
            args_provider=lambda: call_on_gui_thread(pick_fs_root),
            args_description=lambda root: f"Access to {root}",
            args_unresolved_description="No folder specified yet",
            args_settings=args_settings),
        "remote": UrlServerProvider("remote", remote_url,
                                    display_name="Remote (HTTP passthrough)"),
    }

    # The relay URL comes from the command line; the widget never asks for it.
    widget = RelayWidget(relay_url=args.relay, providers=providers,
                         chat_url=args.chat_url,
                         browser_profile_dir=args.browser_profile, **kwargs)
    widget.setWindowTitle("MCP relay agent — three server kinds")
    widget.resize(760, 900)

    # Watch the user-facing state machine (disconnected / needs_pairing /
    # connecting / connected / fatal) in the window title.
    def on_state(state: str) -> None:
        widget.setWindowTitle(f"[{state}] MCP relay agent — three server kinds")
        print(f"state -> {state}")

    widget.state_changed.connect(on_state)
    on_state(widget.state)
    widget.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
