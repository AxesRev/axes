"""ASGI app: streamable HTTP MCP endpoint at /mcp plus the OAuth routes at the root."""

from axes_mcp.server import mcp

# Stateless JSON responses: API Gateway buffers responses and caps them at 30s, so no SSE
# streams and no sticky sessions.
app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)
