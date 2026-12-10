"""A stdio 'server' that starts and stays alive, but never speaks the MCP protocol, so connecting to
it has to time out rather than hang forever. Used by tests/test_mcp.py (with CONNECT_TIMEOUT_SECONDS
monkeypatched down, so the test does not actually wait out the real timeout)."""

import time

if __name__ == "__main__":
    time.sleep(3600)
