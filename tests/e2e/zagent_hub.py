# -*- coding: utf-8 -*-
"""Serial, disposable P0 Hub extension. Never registered in shipping Hub."""
import json
import shutil
import sys
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from qwenpaw.agents.skill_system.store import read_skill_manifest
from qwenpaw.agents.skill_system.workspace_service import SkillService
from qwenpaw.drivers.adapters.mcp_card_builder import build_mcp_driver_card
from qwenpaw.drivers.storage import card_path, dump_card, load_card
from qwenpaw.hub.control_app import create_hub_app
from qwenpaw.hub.model_service.api_models import BudgetBody, ModelBody
from qwenpaw.hub.models import RuntimeSpec, RuntimeState
from qwenpaw.utils.io_utils import write_json_atomic


def runtime_client(record, vault):
    token = vault.get_runtime_secret(
        tenant_id=record.tenant_id,
        runtime_id=record.runtime_id,
        name="QWENPAW_RUNTIME_INTERNAL_TOKEN",
    )
    return httpx.Client(
        base_url=f"http://{record.host}:{record.port}/api/",
        headers={"X-QwenPaw-Runtime-Token": token},
        trust_env=False,
        timeout=30,
    )


def ready(client):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if client.get("healthz").is_success:
            return
        time.sleep(0.2)
    raise TimeoutError("runtime startup")


def configure_mcp(workspace, enabled):
    """Update the native driver card while stopped, preserving secret refs."""
    path = card_path(workspace / "drivers", "lab", "mcp")
    if path.exists():
        card = load_card(path)
        if card.enabled == enabled:
            return
        card.enabled = enabled
    elif enabled:
        card = build_mcp_driver_card(
            "lab",
            {
                "name": "lab",
                "command": sys.executable,
                "args": [
                    str(workspace.parents[1] / "plugin_peer.py"),
                    "stdio",
                    "0",
                    "unused",
                ],
            },
            "",
        )
    else:
        return
    dump_card(card, path)


def await_peer(fetch):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        response = fetch()
        if response.is_success and any(
            tool["name"] == "process_info" for tool in response.json()
        ):
            break
        time.sleep(0.2)
    else:
        raise TimeoutError("MCP discovery")


