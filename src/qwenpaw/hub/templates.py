# -*- coding: utf-8 -*-
"""Hub administration of current personal agent templates."""

import json
import sqlite3
from hashlib import sha256
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, StringConstraints, field_validator, model_validator

from ..constant import SUPPORTED_AGENT_LANGUAGES

from .database import utc_now
from .resources import catalog as inventory, validate_grants
from .capabilities import store_resources
from .model_service.api_models import StrictBody


class Policy(StrictBody):
    model_ids: list[str] | None = None
    default_model_id: str | None = None
    token_limit: int | None = Field(default=None, ge=0, le=2**63 - 1)


def validate(db, policy):
    ids = set(policy.model_ids or [])
    if (
        policy.default_model_id is not None
        and policy.default_model_id not in ids
    ):
        raise HTTPException(422, "Default model must be assigned")
    if ids and ids.difference(
        row[0]
        for row in db.execute(
            "SELECT m.id FROM hub_managed_models m JOIN hub_model_connections c ON c.id=m.connection_id "
            "WHERE json_extract(m.value_json,'$.enabled') AND json_extract(c.value_json,'$.enabled')",
        )
    ):
        raise HTTPException(422, "Unknown or disabled model")


class Template(StrictBody):
    baseline: str | None = None
    source: str | None = None
    grants: dict[str, dict] | None = None
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
    ]
    description: str = Field(default="", max_length=1024)
    language: str
    prompt: str = Field(min_length=1, max_length=16000)
    is_default: bool = False
    policy: Policy = Field(default_factory=Policy)

    @model_validator(mode="before")
    @classmethod
    def omit_read_only_fields(cls, data):
        """Allow round-tripping GET rows, reject unknown write fields."""
        if not isinstance(data, dict):
            return data
        readonly = {"id", "restarts", "agent_count", "user_ids", "sync"}
        return {k: v for k, v in data.items() if k not in readonly}

    @field_validator("language")
    @classmethod
    def supported(cls, value: str) -> str:
        if value not in SUPPORTED_AGENT_LANGUAGES:
            raise ValueError("Unsupported agent language")
        return value


def baseline(row):
    return sha256(
        json.dumps(
            [
                row[k]
                for k in (
                    "name",
                    "description",
                    "language",
                    "prompt",
                    "is_default",
                    "policy",
                    "digest",
                )
            ],
        ).encode(),
    ).hexdigest()


SOURCE = (
    "FROM hub_templates t LEFT JOIN hub_template_policies p ON p.template_id=t.id "
    "LEFT JOIN hub_template_resources r ON r.template_id=t.id "
)


