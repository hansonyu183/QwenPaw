# -*- coding: utf-8 -*-
"""Normalize legacy template bodies once under the governance write lock."""
import json

from ..config.config import ChannelConfig, ToolsConfig
from ..plugins.official_channel_catalog import official_channel_owners
from ..plugins.official_channels import bundled_channel_source
from ..plugins.optional_mcp import get_optional_mcp_plugin_dir
from .capabilities import package, skill_source, store_resources
from .resource_plugins import add_plugin
from .resources import (
    MCP_PLUGIN,
    catalog,
    digest,
    insert,
    public_config,
    service_config,
    with_plugin_grants,
)


def migrate_resources(db):
    from ..agents.skill_system.registry import get_packaged_builtin_versions

    bodies = {
        tid: json.loads(data)
        for tid, data in db.execute(
            "SELECT template_id,resources FROM hub_template_resources",
        )
    }
    owners = official_channel_owners()
    for name in ChannelConfig.model_fields.keys() - owners.keys():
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
    for items in bodies.values():
        for key in items:
            if (
                key.startswith("channel/")
                and (pid := owners.get(key.split("/", 1)[1]))
                and "plugin/" + pid not in plugins
            ):
                with bundled_channel_source(pid) as root:
                    plugins["plugin/" + pid] = package(root)
    for key, data in plugins.items():
        add_plugin(db, key, data)
    rows = catalog(db)
    ids = {r["key"]: rid for rid, r in rows.items()}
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
                        definition = rows.setdefault(rid, {"definition": {}})[
                            "definition"
                        ]
                        params = sorted(
                            set(definition.get("parameters", []))
                            | config.keys(),
                        )
                        definition["parameters"] = params
                        db.execute(
                            "UPDATE hub_resources SET definition=json_set(definition,'$.parameters',json(?)) "
                            "WHERE id=?",
                            (json.dumps(params), rid),
                        )
            grants[rid] = item
        bodies[tid] = grants

    if bodies:
        rows = catalog(db)
        for tid, grants in bodies.items():
            for rid, item in grants.items():
                item["revision"] = rows[rid]["revision"]
            store_resources(db, tid, with_plugin_grants(rows, grants))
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
