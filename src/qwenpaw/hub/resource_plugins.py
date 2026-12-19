# -*- coding: utf-8 -*-
"""Resolve native plugin packages and register their platform resources."""
from pathlib import Path
import tempfile

from ..plugins.channel_adapter import describe_channel
from ..plugins.discovery import read_manifest
from .capabilities import unpack_plugin
from .resources import MCP_PLUGIN, insert


def plugin_manifest(key, archive):
    with tempfile.TemporaryDirectory() as temp:
        root = unpack_plugin(archive, Path(temp) / "source")
        manifest = read_manifest(root / "plugin.json")
        channel = (
            describe_channel(
                root,
                manifest,
                include_revision=False,
            ).descriptor.channel_key
            if manifest.plugin_type.value == "channel"
            else None
        )
    if key != "plugin/" + manifest.id:
        raise ValueError("Plugin identity mismatch: " + key)
    kind = "protocol" if key == MCP_PLUGIN else manifest.plugin_type.value
    return manifest, kind, channel


def tool_definitions(manifest, rid):
    return {
        "tool/"
        + tool["name"]: dict(
            parameters=[
                f["name"]
                for f in tool.get("config_fields", [])
                if f["type"] != "password"
            ],
            dependencies=[rid],
            description=tool.get("description", ""),
        )
        for tool in manifest.meta.get("tools", [])
    }


def add_plugin(db, key, archive):
    manifest, kind, channel = plugin_manifest(key, archive)
    rid = insert(
        db,
        key,
        dict(plugin_type=kind, description=manifest.description),
        archive,
    )
    if channel:
        if db.execute(
            "SELECT 1 FROM hub_resources WHERE key=?",
            ("channel/" + channel,),
        ).fetchone():
            raise ValueError("Conflicting channel provider: " + channel)
        insert(db, "channel/" + channel, dict(dependencies=[rid]))
    if kind == "tool":
        for tool, spec in tool_definitions(manifest, rid).items():
            if db.execute(
                "SELECT 1 FROM hub_resources WHERE key=?",
                (tool,),
            ).fetchone():
                raise ValueError("Conflicting tool provider: " + tool)
            insert(db, tool, spec)
    return rid
