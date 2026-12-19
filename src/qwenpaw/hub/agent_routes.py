# -*- coding: utf-8 -*-
"""Hub Agent ownership, template grants and lifecycle."""

import asyncio
import json
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import Field, StringConstraints

from .resources import project
from .agent_channels import channel_router, configured_channels
from .model_service.api_models import StrictBody
from .personal_access import active_templates, native_agent_id, user_runtime_id
from .models import RuntimeStartPolicy, RuntimeState

Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
]


class CreateAgent(StrictBody):
    name: Name
    template_id: Name
    description: str = Field(default="", max_length=4096)
    avatar: str = Field(default="", max_length=1024 * 1024)
    enabled: bool = True
    grant: bool = False
    copy_from: str | None = None


class EditAgent(StrictBody):
    name: Name | None = None
    template_id: Name | None = None
    description: str | None = Field(default=None, max_length=4096)
    avatar: str | None = Field(default=None, max_length=1024 * 1024)
    enabled: bool | None = None
    grant: bool = False


class AddGrants(StrictBody):
    user_ids: list[str] = Field(min_length=1)
    template_ids: list[str] = Field(min_length=1)


class ReplaceGrants(StrictBody):
    template_ids: list[str]
    primary_template_id: str | None = None
    confirm_count: int | None = None


def user_summaries(store, users):
    with store.connect() as db:
        rows = db.execute(
            "SELECT u.user_id,b.template_id,"
            "(SELECT count(*) FROM hub_agents a WHERE a.user_id=u.user_id) agent_count,"
            "(SELECT json_group_array(template_id) FROM hub_grants g WHERE g.user_id=u.user_id) ids "
            "FROM hub_users u LEFT JOIN hub_bindings b USING(user_id) "
            "WHERE u.user_id IN (SELECT value FROM json_each(?))",
            (json.dumps([user.user_id for user in users]),),
        )
        summaries = {
            row["user_id"]: dict(
                agent_count=row["agent_count"],
                template_ids=json.loads(row["ids"]),
                primary_template_id=row["template_id"],
            )
            for row in rows
        }
    return [user.to_dict() | summaries[user.user_id] for user in users]


def _owned(db, uid, rid):
    row = db.execute(
        "SELECT * FROM hub_agents WHERE user_id=? AND agent_id=?",
        (uid, rid),
    ).fetchone()
    if not row:
        raise HTTPException(403, "Agent not owned by user")
    return row


def _primary(db, uid):
    row = db.execute(
        "SELECT template_id FROM hub_bindings WHERE user_id=?",
        (uid,),
    ).fetchone()
    return row[0] if row else None


def _add(db, uid, keys):
    for key in dict.fromkeys(keys):
        if not db.execute(
            "SELECT 1 FROM hub_templates WHERE id=?",
            (key,),
        ).fetchone():
            raise HTTPException(422, "Unknown template")
        db.execute("INSERT OR IGNORE INTO hub_grants VALUES (?,?)", (uid, key))
    if keys:
        db.execute(
            "INSERT OR IGNORE INTO hub_bindings VALUES (?,?)",
            (uid, keys[0]),
        )


def _active(db, uid):
    return dict(
        db.execute(
            "SELECT agent_id,template_id FROM hub_agents JOIN hub_grants "
            "USING(user_id,template_id) WHERE user_id=? AND enabled",
            (uid,),
        ),
    )


