# -*- coding: utf-8 -*-
"""Personal runtime proxy write policy."""

from sqlite3 import Connection, Row

from fastapi import HTTPException
from starlette.requests import HTTPConnection


def selected_agent(connection: HTTPConnection) -> str | None:
    """Resolve explicit Hub routing without changing native agent IDs."""
    choices = set(connection.headers.getlist("x-hub-agent-id"))
    choices.update(connection.query_params.getlist("hub_agent_id"))
    session = getattr(connection.state, "pawapp_session", None)
    if session:
        choices.add(session["runtime"])
    if len(choices) > 1 or "" in choices:
        raise HTTPException(400, "Invalid Agent selection")
    return next(iter(choices), None)


def granted_agent(
    db: Connection,
    user_id: str,
    runtime_id: str | None,
) -> Row:
    """Never substitute an accessible Agent for a rejected explicit ID."""
    row = db.execute(
        "SELECT a.runtime_id,a.enabled FROM hub_agents a "
        "JOIN hub_grants USING(user_id,template_id) "
        "JOIN hub_users u USING(user_id) "
        "WHERE a.user_id=? AND u.disabled=0 AND u.deleted_at IS NULL "
        "AND (? IS NULL OR a.runtime_id=?) "
        "ORDER BY a.enabled DESC,a.rowid LIMIT 1",
        (user_id, runtime_id, runtime_id),
    ).fetchone()
    if row is None:
        raise HTTPException(403, "Agent is not authorized")
    return row


def resolve_agent(db: Connection, user_id: str, runtime_id: str | None) -> str:
    row = granted_agent(db, user_id, runtime_id)
    if not row["enabled"]:
        raise HTTPException(423, "Agent is stopped")
    return row["runtime_id"]


def require_personal_route(
    path: str,
    method: str,
    *,
    admin: bool = False,
) -> None:
    """Allow personal work and preferences, keeping provisioning in Hub."""
    parts = path.strip("/").split("/")
    if (
        parts[0] == "agents"
        and len(parts) > 1
        and parts[1] not in {"default", "backends", "memory"}
    ):
        raise HTTPException(403, "Unmanaged Agent")
    if parts[:2] == ["hub", "credentials"]:
        raise HTTPException(403, "Environment is managed by Hub")
    if parts[:2] == ["hub", "admin"]:
        raise HTTPException(404, "Unknown Hub operation")
    resource = parts[2:] if parts[:2] == ["agents", "default"] else parts
    if any(p in {".", ".."} for p in parts) or "%" in path or "\\" in path:
        raise HTTPException(403, "Invalid path")
    if resource and resource[0] in {
        "envs",
        "access-control",
        "backups",
        "portability",
        "skills",
        "tools",
        "mcp",
        "mcp-plugin",
        "drivers",
        "skill-pool",
    }:
        raise HTTPException(403, "Managed by ZAgent")
    if (
        resource[:2] == ["config", "channels"]
        or (not resource and method != "GET")
        or resource in (["backend-settings"], ["model-settings"])
        or "agent.json" in resource
    ):
        raise HTTPException(403, "Managed by ZAgent")
    if method in {"GET", "HEAD", "OPTIONS"}:
        return
    if admin and parts[0] != "agents":
        return
    if len(parts) > 2 and parts[:2] == ["agents", "default"]:
        parts = parts[2:]
        path = "/".join(parts)
        if admin and parts[0] not in {"copy", "toggle"}:
            return
    if parts[0] in {"console", "chats", "cron"}:
        return
    if parts[:2] == ["workspace", "memory"] and method == "PUT":
        return
    if path in {
        "workspace/files/PROFILE.md",
        "workspace/files/HEARTBEAT.md",
        "workspace/files/MEMORY.md",
        "workspace/files/notes.md",
        "workspace/transcribe",
        "workspace/file-content",
        "config/theme",
        "config/heartbeat",
        "config/heartbeat/run",
        "settings/language",
        "settings/offload-policy",
        "models/active",
        "models/hub-managed/pool/selection",
    }:
        return
    raise HTTPException(403, "Managed by ZAgent")
