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
        failures = []
        for uid in user_ids:
            for record in service.list(uid):
                if record.state == RuntimeState.RUNNING:
                    try:
                        service.submit("restart", record.runtime_id).result()
                    except Exception:  # pylint: disable=broad-except
                        failures.append(uid)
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
                db.executemany(
                    "DELETE FROM hub_token_budgets WHERE subject=?",
                    [(uid,) for uid in changed],
                )
                for row in db.execute(
                    "SELECT id,value_json FROM hub_managed_models",
                ).fetchall():
                    model = json.loads(row["value_json"])
                    remaining = [
                        u for u in model["user_ids"] if u not in changed
                    ]
                    if remaining != model["user_ids"]:
                        model["user_ids"] = remaining
                        db.execute(
                            "UPDATE hub_managed_models SET value_json=?, revision=revision+1 WHERE id=?",
                            (json.dumps(model), row["id"]),
                        )
                        store.bump(db)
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
            old = db.execute(
                "SELECT * FROM hub_templates WHERE id=?",
                (key,),
            ).fetchone()
            if not create_new and not old:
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


def require_personal_route(path: str, method: str) -> None:
    """Allow personal work and preferences, keeping provisioning in Hub."""
    if method in {"GET", "HEAD", "OPTIONS"}:
        return
    parts = path.strip("/").split("/")
    if not ({"..", "."} & set(parts) or "%" in path or "\\" in path):
        if parts[0] in {
            "console",
            "chats",
            "sessions",
            "inbox",
            "approvals",
            "cron",
            "channels",
            "envs",
            "files",
            "memory",
            "notifications",
            "projects",
        }:
            return
        if parts[:2] == ["workspace", "memory"] and method == "PUT":
            return
        if parts[0] == "mcp" and len(parts) == 2 and method == "PUT":
            return
        if path in {
            "workspace/files/PROFILE.md",
            "workspace/files/MEMORY.md",
            "workspace/files/notes.md",
            "workspace/transcribe",
            "models/active",
            "models/hub-managed/pool/selection",
        }:
            return
        if len(parts) == 3 and (
            (parts[0] == "skills" and parts[2] in {"enable", "disable"})
            or (parts[0] == "tools" and parts[2] == "toggle")
            or parts[:2] == ["mcp", "toggle"]
        ):
            return
    raise HTTPException(403, "Managed by ZAgent")
