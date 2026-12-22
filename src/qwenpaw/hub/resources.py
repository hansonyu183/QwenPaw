# -*- coding: utf-8 -*-
"""Shared definitions, role grants and per-Agent materialization."""
import json
import re
from dataclasses import asdict
from hashlib import sha256
from urllib.parse import urlsplit
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field

from ..config.config import MCPClientConfig
from ..drivers.adapters.mcp_card_builder import build_mcp_driver_card
from .model_service.api_models import StrictBody
from .template_channels import shared_channel

MCP_PLUGIN = "plugin/qwenpaw-mcp"


class Definition(StrictBody):
    description: str = ""
    auth: Literal["none", "user", "platform"] = "none"
    config: dict = {}
    parameters: list[str] = []
    dependencies: list[str] = []
    tools: list[str] = []
    service: dict | None = None
    plugin_type: Literal["channel", "tool", "protocol"] | None = None


class Grant(StrictBody):
    revision: str
    enabled: bool
    config: dict = {}
    async_execution: bool = False
    preload: bool = False
    channels: list[str] = Field(default_factory=lambda: ["all"])
    tags: list[str] = []
    allowed_tools: list[str] = []


def public_config(config):
    for k, v in config.items():
        if re.search(
            r"password|token|secret|api.?key|authorization|credential|private.?key",
            k,
            re.I,
        ) or not isinstance(v, (str, int, float, bool)):
            raise HTTPException(422, "Only public scalar settings are allowed")


