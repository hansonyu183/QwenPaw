# -*- coding: utf-8 -*-
"""Administrator-managed defaults, personal overrides and runtime reconciliation."""

from hashlib import sha256
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import StrictBool
from starlette.concurrency import run_in_threadpool

from ..config.config import BrowserConfig
from ..envs.registry import ENV_VAR_SPECS, validate_unique_env_keys
from .model_service.api_models import StrictBody

_DEFAULTS = "__hub_environment_defaults__"
_BUILTIN = {s.key: s.default for s in ENV_VAR_SPECS if s.editable}


class EnvironmentChange(StrictBody):
    """Omitted names remain unchanged. Explicit null deletes a name."""

    revision: str
    changes: dict[str, str | None]
    choices: dict[str, str] = {}
    browser_experimental: StrictBool | None = None


def browser_experimental(db, uid):
    row = db.execute(
        "SELECT experimental FROM hub_browser_settings WHERE user_id=?",
        (uid,),
    ).fetchone()
    return bool(row[0]) if row else BrowserConfig().experimental


def launch_environment(db, vault, record):
    values = (
        _BUILTIN
        | vault.environment(db, _DEFAULTS)
        | vault.environment(db, record.tenant_id)
    )
    validate_unique_env_keys(values)
    return values, browser_experimental(db, record.owner_user_id)


def _visible(values):
    # Custom variables may contain arbitrary credentials. Registry settings
    # are limited to the public numeric timeouts and shell memory limit.
    return {k: v if k in _BUILTIN else "••••••••" for k, v in values.items()}


def _snapshot(db, uid, tenant):
    settings = {}
    if uid:
        user = db.execute(
            "SELECT username FROM hub_users WHERE user_id=? AND deleted_at IS NULL",
            (uid,),
        ).fetchone()
        if not user:
            raise HTTPException(404, "Unknown user")
        settings["browser_experimental"] = browser_experimental(db, uid)
        settings["username"] = user[0]
    agents = [
        dict(row)
        for row in db.execute(
            "SELECT a.user_id,a.agent_id,a.name,t.name template,u.runtime_id,"
            "CASE WHEN p.enabled THEN r.observed_state ELSE 'stopped' END state,r.desired_state,"
            "s.status sync,s.reason FROM hub_agents a JOIN hub_templates t ON t.id=a.template_id "
            "JOIN hub_agent_sync s USING(agent_id) "
            "LEFT JOIN hub_agent_policies p USING(agent_id,user_id,template_id) "
            "JOIN hub_user_runtimes u USING(user_id) LEFT JOIN runtimes r "
            "ON r.runtime_id=u.runtime_id AND r.deleted_at IS NULL "
            "WHERE (? IS NULL OR a.user_id=?) ORDER BY a.agent_id",
            (uid, uid),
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
            "SELECT tenant_id,credential_name,credential_id,revision FROM tenant_credentials "
            "WHERE scope='tenant' AND (tenant_id=? OR tenant_id=? OR (? IS NULL AND tenant_id GLOB 'personal-*')) "
            "ORDER BY tenant_id,credential_name",
            (_DEFAULTS, tenant, uid),
        )
    ]
    baseline = json.dumps([settings, agents, rows]).encode() + (pending or b"")
    return (
        dict(
            **settings,
            agents=agents,
            keys=[key for owner, key, *_ in rows if owner == tenant],
            revision=sha256(baseline).hexdigest(),
        ),
        pending,
        rows,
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
    router = APIRouter(prefix="/api/hub/admin")

    def environment(uid, change=None, actor=None, preview=False):
        tenant = f"personal-{uid}" if uid else _DEFAULTS
        with sync.store.connect() as db:
            db.execute(
                "BEGIN IMMEDIATE" if change and not preview else "BEGIN",
            )
            result, pending, rows = _snapshot(db, uid, tenant)
            conflicts = json.loads(vault.unseal(pending)) if pending else {}
            defaults = vault.environment(db, _DEFAULTS)
            overrides = vault.environment(db, tenant) if uid else {}
            before = _BUILTIN | defaults | overrides
            if not change:
                return dict(
                    result,
                    defaults=_visible(defaults),
                    effective={
                        k: dict(
                            source="user"
                            if k in overrides
                            else "global"
                            if k in defaults
                            else "builtin",
                            value=v,
                        )
                        for k, v in _visible(before).items()
                    },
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
            _resolve(change, conflicts)
            browser_changed = (
                change.browser_experimental is not None
                and change.browser_experimental
                != result.get("browser_experimental")
            )
            if browser_changed:
                if not uid:
                    raise ValueError("Browser settings require a user")
                db.execute(
                    "INSERT OR REPLACE INTO hub_browser_settings VALUES (?,?)",
                    (uid, change.browser_experimental),
                )
            if pending:
                db.execute(
                    "UPDATE hub_environment_migration SET pending=NULL WHERE tenant_id=?",
                    (tenant,),
                )
            inherited = _BUILTIN | defaults if uid else _BUILTIN
            after = inherited | vault.change_environment(
                db,
                tenant,
                overrides if uid else defaults,
                change.changes,
                preview=preview,
            )
            validate_unique_env_keys(after)
            changed = {
                key
                for key in change.changes
                if before.get(key) != after.get(key)
            }
            covered = {}
            if not uid:
                for owner, key, *_ in rows:
                    if owner != _DEFAULTS:
                        covered.setdefault(
                            owner.removeprefix("personal-"),
                            set(),
                        ).add(
                            key,
                        )
                for keys in covered.values():
                    validate_unique_env_keys(after.keys() | keys)
            affected = [
                a
                for a in result["agents"]
                if pending
                or browser_changed
                or changed - covered.get(a["user_id"], set())
            ]
            if any(a["state"] == "starting" for a in affected):
                raise HTTPException(
                    409,
                    "Agent startup in progress. Reload before saving.",
                )
            running = [
                a
                for a in affected
                if a["state"] == "running"
                or (pending and a["desired_state"] == "running")
            ]
            if preview:
                return sorted({a["runtime_id"] for a in running})
            targets = [a["agent_id"] for a in running]
            receipts = sync.stage(db, targets)
            sync.audit(
                db,
                actor,
                "environment.update",
                uid or _DEFAULTS,
                dict(agents=targets),
            )
        sync.apply(actor, receipts, retry=bool(pending))
        return environment(uid)

    @router.get("/environment")
    @router.get("/users/{uid}/environment")
    def read(request: Request, _=Depends(require_admin)):
        return environment(request.path_params.get("uid"))

    @router.put("/environment")
    @router.post("/environment/preview")
    @router.put("/users/{uid}/environment")
    async def update(request: Request, actor=Depends(require_admin)):
        try:
            # FastAPI's default validation response echoes the rejected input.
            change = EnvironmentChange.model_validate_json(
                await request.body(),
            )
            return await run_in_threadpool(
                environment,
                request.path_params.get("uid"),
                change,
                actor,
                request.method == "POST",
            )
        except ValueError:
            raise HTTPException(
                400,
                "Invalid or reserved environment variable",
            ) from None

    @router.post("/users/{uid}/environment/{rid}/restart")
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
