# MCP relay

Copyright Sebastiaan Mathôt 2026. Contains AI-generated code.

Lets a cloud MCP client (e.g. SigmundAI/ LibreChat) use MCP servers that run on users' desktops, where no inbound connection is possible.


## Quick start


### Server

On the server, set RELAY_API_KEY and start the server. The relay API key should be specified as the bearer token in the client (e.g. LibreChat).

```bash
export RELAY_API_KEY=1234
python server.py
```


### Desktop (agent)

First, `desktop-relay` tool in your MPC client and ask for a pairing code.

Next, on the desktop, start `example_qt_app.py` (or an application derived from it). This connects to the relay server and makes MCP servers available to the client.

#### Servers that need start arguments

A provider can take start arguments that only the user can supply, such as the folder a filesystem server may access. Give it an `args_provider`, a callable that asks the user for them, and `args_description` to show the result in the widget:

> **Who may ask.** An MCP client connects to *every* configured server on startup to list its tools, whether or not the user selected it. So a connection request never runs `args_provider` -- otherwise a folder dialog would pop up uninvited. An unconfigured server is refused with a stable "needs configuration" reason until the user presses the row's **Configure** button, which is the one thing that asks. Cancelling the dialog simply leaves the server unconfigured.

```python
"files": StdioServerProvider(
    "files", files_argv,
    args_provider=lambda: call_on_gui_thread(pick_folder),  # runs on the GUI thread
    args_description=lambda root: f"Access to {root}",
)
```

The arguments are cached for every later session, and can be made to survive application restarts with `args_settings`, a `QSettings`-like store in which they are saved under `mcp_args/<name>` as soon as they are resolved:

```python
args_settings=QSettings("MyOrg", "MyApp"),
args_unresolved_description="No folder specified yet",   # shown until configured
```

The widget shows one row per such server: the description of the resolved arguments (middle-elided when long, full text as tooltip) while configured, or `args_unresolved_description` (a generic hint when not given) while not. Its button reads **Configure** until the arguments are set and **Reconfigure** afterwards; either way, pressing it asks for the arguments right away (the folder dialog appears immediately, because the user asked for it). Reconfigure first forgets the previous arguments -- including the persisted copy -- and closes the server's live sessions, so the chat's next use picks up the new ones.


## Client (LibreChat)

One entry per server name. `user_id` in the pairing step must equal the LibreChat user id.

```yaml
mcpServers:
  # The desktop-relay is a built-in MCP server that handles pairing and needs to be enabled.
  desktop-relay:
    type: streamable-http
    url: https://relay.example.com/mcp/relay
    headers:
      Authorization: "Bearer ${RELAY_API_KEY}"
      X-User-Id: "{{LIBRECHAT_USER_ID}}"
  # In addition, add MCP servers offered by the relay. This depends on your setup.
  desktop-hello:
    type: streamable-http
    url: https://relay.example.com/mcp/hello
    headers:
      Authorization: "Bearer ${RELAY_API_KEY}"
      X-User-Id: "{{LIBRECHAT_USER_ID}}"
```

The `Authorization` token should match the RELAY_API_KEY of the server. The `X-User-Id` is a placeholder following LibreChat's config system, and does not depend on the relay configuration.


## License

`mcp-relay` is licensed under the [GNU General Public License v3](http://www.gnu.org/licenses/gpl-3.0.en.html).
