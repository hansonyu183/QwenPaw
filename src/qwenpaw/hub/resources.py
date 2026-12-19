# -*- coding: utf-8 -*-
"""Shared definitions, role grants and per-Agent materialization."""
import json
import re
from dataclasses import asdict
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field
from typing import Literal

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
        "INSERT INTO hub_resources(id,key,definition,archive,card,revision,enabled) VALUES(?,?,?,?,?,?,1)",
        (
            rid,
            key,
            json.dumps(definition),
            archive,
            json.dumps(card) if card else None,
            uuid4().hex,
        ),
    )
    return rid


def catalog(db):
    return {
        r["id"]: dict(
            r,
            definition=json.loads(r["definition"]),
            enabled=bool(r["enabled"]),
        )
        for r in db.execute(
            "SELECT id,key,definition,enabled,revision FROM hub_resources ORDER BY key,id",
        )
    }


def validate_grants(rows, grants):
    if any(
        rows.get(rid, {}).get("key", "").startswith("plugin/")
        for rid in grants
    ):
        raise HTTPException(
            422,
            "Select the channel, tool or service provided by the plugin",
        )
    grants = dict(grants)
    for rid, raw in list(grants.items()):
        if raw.get("enabled"):
            for dep in (
                rows.get(rid, {}).get("definition", {}).get("dependencies", [])
            ):
                if dep in rows and rows[dep]["key"].startswith("plugin/"):
                    grants.setdefault(
                        dep,
                        dict(enabled=True, revision=rows[dep]["revision"]),
                    )
    keys = set()
    result = {}
    for rid, raw in grants.items():
        row = rows.get(rid)
        if not row or raw.get("revision") != row["revision"]:
            raise HTTPException(409, "Resource changed. Reload before saving.")
        key = row["key"]
        if key in keys or not row["enabled"]:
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
            if grant.config.keys() - set(definition.get("parameters", [])):
                raise HTTPException(422, "Undeclared role parameter: " + key)
            public_config(grant.config)
            if (
                key == "tool/web_search"
                and "provider" in grant.config
                and (
                    grant.config["provider"]
                    not in {"firecrawl", "tavily", "anysearch"}
                    or (
                        definition.get("auth", "none") != "none"
                        and grant.config["provider"]
                        != definition.get("config", {}).get(
                            "provider",
                            "anysearch",
                        )
                    )
                )
            ):
                raise HTTPException(
                    422,
                    "Invalid search provider for this credential",
                )
            defaults = definition.get("config", {})
            if any(
                type(defaults[k]) is not type(v)
                for k, v in grant.config.items()
                if k in defaults
            ):
                raise HTTPException(422, "Role parameter type mismatch")
            if set(grant.allowed_tools) - set(definition.get("tools", [])) or (
                kind == "mcp" and grant.enabled and not grant.allowed_tools
            ):
                raise HTTPException(422, "Select available MCP tools")
            result[rid] = grant.model_dump(exclude_unset=True)
        if result[rid]["enabled"]:
            for dep in definition.get("dependencies", []):
                if not rows.get(dep, {}).get("enabled") or not grants.get(
                    dep,
                    {},
                ).get("enabled"):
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
    SELECT p.user_id,r.id,r.key,r.enabled,r.revision,r.definition,g.value
    FROM hub_agent_policies p JOIN hub_template_resources t USING(template_id)
    JOIN json_each(t.resources) g JOIN hub_resources r ON r.id=g.key
    WHERE p.agent_id=? AND p.enabled""",
        (agent_id,),
    )
    active = {}
    for row in rows:
        grant = json.loads(row["value"])
        spec = json.loads(row["definition"])
        auth = spec.get("auth", "none")
        secret = credential(db, row["id"], auth, row["user_id"])
        if not grant["enabled"]:
            if not versions and row["key"].startswith("tool/"):
                grant.pop("revision")
                result[row["key"]] = grant
            continue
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
    for rid, (row, grant, spec, secret) in active.items():
        key = row["key"]
        version = digest(
            [
                rid,
                row["revision"],
                grant,
                secret["revision"] if secret else None,
            ],
        )
        if versions:
            result[key] = version
            continue
        grant.pop("revision")
        kind, name = key.split("/", 1)
        if kind != "channel":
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
