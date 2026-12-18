# -*- coding: utf-8 -*-
"""Hub administration of current personal agent templates."""

import json
import sqlite3
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints, field_validator

from ..constant import SUPPORTED_AGENT_LANGUAGES
from .database import utc_now
from .models import RuntimeState


class Template(BaseModel):
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
    ]
    description: str = Field(default="", max_length=1024)
    language: str
    prompt: str = Field(min_length=1, max_length=16000)
    is_default: bool = False

    @field_validator("language")
    @classmethod
    def supported(cls, value: str) -> str:
        if value not in SUPPORTED_AGENT_LANGUAGES:
            raise ValueError("Unsupported agent language")
        return value


class Assignment(BaseModel):
    template_id: str
    user_ids: set[str] = Field(min_length=1, max_length=500)


def template_router(store, service, require_admin):
    router = APIRouter(
        prefix="/api/hub/admin/templates",
        dependencies=[Depends(require_admin)],
    )

    def refresh(user_ids):
        failures = {}
        for uid in user_ids:
            try:
                for record in service.list(uid):
                    if record.state == RuntimeState.RUNNING:
                        service.submit("restart", record.runtime_id).result()
            except Exception as exc:  # pylint: disable=broad-except
                failures[uid] = type(exc).__name__
        if failures:
            raise HTTPException(
                503,
                {"saved": True, "restart_failed": failures},
            )

    @router.get("")
    def templates():
        with store.connect() as db:
            return [
                {
                    **row,
                    "is_default": bool(row["is_default"]),
                    "user_ids": json.loads(row["user_ids"]),
                }
                for row in db.execute(
                    "SELECT t.*, json_group_array(b.user_id) FILTER (WHERE b.user_id IS NOT NULL) AS user_ids "
                    "FROM hub_templates t LEFT JOIN hub_bindings b ON t.id=b.template_id "
                    "GROUP BY t.id ORDER BY name",
                )
            ]

    @router.put("/assign", status_code=204)
    def assign(body: Assignment):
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
            if changed:
                store.clear_member_overrides(db, changed)
        refresh(changed)

    @router.post("", status_code=201)
    def create(body: Template):
        return save(body, uuid4().hex, create_new=True)

    @router.put("/{template_id}")
    def update(template_id: str, body: Template):
        return save(body, template_id, create_new=False)

    def save(body, key, *, create_new):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = None
            if not create_new:
                old = db.execute(
                    "SELECT language,prompt,is_default FROM hub_templates WHERE id=?",
                    (key,),
                ).fetchone()
                if not old:
                    raise HTTPException(404, "Unknown template")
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
            changed = []
            if old and (old["language"], old["prompt"]) != (
                body.language,
                body.prompt,
            ):
                changed = [
                    r[0]
                    for r in db.execute(
                        "SELECT user_id FROM hub_bindings WHERE template_id=?",
                        (key,),
                    )
                ]
        refresh(changed)
        return {"id": key, **body.model_dump()}

    @router.delete("/{template_id}", status_code=204)
    def delete(template_id: str):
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

    return router
