# -*- coding: utf-8 -*-
"""Administrator resource inventory, impact and credential rotation."""
import json
import re
from dataclasses import replace
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .capabilities import mcp_target, store_resources, package, skill_source
from .template_channels import shared_channel
from .model_service.api_models import StrictBody
from .template_drafts import platform_plugins
from .resource_plugins import add_plugin, plugin_manifest, tool_definitions
from .resources import (
    Definition,
    MCP_PLUGIN,
    catalog,
    credential,
    check_parameters,
    digest,
    insert,
    project,
    public_config,
    service_config,
)


class Create(StrictBody):
    key: str
    definition: dict


class Update(StrictBody):
    revision: str
    enabled: bool
    definition: dict


class GlobalChange(StrictBody):
    revision: str
    global_enabled: bool


class Import(StrictBody):
    draft_id: str
    id: str | None = None
    revision: str | None = None


class Rotation(StrictBody):
    revision: str
    values: dict[str, str] | None


def inventory(db):
    rows = catalog(db)
    for row in rows.values():
        row.update(
            templates=[],
            user_count=0,
            agent_count=0,
            restarts=[],
            configured=False,
        )
    for (rid,) in db.execute(
        "SELECT resource_id FROM hub_resource_credentials WHERE owner='platform'",
    ):
        rows[rid]["configured"] = True
    for rid, tid, name in db.execute(
        "SELECT j.key,t.id,t.name FROM hub_templates t JOIN hub_template_resources g ON g.template_id=t.id "
        "JOIN json_each(g.resources) j ORDER BY t.name",
    ):
        rows[rid]["templates"].append(dict(id=tid, name=name))
    for rid, count in db.execute(
        "SELECT s.id,count(DISTINCT user_id) FROM hub_grants JOIN hub_resource_scope s USING(template_id) "
        "GROUP BY s.id",
    ):
        rows[rid]["user_count"] = count
    for rid, count, restarts in db.execute(
        "SELECT s.id,count(*),json_group_array(DISTINCT u.runtime_id) FILTER "
        "(WHERE p.enabled AND r.observed_state='running' AND s.selected) "
        "FROM hub_agents a JOIN hub_resource_scope s USING(template_id) "
        "LEFT JOIN hub_agent_policies p USING(agent_id) LEFT JOIN hub_user_runtimes u ON u.user_id=a.user_id "
        "LEFT JOIN runtimes r ON u.runtime_id=r.runtime_id GROUP BY s.id",
    ):
        rows[rid].update(
            agent_count=count,
            restarts=sorted(json.loads(restarts)),
        )
    return rows


def current(row, revision=None):
    if not row:
        raise HTTPException(404, "Unknown resource")
    if revision is not None and row["revision"] != revision:
        raise HTTPException(409, "Resource changed. Reload before saving.")
    return row


def definition_for(rows, key, raw, old=None, *, enabled=True):
    try:
        spec = Definition.model_validate(raw).model_dump(exclude_unset=True)
    except ValueError:
        raise HTTPException(422, "Invalid public definition") from None
    public_config(spec.get("config", {}))
    public_config(dict.fromkeys(spec.get("parameters", []), True))
    if spec.get("plugin_type") or (
        spec.get("auth") == "platform" and not key.startswith("mcp/")
    ):
        raise HTTPException(422, "Invalid resource ownership")
    if key == "tool/browser" and (
        "experimental" in spec.get("config", {})
        or "experimental" in spec.get("parameters", [])
    ):
        raise HTTPException(422, "Browser engine belongs to the user instance")
    if key.startswith("mcp/"):
        spec["service"] = service_config(spec.get("service"))
        plugin = next(
            (rid for rid, row in rows.items() if row["key"] == MCP_PLUGIN),
            None,
        )
        if not plugin:
            raise HTTPException(409, "Install MCP in plugin management first")
        spec["dependencies"] = [plugin]
    elif spec.get("service") or spec.get("tools"):
        raise HTTPException(
            422,
            "Only MCP services declare an endpoint and tools",
        )
    if key.startswith("channel/"):
        if spec.get("auth", "none") != "none":
            raise HTTPException(422, "Channel accounts belong to Agents")
        if "config" in spec:
            spec["config"] = shared_channel(spec["config"], defaults=True)
    check_parameters(key, spec, {})
    if (
        old is not None
        and not key.startswith("skill/")
        and old.get("dependencies", []) != spec.get("dependencies", [])
    ):
        raise HTTPException(422, "Plugin dependencies are fixed")
    retained = () if enabled else old.get("dependencies", [])
    if any(
        dep not in rows
        or rows[dep]["key"] == key
        or (not rows[dep]["enabled"] and dep not in retained)
        for dep in spec.get("dependencies", [])
    ):
        raise HTTPException(422, "Unavailable dependency")
    return spec


