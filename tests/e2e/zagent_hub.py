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


def allow_test_peer(monkeypatch, port):
    from qwenpaw.hub.process_isolation import MacOSSeatbeltIsolator

    profile = MacOSSeatbeltIsolator._profile
    monkeypatch.setattr(
        MacOSSeatbeltIsolator,
        "_profile",
        lambda self, record: profile(self, record)
        + f'\n(allow network-outbound (remote ip "localhost:{port}"))',
    )