def service_config(data):
    if not data or data.keys() - {
        "transport",
        "url",
        "command",
        "args",
        "cwd",
        "http_timeout",
    }:
        raise HTTPException(422, "Expected a public MCP endpoint")
    if not isinstance(data.get("url", ""), str):
        raise HTTPException(422, "Invalid public MCP URL")
    try:
        url = urlsplit(data.get("url", ""))
    except ValueError:
        raise HTTPException(422, "Invalid public MCP URL") from None
    if data.get("url") and (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise HTTPException(422, "Invalid public MCP URL")
    try:
        return MCPClientConfig(name="service", **data).model_dump(
            include=set(data),
        )
    except Exception:
        raise HTTPException(422, "Invalid MCP transport settings") from None


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def insert(db, key, definition, archive=None, card=None):
    rid = uuid4().hex
    db.execute(
        "INSERT INTO hub_resources(id,key,definition,archive,card,revision,enabled,generation) VALUES(?,?,?,?,?,?,1,?)",
        (
            rid,
            key,
            json.dumps(definition),
            archive,
            json.dumps(card) if card else None,
            uuid4().hex,
            digest([key, definition, archive, card]),
        ),
    )
    return rid


def catalog(db):
    return {
        r["id"]: dict(
            r,
            definition=json.loads(r["definition"]),
            enabled=bool(r["enabled"]),
            global_enabled=bool(r["global_enabled"]),
        )
        for r in db.execute(
            "SELECT id,key,definition,enabled,revision,global_enabled FROM hub_resources ORDER BY key,id",
        )
    }


def check_parameters(key, spec, overrides):
    if overrides.keys() - set(spec.get("parameters", [])):
        raise HTTPException(422, "Undeclared role parameter: " + key)
    public_config(overrides)
    defaults = spec.get("config", {})
    if any(
        type(defaults[k]) is not type(v)
        for k, v in overrides.items()
        if k in defaults
    ):
        raise HTTPException(422, "Role parameter type mismatch")
    if key == "tool/web_search":
        default = defaults.get("provider", "anysearch")
        selected = overrides.get("provider", default)
        if selected not in {"firecrawl", "tavily", "anysearch"} or (
            spec.get("auth", "none") != "none" and selected != default
        ):
            raise HTTPException(422, "Invalid provider for this credential")


def with_plugin_grants(rows, grants):
    """Include providers of enabled resources without changing explicit grants."""
    result = dict(grants)
    for rid, raw in grants.items():
        if not raw.get("enabled"):
            continue
        definition = rows.get(rid, {}).get("definition", {})
        for dep in definition.get("dependencies", []):
            if dep in rows and rows[dep]["key"].startswith("plugin/"):
                result.setdefault(
                    dep,
                    dict(enabled=True, revision=rows[dep]["revision"]),
                )
    return result


def validate_grants(rows, grants, prior):
    if any(
        rows.get(rid, {}).get("key", "").startswith("plugin/")
        for rid in grants
    ):
        raise HTTPException(
            422,
            "Select the channel, tool or service provided by the plugin",
        )
    global_keys = {
        r["key"]: rid for rid, r in rows.items() if r["global_enabled"]
    }
    for key, rid in global_keys.items():
        if rid in prior and rid not in grants:
            raise HTTPException(409, "Global resource is read-only: " + key)
    grants = with_plugin_grants(rows, grants)
    keys = set()
    result = {}
    for rid, raw in grants.items():
        row = rows.get(rid)
        if not row or raw.get("revision") != row["revision"]:
            raise HTTPException(409, "Resource changed. Reload before saving.")
        key = row["key"]
        previous = {
            k: v
            for k, v in prior.get(rid, {}).items()
            if k != "preserve_local"
        }
        unchanged = digest(previous) == digest(raw)
        if row["global_enabled"] and not unchanged:
            raise HTTPException(409, "Global resource is read-only: " + key)
        if (
            key in keys
            or global_keys.get(key, rid) != rid
            or (not row["enabled"] and not unchanged)
        ):
            raise HTTPException(
                422,
                "Duplicate or unavailable resource: " + key,
            )
        keys.add(key)
        kind = key.split("/")[0]
        definition = row["definition"]
        if kind == "channel":
            result[rid] = dict(
                shared_channel(
                    {k: v for k, v in raw.items() if k != "revision"},
                ),
                revision=row["revision"],
            )
        else:
            fields = {
                "tool": {"async_execution", "config"},
                "skill": {"channels", "tags", "preload", "config"},
                "mcp": {"allowed_tools"},
                "plugin": set(),
            }
            if raw.keys() - fields[kind] - {"revision", "enabled"}:
                raise HTTPException(422, "Invalid role fields: " + key)
            try:
                grant = Grant.model_validate(raw, strict=True)
            except ValueError:
                raise HTTPException(422, "Invalid grant: " + key) from None
            check_parameters(key, definition, grant.config)
            if set(grant.allowed_tools) - set(definition.get("tools", [])) or (
                kind == "mcp" and grant.enabled and not grant.allowed_tools
            ):
                raise HTTPException(422, "Select available MCP tools")
            result[rid] = grant.model_dump(exclude_unset=True)
        if result[rid]["enabled"]:
            for dep in definition.get("dependencies", []):
                if (
                    not unchanged and not rows.get(dep, {}).get("enabled")
                ) or not (
                    grants.get(dep, {}).get("enabled")
                    or rows.get(dep, {}).get("global_enabled")
                ):
                    raise HTTPException(422, "Missing dependency: " + key)
    return result


def credential(db, rid, auth, uid):
    if auth == "none":
        return None
    return db.execute(
        "SELECT revision,cipher FROM hub_resource_credentials WHERE resource_id=? AND owner=?",
        (rid, "platform" if auth == "platform" else uid),
    ).fetchone()


def project(db, agent_id, *, vault=None, versions=False, missing=None):
    """Resolve current permissions before loading any package or secret."""
    result = {}
    rows = db.execute(
        """
    SELECT p.user_id,r.id,r.key,r.enabled,r.generation,r.definition,g.settings
    FROM hub_agent_policies p JOIN hub_resource_scope g USING(template_id)
    JOIN hub_resources r ON r.id=g.id
    WHERE p.agent_id=? AND p.enabled AND g.selected""",
        (agent_id,),
    )
    active = {}
    for row in rows:
        grant = json.loads(row["settings"])
        grant["enabled"] = True
        spec = json.loads(row["definition"])
        auth = spec.get("auth", "none")
        if row["key"].startswith("mcp/"):
            grant.setdefault("allowed_tools", spec["tools"])
        secret = (
            credential(db, row["id"], auth, row["user_id"])
            if row["enabled"]
            else None
        )
        if not row["enabled"] or (auth != "none" and not secret):
            if missing is not None:
                missing.append(row["key"])
            continue
        active[row["id"]] = (row, grant, spec, secret)
    while blocked := [
        rid
        for rid, (_, _, spec, _) in active.items()
        if set(spec.get("dependencies", [])) - active.keys()
    ]:
        for rid in blocked:
            if missing is not None:
                missing.append(active[rid][0]["key"])
            del active[rid]
    if missing is not None:
        return [row["key"] for row, *_ in active.values()]
    for rid, (row, grant, spec, secret) in active.items():
        key = row["key"]
        grant.pop("revision", None)
        version = digest(
            [
                rid,
                row["generation"],
                grant,
                secret["revision"] if secret else None,
            ],
        )
        if versions:
            result[key] = version
            continue
        kind, name = key.split("/", 1)
        if kind == "channel":
            grant = spec.get("config", {}) | grant
        else:
            grant["grant"] = version
        if vault and secret:
            grant["credential"] = json.loads(vault.unseal(secret["cipher"]))
        if kind in {"tool", "skill"}:
            grant["config"] = spec.get("config", {}) | grant.get("config", {})
        if kind in {"plugin", "skill"}:
            grant["archive"] = db.execute(
                "SELECT archive FROM hub_resources WHERE id=?",
                (rid,),
            ).fetchone()[0]
        if kind == "mcp":
            saved = db.execute(
                "SELECT card FROM hub_resources WHERE id=?",
                (rid,),
            ).fetchone()[0]
            card = (
                json.loads(saved)
                if saved
                else asdict(build_mcp_driver_card(name, spec["service"], ""))
            )
            card["config"]["tools"] = grant.pop("allowed_tools")
            grant["card"] = card
        result[key] = grant
    return result
