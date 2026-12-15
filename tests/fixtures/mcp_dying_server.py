"""A stdio 'server' that exits the instant it starts, before speaking any MCP protocol, so that
connecting to it fails the way a real misconfigured server does (e.g. mcp-server-git pointed at a
repository that does not exist): the pipe closes under the client's handshake. Used by tests/test_mcp.py.
"""

import sys

if __name__ == "__main__":
    sys.exit(1)
