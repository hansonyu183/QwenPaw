# -*- coding: utf-8 -*-
"""Apply Hub assignments before the native workspace and plugins load."""

import tempfile
from pathlib import Path

from fastapi import HTTPException, Request

from ..agents.skill_system.registry import (
    reconcile_workspace_manifest,
)
from ..agents.skill_system.store import (
    copy_skill_dir,
    default_workspace_manifest,
    get_workspace_skill_manifest_path,
    mutate_json,
    get_workspace_skills_dir,
    install_staged_skill_dir,
    read_skill_manifest,
    safe_skill_dir,
    scan_skill_dir_or_raise,
    staged_skill_dir,
)
from ..agents.skill_system.workspace_service import SkillService
from ..config.config import ModelSlotConfig, BuiltinToolConfig
from .resource_grants import WorkspaceGrants, installed
from ..config.utils import get_plugins_dir
from ..drivers.storage import card_path, dump_card, list_card_paths, load_card
from ..hub.capabilities import (
    skill_source,
    unpack_plugin,
    resource_digest,
    package,
)
from ..hub.template_channels import (
    CHANNEL_FIELDS,
    import_wechat_token,
    read_token,
)
from ..plugins.architecture import PluginType
from ..plugins.discovery import discover_plugins
from ..plugins.settings import clear_plugin_intent, is_plugin_enabled
from ..providers.hub_managed import PROVIDER_ID, directory


async def require_unmanaged(request: Request):
    if hasattr(request.app.state, "managed_capabilities"):
        raise HTTPException(403, "Managed by ZAgent")


def definitions(items, kind):
    prefix = kind + "/"
    for key, item in items.items():
        if key.startswith(prefix):
            yield key.removeprefix(prefix), item


