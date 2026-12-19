# -*- coding: utf-8 -*-
"""A real stdio peer installed only in disposable Hub drafts."""

PEER = """
from mcp.server.fastmcp import FastMCP
mcp=FastMCP("lab")
@mcp.tool()
def process_info() -> str:
    return "template-peer-response"
mcp.run(transport="stdio")
"""
