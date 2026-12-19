# -*- coding: utf-8 -*-
"""Convert the catalog and personal switches once, under the Hub writer lock."""
import json
from pathlib import Path
from uuid import uuid4


import yaml

from .template_channels import (
    CHANNEL_FIELDS,
    shared_channel,
    import_wechat_token,
)
from .agent_channels import configured_names
from ..app.channels.conflict import get_channel_bot_identity
from .capabilities import store_resources, skill_source, package


class NativeState:
    def __init__(self, root, baseline, backup=None):
        self.root = Path(root).resolve() if root else None
        self.baseline = baseline
        self.backup = backup
        self.agent = self.read("workspaces/default/agent.json")
        self.tools = self.agent.get("tools", {}).get("builtin_tools", {})
        self.skills = self.read("workspaces/default/skill.json").get(
            "skills",
            {},
        )
        self.config = self.read("config.json")

    def read(self, relative, *, text=False):
        if not self.root:
            return {}
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Invalid workspace path")
        if path not in self.baseline:
            data = path.read_bytes() if path.exists() else None
            self.baseline[path] = data
            if data is not None:
                target = self.backup / path.relative_to(self.root)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                if target.read_bytes() != data:
                    raise ValueError("Invalid workspace backup")
        data = self.baseline[path]
        if data is None:
            return {}
        if text:
            return data.decode()
        return (
            json.loads(data)
            if path.suffix == ".json"
            else yaml.safe_load(data)
        )

    def settings(self, kind, name):
        if kind == "tool":
            return self.tools.get(name, {})
        if kind == "skill":
            return self.skills.get(name, {})
        if kind == "plugin":
            return self.config.get("plugins", {}).get(name, {})
        if kind == "mcp":
            from ..drivers.storage import card_path

            return self.read(
                card_path(Path("workspaces/default/drivers"), name, "mcp"),
            )
        return {}


