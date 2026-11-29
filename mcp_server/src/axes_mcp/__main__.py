"""Run the MCP server with HOST/PORT from McpSettings."""

import logging

import uvicorn

from axes_mcp.config import mcp_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    uvicorn.run("axes_mcp.app:app", host=mcp_settings.HOST, port=mcp_settings.PORT, proxy_headers=True)


if __name__ == "__main__":
    main()
