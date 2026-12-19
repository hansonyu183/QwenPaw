# -*- coding: utf-8 -*-
"""Convert the catalog and personal switches once, under the Hub writer lock."""
import json
from pathlib import Path
from uuid import uuid4


import yaml

from .capabilities import store_resources, skill_source, package


class NativeState:
    def __init__(self, root, baseline, backup=None):
        self.root = Path(root).resolve() if root else None
        self.baseline = baseline
        self.backup = backup
        self.tools = (
            self.read("workspaces/default/agent.json")
            .get("tools", {})
            .get("builtin_tools", {})
        )
        self.skills = self.read("workspaces/default/skill.json").get(
            "skills",
            {},
        )
        self.config = self.read("config.json")

    def read(self, relative):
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


def migrate_templates(db, backup):
    from .model_service.catalog import assigned_model

    definitions = dict(
        db.execute("SELECT key,definition FROM hub_capabilities"),
    )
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
        "SELECT t.*,p.policy FROM hub_templates t LEFT JOIN hub_template_policies p ON p.template_id=t.id",
    ).fetchall()
    for template in templates:
        tid = template["id"]
        policy = json.loads(template["policy"] or "{}")
        modes = policy.pop("capabilities", {})
        base = resources(modes, NativeState(None, baseline))
        if base:
            store_resources(db, tid, base)
        db.execute(
            "UPDATE hub_template_policies SET policy=? WHERE template_id=?",
            (json.dumps(policy), tid),
        )
        grants = db.execute(
            """
          SELECT g.user_id,e.delta,a.runtime_id,json_extract(r.storage_json,'$.working_dir') AS root
          FROM hub_grants g LEFT JOIN hub_bindings b USING(user_id,template_id)
          LEFT JOIN hub_member_exceptions e ON e.user_id=b.user_id
          LEFT JOIN hub_agents a ON a.user_id=g.user_id AND a.template_id=g.template_id
          LEFT JOIN runtimes r ON r.runtime_id=a.runtime_id WHERE g.template_id=?
        """,
            (tid,),
        ).fetchall()
        variants = {}
        for row in grants:
            uid = row["user_id"]
            delta = json.loads(row["delta"] or "{}")
            items = resources(
                {**modes, **delta.get("capabilities", {})},
                NativeState(
                    row["root"],
                    baseline,
                    files / row["runtime_id"] if row["root"] else None,
                ),
            )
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
                    db.execute(
                        "INSERT INTO hub_grants VALUES (?,?)",
                        (uid, key),
                    )
                if row["runtime_id"]:
                    db.execute(
                        "UPDATE hub_agents SET template_id=? WHERE runtime_id=?",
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
    db.execute("DROP TABLE hub_member_exceptions")
    db.execute("DROP TABLE hub_capabilities")
