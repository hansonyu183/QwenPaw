# -*- coding: utf-8 -*-
"""Administrator resource inventory, impact and credential rotation."""
import json
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .capabilities import store_resources, package, skill_source
from .model_service.api_models import StrictBody
from .template_drafts import platform_plugins
from .resource_migration import add_plugin, plugin_manifest
from .resources import (
    Definition,
    MCP_PLUGIN,
    catalog,
    credential,
    digest,
    insert,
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
        "SELECT j.key,count(DISTINCT user_id) FROM hub_grants JOIN hub_template_resources USING(template_id) "
        "JOIN json_each(resources) j GROUP BY j.key",
    ):
        rows[rid]["user_count"] = count
    for rid, count, restarts in db.execute(
        "SELECT j.key,count(*),json_group_array(DISTINCT u.runtime_id) FILTER "
        "(WHERE p.enabled AND r.observed_state='running' AND json_extract(j.value,'$.enabled')) "
        "FROM hub_agents a JOIN hub_template_resources USING(template_id) JOIN json_each(resources) j "
        "LEFT JOIN hub_agent_policies p USING(agent_id) LEFT JOIN hub_user_runtimes u ON u.user_id=a.user_id "
        "LEFT JOIN runtimes r ON u.runtime_id=r.runtime_id GROUP BY j.key",
    ):
        rows[rid].update(
            agent_count=count,
            restarts=sorted(json.loads(restarts)),
        )
    return rows


def current(db, rid, revision=None):
    row = catalog(db).get(rid)
    if not row:
        raise HTTPException(404, "Unknown resource")
    if revision is not None and row["revision"] != revision:
        raise HTTPException(409, "Resource changed. Reload before saving.")
    return row


def definition_for(db, key, raw, old=None):
    try:
        spec = Definition.model_validate(raw).model_dump(exclude_unset=True)
    except ValueError:
        raise HTTPException(422, "Invalid public definition") from None
    public_config(spec.get("config", {}))
    public_config(dict.fromkeys(spec.get("parameters", []), True))
    if key == "tool/browser" and (
        "experimental" in spec.get("config", {})
        or "experimental" in spec.get("parameters", [])
    ):
        raise HTTPException(422, "Browser engine belongs to the user instance")
    if key.startswith("mcp/"):
        spec["service"] = service_config(spec.get("service"))
        plugin = db.execute(
            "SELECT id FROM hub_resources WHERE key=?",
            (MCP_PLUGIN,),
        ).fetchone()
        if not plugin:
            from ..plugins.optional_mcp import get_optional_mcp_plugin_dir

            spec["dependencies"] = [
                add_plugin(
                    db,
                    MCP_PLUGIN,
                    package(get_optional_mcp_plugin_dir()),
                ),
            ]
        else:
            spec["dependencies"] = [plugin[0]]
    elif spec.get("service") or spec.get("tools"):
        raise HTTPException(
            422,
            "Only MCP services declare an endpoint and tools",
        )
    if (
        key.startswith(("plugin/", "channel/"))
        and spec.get("auth", "none") != "none"
    ):
        raise HTTPException(422, "Channel accounts belong to Agents")
    if key == "tool/web_search" and spec.get("config", {}).get(
        "provider",
        "anysearch",
    ) not in {"firecrawl", "tavily", "anysearch"}:
        raise HTTPException(422, "Unknown search provider")
    if old is not None and (
        old.get("plugin_type") != spec.get("plugin_type")
        or (
            not key.startswith("skill/")
            and old.get("dependencies", []) != spec.get("dependencies", [])
        )
    ):
        raise HTTPException(422, "Plugin identity and dependencies are fixed")
    rows = catalog(db)
    if any(
        not rows.get(dep, {}).get("enabled") or rows[dep]["key"] == key
        for dep in spec.get("dependencies", [])
    ):
        raise HTTPException(422, "Unavailable dependency")
    return spec


def targets(db, rid, owner=None):
    return [
        r[0]
        for r in db.execute(
            "SELECT agent_id FROM hub_agent_policies JOIN hub_template_resources USING(template_id) "
            "JOIN json_each(resources) j WHERE j.key=? AND json_extract(j.value,'$.enabled') AND enabled "
            "AND (? IS NULL OR user_id=?)",
            (rid, owner, owner),
        )
    ]


