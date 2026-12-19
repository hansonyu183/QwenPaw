# -*- coding: utf-8 -*-
"""Normalize legacy template bodies once under the governance write lock."""
import json
from pathlib import Path
import tempfile

from ..config.config import ChannelConfig, ToolsConfig
from ..plugins.optional_mcp import get_optional_mcp_plugin_dir
from .capabilities import package, skill_source, store_resources, unpack_plugin
from .resources import (
    MCP_PLUGIN,
    catalog,
    digest,
    insert,
    public_config,
    service_config,
)


def plugin_manifest(key, archive):
    with tempfile.TemporaryDirectory() as temp:
        root = unpack_plugin(archive, Path(temp) / "source")
        manifest = json.loads(
            (root / "plugin.json").read_text(encoding="utf-8"),
        )
    if key != "plugin/" + manifest["id"]:
        raise ValueError("Plugin identity mismatch: " + key)
    return manifest


def add_plugin(db, key, archive):
    manifest = plugin_manifest(key, archive)
    kind = "protocol" if key == MCP_PLUGIN else manifest.get("type", "tool")
    rid = insert(
        db,
        key,
        dict(plugin_type=kind, description=manifest.get("description", "")),
        archive,
    )
    if kind == "channel":
        channel = "channel/" + manifest["id"]
        existing = db.execute(
            "SELECT id FROM hub_resources WHERE key=?",
            (channel,),
        ).fetchone()
        if not existing:
            insert(db, channel, dict(dependencies=[rid]))
        else:
            db.execute(
                "UPDATE hub_resources SET definition=json_set(definition,'$.dependencies',json_array(?)) WHERE id=?",
                (rid, existing[0]),
            )
    if kind == "tool":
        for tool in manifest.get("meta", {}).get("tools", []):
            params = [
                f["name"]
                for f in tool.get("config_fields", [])
                if f["type"] != "password"
            ]
            insert(
                db,
                "tool/" + tool["name"],
                dict(
                    parameters=params,
                    dependencies=[rid],
                    description=tool.get("description", ""),
                ),
            )
    return rid


def migrate_resources(db):
    from ..agents.skill_system.registry import get_packaged_builtin_versions

    bodies = {
        tid: json.loads(data)
        for tid, data in db.execute(
            "SELECT template_id,resources FROM hub_template_resources",
        )
    }
    for name in ChannelConfig.model_fields:
        insert(db, "channel/" + name, {})
    for name, tool in ToolsConfig().builtin_tools.items():
        insert(
            db,
            "tool/" + name,
            dict(
                description=tool.description,
                parameters=["provider"] if name == "web_search" else [],
            ),
        )
    plugins = {}
    for items in bodies.values():
        for key, item in items.items():
            if key.startswith("plugin/"):
                if plugins.setdefault(key, item["archive"]) != item["archive"]:
                    raise ValueError("Conflicting plugin versions: " + key)
    if MCP_PLUGIN not in plugins:
        plugins[MCP_PLUGIN] = package(get_optional_mcp_plugin_dir())
    ids = {key: add_plugin(db, key, data) for key, data in plugins.items()}
    rows = catalog(db)
    ids.update({r["key"]: rid for rid, r in rows.items()})
    reused = {}
    browser = {}
    for tid, items in bodies.items():
        grants = {}
        for key, item in items.items():
            kind, name = key.split("/", 1)
            spec = {}
            archive = item.pop("archive", None)
            card = item.pop("card", None)
            config = item.get("config", {})
            if key == "tool/browser" and "experimental" in config:
                value = config.pop("experimental")
                for (uid,) in db.execute(
                    "SELECT user_id FROM hub_agents WHERE template_id=? UNION "
                    "SELECT user_id FROM hub_grants WHERE template_id=?",
                    (tid, tid),
                ):
                    if (
                        not isinstance(value, bool)
                        or browser.setdefault(uid, value) != value
                    ):
                        raise ValueError(
                            "Conflicting browser settings for " + uid,
                        )
            public_config(config)
            if kind == "plugin":
                rid = ids[key]
            elif kind in {"skill", "mcp"}:
                if kind == "skill":
                    spec["parameters"] = sorted(config)
                else:
                    endpoint = dict(card["endpoint"])
                    if (
                        card.get("credentials")
                        or endpoint.pop("headers", {})
                        or endpoint.pop("env", {})
                    ):
                        raise ValueError(
                            "Unresolved credential ownership: " + key,
                        )
                    tools = card["config"].get("tools")
                    if tools is None:
                        raise ValueError(
                            "Confirm existing MCP tool scope before upgrading: "
                            + key,
                        )
                    spec = dict(
                        service=service_config(endpoint),
                        tools=tools,
                        dependencies=[ids[MCP_PLUGIN]],
                    )
                    item["allowed_tools"] = tools
                    item["preserve_local"] = True
                fingerprint = digest([key, spec, archive, card])
                if fingerprint not in reused:
                    reused[fingerprint] = insert(db, key, spec, archive, card)
                rid = reused[fingerprint]
            else:
                if key not in ids:
                    ids[key] = insert(db, key, {})
                rid = ids[key]
                if kind == "tool":
                    item["preserve_local"] = True
                    if config:
                        params = (
                            set(
                                rows.get(rid, {})
                                .get("definition", {})
                                .get("parameters", []),
                            )
                            | config.keys()
                        )
                        db.execute(
                            "UPDATE hub_resources SET definition=json_set(definition,'$.parameters',json(?)) "
                            "WHERE id=?",
                            (json.dumps(sorted(params)), rid),
                        )
            grants[rid] = item
        for rid, item in grants.items():
            item["revision"] = db.execute(
                "SELECT revision FROM hub_resources WHERE id=?",
                (rid,),
            ).fetchone()[0]
        store_resources(db, tid, grants)
    db.executemany(
        "INSERT INTO hub_browser_settings VALUES(?,?)",
        browser.items(),
    )
    for name in get_packaged_builtin_versions():
        key = "skill/" + name
        if not db.execute(
            "SELECT 1 FROM hub_resources WHERE key=?",
            (key,),
        ).fetchone():
            with skill_source(name, {}) as path:
                insert(db, key, {}, package(path))
