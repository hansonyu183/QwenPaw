# -*- coding: utf-8 -*-
"""A real stdio peer installed only in disposable Hub drafts."""
import sys
import time

PEER = """
from mcp.server.fastmcp import FastMCP
mcp=FastMCP("lab")
@mcp.tool()
def process_info() -> str:
    return "template-peer-response"
mcp.run(transport="stdio")
"""


def install_peer(admin, api):
    state = admin.call(api + "mcp-plugin")
    if state["status"] != "active":
        result = admin.call(api + "mcp-plugin/install", method="POST")
        assert result["status"] == "active", result
    admin.call(
        api + "mcp",
        dict(
            client_key="lab",
            client=dict(name="lab", command=sys.executable, args=["-c", PEER]),
        ),
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        response = admin.client.get(
            "/api/" + api + "mcp/tools/lab",
            headers=admin.headers,
        )
        if response.is_success and any(
            tool["name"] == "process_info" for tool in response.json()
        ):
            return
        time.sleep(0.2)
    raise TimeoutError("MCP discovery")