def update_resource(db, row, spec, enabled, archive=None):
    rid = row["id"]
    rev = uuid4().hex
    previous = row["definition"]
    rebound = (
        any(
            previous.get(k) != spec.get(k)
            for k in ("service", "auth", "config")
        )
        or archive is not None
    )
    if rebound:
        db.execute(
            "DELETE FROM hub_resource_credentials WHERE resource_id=?",
            (rid,),
        )
    db.execute(
        "UPDATE hub_resources SET revision=?,enabled=?,definition=?,archive=coalesce(?,archive),"
        "card=CASE WHEN ? THEN NULL ELSE card END WHERE id=?",
        (
            rev,
            enabled,
            json.dumps(spec),
            archive,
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
        if grant.get("config", {}).keys() - set(spec.get("parameters", [])):
            raise HTTPException(
                409,
                "Remove role overrides before deleting parameters",
            )
        if (
            row["key"] == "tool/web_search"
            and spec.get("auth", "none") != "none"
            and grant.get("config", {}).get(
                "provider",
                spec.get("config", {}).get("provider", "anysearch"),
            )
            != spec.get("config", {}).get("provider", "anysearch")
        ):
            raise HTTPException(
                409,
                "Remove conflicting provider overrides first",
            )
        if "allowed_tools" in grant:
            grant["allowed_tools"] = [
                t for t in grant["allowed_tools"] if t in spec.get("tools", [])
            ]
            if not grant["allowed_tools"]:
                grant["enabled"] = False
        store_resources(db, tid, grants)


def publish_plugin(db, key, item, agents):
    rows = inventory(db)
    plugin = next((r for r in rows.values() if r["key"] == key), None)
    if not plugin:
        if db.execute(
            "SELECT 1 FROM hub_template_resources JOIN json_each(resources) j "
            "JOIN hub_resources r ON j.key=r.id WHERE r.key=?",
            ("channel/" + key.split("/", 1)[1],),
        ).fetchone():
            raise HTTPException(
                409,
                "Unlink the existing channel before installing " + key,
            )
        rid = add_plugin(db, key, item["archive"])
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
            if (r in provided and r["id"] not in linked)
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
    manifest = plugin_manifest(key, item["archive"])
    kind = "protocol" if key == MCP_PLUGIN else manifest.get("type", "tool")
    if kind != plugin["definition"]["plugin_type"]:
        raise HTTPException(409, "Plugin type mismatch")
    if kind == "tool":
        names = {
            "tool/" + t["name"]
            for t in manifest.get("meta", {}).get("tools", [])
        }
        if names != {
            r["key"] for r in provided if r["key"].startswith("tool/")
        }:
            raise HTTPException(
                409,
                "Tool set changed. Unlink and reinstall " + key,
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


def resource_router(sync, drafts, require_admin):
    router = APIRouter(
        prefix="/api/hub/admin/resources",
        dependencies=[Depends(require_admin)],
    )
    store = sync.store

    @router.get("")
    def resources():
        with store.connect() as db:
            db.execute("BEGIN")
            return list(inventory(db).values())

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
            if db.execute(
                "SELECT 1 FROM hub_resources WHERE key=?",
                (key,),
            ).fetchone():
                raise HTTPException(409, "Resource name already in use")
            spec = definition_for(db, key, body.definition)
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
                        row = current(db, body.id, body.revision)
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

    @router.put("/{rid}")
    def update(rid: str, body: Update, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = current(db, rid, body.revision)
            spec = definition_for(
                db,
                row["key"],
                body.definition,
                row["definition"],
            )
            if row["key"] == "channel/console" and not body.enabled:
                raise HTTPException(422, "Console must remain available")
            agents = targets(db, rid)
            update_resource(db, row, spec, body.enabled)
            receipts = sync.stage(db, agents)
            sync.audit(
                db,
                actor,
                "resource.update",
                rid,
                dict(agents=list(receipts)),
            )
            result = inventory(db)[rid]
        sync.deliver(actor, receipts)
        return result

    @router.delete("/{rid}", status_code=204)
    def delete(rid: str, revision: str, actor=Depends(require_admin)):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = current(db, rid, revision)
            refs = inventory(db)[rid]["templates"]
            deps = [
                r["key"]
                for r in catalog(db).values()
                if rid in r["definition"].get("dependencies", [])
            ]
            if row["key"].startswith("plugin/") or (
                row["key"].startswith(("channel/", "tool/"))
                and row["definition"].get("dependencies")
            ):
                raise HTTPException(409, "Use platform plugin management")
            if refs or deps or row["key"] == "channel/console":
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
            row = current(db, rid)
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