def create_lab(root, transport):
    hub = create_hub_app(root_dir=root, model_transport=transport)
    # Mount the original Hub after the lab routes, sharing its lifespan.
    app = FastAPI(lifespan=hub.router.lifespan_context)
    state = hub.state
    service = state.runtime_service
    catalog = state.model_catalog
    vault = state.auth_service.credential_vault
    connect = catalog.store.connect
    with connect() as db:
        db.executescript(
            """
        CREATE TABLE templates(name TEXT PRIMARY KEY, body TEXT);
        CREATE TABLE members(
            uid TEXT PRIMARY KEY, template TEXT, status TEXT,
            extra INTEGER DEFAULT 0, tool INTEGER DEFAULT 1,
            skill INTEGER DEFAULT 1, mcp INTEGER DEFAULT 1
        );
        """,
        )

    def member(uid):
        with connect() as db:
            row = db.execute(
                "SELECT body,extra,tool,skill,mcp FROM members "
                "JOIN templates ON template=name WHERE uid=?",
                (uid,),
            ).fetchone()
            if not row:
                raise HTTPException(403)
            return json.loads(row["body"]), row

    # P0 varies capabilities independently of the shipping P1 template store.
    credentials = service.credential_provider

    def lab_credentials(record):
        template, _ = member(record.owner_user_id)
        return {
            **credentials(record),
            "QWENPAW_HUB_TEMPLATE": json.dumps(
                {
                    "language": template["language"],
                    "prompt": template["prompt"],
                },
            ),
        }

    service.credential_provider = lab_credentials

    def sync(uid):
        try:
            result = apply(uid)
        except (OSError, ValueError, httpx.HTTPError, RuntimeError) as exc:
            result = "failed: " + type(exc).__name__ + " during runtime sync"
        with connect() as db:
            db.execute(
                "UPDATE members SET status=? WHERE uid=?",
                (result, uid),
            )
        return result

    def apply(uid):
        template, prefs = member(uid)
        slot = publish_models(uid, template, prefs["extra"])
        records = service.list(uid)
        if records:
            (record,) = records
        else:
            record = initialize(uid)
        return deploy(record, template, prefs, slot)

    def publish_models(uid, template, extra):
        models = {
            row["name"]: row for row in catalog.rows("hub_managed_models")
        }
        pro = models["Pro"]
        granted = template["pro"] or bool(extra)
        if (uid in pro["user_ids"]) != granted:
            update = pro.copy()
            users = set(update["user_ids"])
            if granted:
                users.add(uid)
            else:
                users.remove(uid)
            update["user_ids"] = sorted(users)
            model_id = update.pop("id")
            catalog.save_model(ModelBody(**update), model_id)
        state.model_budgets.set_limit(
            uid,
            BudgetBody(token_limit=template["limit"]),
        )
        return {
            "provider_id": "hub-managed",
            "model": models["Pro" if template["pro"] else "Flash"]["id"],
        }

    def initialize(uid):
        record = service.create(
            RuntimeSpec(
                "personal-" + uid[:24],
                "personal-" + uid,
                uid,
                metadata={"hub_default": True},
            ),
        )
        work = record.working_dir
        # The sandbox must reach the local gateway directly on proxy hosts.
        vault.put(
            tenant_id=record.tenant_id,
            scope="tenant",
            name="NO_PROXY",
            value="127.0.0.1,localhost",
        )
        shutil.copy(
            Path(__file__).resolve().parents[1]
            / "fixtures/mcp/plugin_peer.py",
            work,
        )
        shutil.copytree(
            Path(__file__).resolve().parents[2] / "plugins/protocol/mcp",
            work / "plugins/qwenpaw-mcp",
        )
        write_json_atomic(
            work / "config.json",
            {
                "agents": {"profiles": {}, "create_qa_agent": False},
                "plugins": {"qwenpaw-mcp": {"enabled": True}},
            },
        )
        return service.start(record.runtime_id)

    def deploy(record, template, prefs, slot):
        running = record.state == RuntimeState.RUNNING
        enabled = bool(template["mcp"] and prefs["mcp"])
        if running:
            with runtime_client(record, vault) as client:
                ready(client)
            service.stop(record.runtime_id)
        workspace = record.working_dir / "workspaces/default"
        configure_mcp(workspace, enabled)
        path = workspace / "agent.json"
        config = json.loads(path.read_text())
        config.update(active_model=slot)
        tool = bool(template["tool"] and prefs["tool"])
        config["tools"]["builtin_tools"]["get_current_time"]["enabled"] = tool
        skill = bool(template["mandatory"] or prefs["skill"])
        if (
            skill
            != read_skill_manifest(workspace)["skills"]["docx"]["enabled"]
        ):
            skills = SkillService(workspace)
            update = skills.enable_skill if skill else skills.disable_skill
            if not update("docx")["success"]:
                raise ValueError("skill update failed")
        write_json_atomic(path, config)
        if not running:
            return "pending"
        record = service.start(record.runtime_id)
        with runtime_client(record, vault) as client:
            ready(client)

            def get(path):
                return client.get(path).raise_for_status().json()

            if enabled:
                await_peer(lambda: client.get("mcp/tools/lab"))
            if (
                get("models/active")["active_llm"] != slot
                or get("workspace/files/SOUL.md")["content"]
                != template["prompt"]
                or get("workspace/language")["language"]
                != template["language"]
                or not any(
                    t["name"] == "get_current_time" and t["enabled"] == tool
                    for t in get("tools")
                )
                or not any(
                    t["name"] == "docx" and t["enabled"] == skill
                    for t in get("skills")
                )
                or any(m["key"] == "lab" and m["enabled"] for m in get("mcp"))
                != enabled
            ):
                raise ValueError("runtime readback mismatch")
        return "verified"

    def identity(request):
        scheme, _, token = request.headers.get("authorization", "").partition(
            " ",
        )
        user = (
            state.auth_service.verify_token(token)
            if scheme == "Bearer"
            else None
        )
        if not user:
            raise HTTPException(401)
        return user

    def admin(request):
        if not identity(request).is_admin:
            raise HTTPException(403)

    @app.post("/api/p0/me/credential")
    def matches(body: dict, request: Request):
        user = identity(request)
        (record,) = service.list(user.user_id)
        return (
            vault.get(
                tenant_id=record.tenant_id,
                scope="tenant",
                name=body["name"],
            )
            == body["value"]
        )

    @app.put("/api/p0/templates/{name}")
    def save(name: str, body: dict, request: Request):
        admin(request)
        with connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO templates VALUES (?,?)",
                (name, json.dumps(body)),
            )
            users = db.execute(
                "SELECT uid FROM members WHERE template=?",
                (name,),
            ).fetchall()
        return {row["uid"]: sync(row["uid"]) for row in users}

    @app.put("/api/p0/members/{uid}")
    def bind(uid: str, body: dict, request: Request):
        admin(request)
        with connect() as db:
            db.execute(
                "INSERT INTO members(uid,template) VALUES (?,?) "
                "ON CONFLICT(uid) DO UPDATE SET template=excluded.template,extra=0 "
                "WHERE template!=excluded.template",
                (uid, body["template"]),
            )
        return sync(uid)

    @app.put("/api/p0/members/{uid}/extra")
    def grant(uid: str, request: Request):
        admin(request)
        with connect() as db:
            db.execute("UPDATE members SET extra=1 WHERE uid=?", (uid,))
        return sync(uid)

    @app.get("/api/p0/members/{uid}")
    def status(uid: str, request: Request):
        admin(request)
        with connect() as db:
            return db.execute(
                "SELECT status FROM members WHERE uid=?",
                (uid,),
            ).fetchone()[0]

    @app.post("/api/p0/members/{uid}/retry")
    def retry(uid: str, request: Request):
        admin(request)
        return sync(uid)

    @hub.middleware("http")
    async def restrict(request, call_next):
        path = request.url.path.removeprefix("/api/")
        if request.method == "GET" or path in {"auth/login", "auth/register"}:
            return await call_next(request)
        try:
            user = identity(request)
            if user.is_admin:
                return await call_next(request)
            uid = user.user_id
            template, _ = member(uid)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, exc.status_code)
        allowed = {
            "console/chat/task",
            "hub/credentials",
            "workspace/files/PROFILE.md",
            "workspace/files/MEMORY.md",
            "workspace/files/notes.md",
        }
        preference = None
        if path == "models/active" and request.method == "PUT":
            body = await request.json()
            if body["provider_id"] == "hub-managed" and any(
                m["id"] == body["model"]
                for m in catalog.member_catalog(uid)["models"]
            ):
                allowed.add(path)
        if not template["mandatory"] and path in {
            "skills/docx/enable",
            "skills/docx/disable",
        }:
            preference = "skill"
        if template["tool"] and path == "tools/get_current_time/toggle":
            preference = "tool"
        if template["mcp"]:
            if path == "mcp/toggle/lab":
                preference = "mcp"
            if path == "mcp/lab" and request.method == "PUT":
                payload = await request.json()
                if set(payload) == {"env"} and set(payload["env"]) == {
                    "MCP_CONTROLLED_ENV",
                }:
                    allowed.add(path)
        if not preference and path not in allowed:
            return JSONResponse({"detail": "Managed by template"}, 403)
        response = await call_next(request)
        if preference and response.status_code == 200:
            with connect() as db:
                if preference == "skill":
                    db.execute(
                        "UPDATE members SET skill=? WHERE uid=?",
                        (path.endswith("/enable"), uid),
                    )
                else:
                    db.execute(
                        f"UPDATE members SET {preference}=1-{preference} WHERE uid=?",
                        (uid,),
                    )
        return response

    app.mount("/", hub)
    return app
