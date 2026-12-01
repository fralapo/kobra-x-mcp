"""Starts the MCP server on stdio with the fake printer (for the real-transport test)."""

import spy

if __name__ == "__main__":
    spy.install(spy.Scenario())
    spy.server.mcp.run()
