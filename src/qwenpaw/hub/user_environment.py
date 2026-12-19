# -*- coding: utf-8 -*-
"""Administrator-managed personal environment and runtime reconciliation."""

from hashlib import sha256
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ..envs.registry import ENV_VAR_SPECS
from .model_service.api_models import StrictBody


class EnvironmentChange(StrictBody):
    """Omitted names remain unchanged. Explicit null deletes a name."""

    revision: str
    changes: dict[str, str | None]
    choices: dict[str, str] = {}


def _snapshot(db, uid, tenant):
    user = db.execute(
        "SELECT username FROM hub_users WHERE user_id=? AND deleted_at IS NULL",
        (uid,),
    ).fetchone()
    if not user:
        raise HTTPException(404, "Unknown user")
    agents = [
        dict(row)
        for row in db.execute(
            "SELECT a.agent_id,a.name,t.name template,u.runtime_id,"
            "CASE WHEN p.enabled THEN r.observed_state ELSE 'stopped' END state,r.desired_state,"
            "s.status sync,s.reason FROM hub_agents a JOIN hub_templates t ON t.id=a.template_id "
            "JOIN hub_agent_sync s USING(agent_id) "
            "LEFT JOIN hub_agent_policies p USING(agent_id,user_id,template_id) "
            "JOIN hub_user_runtimes u USING(user_id) LEFT JOIN runtimes r "
            "ON r.runtime_id=u.runtime_id AND r.deleted_at IS NULL "
            "WHERE a.user_id=? ORDER BY a.agent_id",
            (uid,),
        )
    ]
    row = db.execute(
        "SELECT pending FROM hub_environment_migration WHERE tenant_id=?",
        (tenant,),
    ).fetchone()
    pending = row[0] if row else None
    rows = [
        tuple(r)
        for r in db.execute(
            "SELECT credential_name,credential_id,revision FROM tenant_credentials "
            "WHERE tenant_id=? AND scope='tenant' ORDER BY credential_name",
            (tenant,),
        )
    ]
    baseline = json.dumps([uid, agents, rows]).encode() + (pending or b"")
    return (
        dict(
            username=user[0],
            agents=agents,
            keys=[r[0] for r in rows],
            revision=sha256(baseline).hexdigest(),
        ),
        pending,
    )


def _resolve(change, conflicts):
    if (
        change.choices.keys() != conflicts.keys()
        or conflicts.keys() & change.changes.keys()
    ):
        raise HTTPException(409, "Resolve every environment conflict")
    for key, source in change.choices.items():
        if source != "delete" and source not in conflicts[key]:
            raise HTTPException(400, "Unknown environment source")
        change.changes[key] = conflicts[key].get(source)


def environment_router(sync, require_admin):
    vault = sync.vault
    router = APIRouter(prefix="/api/hub/admin/users/{uid}/environment")

    def environment(uid, change=None, actor=None):
        tenant = f"personal-{uid}"
        with sync.store.connect() as db:
            db.execute("BEGIN IMMEDIATE" if change else "BEGIN")
            result, pending = _snapshot(db, uid, tenant)
            conflicts = json.loads(vault.unseal(pending)) if pending else {}
            if not change:
                return dict(
                    result,
                    conflicts={k: list(v) for k, v in conflicts.items()},
                    catalog=[
                        dict(
                            key=s.key,
                            default=s.default,
                            editable=s.editable,
                            readonly_reason_code=s.readonly_reason_code,
                        )
                        for s in ENV_VAR_SPECS
                    ],
                )
            if result["revision"] != change.revision:
                raise HTTPException(409, "Environment changed. Reload first.")
            if any(a["state"] == "starting" for a in result["agents"]):
                raise HTTPException(
                    409,
                    "Agent startup in progress. Reload before saving.",
                )
            _resolve(change, conflicts)
            if pending:
                db.execute(
                    "UPDATE hub_environment_migration SET pending=NULL WHERE tenant_id=?",
                    (tenant,),
                )
            vault.change_environment(
                db,
                tenant,
                result["keys"],
                change.changes,
            )
            targets = [
                a["agent_id"]
                for a in result["agents"]
                if a["state"] == "running"
                or (pending and a["desired_state"] == "running")
            ]
            receipts = sync.stage(db, targets)
            sync.audit(
                db,
                actor,
                "environment.update",
                uid,
                dict(agents=targets),
            )
        sync.apply(actor, receipts, retry=bool(pending))
        return environment(uid)

    @router.get("")
    def read(uid: str, _=Depends(require_admin)):
        return environment(uid)

    @router.put("")
    async def update(uid: str, request: Request, actor=Depends(require_admin)):
        try:
            # FastAPI's default validation response echoes the rejected input.
            change = EnvironmentChange.model_validate_json(
                await request.body(),
            )
            return await run_in_threadpool(environment, uid, change, actor)
        except ValueError:
            raise HTTPException(
                400,
                "Invalid or reserved environment variable",
            ) from None

    @router.post("/{rid}/restart")
    def restart(uid: str, rid: str, actor=Depends(require_admin)):
        with sync.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM hub_user_runtimes a JOIN runtimes r USING(runtime_id) "
                "WHERE a.user_id=? AND a.runtime_id=? AND r.deleted_at IS NULL AND r.desired_state='running'",
                (uid, rid),
            ).fetchone():
                raise HTTPException(409, "No active Agent to restart")
            receipts = sync.stage(
                db,
                [
                    r[0]
                    for r in db.execute(
                        "SELECT agent_id FROM hub_agent_policies WHERE user_id=? AND enabled",
                        (uid,),
                    )
                ],
            )
        sync.apply(actor, receipts, retry=True)
        return environment(uid)

    return router