def targets(db, rid, owner=None):
    return [
        r[0]
        for r in db.execute(
            "SELECT agent_id FROM hub_agent_policies JOIN hub_resource_scope s USING(template_id) "
            "WHERE s.id=? AND s.selected AND enabled "
            "AND (? IS NULL OR user_id=?)",
            (rid, owner, owner),
        )
    ]


def check_global_scope(key, spec):
    if key.startswith("mcp/") and (
        not spec.get("tools")
        or any(not name.strip() for name in spec["tools"])
    ):
        raise HTTPException(422, "Select available MCP tools")


def update_resource(db, row, spec, enabled, archive=None):
    rid = row["id"]
    rev = uuid4().hex
    previous = row["definition"]

    def binding(d):
        return (
            d.get("auth", "none"),
            mcp_target(d.get("service") or {}),
            d.get("config", {}).get("provider")
            if row["key"] == "tool/web_search"
            else None,
        )

    rebound = binding(previous) != binding(spec)
    changed = (
        archive is not None
        or rebound
        or row["enabled"] != enabled
        or any(
            previous.get(k, default) != spec.get(k, default)
            for k, default in (
                ("service", None),
                ("config", {}),
                ("dependencies", []),
                ("tools", []),
            )
        )
    )
    if rebound:
        db.execute(
            "DELETE FROM hub_resource_credentials WHERE resource_id=?",
            (rid,),
        )
    db.execute(
        "UPDATE hub_resources SET revision=?,enabled=?,definition=?,archive=coalesce(?,archive),"
        "generation=CASE WHEN ? THEN ? ELSE generation END,card=CASE WHEN ? THEN NULL ELSE card END WHERE id=?",
        (
            rev,
            enabled,
            json.dumps(spec),
            archive,
            changed,
            digest([rev, spec, archive]),
            previous.get("service") != spec.get("service"),
            rid,
        ),
    )
    for tid, data in db.execute(
        "SELECT template_id,resources FROM hub_template_resources JOIN json_each(resources) j WHERE j.key=?",
        (rid,),
    ).fetchall():
        grants = json.loads(data)
        grant = grants[rid]
        grant["revision"] = rev
        if rebound:
            grant.pop("preserve_local", None)
        check_parameters(row["key"], spec, grant.get("config", {}))
        if "allowed_tools" in grant:
            grant["allowed_tools"] = [
                t for t in grant["allowed_tools"] if t in spec.get("tools", [])
            ]
            if not grant["allowed_tools"]:
                grant["enabled"] = False
        store_resources(db, tid, grants)
    return changed