def read_template(db, key, *, with_resources=False):
    fields = "t.*,policy,digest" + (",resources" if with_resources else "")
    row = db.execute(
        "SELECT " + fields + " " + SOURCE + "WHERE t.id=?",
        (key,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Unknown template")
    return row


def public_grants(data, rows):
    return {
        rid: {k: v for k, v in grant.items() if k != "preserve_local"}
        for rid, grant in json.loads(data or "{}").items()
        if not rows[rid]["key"].startswith("plugin/")
    }


def template_router(catalog, drafts, sync, require_admin):
    store = catalog.store
    router = APIRouter(
        prefix="/api/hub/admin/templates",
        dependencies=[Depends(require_admin)],
    )

    drafts.register(router, require_admin, store)

    @router.get("")
    def templates():
        with store.connect() as db:
            db.execute("BEGIN")
            rows = inventory(db)
            return [
                {
                    **{
                        k: v
                        for k, v in dict(row).items()
                        if k not in {"digest", "resources"}
                    },
                    "baseline": baseline(row),
                    "grants": public_grants(row["resources"], rows),
                    "restarts": json.loads(row["restarts"]),
                    "policy": json.loads(row["policy"] or "{}"),
                    "is_default": bool(row["is_default"]),
                    "user_ids": json.loads(row["user_ids"]),
                    "sync": json.loads(row["sync"]),
                }
                for row in db.execute(
                    "SELECT t.*,p.policy,r.digest,r.resources,"
                    "(SELECT json_group_array(DISTINCT u.runtime_id) FROM hub_agent_policies a "
                    "JOIN hub_user_runtimes u USING(user_id) JOIN runtimes x USING(runtime_id) "
                    "WHERE a.template_id=t.id AND a.enabled AND x.observed_state='running') AS restarts,"
                    "(SELECT count(*) FROM hub_agents WHERE template_id=t.id) AS agent_count, "
                    "(SELECT json_group_array(user_id) FROM hub_grants WHERE template_id=t.id) AS user_ids, "
                    "(SELECT json_group_object(agent_id,status) FROM hub_agents "
                    "JOIN hub_agent_sync USING(agent_id) WHERE template_id=t.id) AS sync "
                    + SOURCE
                    + "ORDER BY name",
                )
            ]

    @router.post("", status_code=201)
    def create(body: Template, actor=Depends(require_admin)):
        return save(actor, body, uuid4().hex, create_new=True)

    @router.put("/{template_id}")
    def update(template_id: str, body: Template, actor=Depends(require_admin)):
        return save(actor, body, template_id, create_new=False)

    def save(actor, body, key, *, create_new):
        receipts, refresh = publish(actor, body, key, create_new)
        sync.deliver(actor, receipts, refresh=refresh)
        return {"id": key}

    def publish(actor, body, key, create_new):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = None
            copied = {}
            resources = body.grants
            rows = (
                inventory(db) if resources is not None or body.source else {}
            )
            if body.source:
                if not create_new or body.is_default:
                    raise HTTPException(422, "A copy cannot be the default")
                source = read_template(db, body.source, with_resources=True)
                if body.baseline != baseline(source):
                    raise HTTPException(409, "Source template changed")
                copied = public_grants(source["resources"], rows)
                if resources is None:
                    resources = copied
            if not create_new:
                old = read_template(
                    db,
                    key,
                    with_resources=resources is not None,
                )
                if body.baseline != baseline(old):
                    raise HTTPException(
                        409,
                        "Template changed. Reopen to edit.",
                    )
            validate(db, body.policy)
            policy = body.policy.model_dump(exclude_defaults=True)
            values = body.model_dump(
                exclude={"policy", "baseline", "source", "grants"},
            )
            fields = [k for k, v in values.items() if not old or old[k] != v]
            previous = json.loads(old["policy"] or "{}") if old else {}
            if previous != policy:
                fields.append("policy")
            if body.is_default and (not old or not old["is_default"]):
                db.execute(
                    "UPDATE hub_templates SET is_default=0 WHERE is_default=1",
                )
            elif not body.is_default and old and old["is_default"]:
                raise HTTPException(409, "Choose another default first")
            try:
                db.execute(
                    "INSERT INTO hub_templates VALUES (:id,:name,:description,:language,:prompt,:is_default) "
                    "ON CONFLICT(id) DO UPDATE SET name=:name,description=:description,"
                    "language=:language,prompt=:prompt,is_default=:is_default",
                    dict(id=key, **values),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "Template name in use") from exc
            db.execute(
                "INSERT INTO hub_template_policies VALUES (?,?) "
                "ON CONFLICT(template_id) DO UPDATE SET policy=excluded.policy",
                (key, json.dumps(policy)),
            )

            changed = set()
            if resources is not None:
                prior = json.loads(old["resources"] or "{}") if old else {}
                frozen = {
                    rid: g
                    for rid, g in copied.items()
                    if rows[rid]["global_enabled"]
                }
                resources = validate_grants(rows, resources, prior or frozen)
                for rid, grant in resources.items():
                    if prior.get(rid, {}).get("preserve_local") and grant.get(
                        "config",
                    ) == prior[rid].get("config"):
                        grant["preserve_local"] = True
                changed = {
                    rows[k]["key"]
                    for k in prior.keys() | resources.keys()
                    if prior.get(k) != resources.get(k)
                }
                if changed:
                    store_resources(db, key, resources)
                    fields.append("resources")
            sync.audit(
                db,
                actor,
                "template.create" if create_new else "template.update",
                key,
                dict(fields=fields, policy=policy),
            )

            if "policy" in fields:
                store.bump(db)
            models_changed = any(
                previous.get(k) != getattr(body.policy, k)
                for k in ("model_ids", "default_model_id")
            )
            if not old or not (
                changed
                or models_changed
                or {"language", "prompt"}.intersection(fields)
            ):
                return {}, {}
            agents = db.execute(
                "SELECT agent_id,receipt,status FROM hub_agent_policies "
                "JOIN hub_agent_sync USING(agent_id) WHERE template_id=?",
                (key,),
            ).fetchall()
            refresh = {}
            if not {"language", "prompt"}.intersection(fields) and all(
                k.startswith("channel/") for k in changed
            ):
                refresh = {
                    r["agent_id"]: r["receipt"]
                    for r in agents
                    if r["status"] != "failed"
                }
            return sync.stage(db, (r[0] for r in agents)), refresh

    @router.delete("/{template_id}", status_code=204)
    def delete(template_id: str, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM hub_invites WHERE json_extract(policy_json,'$.template_id')=? "
                "AND revoked_at IS NULL AND expires_at>? AND "
                "json_extract(policy_json,'$.used')<json_extract(policy_json,'$.max_uses')",
                (template_id, utc_now()),
            ).fetchone():
                raise HTTPException(409, "Revoke active invitations first")
            try:
                if db.execute(
                    "SELECT 1 FROM hub_grants WHERE template_id=?",
                    (template_id,),
                ).fetchone():
                    raise HTTPException(409, "Revoke user grants first")
                if db.execute(
                    "SELECT 1 FROM hub_agents WHERE template_id=?",
                    (template_id,),
                ).fetchone():
                    raise HTTPException(409, "Reassign linked Agents first")
                if not db.execute(
                    "DELETE FROM hub_templates WHERE id=? AND is_default=0",
                    (template_id,),
                ).rowcount:
                    raise HTTPException(409, "Unknown or default template")
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "Template in use") from exc

            sync.audit(db, actor, "template.delete", template_id, {})

    return router
