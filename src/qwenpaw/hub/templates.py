# -*- coding: utf-8 -*-
"""Hub administration of current personal agent templates."""

import json
import sqlite3
from functools import cached_property
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints, field_validator

from ..constant import SUPPORTED_AGENT_LANGUAGES
from .capabilities import Mode, capability_router
from .database import utc_now
from .model_service.api_models import BudgetBody, StrictBody


class Policy(StrictBody):
    capabilities: dict[str, Mode] = Field(default_factory=dict)
    model_ids: list[str] | None = None
    default_model_id: str | None = None
    token_limit: int | None = Field(default=None, ge=0, le=2**63 - 1)


class _PolicyValidator:
    """Reuse the capability directory within one write transaction."""

    def __init__(self, db):
        self.db = db

    @cached_property
    def capability_keys(self):
        return {
            row[0]
            for row in self.db.execute("SELECT key FROM hub_capabilities")
        }

    def validate(self, policy: Policy):
        capabilities = policy.capabilities
        if capabilities and not capabilities.keys() <= self.capability_keys:
            raise HTTPException(422, "Unknown capability")
        if (
            any(
                key.startswith("mcp/") and mode != "forbidden"
                for key, mode in capabilities.items()
            )
            and capabilities.get("plugin/qwenpaw-mcp") != "required"
        ):
            raise HTTPException(
                422,
                "MCP services require the qwenpaw-mcp plugin",
            )
        ids = set(policy.model_ids or [])
        if (
            policy.default_model_id is not None
            and policy.default_model_id not in ids
        ):
            raise HTTPException(422, "Default model must be assigned")
        if ids and ids.difference(
            row[0]
            for row in self.db.execute(
                "SELECT m.id FROM hub_managed_models m JOIN hub_model_connections c ON c.id=m.connection_id "
                "WHERE json_extract(m.value_json,'$.enabled') AND json_extract(c.value_json,'$.enabled')",
            )
        ):
            raise HTTPException(422, "Unknown or disabled model")


class Template(BaseModel):
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
    ]
    description: str = Field(default="", max_length=1024)
    language: str
    prompt: str = Field(min_length=1, max_length=16000)
    is_default: bool = False
    policy: Policy = Field(default_factory=Policy)

    @field_validator("language")
    @classmethod
    def supported(cls, value: str) -> str:
        if value not in SUPPORTED_AGENT_LANGUAGES:
            raise ValueError("Unsupported agent language")
        return value


class Assignment(BaseModel):
    template_id: str
    user_ids: set[str] = Field(min_length=1, max_length=500)


class Exceptions(StrictBody):
    template_id: str
    models: dict[str, bool] = Field(default_factory=dict)
    capabilities: dict[str, Mode] = Field(default_factory=dict)
    token_limit: int | None = Field(default=None, ge=0, le=2**63 - 1)


