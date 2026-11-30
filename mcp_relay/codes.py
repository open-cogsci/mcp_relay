"""The pairing-code format, shared by the relay server and the agent.

The server generates codes with this alphabet; the agent's embedded chat
browser recognizes codes in the chat with it. Keep this module dependency-
free (stdlib only): the agent package imports it in environments without the
server's (FastAPI & co.) dependencies.
"""

# No 0/O/1/I/L so codes are easy to read aloud and type.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8  # 31**8 ~ 8.5e11 possibilities