def agent_router(
    sync,
    require_user,
    require_admin,
    ensure_personal_runtime,
    auth,
    disconnect,
):
    router = APIRouter(prefix="/api/hub")
    store = sync.store
    service = sync.service
    changes = asyncio.Lock()
    router.include_router(channel_router(sync, changes, require_admin))

    def owner(actor, user_id):
        if user_id is None or user_id == actor.user_id:
            return actor
        if not actor.is_admin:
            raise HTTPException(403, "Not your Agents")
        user = auth.get_user(user_id)
        if not user:
            raise HTTPException(404, "Unknown user")
        return user

    @router.get("/agents")
    def agents(user_id: str | None = None, actor=Depends(require_user)):
        uid = owner(actor, user_id).user_id
        with store.connect() as db:
            db.execute("BEGIN")
            templates = [
                dict(r)
                for r in db.execute(
                    "SELECT id,name FROM hub_templates JOIN hub_grants ON template_id=id WHERE user_id=?",
                    (uid,),
                )
            ]
            primary = _primary(db, uid)
            runtime_id = user_runtime_id(db, uid)
            rows = db.execute(
                "SELECT a.*,t.name template_name,g.user_id IS NOT NULL authorized,"
                "s.receipt,s.status sync,s.reason "
                "FROM hub_agents a JOIN hub_templates t ON t.id=a.template_id "
                "LEFT JOIN hub_grants g USING(user_id,template_id) JOIN hub_agent_sync s USING(agent_id) "
                "WHERE a.user_id=? ORDER BY a.rowid",
                (uid,),
            ).fetchall()
            missing = {}
            if actor.is_admin:
                for row in rows:
                    missing[row["agent_id"]] = []
                    project(
                        db,
                        row["agent_id"],
                        versions=True,
                        missing=missing[row["agent_id"]],
                    )
        try:
            record = service.status(runtime_id)
            runtime_state = record.state.value
        except KeyError:
            record = None
            runtime_state = "created"
        except Exception:
            record = None
            runtime_state = "unavailable"
        items = []
        for row in rows:
            item = dict(
                row,
                enabled=bool(row["enabled"]),
                authorized=bool(row["authorized"]),
            )
            rid = row["agent_id"]
            item["missing_resources"] = missing.get(rid, [])
            item["runtime"] = (
                runtime_state
                if item["enabled"] and item["authorized"]
                else "stopped"
            )
            item["runtime_id"] = runtime_id
            item["channels"] = configured_channels(
                record,
                native_agent_id(runtime_id, rid),
            )
            receipt = item.pop("receipt")
            if record and item["authorized"] and item["enabled"]:
                sync.inspect(actor, record, receipt, item)
            items.append(item)
        return dict(
            templates=templates,
            primary_template_id=primary,
            agents=items,
        )

    async def lifecycle(actor, pending, start):
        failures = {}
        stops = {}
        with store.connect() as db:
            owners = dict(
                db.execute(
                    "SELECT agent_id,user_id FROM hub_agents WHERE agent_id IN (SELECT key FROM json_each(?))",
                    (json.dumps(pending),),
                ),
            )
            targets = {
                uid: (user_runtime_id(db, uid), active_templates(db, uid))
                for uid in set(owners.values())
            }
        for rid, receipt in pending.items():
            user = start.get(rid)
            phase = "startup" if user else "stop"
            try:
                runtime_id, templates = targets[owners[rid]]
                record = service.registry.get(runtime_id)
                if not user:
                    disconnect(runtime_id, rid)
                    if record and not templates:
                        if runtime_id not in stops:
                            stops[runtime_id] = asyncio.create_task(
                                run_in_threadpool(
                                    service.stop,
                                    runtime_id,
                                    start_policy=record.start_policy,
                                ),
                            )
                        await stops[runtime_id]
                        continue
                elif user.disabled:
                    continue
                elif record and (
                    record.desired_state == RuntimeState.STOPPED
                    or record.state == RuntimeState.FAILED
                ):
                    await service.execute(
                        "restart",
                        runtime_id,
                        owner_initiated=not actor.is_admin,
                    )
                    continue
                elif not record or record.state != RuntimeState.RUNNING:
                    await ensure_personal_runtime(user, rid)
                    continue
                if record and record.state == RuntimeState.RUNNING:
                    await run_in_threadpool(
                        sync.reconcile,
                        record,
                        rid,
                        templates.get(rid, {}),
                    )
            except Exception as exc:
                reason = f"{phase}: {type(exc).__name__}"
                if sync.finish(
                    actor,
                    "agent.start" if user else "agent.stop",
                    rid,
                    receipt,
                    "failed",
                    reason,
                ):
                    failures[rid] = reason
        return failures

    @router.post("/admin/templates/agents/{rid}/retry", status_code=204)
    async def retry(rid: str, actor=Depends(require_admin)):
        async with changes:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT a.user_id,a.enabled,g.user_id IS NOT NULL authorized,s.reason "
                    "FROM hub_agents a JOIN hub_agent_sync s USING(agent_id) "
                    "LEFT JOIN hub_grants g USING(user_id,template_id) "
                    "WHERE agent_id=? AND s.status='failed'",
                    (rid,),
                ).fetchone()
                if not row:
                    raise HTTPException(409, "No failed sync for agent")
                phase = (row["reason"] or "").partition(":")[0]
                if not row["authorized"] and phase != "stop":
                    raise HTTPException(409, "Template authorization required")
                pending = sync.stage(db, [rid])
            if phase == "stop" or (phase == "startup" and row["enabled"]):
                start = (
                    {}
                    if phase == "stop"
                    else {rid: owner(actor, row["user_id"])}
                )
                sync.raise_failures(await lifecycle(actor, pending, start))
                with store.connect() as db:
                    sync.audit(
                        db,
                        actor,
                        "agent.retry",
                        rid,
                        dict(phase=phase),
                    )
            else:
                await run_in_threadpool(
                    sync.deliver,
                    actor,
                    pending,
                    retry=True,
                )

    async def reconcile(actor, users, mutate):
        # Serialize post-commit lifecycle effects with the next grant edit.
        async with changes:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                stop = set()
                start = {}
                refresh = set()
                for user in users:
                    uid = user.user_id
                    before = _active(db, uid)
                    primary = _primary(db, uid)
                    changed = mutate(db, uid, primary)
                    after = _active(db, uid)
                    if (
                        changed
                        and changed not in before
                        and changed not in after
                    ):
                        # A paused Agent receives its new policy on next start.
                        sync.stage(db, [changed])
                    stop.update(before.keys() - after.keys())
                    for rid, key in after.items():
                        if rid not in before:
                            start[rid] = user
                        elif before[rid] != key:
                            refresh.add(rid)
                store.bump(db)
                receipts = sync.stage(db, refresh)
                pending = sync.stage(db, [*stop, *start])
            failures = await lifecycle(actor, pending, start)
            if receipts:
                await run_in_threadpool(sync.deliver, actor, receipts)
            sync.raise_failures(failures)

    @router.put("/admin/grants")
    async def grant(body: AddGrants, actor=Depends(require_admin)):
        def mutate(db, uid, _primary_id):
            _add(db, uid, body.template_ids)
            sync.audit(
                db,
                actor,
                "grant.add",
                uid,
                dict(template_ids=body.template_ids),
            )

        await reconcile(
            actor,
            [owner(actor, uid) for uid in set(body.user_ids)],
            mutate,
        )

    @router.put("/admin/users/{uid}/grants")
    async def replace(
        uid: str,
        body: ReplaceGrants,
        actor=Depends(require_admin),
    ):
        def mutate(db, uid, old):
            keys = body.template_ids
            primary = body.primary_template_id or (
                old if old and keys else next(iter(keys), None)
            )
            if (primary or keys) and primary not in keys:
                raise HTTPException(422, "Choose a new primary template")
            removed = {
                r[0]
                for r in db.execute(
                    "SELECT template_id FROM hub_grants WHERE user_id=?",
                    (uid,),
                )
            } - set(keys)
            if removed:
                count = sum(
                    r[0] in removed
                    for r in db.execute(
                        "SELECT template_id FROM hub_agents WHERE user_id=?",
                        (uid,),
                    )
                )
                if body.confirm_count != count:
                    raise HTTPException(409, dict(affected=count))
                db.executemany(
                    "DELETE FROM hub_grants WHERE user_id=? AND template_id=?",
                    [(uid, k) for k in removed],
                )
            if primary != old:
                db.execute("DELETE FROM hub_bindings WHERE user_id=?", (uid,))
            _add(db, uid, [primary, *keys] if primary else [])
            sync.audit(db, actor, "grant.replace", uid, body.model_dump())

        await reconcile(actor, [owner(actor, uid)], mutate)

    def authorize(db, actor, uid, key, grant):
        if grant and actor.is_admin:
            _add(db, uid, [key])
        elif (
            grant
            or not db.execute(
                "SELECT 1 FROM hub_grants WHERE user_id=? AND template_id=?",
                (uid, key),
            ).fetchone()
        ):
            raise HTTPException(403, "Template not granted")

    @router.post("/agents", status_code=201)
    async def create(
        body: CreateAgent,
        user_id: str | None = None,
        actor=Depends(require_user),
    ):
        rid = "agent-" + uuid4().hex

        def mutate(db, uid, _primary_id):
            avatar, description = body.avatar, body.description
            if body.copy_from:
                source = _owned(db, uid, body.copy_from)
                authorize(db, actor, uid, source["template_id"], False)
                avatar = avatar or source["avatar"]
                description = description or source["description"]
            authorize(db, actor, uid, body.template_id, body.grant)
            db.execute(
                "INSERT INTO hub_agents(agent_id,user_id,template_id,name,avatar,description,enabled) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    rid,
                    uid,
                    body.template_id,
                    body.name,
                    avatar,
                    description,
                    body.enabled,
                ),
            )
            sync.audit(
                db,
                actor,
                "agent.create",
                rid,
                dict(
                    user_id=uid,
                    template_id=body.template_id,
                    grant=body.grant,
                ),
            )
            return rid

        await reconcile(actor, [owner(actor, user_id)], mutate)
        return dict(agent_id=rid)

    @router.patch("/agents/{rid}")
    async def edit(
        rid: str,
        body: EditAgent,
        user_id: str | None = None,
        actor=Depends(require_user),
    ):
        def mutate(db, uid, _primary_id):
            old = _owned(db, uid, rid)
            values = dict(old) | body.model_dump(
                exclude_none=True,
                exclude={"grant"},
            )
            if body.enabled and not actor.is_admin:
                record = service.registry.get(user_runtime_id(db, uid))
                if (
                    record
                    and record.start_policy == RuntimeStartPolicy.ADMIN_ONLY
                ):
                    raise HTTPException(403, "Agent disabled by administrator")
            if body.template_id or body.enabled or body.grant:
                authorize(db, actor, uid, values["template_id"], body.grant)
            db.execute(
                "UPDATE hub_agents SET template_id=:template_id,name=:name,avatar=:avatar,"
                "description=:description,enabled=:enabled WHERE agent_id=:agent_id",
                values,
            )
            sync.audit(
                db,
                actor,
                "agent.edit",
                rid,
                dict(template_id=values["template_id"], grant=body.grant),
            )
            return rid if old["template_id"] != values["template_id"] else None

        await reconcile(actor, [owner(actor, user_id)], mutate)

    @router.delete("/agents/{rid}")
    async def delete(
        rid: str,
        user_id: str | None = None,
        actor=Depends(require_user),
    ):
        uid = owner(actor, user_id).user_id
        async with changes:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                _owned(db, uid, rid)
                db.execute(
                    "UPDATE hub_agents SET enabled=0 WHERE agent_id=?",
                    (rid,),
                )
                pending = sync.stage(db, [rid])
            sync.raise_failures(await lifecycle(actor, pending, {}))
            with store.connect() as db:
                db.execute("DELETE FROM hub_agents WHERE agent_id=?", (rid,))
                sync.audit(db, actor, "agent.delete", rid, dict(user_id=uid))

    return router