def publish_plugin(db, key, item, agents):
    rows = inventory(db)
    plugin = next((r for r in rows.values() if r["key"] == key), None)
    if not plugin:
        try:
            rid = add_plugin(db, key, item["archive"])
        except ValueError:
            raise HTTPException(
                409,
                "Invalid or conflicting plugin: " + key,
            ) from None
        if not item["enabled"]:
            db.execute("UPDATE hub_resources SET enabled=0 WHERE id=?", (rid,))
        return rid
    rid = plugin["id"]
    provided = [
        r
        for r in rows.values()
        if rid in r["definition"].get("dependencies", [])
    ]
    if not item:
        refs = {t["name"] for r in [plugin, *provided] for t in r["templates"]}
        linked = {
            r["id"]
            for r in provided
            if r["key"].startswith(("tool/", "channel/"))
        }
        deps = [
            r["key"]
            for r in rows.values()
            if (
                r in provided
                and (r["id"] not in linked or r["global_enabled"])
            )
            or linked.intersection(r["definition"].get("dependencies", []))
        ]
        if refs or deps:
            raise HTTPException(
                409,
                "Unlink " + key + " first: " + ", ".join(sorted(refs) + deps),
            )
        db.executemany(
            "DELETE FROM hub_resources WHERE id=?",
            [(k,) for k in linked | {rid}],
        )
        return rid
    manifest, kind, channel = plugin_manifest(key, item["archive"])
    if channel and "channel/" + channel not in {r["key"] for r in provided}:
        raise HTTPException(409, "Channel identity changed")
    if kind != plugin["definition"]["plugin_type"]:
        raise HTTPException(409, "Plugin type mismatch")
    if kind == "tool":
        declarations = tool_definitions(manifest, rid)
        tools = {r["key"]: r for r in provided if r["key"].startswith("tool/")}
        if declarations.keys() != tools.keys():
            raise HTTPException(
                409,
                "Tool set changed. Unlink and reinstall " + key,
            )
        for name, tool in tools.items():
            fields = declarations[name]["parameters"]
            spec = tool["definition"]
            if spec.get("config", {}).keys() - set(fields):
                raise HTTPException(
                    409,
                    "Remove retired public parameters: " + name,
                )
            retained = [k for k in spec.get("parameters", []) if k in fields]
            if retained != spec.get("parameters", []):
                update_resource(
                    db,
                    tool,
                    dict(spec, parameters=retained),
                    tool["enabled"],
                )
    update_resource(
        db,
        plugin,
        plugin["definition"],
        item["enabled"],
        item["archive"],
    )
    agents.update(targets(db, rid))
    return rid


