# -*- coding: utf-8 -*-
"""Personal runtime proxy write policy."""

from fastapi import HTTPException


def require_personal_route(path: str, method: str) -> None:
    """Allow personal work and preferences, keeping provisioning in Hub."""
    if method in {"GET", "HEAD", "OPTIONS"}:
        return
    parts = path.strip("/").split("/")
    if not ({"..", "."} & set(parts) or "%" in path or "\\" in path):
        if parts[0] in {"console", "chats", "cron", "envs"}:
            return
        if parts[:2] == ["config", "channels"]:
            return
        if parts[:2] == ["workspace", "memory"] and method == "PUT":
            return
        if parts[0] == "mcp" and len(parts) == 2 and method == "PUT":
            return
        if path in {
            "workspace/files/PROFILE.md",
            "workspace/files/MEMORY.md",
            "workspace/files/notes.md",
            "workspace/transcribe",
            "workspace/file-content",
            "config/theme",
            "models/active",
            "models/hub-managed/pool/selection",
        }:
            return
        if len(parts) == 3 and (
            (parts[0] == "skills" and parts[2] in {"enable", "disable"})
            or (parts[0] == "tools" and parts[2] == "toggle")
            or parts[:2] == ["mcp", "toggle"]
            or (
                parts[0] == "plugins"
                and parts[2] == "enabled"
                and method == "POST"
            )
        ):
            return
    raise HTTPException(403, "Managed by ZAgent")