def apply_plugins(config, items):
    root = get_plugins_dir()
    root.mkdir(exist_ok=True, parents=True)
    for name, item in definitions(items, "plugin"):
        target = root / name
        with tempfile.TemporaryDirectory(dir=root) as staging:
            source = unpack_plugin(
                item["archive"],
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
        settings["enabled"] = item["enabled"]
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


def apply_services(workspace, items, grants):
    from ..drivers.contracts import DriverCard

    directory = workspace / "drivers"
    existing = {}
    for path in list_card_paths(directory, protocols=["mcp"]):
        old = load_card(path)
        if "mcp/" + old.name in items:
            existing[path] = old
        elif old.enabled:
            old.enabled = False
            dump_card(old, path)
    for name, item in definitions(items, "mcp"):
        path = card_path(directory, name, "mcp")
        card = DriverCard(**item["card"])
        card.enabled = item["enabled"]
        if (
            item.get("preserve_local")
            and not item.get("credential")
            and (old := existing.get(path))
        ):
            private = (
                "env"
                if card.endpoint.get("transport") == "stdio"
                else "headers"
            )
            if {k: v for k, v in old.endpoint.items() if k != private} == {
                k: v for k, v in card.endpoint.items() if k != private
            }:
                if private in old.endpoint:
                    card.endpoint[private] = old.endpoint[private]
                card.credentials = old.credentials
        dump_card(card, path)
        if grants and card.enabled:
            grants.services[name] = card


def apply_capabilities(app, config, profile, workspace, items):
    draft = getattr(app.state, "template_draft", False)
    if draft:
        apply_plugins(config, items)
    if not draft:
        profile.hub_plugins = [
            name
            for name, item in definitions(items, "plugin")
            if item["enabled"]
        ]
        select_model(profile, directory())
        app.state.managed_capabilities[profile.id] = set(items)
        apply_channels(profile, items, workspace)
    grants = None if draft else WorkspaceGrants(profile.id, items)
    apply_services(workspace, items, grants)
    for name, _ in definitions(items, "tool"):
        profile.tools.builtin_tools.setdefault(
            name,
            BuiltinToolConfig(name=name),
        )
    for name, tool in profile.tools.builtin_tools.items():
        item = items.get("tool/" + name, {})
        tool.enabled = item.get("enabled", False)
        tool.async_execution = item.get("async_execution", False)
        tool.config = item.get("config", {})
    apply_skills(workspace, items)
    if grants:
        installed[profile.id] = grants


def apply_channels(profile, items, workspace=None):
    from ..config.config import ChannelConfig

    channels = (profile.channels or ChannelConfig()).model_dump()
    if workspace is not None:
        import_wechat_token(channels, workspace, read_token)
        channels["wechat"]["bot_token_file"] = ""
    shared = dict(definitions(items, "channel"))
    for name in channels.keys() | shared.keys():
        channel = channels.setdefault(name, {})
        fields = shared.get(name, {})
        # The template gates an account. It cannot opt a user into a connection.
        intent = profile.hub_channel_intent.setdefault(
            name,
            name == "console" or channel.get("enabled", False),
        )
        for key in CHANNEL_FIELDS:
            channel.pop(key, None)
        channel.update(fields)
        channel["enabled"] = name == "console" or (
            intent and fields.get("enabled", False)
        )
    profile.channels = ChannelConfig.model_validate(channels)


def select_model(profile, models):
    default = models["default_model_id"]
    selected = profile.active_model
    if (
        not selected
        or selected.provider_id != PROVIDER_ID
        or not profile.hub_model_selected
        or selected.model not in {m["id"] for m in models["models"]}
    ):
        profile.active_model = (
            ModelSlotConfig(provider_id=PROVIDER_ID, model=default)
            if default
            else None
        )
        profile.hub_model_selected = False


def apply_skills(workspace, items):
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
        item = items.get("skill/" + name, {})
        desired = item.get("enabled", False)
        if desired != entry["enabled"]:
            change = service.enable_skill if desired else service.disable_skill
            if not change(name)["success"]:
                raise ValueError("Cannot apply Skill " + name)

    def metadata(manifest):
        for key, settings in definitions(items, "skill"):
            entry = manifest["skills"][key]
            for field in ("preload", "channels", "tags", "config"):
                if field in settings:
                    entry[field] = settings[field]

    mutate_json(
        get_workspace_skill_manifest_path(workspace),
        default_workspace_manifest(),
        metadata,
    )


def workspace_state(agent_id="default"):
    from ..config.config import load_agent_config
    from ..config.utils import load_config

    config = load_config()
    return (
        config,
        load_agent_config(agent_id),
        Path(config.agents.profiles[agent_id].workspace_dir),
    )


def read_assignments(state, agent_id):
    """Read back native workspace state, without returning private values."""
    from dataclasses import asdict

    config, profile, workspace = workspace_state(agent_id)
    skills = read_skill_manifest(workspace)["skills"]
    channels = profile.channels.model_dump() if profile.channels else {}
    result = {}
    for key in state.managed_capabilities[agent_id]:
        kind, name = key.split("/", 1)
        if kind == "tool":
            item = profile.tools.builtin_tools[name].model_dump()
        elif kind == "skill":
            path = safe_skill_dir(get_workspace_skills_dir(workspace), name)
            item = dict(skills[name], archive=package(path))
        elif kind == "mcp":
            card = load_card(card_path(workspace / "drivers", name, "mcp"))
            item = dict(card=asdict(card), enabled=card.enabled)
        elif kind == "plugin":
            item = dict(
                enabled=name in profile.hub_plugins
                and is_plugin_enabled(config.plugins.get(name)),
            )
        elif kind == "channel":
            result[key] = {
                k: v for k, v in channels[name].items() if k in CHANNEL_FIELDS
            }
            result[key]["account_enabled"] = profile.hub_channel_intent[name]
            continue
        else:
            raise ValueError("Unknown template resource")
        result[key] = resource_digest(kind, item)
    return result


def export_resources():
    """Only transport package bytes from the isolated installer."""
    config, _, workspace = workspace_state()
    root = get_workspace_skills_dir(workspace)
    items = {}
    for name in read_skill_manifest(workspace)["skills"]:
        path = safe_skill_dir(root, name)
        if path.is_dir():
            items["skill/" + name] = dict(archive=package(path))
    for manifest, path in discover_plugins([get_plugins_dir()]).plugins:
        if (
            manifest.plugin_type in {PluginType.CHANNEL, PluginType.TOOL}
            or manifest.id == "qwenpaw-mcp"
        ):
            items["plugin/" + manifest.id] = dict(
                archive=package(path),
                enabled=is_plugin_enabled(config.plugins.get(manifest.id)),
            )
    return items


async def refresh_template_settings(state, agent_id, previous, receipt):
    from ..config.config import update_agent_config_async
    from ..providers.hub_managed import runtime_directory
    from ..utils.io_utils import run_sync_io

    if not hasattr(state, "managed_capabilities"):
        raise HTTPException(404)
    async with state.template_lock:
        if state.template_receipts.get(agent_id) != previous:
            raise HTTPException(409, "Superseded delivery")
        items = await run_sync_io(runtime_directory, "capabilities")
        models = await run_sync_io(directory)

        def update(profile):
            select_model(profile, models)
            apply_channels(profile, items)

        saved = await update_agent_config_async(agent_id, update)
        targets = sorted(
            key.split("/", 1)[1]
            for key in state.managed_capabilities[agent_id] | items.keys()
            if key.startswith("channel/")
        )
        if targets:
            result = await state.multi_agent_manager.apply_agent_config_change(
                agent_id,
                target_channels=targets,
                agent_config=saved,
            )
            if result == "failed":
                raise HTTPException(503, "Channel reload failed")
        state.managed_capabilities[agent_id] = set(items)
        state.template_receipts[agent_id] = receipt
