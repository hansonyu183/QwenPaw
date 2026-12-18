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
from ..config.config import ModelSlotConfig
from ..config.utils import get_plugins_dir
from ..drivers.adapters.mcp_card_builder import build_mcp_driver_card
from ..drivers.storage import card_path, dump_card, list_card_paths, load_card
from ..hub.capabilities import skill_source, unpack_plugin
from ..plugins.architecture import PluginType
from ..plugins.discovery import discover_plugins
from ..plugins.settings import clear_plugin_intent, is_plugin_enabled
from ..providers.hub_managed import PROVIDER_ID, directory
from ..utils.io_utils import read_json, write_json_atomic


def require_optional(request, key):
    items = getattr(request.app.state, "managed_capabilities", None)
    if items is not None and items.get(key, {}).get("mode") != "allowed":
        raise HTTPException(403, "Managed by ZAgent")


def definitions(items, kind):
    prefix = kind + "/"
    for key, item in items.items():
        if key.startswith(prefix):
            yield key.removeprefix(prefix), item


def apply_plugins(config, items, enabled):
    root = get_plugins_dir()
    root.mkdir(exist_ok=True, parents=True)
    for name, item in definitions(items, "plugin"):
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
        settings["enabled"] = enabled(
            "plugin/" + name,
            is_plugin_enabled(settings),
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
        settings = config.plugins.setdefault(name, {})
        settings["enabled"] = enabled(
            "plugin/" + name,
            is_plugin_enabled(settings),
        )
    return blocked


def credential_field(service):
    return "env" if service["transport"] == "stdio" else "headers"


def apply_services(workspace, items, enabled):
    directory = workspace / "drivers"
    existing = {}
    for path in list_card_paths(directory, protocols=["mcp"]):
        old = load_card(path)
        if "mcp/" + old.name in items:
            existing[old.name] = old
        elif old.enabled != enabled("mcp/" + old.name, old.enabled):
            old.enabled = False
            dump_card(old, path)
    for name, item in definitions(items, "mcp"):
        service = item["service"]
        path = card_path(directory, name, "mcp")
        card = build_mcp_driver_card(name, service, "")
        old = existing.get(name)
        card.enabled = enabled("mcp/" + name, old.enabled if old else True)
        if old:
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
    # Keep preferences separate while policy overrides the native toggles.
    path = workspace / ".hub-preferences.json"
    preferences = read_json(path) if path.exists() else {}
    suspended = preferences.setdefault("suspended", {})

    def enabled(key, current):
        mode = items.get(key, {}).get("mode")
        if mode == "allowed":
            return suspended.pop(key, current)
        suspended.setdefault(key, current)
        return mode == "required"

    models = directory()
    default = models["default_model_id"]
    selected = profile.active_model
    if (
        not selected
        or selected.provider_id != PROVIDER_ID
        or selected.model == preferences.get("default_model_id")
        or selected.model not in {m["id"] for m in models["models"]}
    ):
        profile.active_model = (
            ModelSlotConfig(provider_id=PROVIDER_ID, model=default)
            if default
            else None
        )
    preferences["default_model_id"] = default
    modes = {}
    for key, item in items.items():
        fields = {"mode": item["mode"]}
        if service := item.get("service"):
            fields["credentials"] = service["credentials"]
            fields["field"] = credential_field(service)
        modes[key] = fields
    app.state.managed_capabilities = modes
    app.state.blocked_plugins = apply_plugins(config, items, enabled)
    apply_services(workspace, items, enabled)
    for name, tool in profile.tools.builtin_tools.items():
        item = items.get("tool/" + name)
        if item and item.get("parameters"):
            tool.config["managed_parameters"] = item["parameters"]
        else:
            tool.config.pop("managed_parameters", None)
        tool.enabled = enabled("tool/" + name, tool.enabled)
    apply_skills(workspace, items, enabled)
    write_json_atomic(path, preferences)


def apply_skills(workspace, items, enabled):
    previous = read_skill_manifest(workspace)["skills"]
    root = get_workspace_skills_dir(workspace)
    for name, item in definitions(items, "skill"):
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
        desired = enabled(
            "skill/" + name,
            entry["enabled"] if name in previous else True,
        )
        if desired != entry["enabled"]:
            change = service.enable_skill if desired else service.disable_skill
            if not change(name)["success"]:
                raise ValueError("Cannot apply Skill " + name)