def resource_router(sync, drafts, require_admin, plugin_admins):
    router = APIRouter(
        prefix="/api/hub/admin/resources",
        dependencies=[Depends(require_admin)],
    )
    store = sync.store

    @router.get("")
    def resources():
        with store.connect() as db:
            db.execute("BEGIN")
            rows = list(inventory(db).values())
        for row in rows:
            if admin := plugin_admins.for_resource(row):
                if admin.handle:
                    row["admin_page"] = True
                if admin.credentials:
                    row["credential_page"] = True
        return rows

    def plugin_admin(rid: str, revision: str, user_id: str | None = None):
        with store.connect() as db:
            row = db.execute(
                "SELECT key,enabled,revision FROM hub_resources WHERE id=?",
                (rid,),
            ).fetchone()
        admin = plugin_admins.for_resource(current(row, revision))
        if admin:
            if user_id is None and admin.handle:
                return admin
            if user_id and admin.credentials:

                def scoped(actor, data):
                    return admin.credentials(actor, user_id, data)

                return replace(admin, handle=scoped)
        raise HTTPException(404, "Plugin administration unavailable")

    @router.get("/{rid}/admin/page")
    def admin_page(admin=Depends(plugin_admin)):
        return JSONResponse(
            {"html": admin.html},
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/{rid}/admin")
    def read_admin(admin=Depends(plugin_admin), actor=Depends(require_admin)):
        return JSONResponse(
            admin.handle(actor.user_id, None),
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/{rid}/admin")
    def manage(
        data: dict,
        admin=Depends(plugin_admin),
        actor=Depends(require_admin),
    ):
        return JSONResponse(
            admin.handle(actor.user_id, data),
            headers={"Cache-Control": "no-store"},
        )

    @router.post("", status_code=201)
    def create(body: Create, actor=Depends(require_admin)):
        key = body.key
        if not re.fullmatch(r"(skill|mcp)/[\w-][\w.-]{0,127}", key):
            raise HTTPException(
                422,
                "Import native plugins to register tools and channels",
            )
        archive = None
        if key.startswith("skill/"):
            from ..agents.skill_system.store import (
                scan_skill_dir_or_raise,
                validate_skill_content,
            )

            name = key.split("/")[1]
            try:
                content = body.definition.pop("content")
                if validate_skill_content(content)[0] != name:
                    raise ValueError
                with skill_source(name, {"content": content}) as root:
                    scan_skill_dir_or_raise(root, name)
                    archive = package(root)
            except Exception:
                raise HTTPException(422, "Invalid or unsafe skill") from None
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = catalog(db)
            if any(row["key"] == key for row in rows.values()):
                raise HTTPException(409, "Resource name already in use")
            spec = definition_for(rows, key, body.definition)
            rid = insert(db, key, spec, archive)
            sync.audit(db, actor, "resource.create", rid, {})
            return inventory(db)[rid]

    @router.post("/import")
    def import_packages(body: Import, actor=Depends(require_admin)):
        draft = drafts.get(body.draft_id, actor)
        with draft.lock:
            changes = draft.packages()
            if not changes or (
                body.id
                and (
                    draft.plugins is not None
                    or len(changes) != 1
                    or not body.revision
                )
            ):
                raise HTTPException(
                    422,
                    "Select packages or one skill to upgrade",
                )
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if (
                    draft.plugins is not None
                    and draft.plugins != platform_plugins(db)
                ):
                    raise HTTPException(
                        409,
                        "Platform plugins changed. Reload before saving.",
                    )
                imported = []
                agents = set()
                for key, item in changes.items():
                    if draft.plugins is not None:
                        rid = publish_plugin(db, key, item, agents)
                    elif body.id:
                        row = current(catalog(db).get(body.id), body.revision)
                        if row["key"] != key:
                            raise HTTPException(409, "Skill identity mismatch")
                        rid = body.id
                        update_resource(
                            db,
                            row,
                            row["definition"],
                            row["enabled"],
                            item["archive"],
                        )
                        agents.update(targets(db, rid))
                    else:
                        if db.execute(
                            "SELECT 1 FROM hub_resources WHERE key=?",
                            (key,),
                        ).fetchone():
                            raise HTTPException(
                                409,
                                "Choose an existing skill to upgrade: " + key,
                            )
                        rid = insert(db, key, {}, item["archive"])
                    imported.append(rid)
                    sync.audit(
                        db,
                        actor,
                        "resource.import" if item else "resource.uninstall",
                        rid,
                        dict(key=key),
                    )
                receipts = sync.stage(db, agents)
            drafts.discard(draft)
        sync.deliver(actor, receipts)
        return imported

    @router.put("/{rid}/global")
    def change_global(
        rid: str,
        body: GlobalChange,
        actor=Depends(require_admin),
    ):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = catalog(db)
            row = current(rows.get(rid), body.revision)
            key = row["key"]
            if not key.startswith(("skill/", "tool/", "mcp/")):
                raise HTTPException(422, "Unsupported global resource")
            if row["global_enabled"] == body.global_enabled:
                return inventory(db)[rid]
            if body.global_enabled:
                check_global_scope(key, row["definition"])
                if db.execute(
                    "SELECT 1 FROM hub_resources r WHERE r.key=? AND r.id!=? AND (r.global_enabled OR "
                    "EXISTS (SELECT 1 FROM hub_resource_scope s WHERE s.id=r.id))",
                    (key, rid),
                ).fetchone():
                    raise HTTPException(409, "Conflicting resource: " + key)
            before = {
                agent: project(db, agent, versions=True)
                for (agent,) in db.execute(
                    "SELECT agent_id FROM hub_agent_policies WHERE enabled",
                )
            }
            db.execute(
                "UPDATE hub_resources SET global_enabled=? WHERE id=?",
                (body.global_enabled, rid),
            )
            update_resource(
                db,
                row,
                row["definition"],
                body.global_enabled or row["enabled"],
            )
            receipts = sync.stage(
                db,
                (
                    agent
                    for agent, versions in before.items()
                    if versions != project(db, agent, versions=True)
                ),
            )
            sync.audit(
                db,
                actor,
                "resource.global",
                rid,
                dict(
                    global_enabled=body.global_enabled,
                    agents=list(receipts),
                ),
            )
            result = inventory(db)[rid]
        sync.deliver(actor, receipts)
        return result

    @router.put("/{rid}")
    def update(rid: str, body: Update, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = catalog(db)
            row = current(rows.get(rid), body.revision)
            if row["key"].startswith("plugin/"):
                raise HTTPException(409, "Use platform plugin management")
            spec = definition_for(
                rows,
                row["key"],
                body.definition,
                row["definition"],
                enabled=body.enabled,
            )
            if row["global_enabled"]:
                check_global_scope(row["key"], spec)
            if row["key"] == "channel/console" and not body.enabled:
                raise HTTPException(422, "Console must remain available")
            agents = targets(db, rid)
            changed = update_resource(db, row, spec, body.enabled)
            refresh = {}
            if (
                changed
                and row["key"].startswith("channel/")
                and not any(
                    rid in r["definition"].get("dependencies", [])
                    for r in rows.values()
                )
            ):
                refresh = dict(
                    db.execute(
                        "SELECT agent_id,receipt FROM hub_agent_sync WHERE status!='failed' "
                        "AND agent_id IN (SELECT value FROM json_each(?))",
                        (json.dumps(agents),),
                    ),
                )
            receipts = sync.stage(db, agents) if changed else {}
            sync.audit(
                db,
                actor,
                "resource.update",
                rid,
                dict(agents=list(receipts)),
            )
            result = inventory(db)[rid]
        sync.deliver(actor, receipts, refresh=refresh)
        return result

    @router.delete("/{rid}", status_code=204)
    def delete(rid: str, revision: str, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = inventory(db)
            row = current(rows.get(rid), revision)
            refs = row["templates"]
            deps = [
                r["key"]
                for r in rows.values()
                if rid in r["definition"].get("dependencies", [])
            ]
            if row["key"].startswith("plugin/") or (
                row["key"].startswith(("channel/", "tool/"))
                and row["definition"].get("dependencies")
            ):
                raise HTTPException(409, "Use platform plugin management")
            if (
                row["global_enabled"]
                or refs
                or deps
                or row["key"] == "channel/console"
            ):
                raise HTTPException(
                    409,
                    dict(
                        message="Resource in use",
                        errors=[t["name"] for t in refs] + deps,
                    ),
                )
            db.execute("DELETE FROM hub_resources WHERE id=?", (rid,))
            sync.audit(db, actor, "resource.delete", rid, {})

    def credentials(rid, uid, actor=None, change=None):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE" if change else "BEGIN")
            row = current(catalog(db).get(rid))
            auth = row["definition"].get("auth", "none")
            if auth == "none" or (auth == "platform") != (uid == "platform"):
                raise HTTPException(422, "Credential scope does not match")
            if (
                uid != "platform"
                and not db.execute(
                    "SELECT 1 FROM hub_users WHERE user_id=? AND deleted_at IS NULL",
                    (uid,),
                ).fetchone()
            ):
                raise HTTPException(404, "Unknown user")
            saved = credential(db, rid, auth, uid)
            rev = digest(
                [row["revision"], saved["revision"] if saved else None],
            )
            if not change:
                return dict(revision=rev, configured=bool(saved))
            if rev != change.revision:
                raise HTTPException(409, "Credential or resource changed")
            if change.values is None:
                db.execute(
                    "DELETE FROM hub_resource_credentials WHERE resource_id=? AND owner=?",
                    (rid, uid),
                )
            else:
                if row["key"] == "tool/web_search" and set(change.values) != {
                    "api_key",
                }:
                    raise HTTPException(422, "Expected api_key")
                if not change.values or any(
                    not re.fullmatch(r"[\w.-]+", k) or not v or "\0" in v
                    for k, v in change.values.items()
                ):
                    raise HTTPException(422, "Invalid credential")
                db.execute(
                    "INSERT OR REPLACE INTO hub_resource_credentials VALUES(?,?,?,?)",
                    (
                        rid,
                        uid,
                        uuid4().hex,
                        sync.vault.seal(json.dumps(change.values).encode()),
                    ),
                )
            receipts = sync.stage(
                db,
                targets(db, rid, uid if auth == "user" else None),
            )
            sync.audit(
                db,
                actor,
                "resource.credential",
                rid,
                dict(owner=uid, configured=bool(change.values)),
            )
        sync.deliver(actor, receipts)
        return credentials(rid, uid)

    @router.get("/{rid}/credentials/{uid}")
    def read(rid: str, uid: str):
        return credentials(rid, uid)

    @router.put("/{rid}/credentials/{uid}")
    async def rotate(
        rid: str,
        uid: str,
        request: Request,
        actor=Depends(require_admin),
    ):
        try:
            change = Rotation.model_validate_json(await request.body())
        except ValueError:
            raise HTTPException(422, "Invalid credential") from None
        return await run_in_threadpool(credentials, rid, uid, actor, change)

    return router