def migrate_templates(db, backup, *, catalog):
    from .model_service.catalog import assigned_model

    definitions = (
        dict(
            db.execute("SELECT key,definition FROM hub_capabilities"),
        )
        if catalog
        else {}
    )
    exceptions = (
        dict(db.execute("SELECT user_id,delta FROM hub_member_exceptions"))
        if catalog
        else {}
    )
    identities = set()
    files = backup.with_suffix(".files")
    files.mkdir(mode=0o700)
    baseline = {}
    models = None
    archives = {}

    def resources(modes, state):
        result = {}
        for key, mode in modes.items():
            if mode == "forbidden":
                continue
            if key not in definitions:
                raise ValueError("Missing resource " + key)
            item = json.loads(definitions[key])
            kind, name = key.split("/", 1)
            settings = state.settings(kind, name)
            if kind == "tool":
                config = {}
                if item.get("parameters"):
                    config["managed_parameters"] = item["parameters"]
                if name == "web_search":
                    provider = settings.get("config", {}).get("provider")
                    if provider in ("tavily", "firecrawl", "anysearch"):
                        config["provider"] = provider
                if name == "browser":
                    experimental = state.config.get("browser", {}).get(
                        "experimental",
                    )
                    if isinstance(experimental, bool):
                        config["experimental"] = experimental
                item = {
                    "config": config,
                    "async_execution": settings.get("async_execution") is True,
                }
            if kind == "skill":
                if key not in archives:
                    with skill_source(name, item) as source:
                        archives[key] = package(source)
                item = {"archive": archives[key]}
                for field in ("channels", "tags", "preload"):
                    if field in settings:
                        item[field] = settings[field]
            if kind == "mcp":
                from dataclasses import asdict
                from ..drivers.adapters.mcp_card_builder import (
                    build_mcp_driver_card,
                )

                item = {
                    "card": asdict(
                        build_mcp_driver_card(
                            name,
                            item["service"],
                            "",
                        ),
                    ),
                }
            item["enabled"] = mode == "required" or (
                mode == "allowed" and settings.get("enabled") is True
            )
            result[key] = item
        return result

    templates = db.execute(
        "SELECT t.*,p.policy,r.resources FROM hub_templates t "
        "LEFT JOIN hub_template_policies p ON p.template_id=t.id "
        "LEFT JOIN hub_template_resources r ON r.template_id=t.id",
    ).fetchall()
    for template in templates:
        tid = template["id"]
        policy = json.loads(template["policy"] or "{}")
        modes = policy.pop("capabilities", {})
        base = (
            resources(modes, NativeState(None, baseline))
            if catalog
            else json.loads(template["resources"] or "{}")
        )
        # Older templates could carry account access controls. Keep their
        # effective values in agent.json and retire them from publication.
        changed = False
        for key, fields in base.items():
            if key.startswith("channel/") and fields.keys() - CHANNEL_FIELDS:
                base[key] = shared_channel(
                    {k: v for k, v in fields.items() if k in CHANNEL_FIELDS},
                )
                changed = True
        if (catalog and base) or changed:
            store_resources(db, tid, base)
        if catalog:
            db.execute(
                "UPDATE hub_template_policies SET policy=? WHERE template_id=?",
                (json.dumps(policy), tid),
            )
        grants = db.execute(
            """
          WITH members AS (
              SELECT user_id,template_id FROM hub_grants
              UNION SELECT user_id,template_id FROM hub_agents
          )
          SELECT m.user_id,g.user_id AS granted,b.user_id AS primary_user,
                 a.agent_id AS runtime_id,r.owner_user_id,json_extract(r.storage_json,'$.working_dir') AS root
          FROM members m LEFT JOIN hub_bindings b USING(user_id,template_id)
          LEFT JOIN hub_grants g USING(user_id,template_id)
          LEFT JOIN hub_agents a USING(user_id,template_id)
          LEFT JOIN runtimes r ON r.runtime_id=a.agent_id WHERE m.template_id=?
        """,
            (tid,),
        ).fetchall()
        variants = {}
        for row in grants:
            uid = row["user_id"]
            delta = json.loads(exceptions.get(row["primary_user"]) or "{}")
            if row["root"] and row["owner_user_id"] != uid:
                raise ValueError("Channel account ownership mismatch")
            state = NativeState(
                row["root"],
                baseline,
                files / row["runtime_id"] if row["root"] else None,
            )
            items = (
                resources({**modes, **delta.get("capabilities", {})}, state)
                if catalog
                else base.copy()
            )
            channels = state.agent.get("channels") or {}
            if "weixin" in channels:
                channels.setdefault("wechat", channels.pop("weixin"))
            if state.root:
                import_wechat_token(
                    channels,
                    state.root / "workspaces/default",
                    lambda path: state.read(path, text=True),
                )
            for name in configured_names(channels):
                data = channels[name]
                identity = get_channel_bot_identity(name, data)
                if identity:
                    if (name, identity) in identities:
                        raise ValueError("Duplicate channel account")
                    identities.add((name, identity))
                key = "channel/" + name
                if key not in base and name not in state.agent.get(
                    "hub_channel_intent",
                    {},
                ):
                    items[key] = shared_channel(
                        {k: v for k, v in data.items() if k in CHANNEL_FIELDS},
                    ) | {"enabled": True}
            if not catalog and items == base and not changed:
                continue
            effective = policy.copy()
            if delta.get("models"):
                ids = []
                if models is None:
                    models = {
                        mid: json.loads(data)
                        for mid, data in db.execute(
                            "SELECT id,value_json FROM hub_managed_models",
                        )
                    }
                for mid, model in models.items():
                    if delta["models"].get(
                        mid,
                        assigned_model({**model, "id": mid}, uid, policy),
                    ):
                        ids.append(mid)
                effective["model_ids"] = ids
                if effective.get("default_model_id") not in ids:
                    effective.pop("default_model_id", None)
            if items != base or effective != policy:
                signature = uid, json.dumps([items, effective], sort_keys=True)
                if signature not in variants:
                    key = uuid4().hex
                    variants[signature] = key
                    db.execute(
                        "INSERT INTO hub_templates VALUES (?,?,?,?,?,0)",
                        (
                            key,
                            template["name"][:110] + " · " + key[:12],
                            template["description"],
                            template["language"],
                            template["prompt"],
                        ),
                    )
                    db.execute(
                        "INSERT INTO hub_template_policies VALUES (?,?)",
                        (key, json.dumps(effective)),
                    )
                    store_resources(db, key, items)
                    if row["granted"]:
                        db.execute(
                            "INSERT INTO hub_grants VALUES (?,?)",
                            (uid, key),
                        )
                if row["runtime_id"]:
                    db.execute(
                        "UPDATE hub_agents SET template_id=? WHERE agent_id=?",
                        (variants[signature], row["runtime_id"]),
                    )
            if row["runtime_id"]:
                db.execute(
                    "INSERT OR REPLACE INTO hub_agent_sync VALUES(?,?,'pending',NULL)",
                    (row["runtime_id"], uuid4().hex),
                )
        for (uid, _), key in variants.items():
            if not db.execute(
                "SELECT 1 FROM hub_agents WHERE user_id=? AND template_id=?",
                (uid, tid),
            ).fetchone():
                db.execute(
                    "UPDATE hub_bindings SET template_id=? WHERE user_id=? AND template_id=?",
                    (key, uid, tid),
                )
                db.execute(
                    "DELETE FROM hub_grants WHERE user_id=? AND template_id=?",
                    (uid, tid),
                )
    for path, data in baseline.items():
        if (path.read_bytes() if path.exists() else None) != data:
            raise ValueError("Native configuration changed during migration")
    if catalog:
        db.execute("DROP TABLE hub_member_exceptions")
        db.execute("DROP TABLE hub_capabilities")
