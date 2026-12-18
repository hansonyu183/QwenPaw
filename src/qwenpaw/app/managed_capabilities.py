# -*- coding: utf-8 -*-
"""Apply Hub assignments before the native workspace and plugins load."""

import tempfile
from pathlib import Path

from fastapi import HTTPException

from ..agents.skill_system.registry import (
    reconcile_workspace_manifest,
)
from ..agents.skill_system.store import (
    copy_skill_dir,
    get_workspace_skills_dir,
    install_staged_skill_dir,
    read_skill_manifest,
    safe_skill_dir,
    scan_skill_dir_or_raise,
    staged_skill_dir,
)
from ..agents.skill_system.workspace_service import SkillService
from ..config.utils import get_plugins_dir
from ..drivers.adapters.mcp_card_builder import build_mcp_driver_card
from ..drivers.storage import card_path, dump_card, list_card_paths, load_card
from ..hub.capabilities import skill_source, unpack_plugin
from ..plugins.architecture import PluginType
from ..plugins.discovery import discover_plugins
from ..plugins.settings import clear_plugin_intent


def require_optional(request, key):
    items = getattr(request.app.state, "managed_capabilities", None)
    if items is not None and items.get(key, {}).get("mode") != "allowed":
        raise HTTPException(403, "Managed by ZAgent")


def apply_plugins(config, items):
    root = get_plugins_dir()
    root.mkdir(exist_ok=True, parents=True)
    for key, item in items.items():
        kind, name = key.split("/")
        if kind != "plugin":
            continue
        target = root / name
        with tempfile.TemporaryDirectory(dir=root) as staging:
            source = unpack_plugin(
                item.pop("archive"),
                Path(staging) / "source",
            )
            old = Path(staging) / "previous"
            if target.exists():
                target.rename(old)
            try:
                source.rename(target)
            except OSError:
                if old.exists():
                    old.rename(target)
                raise
        clear_plugin_intent(name, plugins_dir=root)
        settings = config.plugins.setdefault(name, {})
        settings["enabled"] = item["mode"] == "required" or settings.get(
            "enabled",
            True,
        )

    blocked = {
        manifest.id
        for manifest, _ in discover_plugins(
            [root],
            include_uninstalled=True,
        ).plugins
        if manifest.plugin_type != PluginType.CHANNEL
        and "plugin/" + manifest.id not in items
    }
    for name in blocked:
        config.plugins.setdefault(name, {})["enabled"] = False
    return blocked


def credential_field(service):
    return "env" if service["transport"] == "stdio" else "headers"


def apply_services(workspace, items):
    directory = workspace / "drivers"
    existing = {}
    for path in list_card_paths(directory, protocols=["mcp"]):
        old = load_card(path)
        if "mcp/" + old.name in items:
            existing[old.name] = old
        elif old.enabled:
            old.enabled = False
            dump_card(old, path)
    for key, item in items.items():
        kind, name = key.split("/")
        if kind != "mcp":
            continue
        service = item["service"]
        path = card_path(directory, name, "mcp")
        card = build_mcp_driver_card(name, service, "")
        if old := existing.get(name):
            card.enabled = item["mode"] == "required" or old.enabled
            section = credential_field(service)
            if all(
                old.endpoint.get(k) == v
                for k, v in card.endpoint.items()
                if k != section
            ):
                card.endpoint[section] = {
                    k: v
                    for k, v in old.endpoint.get(section, {}).items()
                    if k in service["credentials"]
                }
                card.credentials = old.credentials
        dump_card(card, path)


def apply_capabilities(app, config, profile, workspace, items):
    modes = {}
    for key, item in items.items():
        fields = {"mode": item["mode"]}
        if service := item.get("service"):
            fields["credentials"] = service["credentials"]
            fields["field"] = credential_field(service)
        modes[key] = fields
    app.state.managed_capabilities = modes
    app.state.blocked_plugins = apply_plugins(config, items)
    apply_services(workspace, items)
    for name, tool in profile.tools.builtin_tools.items():
        item = items.get("tool/" + name)
        if item and item.get("parameters"):
            tool.config["managed_parameters"] = item["parameters"]
        else:
            tool.config.pop("managed_parameters", None)
        tool.enabled = bool(
            item and (item["mode"] == "required" or tool.enabled),
        )
    apply_skills(workspace, items)


def apply_skills(workspace, items):
    previous = read_skill_manifest(workspace)["skills"]
    root = get_workspace_skills_dir(workspace)
    for key, item in items.items():
        kind, name = key.split("/")
        if kind != "skill":
            continue
        target = safe_skill_dir(root, name)
        with skill_source(name, item) as source, staged_skill_dir(
            name,
        ) as stage:
            copy_skill_dir(source, stage)
            scan_skill_dir_or_raise(stage, name)
            install_staged_skill_dir(stage, target)
    entries = reconcile_workspace_manifest(workspace)["skills"]
    service = SkillService(workspace)
    for name, entry in entries.items():
        item = items.get("skill/" + name)
        enabled = bool(
            item
            and (
                item["mode"] == "required"
                or name not in previous
                or entry["enabled"]
            ),
        )
        if enabled != entry["enabled"]:
            change = service.enable_skill if enabled else service.disable_skill
            if not change(name)["success"]:
                raise ValueError("Cannot apply Skill " + name)