def template_router(catalog, budgets, sync, require_admin):
    store = catalog.store
    router = APIRouter(
        prefix="/api/hub/admin/templates",
        dependencies=[Depends(require_admin)],
    )

    def effective(db, uid, directory, delta=None):
        policy = store.member_policy(db, uid)
        models, default = catalog.member_models(directory, uid, policy)
        limit, overridden = budgets.resolve_limit(
            db,
            uid,
            policy,
            directory.settings,
        )
        if delta is not None and overridden:
            delta["token_limit"] = limit
        return dict(
            model_ids=list(models),
            default_model_id=default,
            capabilities=policy.get("capabilities", {}),
            token_limit=limit,
        )

    def binding(db, uid):
        row = db.execute(
            "SELECT template_id,delta,status,reason,receipt FROM hub_bindings "
            "LEFT JOIN hub_member_exceptions USING(user_id) "
            "LEFT JOIN hub_member_sync USING(user_id) WHERE user_id=?",
            (uid,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Unknown user")
        return row

    @router.get("/members/{uid}")
    def member(uid: str, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN")
            row = binding(db, uid)
            delta = json.loads(row["delta"] or "{}")
            directory = catalog.directory(db)
            current = effective(db, uid, directory, delta)
            result = dict(
                template_id=row["template_id"],
                exceptions=delta,
                effective=current,
                usage=budgets.usage_at_limit(
                    db,
                    uid,
                    budgets.period(db, directory.settings),
                    current["token_limit"],
                ),
                sync=row["status"] or "unverified",
                reason=row["reason"],
            )
        sync.inspect(actor, uid, row["receipt"], result)
        return result

    @router.put("/members/{uid}", status_code=204)
    def exceptions(uid: str, body: Exceptions, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = binding(db, uid)
            if row["template_id"] != body.template_id:
                raise HTTPException(409, "Template changed")
            directory = catalog.directory(db)
            before = effective(db, uid, directory)
            delta = body.model_dump(
                include={"models", "capabilities"},
                exclude_defaults=True,
            )
            db.execute(
                "INSERT OR REPLACE INTO hub_member_exceptions VALUES (?,?)",
                (uid, json.dumps(delta)),
            )
            budgets.write_limit(
                db,
                uid,
                BudgetBody(
                    token_limit=body.token_limit,
                    inherit="token_limit" not in body.model_fields_set,
                ),
            )
            after = effective(db, uid, directory)
            _PolicyValidator(db).validate(
                Policy(capabilities=after["capabilities"]),
            )
            previous = json.loads(row["delta"] or "{}").get("models", {})
            if body.models.keys() - directory.models.keys():
                raise HTTPException(422, "Unknown model")
            if any(
                grant
                and not previous.get(mid)
                and mid not in after["model_ids"]
                for mid, grant in body.models.items()
            ):
                raise HTTPException(422, "Disabled model")
            sync.audit(
                db,
                actor,
                "member.exceptions",
                uid,
                body.model_dump(exclude_unset=True),
            )
            receipts = {}
            if before != after:
                store.bump(db)
                receipts = sync.stage(db, [uid])
        sync.deliver(actor, receipts)

    @router.post("/members/{uid}/retry", status_code=204)
    def retry(uid: str, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if binding(db, uid)["status"] != "failed":
                raise HTTPException(409, "No failed sync")
            receipts = sync.stage(db, [uid])
        sync.deliver(actor, receipts, retry=True)

    @router.get("")
    def templates():
        with store.connect() as db:
            return [
                {
                    **row,
                    "policy": json.loads(row["policy"] or "{}"),
                    "is_default": bool(row["is_default"]),
                    "user_ids": json.loads(row["user_ids"]),
                    "sync": json.loads(row["sync"]),
                }
                for row in db.execute(
                    "SELECT t.*,p.policy, json_group_array(b.user_id) "
                    "FILTER (WHERE b.user_id IS NOT NULL) AS user_ids, "
                    "json_group_object(b.user_id,s.status) FILTER (WHERE s.status IS NOT NULL) AS sync "
                    "FROM hub_templates t LEFT JOIN hub_template_policies p ON p.template_id=t.id "
                    "LEFT JOIN hub_bindings b ON t.id=b.template_id LEFT JOIN hub_member_sync s ON s.user_id=b.user_id "
                    "GROUP BY t.id ORDER BY name",
                )
            ]

    @router.put("/assign", status_code=204)
    def assign(body: Assignment, actor=Depends(require_admin)):
        changed = set()
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM hub_templates WHERE id=?",
                (body.template_id,),
            ).fetchone():
                raise HTTPException(404, "Unknown template")
            for uid in body.user_ids:
                row = db.execute(
                    "SELECT template_id FROM hub_bindings WHERE user_id=?",
                    (uid,),
                ).fetchone()
                if not row:
                    raise HTTPException(404, "Unknown user")
                if row[0] != body.template_id:
                    db.execute(
                        "UPDATE hub_bindings SET template_id=? WHERE user_id=?",
                        (body.template_id, uid),
                    )
                    changed.add(uid)
                    sync.audit(
                        db,
                        actor,
                        "member.assign",
                        uid,
                        dict(previous=row[0], template_id=body.template_id),
                    )
            if changed:
                store.clear_member_overrides(db, changed)
                store.bump(db)
            receipts = sync.stage(db, changed)
        sync.deliver(actor, receipts)

    @router.post("", status_code=201)
    def create(body: Template, actor=Depends(require_admin)):
        return save(actor, body, uuid4().hex, create_new=True)

    @router.put("/{template_id}")
    def update(template_id: str, body: Template, actor=Depends(require_admin)):
        return save(actor, body, template_id, create_new=False)

    def save(actor, body, key, *, create_new):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = None
            if not create_new:
                old = db.execute(
                    "SELECT name,description,language,prompt,is_default,policy FROM hub_templates "
                    "LEFT JOIN hub_template_policies ON template_id=id WHERE id=?",
                    (key,),
                ).fetchone()
                if not old:
                    raise HTTPException(404, "Unknown template")
            validator = _PolicyValidator(db)
            validator.validate(body.policy)
            policy = body.policy.model_dump_json(exclude_defaults=True)
            fields = [
                field
                for field, value in body.model_dump(exclude={"policy"}).items()
                if not old or old[field] != value
            ]
            if not old or json.loads(old["policy"] or "{}") != json.loads(
                policy,
            ):
                fields.append("policy")
            before = {}
            all_members = bool({"language", "prompt"}.intersection(fields))
            if old and (all_members or "policy" in fields):
                if not all_members:
                    directory = catalog.directory(db)
                for (uid,) in db.execute(
                    "SELECT user_id FROM hub_bindings WHERE template_id=?",
                    (key,),
                ):
                    before[uid] = (
                        None if all_members else effective(db, uid, directory)
                    )
            if body.is_default:
                db.execute(
                    "UPDATE hub_templates SET is_default=0 WHERE is_default=1",
                )
            elif old and old["is_default"]:
                raise HTTPException(409, "Choose another default first")
            try:
                db.execute(
                    "INSERT INTO hub_templates VALUES (:id,:name,:description,:language,:prompt,:is_default) "
                    "ON CONFLICT(id) DO UPDATE SET name=:name,description=:description,"
                    "language=:language,prompt=:prompt,is_default=:is_default",
                    dict(id=key, **body.model_dump()),
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "Template name in use") from exc
            db.execute(
                "INSERT INTO hub_template_policies VALUES (?,?) "
                "ON CONFLICT(template_id) DO UPDATE SET policy=excluded.policy",
                (key, policy),
            )
            sync.audit(
                db,
                actor,
                "template.create" if create_new else "template.update",
                key,
                dict(fields=fields, policy=json.loads(policy)),
            )
            changed = []
            for uid, previous in before.items():
                if "policy" in fields:
                    if all_members:
                        current = store.member_policy(db, uid)
                    else:
                        current = effective(db, uid, directory)
                        if previous == current:
                            continue
                    validator.validate(
                        Policy(capabilities=current.get("capabilities", {})),
                    )
                changed.append(uid)
            if changed:
                store.bump(db)
            receipts = sync.stage(db, changed)
        sync.deliver(actor, receipts)
        return {"id": key, **body.model_dump()}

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
                if not db.execute(
                    "DELETE FROM hub_templates WHERE id=? AND is_default=0",
                    (template_id,),
                ).rowcount:
                    raise HTTPException(409, "Unknown or default template")
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "Template in use") from exc

            sync.audit(db, actor, "template.delete", template_id, {})

    routes = APIRouter()
    routes.include_router(router)
    routes.include_router(capability_router(store, require_admin, sync))
    return routes
