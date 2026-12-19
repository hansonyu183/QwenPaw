# -*- coding: utf-8 -*-
"""Issue #5. Run only with native Local isolation and disposable Hub data."""
import json
import os
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from . import zagent_hub


class Member:
    def __init__(self, client, login):
        self.client = client
        self.headers = {"Authorization": "Bearer " + login["token"]}
        self.uid = login["user"]["user_id"]

    def call(self, path, body=None, method=None, *, denied=False):
        verb = method or ("POST" if body is not None else "GET")
        r = self.client.request(
            verb,
            "/api/" + path,
            headers=self.headers,
            json=body,
        )
        print(
            self.uid[:6],
            verb,
            path.partition("?")[0],
            r.status_code,
            flush=True,
        )
        if denied:
            assert r.status_code == 403
            return None
        r.raise_for_status()
        return r.json() if r.content else None

    def environment(self, user, **changes):
        path = f"hub/admin/users/{user.uid}/environment"
        current = self.call(path)
        if not changes:
            return current
        return self.call(
            path,
            dict(revision=current["revision"], changes=changes),
            "PUT",
        )

    def agent(self):
        (item,) = self.call("hub/agents")["agents"]
        return item

    def reassign(self, user, key):
        rid = user.agent()["agent_id"]
        self.call(
            f"hub/agents/{rid}?user_id={user.uid}",
            dict(template_id=key, grant=True),
            "PATCH",
        )
        self.call(
            f"hub/admin/users/{user.uid}/grants",
            dict(template_ids=[key], primary_template_id=key, confirm_count=0),
            "PUT",
        )

    def runtime(self):
        (record,) = self.call("hub/runtimes")["items"]
        assert record["owner_user_id"] == self.uid
        print(record["runtime_id"], record["pid"], record["state"])
        return record

    def usage(self):
        return self.call("hub/me/usage")["member"]

    def chat(self, calls, model, text="Hello"):
        start = len(calls)
        before = self.usage()
        path = "console/chat/task"
        task = self.call(
            path,
            {
                "channel": "console",
                "user_id": self.uid,
                "session_id": "console:" + uuid4().hex,
                "input": [
                    {
                        "role": "user",
                        "type": "message",
                        "content": [{"type": "text", "text": text}],
                    },
                ],
                "request_context": {"approval_level": "off"},
            },
        )
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            time.sleep(0.3)
            result = self.call(path + "/" + task["task_id"])
            if result["status"] == "finished":
                break
        else:
            pytest.fail("chat did not finish")
        assert result["result"]["status"] == "completed"
        observed = calls[start:]
        assert observed and all(c["model"] == model for c in observed)
        after = self.usage()
        print(model, len(observed), after["actual"])
        assert (
            after["actual"]
            == before["actual"] + 13 * len(observed)
            == after["charged"]
        )
        return observed


def upstream(request, calls) -> httpx.Response:
    body = json.loads(request.content)
    calls.append(body)

    chunk = {
        "id": "chatcmpl-p0",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": body["model"],
    }
    delta: dict = {"role": "assistant", "content": "ok"}
    last = body["messages"][-1]
    message = str(last) if last["role"] == "user" else ""
    tool, arguments = "", {}
    if "CALL_PEER" in message:
        tool = "lab__process_info"
    elif "CALL_READ" in message:
        tool = "read_file"
        arguments = {
            "file_path": "PROFILE.md" if "OTHER" in message else "SOUL.md",
        }
    elif "CALL_SKILL" in message:
        tool = "execute_shell_command"
        arguments = {
            "command": 'if [ -n "$MANUAL_KEY" ]; then echo present; else echo absent; fi',
            "cwd": "." if "OTHER" in message else "skills/manual",
        }
    if tool:
        delta = {
            "role": "assistant",
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_lab",
                    "type": "function",
                    "function": {
                        "name": tool,
                        "arguments": json.dumps(arguments),
                    },
                },
            ],
        }
    choice = {"index": 0, "delta": delta, "finish_reason": None}
    usage = {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}
    parts: list[dict] = [
        dict(chunk, choices=[choice]),
        dict(
            chunk,
            choices=[
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": "tool_calls" if tool else "stop",
                },
            ],
        ),
        dict(chunk, choices=[], usage=usage),
    ]
    stream = (
        "".join("data: " + json.dumps(p) + "\n\n" for p in parts)
        + "data: [DONE]\n\n"
    )
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=stream,
    )


def personal_data(admin, user):
    return (
        [
            user.call(f"workspace/files/{file}.md")["content"]
            for file in ("notes", "PROFILE", "MEMORY")
        ],
        admin.environment(user)["keys"],
    )


def tools(call):
    return {t["function"]["name"] for t in call["tools"]}


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_template_onboarding(tmp_path):
    from qwenpaw.hub.config import HubConfig
    from qwenpaw.hub.control_app import create_hub_app

    config = HubConfig()
    config.control_plane.registration.mode = "invite"
    hub = create_hub_app(root_dir=tmp_path, hub_config=config)
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:

        def login(name, **extra):
            credentials = {"username": name, "password": uuid4().hex}
            if name == "alice":
                admin.call("hub/admin/users", credentials)
                path = "login"
            else:
                path = "register"
            response = client.post(
                "/api/auth/" + path,
                json={**credentials, **extra},
            )
            return Member(client, response.raise_for_status().json())

        admin = login("owner")
        url = "hub/admin/templates"
        (base,) = admin.call(url)
        body = {"name": "Office", "language": "en", "prompt": "first"}
        key = admin.call(url, body)["id"]
        code = admin.call(
            "hub/admin/invite-batches",
            {
                "template_id": key,
                "request_id": uuid4().hex,
            },
        )["codes"][0]["code"]
        admin.call(
            url + "/" + key,
            {
                **next(t for t in admin.call(url) if t["id"] == key),
                "prompt": "current",
            },
            "PUT",
        )
        a = login("alice")
        b = login("bob", invite_code=code)

        def snapshot(user):
            return (
                [agent["id"] for agent in user.call("agents")["agents"]],
                user.call("workspace/language")["language"],
                user.call("workspace/files/SOUL.md")["content"],
            )

        assert snapshot(a) == (["default"], base["language"], base["prompt"])
        assert snapshot(b) == (["default"], "en", "current")
        assert a.runtime()["pid"] != b.runtime()["pid"]
        for user in (a, b):
            for file in ("PROFILE", "MEMORY", "notes"):
                user.call(
                    f"workspace/files/{file}.md",
                    {"content": user.uid},
                    "PUT",
                )
            admin.environment(user, PERSONAL_KEY=uuid4().hex)

        def protected_state():
            return (
                a.runtime()["runtime_id"],
                [item["name"] for item in a.call("console/skills")],
                [item["id"] for item in a.call("models?view=stored")],
                snapshot(a),
                snapshot(b),
                admin.call(url),
            )

        before = protected_state()
        for path, method, data in [
            ("hub/runtimes", "POST", {"runtime_id": "extra"}),
            ("agents", "POST", {"name": "extra"}),
            ("agents/default/copy", "POST", {"name": "copy"}),
            ("agents/default", "DELETE", None),
            ("skills", "POST", {"name": "extra", "content": "example"}),
            (
                "models/custom-providers",
                "POST",
                {"id": "extra", "name": "Extra"},
            ),
            ("workspace/files/SOUL.md", "PUT", {"content": "changed"}),
            (
                "workspace/file-content?root=workspace&path=SOUL.md",
                "PUT",
                {"content": "changed"},
            ),
            (
                "hub/admin/grants",
                "PUT",
                {"template_ids": [base["id"]], "user_ids": [b.uid]},
            ),
        ]:
            a.call(path, data, method, denied=True)
        assert protected_state() == before
        data_before = [personal_data(admin, user) for user in (a, b)]
        pid_b = b.runtime()["pid"]
        admin.reassign(a, key)
        assert snapshot(a) == (["default"], "en", "current")
        assert b.runtime()["pid"] == pid_b
        admin.reassign(a, base["id"])
        admin.reassign(b, base["id"])
        a.call("hub/me/runtime/restart", {})
        for user in (a, b):
            assert snapshot(user) == (
                ["default"],
                base["language"],
                base["prompt"],
            )
            user.runtime()
        assert [personal_data(admin, user) for user in (a, b)] == data_before


def configure_models(admin):
    conn = admin.call(
        "hub/admin/model-connections",
        {
            "name": "lab",
            "quota_scope": "lab",
            "base_url": "http://lab.invalid/v1",
            "api_key": uuid4().hex,
        },
    )
    models = {}
    for name in ["Flash", "Pro"]:
        models[name] = admin.call(
            "hub/admin/models",
            {
                "name": name,
                "connection_id": conn["id"],
                "upstream_model": name,
                "all_members": name == "Flash",
                "input_token_limit": 64000,
                "output_token_limit": 1024,
                "budget_verified": True,
                "supports_tool_calling": True,
            },
        )["id"]
    policy = admin.call("hub/admin/model-policy")
    admin.call(
        "hub/admin/model-policy",
        {
            "revision": policy["revision"],
            "default_model_id": models["Flash"],
        },
        "PUT",
    )
    return models


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_agent_grants_and_runtime_isolation(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app

    calls = []
    hub = create_hub_app(
        root_dir=tmp_path,
        model_transport=httpx.MockTransport(lambda r: upstream(r, calls)),
    )
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        admin = Member(
            client,
            client.post(
                "/api/auth/register",
                json={"username": "owner", "password": uuid4().hex},
            )
            .raise_for_status()
            .json(),
        )

        def member(name):
            login = {"username": name, "password": uuid4().hex}
            admin.call("hub/admin/users", login)
            return Member(
                client,
                client.post("/api/auth/login", json=login)
                .raise_for_status()
                .json(),
            )

        a, b = member("alice"), member("bob")
        models = configure_models(admin)
        admin.environment(a, NO_PROXY="127.0.0.1,localhost")
        url = "hub/agents"
        (first,) = a.call(url)["agents"]
        base = first["template_id"]
        office, finance = [
            admin.call(
                "hub/admin/templates",
                dict(
                    name=name,
                    language="en",
                    prompt=name,
                    policy=dict(
                        model_ids=[models["Pro"]],
                        default_model_id=models["Pro"],
                        token_limit=0,
                    ),
                ),
            )["id"]
            for name in ("Office", "Finance")
        ]
        target = "?user_id=" + a.uid
        body = dict(name="Analyst", template_id=finance)
        a.call(url, body, denied=True)
        a.call(url, dict(body, grant=True), denied=True)
        b.call(url + target, denied=True)
        admin.call(
            "hub/admin/grants",
            dict(user_ids=[a.uid, b.uid], template_ids=[office, office]),
            "PUT",
        )
        assert len(a.call(url)["agents"]) == 1
        admin.call(url + target, dict(body, grant=True))
        second = a.call(url)["agents"][-1]["agent_id"]
        shared = a.runtime()
        assert shared["runtime_id"] == first["runtime_id"] != second
        assert {item["runtime_id"] for item in a.call(url)["agents"]} == {
            shared["runtime_id"],
        }
        b.call(url + "/" + second, dict(enabled=False), "PATCH", denied=True)
        a.headers["X-Hub-Agent-Id"] = second
        assert a.call("workspace/files/SOUL.md")["content"] == "Finance"
        a.call("workspace/files/notes.md", {"content": "private"}, "PUT")
        a.chat(calls, "Pro")
        job = a.call(
            "cron/jobs",
            dict(
                name="Finance",
                task_type="text",
                text="test",
                schedule=dict(cron="1 2 3 4 *"),
                dispatch=dict(
                    target=dict(user_id=a.uid, session_id="private"),
                ),
            ),
        )
        a.call(url, dict(body, name="Copy", copy_from=second, enabled=False))
        copy = a.call(url)["agents"][-1]["agent_id"]
        a.headers["X-Hub-Agent-Id"] = first["agent_id"]
        assert a.call("workspace/files/SOUL.md")["content"] != "Finance"
        assert not any(j["id"] == job["id"] for j in a.call("cron/jobs"))
        a.chat(calls, "Flash")
        used = a.usage()["actual"]
        grants = "hub/admin/users/" + a.uid + "/grants"
        admin.call(
            grants,
            dict(template_ids=[base, office], confirm_count=2),
            "PUT",
        )
        assert a.runtime()["pid"] == shared["pid"]
        a.headers["X-Hub-Agent-Id"] = second
        a.call("workspace/files/notes.md", denied=True)
        admin.call(grants, dict(template_ids=[base, office, finance]), "PUT")
        assert a.call("workspace/files/notes.md")["content"] == "private"
        assert any(j["id"] == job["id"] for j in a.call("cron/jobs"))
        assert a.usage()["actual"] == used
        assert not a.call(url)["agents"][-1]["enabled"]
        a.call(url + "/" + copy, method="DELETE")
        a.call(url + "/" + first["agent_id"], dict(enabled=False), "PATCH")
        assert a.runtime()["pid"] == shared["pid"]
        assert a.call("workspace/files/notes.md")["content"] == "private"
        a.call("hub/me/runtime/restart", {})
        assert a.call("workspace/files/notes.md")["content"] == "private"
        a.chat(calls, "Pro")
        a.call(url + "/" + first["agent_id"], dict(enabled=True), "PATCH")
        admin.call(grants, dict(template_ids=[], confirm_count=2), "PUT")
        assert a.call(url)["primary_template_id"] is None
        a.call(url, body, denied=True)


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_legacy_personal_runtime_upgrade(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app

    from qwenpaw.hub.config import HubConfig

    config = HubConfig()
    config.control_plane.registration.mode = "invite"
    calls = []
    transport = httpx.MockTransport(lambda r: upstream(r, calls))
    hub = create_hub_app(
        root_dir=tmp_path,
        model_transport=transport,
        hub_config=config,
    )
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        login = (
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json()
        )
        user = Member(client, login)
        configure_models(user)
        user.environment(user, NO_PROXY="127.0.0.1,localhost")
        user.call("workspace/files/notes.md", dict(content="retained"), "PUT")
        user.chat(calls, "Flash")
        used = user.usage()["actual"]
        rid = user.agent()["agent_id"]
        invite = user.call(
            "hub/admin/invite-batches",
            dict(request_id=uuid4().hex),
        )["codes"][0]["code"]

    # Reproduce the legacy control plane around the real personal workspace.
    with hub.state.model_catalog.store.connect() as db:
        db.executescript(
            """
            CREATE TABLE hub_member_sync AS
                SELECT user_id,receipt,status,reason FROM hub_agent_sync JOIN hub_agents USING(agent_id);
            DROP VIEW hub_agent_policies;
            DROP TABLE hub_agent_sync;
            DROP TABLE hub_agents;
            DROP TABLE hub_grants;
        """,
        )
    for attempt in range(2):
        hub = create_hub_app(
            root_dir=tmp_path,
            model_transport=transport,
            hub_config=config,
        )
        with TestClient(hub, client=("127.0.0.1", 1234)) as client:
            user = Member(client, login)
            assert user.agent()["agent_id"] == rid
            assert (
                user.call("workspace/files/notes.md")["content"] == "retained"
            )
            assert user.usage()["actual"] == used
            if attempt == 1:
                client.post(
                    "/api/auth/register",
                    json=dict(
                        username="guest",
                        password=uuid4().hex,
                        invite_code=invite,
                    ),
                ).raise_for_status()


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_native_template_draft(tmp_path, monkeypatch):
    from qwenpaw.hub.control_app import create_hub_app

    calls = []
    hub = create_hub_app(
        root_dir=tmp_path,
        model_transport=httpx.MockTransport(lambda r: upstream(r, calls)),
    )
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        admin = Member(
            client,
            client.post(
                "/api/auth/register",
                json={"username": "owner", "password": uuid4().hex},
            )
            .raise_for_status()
            .json(),
        )
        url = "hub/admin/templates"
        models = configure_models(admin)
        (base,) = admin.call(url)
        draft = url + "/drafts/" + admin.call(url + "/drafts", {})["id"]
        admin.call(
            draft + "/api/skills",
            dict(
                name="discarded",
                content="---\nname: discarded\ndescription: Unpublished\n---\nDraft",
            ),
        )
        admin.call(draft, method="DELETE")
        assert admin.call(url) == [base]
        assert "skill/discarded" not in str(admin.call("hub/admin/resources"))
        assert (
            client.get(
                "/api/" + draft + "/api/skills",
                headers=admin.headers,
            ).status_code
            == 404
        )
        edit = dict(
            name="New",
            language="zh",
            prompt="Changed",
            is_default=True,
            baseline=base["baseline"],
        )
        admin.call(url + "/" + base["id"], edit, "PUT")
        assert (
            client.put(
                "/api/" + url + "/" + base["id"],
                headers=admin.headers,
                json=edit,
            ).status_code
            == 409
        )
        (current,) = admin.call(url)
        key = admin.call(url + "/drafts", {})["id"]
        api = url + "/drafts/" + key + "/api/"
        admin.call(
            api + "skills",
            dict(
                name="manual",
                content="---\nname: manual\ndescription: Team manual\n---\nHello",
            ),
        )
        admin.call(api + "skills/manual/enable", method="POST")
        admin.call("hub/admin/resources/import", dict(draft_id=key))
        import sys

        admin.call(
            "hub/admin/resources",
            dict(
                key="mcp/lab",
                definition=dict(
                    tools=["process_info"],
                    service=dict(
                        transport="stdio",
                        command=sys.executable,
                        args=["-c", zagent_hub.PEER],
                    ),
                ),
            ),
        )
        resources = {r["key"]: r for r in admin.call("hub/admin/resources")}
        grants = {
            resources[k]["id"]: dict(
                enabled=True,
                revision=resources[k]["revision"],
                **settings,
            )
            for k, settings in {
                "channel/console": {"show_thinking": False},
                "tool/get_current_time": {},
                "skill/manual": {},
                "mcp/lab": {"allowed_tools": ["process_info"]},
            }.items()
        }
        copy = admin.call(
            url,
            dict(
                name="Copy",
                prompt="Test",
                language="en",
                source=current["id"],
                baseline=current["baseline"],
                grants=grants,
            ),
        )["id"]
        copied = next(t for t in admin.call(url) if t["id"] == copy)
        assert (
            not copied["is_default"]
            and not copied["user_ids"]
            and not copied["agent_count"]
        )
        login = dict(username="alice", password=uuid4().hex)
        admin.call("hub/admin/users", dict(login, template_id=copy))
        alice = Member(
            client,
            client.post("/api/auth/login", json=login)
            .raise_for_status()
            .json(),
        )
        admin.environment(alice, NO_PROXY="127.0.0.1,localhost")
        for path in (
            "skills",
            "tools",
            "mcp",
            "agents/default/tools",
            "mcp-plugin",
        ):
            alice.call(path, denied=True)
        assert "manual" in [s["name"] for s in alice.call("console/skills")]
        assert alice.call("workspace/language")["language"] == "en"
        assert "get_current_time" in tools(alice.chat(calls, "Flash")[0])
        assert any(
            "template-peer-response" in str(call)
            for call in alice.chat(calls, "Flash", "CALL_PEER")
        )
        assert alice.agent()["sync"] == "verified"
        running = alice.runtime()
        admin.call(url + "/" + copy, {**copied, "description": "Info"}, "PUT")
        assert alice.runtime()["pid"] == running["pid"]

        def latest():
            return next(t for t in admin.call(url) if t["id"] == copy)

        target = url + "/" + copy
        policy = dict(
            model_ids=[models["Pro"]],
            default_model_id=models["Pro"],
            token_limit=100000,
        )
        admin.call(target, {**latest(), "policy": policy}, "PUT")
        assert alice.agent()["sync"] == "verified"
        assert alice.runtime()["pid"] == running["pid"]
        assert alice.usage()["token_limit"] == 100000
        alice.chat(calls, "Pro")
        edit = latest()
        edit["grants"][resources["channel/console"]["id"]][
            "show_thinking"
        ] = True
        admin.call(target, edit, "PUT")
        assert alice.runtime()["pid"] == running["pid"]
        assert alice.agent()["sync"] == "verified"
        admin.call(target, {**latest(), "prompt": "Updated"}, "PUT")
        assert alice.runtime()["pid"] != running["pid"]
        assert alice.call("workspace/files/SOUL.md")["content"] == "Updated"
        first = alice.agent()["agent_id"]
        second = alice.call(
            "hub/agents",
            dict(name="Second", template_id=copy),
        )["agent_id"]
        paused = alice.call(
            "hub/agents",
            dict(name="Later", template_id=copy, enabled=False),
        )["agent_id"]
        from qwenpaw.hub.member_sync import MemberSync

        verify = MemberSync.verify

        def disconnected(self, record, agent_id, *args, **kwargs):
            if agent_id == second:
                raise OSError("disconnected")
            return verify(self, record, agent_id, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(MemberSync, "verify", disconnected)
            result = client.put(
                "/api/" + target,
                headers=admin.headers,
                json={**latest(), "prompt": "Revised"},
            )
            assert result.status_code == 503
            assert list(result.json()["detail"]["restart_failed"]) == [second]
        assert latest()["sync"] == {
            first: "verified",
            second: "failed",
            paused: "pending",
        }
        admin.call(url + "/agents/" + second + "/retry", method="POST")
        assert latest()["sync"][second] == "verified"
        assert any(
            e["action"] == "agent.retry" and e["resource_id"] == second
            for e in admin.call("hub/admin/audit")["items"]
        )
        alice.call("hub/agents/" + paused, dict(enabled=True), "PATCH")
        alice.headers["X-Hub-Agent-Id"] = paused
        assert alice.call("workspace/files/SOUL.md")["content"] == "Revised"


def test_upgrade_template_exceptions(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app

    hub = create_hub_app(root_dir=tmp_path)
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        login = (
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json()
        )
        admin = Member(client, login)
        models = configure_models(admin)
        admin.call(
            "hub/admin/users",
            dict(username="bob", password=uuid4().hex),
        )
        path = "hub/admin/templates"
        (base,) = admin.call(path)
        rid = admin.agent()["agent_id"]
        from qwenpaw.hub.models import RuntimeSpec

        runtime = hub.state.runtime_service.create(
            RuntimeSpec(rid, "personal-" + admin.uid, admin.uid),
        )
        native = runtime.working_dir / "workspaces/default/agent.json"
        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_text(
            json.dumps(
                {
                    "channels": {
                        "telegram": {
                            "enabled": True,
                            "bot_token": "private",
                            "bot_prefix": "Team",
                        },
                    },
                    "tools": {
                        "builtin_tools": {
                            "get_current_time": {
                                "enabled": True,
                                "async_execution": True,
                            },
                            "web_search": {
                                "enabled": False,
                                "config": {
                                    "provider": "tavily",
                                    "api_key": "private",
                                },
                            },
                        },
                    },
                },
            ),
        )
    store = hub.state.model_catalog.store
    with store.connect() as db:
        db.executescript(
            """
        DROP TABLE hub_resource_credentials;
        DROP TABLE hub_resources;
        DROP TABLE hub_template_resources;
        CREATE TABLE IF NOT EXISTS hub_capabilities(key TEXT PRIMARY KEY,definition TEXT);
        CREATE TABLE IF NOT EXISTS hub_member_exceptions(user_id TEXT PRIMARY KEY,delta TEXT);
        """,
        )
        db.execute(
            "INSERT OR REPLACE INTO hub_template_policies VALUES(?,?)",
            (
                base["id"],
                json.dumps(
                    dict(
                        capabilities={
                            "tool/read_file": "required",
                            "tool/get_current_time": "allowed",
                            "tool/web_search": "allowed",
                        },
                        token_limit=10000,
                    ),
                ),
            ),
        )
        db.execute(
            "INSERT INTO hub_member_exceptions VALUES(?,?)",
            (
                admin.uid,
                json.dumps(
                    dict(
                        models={models["Flash"]: False, models["Pro"]: True},
                        capabilities={"tool/read_file": "forbidden"},
                    ),
                ),
            ),
        )
        db.execute(
            "INSERT INTO hub_capabilities VALUES('tool/read_file','{}')",
        )
    with pytest.raises(ValueError, match="Missing resource"):
        create_hub_app(root_dir=tmp_path)
    (backup,) = tmp_path.glob("*.pre-templates-*.bak")
    import sqlite3

    with sqlite3.connect(backup) as source, store.connect() as db:
        source.backup(db)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with store.connect() as db:
        db.execute(
            "INSERT INTO hub_capabilities VALUES('tool/get_current_time','{}'),('tool/web_search','{}')",
        )
    for _ in range(2):
        with TestClient(
            create_hub_app(root_dir=tmp_path),
            client=("127.0.0.1", 1234),
        ) as client:
            admin = Member(client, login)
            assert admin.agent()["agent_id"] == rid
            templates = admin.call(path)
            assert len(templates) == 2
            variant = next(t for t in templates if admin.uid in t["user_ids"])
            assert variant["user_ids"] == [admin.uid]
            assert variant["id"] != base["id"]
            assert [
                m["id"] for m in admin.call("hub/me/models")["models"]
            ] == [models["Pro"]]
            assert admin.usage()["token_limit"] == 10000

            resources = {
                r["key"]: r for r in admin.call("hub/admin/resources")
            }
            items = {
                k: variant["grants"][r["id"]]
                for k, r in resources.items()
                if r["id"] in variant["grants"]
            }
            assert items["channel/telegram"] == dict(
                enabled=True,
                bot_prefix="Team",
                revision=resources["channel/telegram"]["revision"],
            )
            assert "private" not in str(items)
            assert admin.agent()["channels"] == ["telegram"]
            assert items["tool/get_current_time"]["enabled"]
            assert items["tool/get_current_time"]["async_execution"]
            assert "tool/read_file" not in items
            assert items["tool/web_search"]["config"] == {"provider": "tavily"}
            assert not items["tool/web_search"]["enabled"]
    (saved,) = tmp_path.glob(
        f"*.pre-templates-*.files/{rid}/workspaces/default/agent.json",
    )
    native.unlink()
    native.write_bytes(saved.read_bytes())
    assert (
        json.loads(native.read_bytes())["tools"]["builtin_tools"][
            "web_search"
        ]["config"]["api_key"]
        == "private"
    )


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_user_environment_delivery(tmp_path, monkeypatch):
    import psutil
    from qwenpaw.hub.control_app import create_hub_app

    hub = create_hub_app(
        root_dir=tmp_path,
        model_transport=httpx.MockTransport(lambda req: upstream(req, [])),
    )
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        admin = Member(
            client,
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json(),
        )
        configure_models(admin)
        login = dict(username="alice", password=uuid4().hex)
        admin.call("hub/admin/users", login)
        a = Member(
            client,
            client.post("/api/auth/login", json=login)
            .raise_for_status()
            .json(),
        )
        first = a.agent()
        rid = first["agent_id"]
        admin.environment(a, SHARED_TEST="first")
        a.call("workspace/files/SOUL.md")
        a.call(
            "hub/agents",
            dict(name="Second", template_id=first["template_id"]),
        )
        second = a.call("hub/agents")["agents"][-1]["agent_id"]
        admin.call("workspace/files/SOUL.md")
        service = hub.state.runtime_service

        def value(runtime):
            return (
                psutil.Process(service.get(runtime).pid)
                .environ()
                .get("SHARED_TEST")
            )

        assert value(rid) == "first"
        assert value(admin.agent()["agent_id"]) is None
        assert a.runtime()["runtime_id"] == rid
        original = service.submit
        restarts = []

        def count(operation, target, **kwargs):
            if operation == "sync":
                restarts.append(target)
            return original(operation, target, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(service, "submit", count)
            result = admin.environment(a, SHARED_TEST="private-value")
        assert restarts == [rid]
        assert "private-value" not in str(result)
        assert {r["agent_id"]: r["sync"] for r in result["agents"]} == {
            rid: "verified",
            second: "verified",
        }
        assert value(rid) == "private-value"
        defaults = "hub/admin/environment"
        owner_id = admin.agent()["agent_id"]
        body = dict(
            revision=admin.call(defaults)["revision"],
            changes={"SHARED_TEST": "inherited"},
        )
        assert admin.call(defaults + "/preview", body) == [owner_id]
        assert value(owner_id) is None
        before = service.get(rid).pid
        admin.call(defaults, body, "PUT")
        assert value(owner_id) == "inherited"
        assert service.get(rid).pid == before
        assert value(rid) == "private-value"
        admin.call(f"hub/runtimes/{rid}/stop", {})
        admin.call(
            f"hub/admin/users/{a.uid}/environment",
            dict(
                revision=admin.environment(a)["revision"],
                changes={"SHARED_TEST": None},
                browser_experimental=False,
            ),
            "PUT",
        )
        assert service.get(rid).pid is None
        admin.call(f"hub/runtimes/{rid}/start", {})
        assert value(rid) == "inherited"
        admin.environment(a, SHARED_TEST="")
        assert value(rid) == ""
        assert a.call("healthz")["browser_experimental"] is False
        assert admin.call("healthz")["browser_experimental"] is True
        assert all(item["enabled"] for item in a.call("hub/agents")["agents"])
        assert "private-value" not in str(
            admin.call("hub/admin/audit?page_size=100"),
        )


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_agent_channels(tmp_path, wechat_peer):
    from qwenpaw.hub.control_app import create_hub_app

    hub = create_hub_app(root_dir=tmp_path)
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        admin = Member(
            client,
            client.post(
                "/api/auth/register",
                json=dict(
                    username="owner",
                    password=uuid4().hex,
                ),
            )
            .raise_for_status()
            .json(),
        )
        templates = "hub/admin/templates"
        admin.environment(admin, NO_PROXY="127.0.0.1,localhost")
        (base,) = admin.call(templates)
        draft = admin.call(templates + "/drafts", {"plugins": True})["id"]
        api = f"{templates}/drafts/{draft}/api/"
        admin.call(api + "plugins/install", dict(source="bundled:wechat"))
        admin.call(api + "plugins/install", dict(source="bundled:telegram"))
        admin.call("hub/admin/resources/import", dict(draft_id=draft))
        resources = {r["key"]: r for r in admin.call("hub/admin/resources")}
        grants = {
            resources[k]["id"]: dict(
                enabled=True,
                revision=resources[k]["revision"],
            )
            for k in ["channel/wechat", "channel/telegram"]
        }
        grants[resources["channel/telegram"]["id"]]["bot_prefix"] = "shared"
        admin.call(
            templates + "/" + base["id"],
            dict(base, grants=grants),
            "PUT",
        )
        rid = admin.agent()["agent_id"]
        admin.call("console/skills")

        def scope(runtime):
            return f"hub/admin/users/{admin.uid}/agents/{runtime}/api/config/channels"

        url = scope(rid)
        assert set(admin.call(url)) == {"telegram", "wechat"}
        login = dict(username="member", password=uuid4().hex)
        admin.call("hub/admin/users", login)
        member = Member(
            client,
            client.post("/api/auth/login", json=login)
            .raise_for_status()
            .json(),
        )
        member.call(url, denied=True)
        admin.call(url.replace(admin.uid, member.uid, 1), denied=True)
        member.call("config/channels", denied=True)
        values = dict(enabled=False, bot_token="private", bot_prefix="wrong")
        admin.call(url + "/telegram", values, "PUT")
        result = admin.call(url)
        assert "private" not in str(result)
        assert result["telegram"]["bot_prefix"] == "shared"
        channel = resources["channel/telegram"]
        admin.call(
            "hub/admin/resources/" + channel["id"],
            dict(
                revision=channel["revision"],
                enabled=True,
                definition=dict(
                    channel["definition"],
                    config=dict(bot_prefix="global", show_thinking=False),
                ),
            ),
            "PUT",
        )
        inherited = admin.call(url)["telegram"]
        assert inherited["bot_prefix"] == "shared"
        assert inherited["show_thinking"] is False
        current = admin.call(templates)[0]
        del current["grants"][channel["id"]]["bot_prefix"]
        admin.call(templates + "/" + base["id"], current, "PUT")
        assert admin.call(url)["telegram"]["bot_prefix"] == "global"
        assert admin.agent()["channels"] == ["telegram"]
        copy = admin.call(
            "hub/agents",
            dict(name="Copy", template_id=base["id"], copy_from=rid),
        )["agent_id"]
        assert not admin.call(scope(copy))["telegram"]["bot_token"]
        assert (
            client.put(
                "/api/" + scope(copy) + "/telegram",
                headers=admin.headers,
                json=values,
            ).status_code
            == 409
        )
        acl = url.removesuffix("config/channels") + "access-control"
        admin.call(
            acl + "/whitelist/add",
            dict(entries=[dict(channel="telegram", user_id="lab")]),
        )
        assert "lab" in admin.call(acl + "/telegram")["whitelist"]
        admin.call(
            acl + "/whitelist/add",
            dict(entries=[dict(channel="discord", user_id="lab")]),
            denied=True,
        )
        admin.call(url + "/telegram", method="DELETE")
        assert not admin.call(acl + "/telegram")["whitelist"]
        assert not admin.call(url)["telegram"]["bot_token"]

        peer, received = wechat_peer
        qr = admin.call(url + "/wechat/qrcode?base_url=" + peer)
        token = qr["poll_token"]
        poll = "/wechat/qrcode/status"
        headers = {**admin.headers, "X-Channel-Auth-Session": token}
        assert client.get(
            "/api/" + scope(copy) + poll,
            headers=headers,
        ).is_error
        result = (
            client.get("/api/" + url + poll, headers=headers)
            .raise_for_status()
            .json()
        )
        assert "lab-token" not in str(result)
        assert result["status"] == "confirmed"
        client.put(
            "/api/" + url + "/wechat",
            headers=headers,
            json=dict(result["credentials"], enabled=True),
        ).raise_for_status()
        assert received.wait(20)
        assert admin.call(url + "/wechat/health")["status"] == "healthy"
        profile = (
            hub.state.runtime_service.get(rid).working_dir
            / "workspaces/default/agent.json"
        )
        assert "lab-token" not in profile.read_text()
        for _ in range(40):
            if "wechat" in str(admin.call("chats?hub_agent_id=" + rid)):
                break
            time.sleep(0.25)
        else:
            pytest.fail("No WeChat session")
        assert "wechat" not in str(admin.call("chats?hub_agent_id=" + copy))
        assert "lab-token" not in str(
            admin.call("agents/default?hub_agent_id=" + rid),
        )

        service = hub.state.runtime_service
        runtime_id = admin.runtime()["runtime_id"]
        before = service.get(runtime_id).pid
        channel = resources["channel/wechat"]
        for enabled in (False, True):
            channel = admin.call(
                "hub/admin/resources/" + channel["id"],
                dict(
                    enabled=enabled,
                    revision=channel["revision"],
                    definition=channel["definition"],
                ),
                "PUT",
            )
            assert ("wechat" in admin.call(url)) == enabled
            assert service.get(runtime_id).pid == before

        def toggle(enabled):
            current = next(
                t for t in admin.call(templates) if t["id"] == base["id"]
            )
            current["grants"][resources["channel/wechat"]["id"]][
                "enabled"
            ] = enabled
            admin.call(templates + "/" + base["id"], current, "PUT")

        toggle(False)
        assert "wechat" not in admin.call(url)
        admin.call(url + "/wechat", dict(enabled=True), "PUT", denied=True)
        toggle(True)
        assert admin.call(url)["wechat"]["enabled"]
        other = admin.call(
            templates,
            dict(name="Other", language="en", prompt="Other"),
        )["id"]
        admin.call(
            "hub/agents/" + rid,
            dict(template_id=other, grant=True),
            "PATCH",
        )
        assert "wechat" not in admin.call(url)
        admin.call("hub/agents/" + rid, dict(template_id=base["id"]), "PATCH")
        assert admin.call(url)["wechat"]["enabled"]
        admin.call(url + "/wechat", dict(enabled=False), "PUT")
        toggle(False)
        toggle(True)
        assert not admin.call(url)["wechat"]["enabled"]
        for log in tmp_path.rglob("*.log"):
            text = log.read_text(errors="replace")
            assert token not in text and "lab-token" not in text


@pytest.fixture
def wechat_peer(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread, Event

    received = Event()

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, **values):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            from contextlib import suppress

            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(json.dumps(values).encode())

        def do_GET(self):
            if "get_bot_qrcode" in self.path:
                self.reply(
                    qrcode="test",
                    qrcode_img_content="https://login.test/scan",
                )
            else:
                self.reply(
                    status="confirmed",
                    bot_token="lab-token",
                    baseurl=address,
                )

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if "getupdates" in self.path:
                time.sleep(0.2)
                if not received.is_set():
                    received.set()
                    self.reply(
                        ret=0,
                        msgs=[
                            dict(
                                message_type=1,
                                from_user_id="lab",
                                context_token="lab-session",
                                item_list=[
                                    dict(type=1, text_item=dict(text="hello")),
                                ],
                            ),
                        ],
                    )
                    return
            self.reply(ret=0, msgs=[])

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        address = f"http://127.0.0.1:{server.server_port}"
        zagent_hub.allow_test_peer(monkeypatch, server.server_port)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield address, received
        finally:
            server.shutdown()
            thread.join()


def test_upgrade_channel_ownership_and_retry(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app
    from qwenpaw.hub.models import RuntimeSpec

    hub = create_hub_app(root_dir=tmp_path)
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        login = (
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json()
        )
        admin = Member(client, login)
        rid = admin.agent()["agent_id"]
        runtime = hub.state.runtime_service.create(
            RuntimeSpec(rid, "personal-" + admin.uid, admin.uid),
        )
        native = runtime.working_dir / "workspaces/default/agent.json"
        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_text(
            json.dumps(
                dict(
                    channels=dict(
                        discord=dict(enabled=False, bot_token="private"),
                    ),
                ),
            ),
        )
    store = hub.state.model_catalog.store
    with store.connect() as db:
        token_file = native.parent / "wechat/wechat_bot_token"
        token_file.parent.mkdir(exist_ok=True)
        token_file.write_text("private-wechat")
        from qwenpaw.hub.capabilities import store_resources

        store_resources(
            db,
            "default",
            {"channel/telegram": {"enabled": True, "dm_disabled": True}},
        )
        db.execute("DROP TABLE hub_resource_credentials")
        db.execute("DROP TABLE hub_resources")
        db.execute("DROP TABLE hub_migrations")
        db.execute("DELETE FROM hub_bindings")
        db.execute("UPDATE hub_agents SET enabled=0")
        db.execute("DELETE FROM hub_grants")
        db.execute("UPDATE runtimes SET owner_user_id='wrong'")
    with pytest.raises(ValueError, match="ownership mismatch"):
        create_hub_app(root_dir=tmp_path)
    with store.connect() as db:
        db.execute("UPDATE runtimes SET owner_user_id=?", (admin.uid,))
    for attempt in range(2):
        with TestClient(
            create_hub_app(root_dir=tmp_path),
            client=("127.0.0.1", 1234),
        ) as client:
            admin = Member(client, login)
            agent = admin.agent()
            if not attempt:
                assert not agent["authorized"]
                admin.call(
                    "hub/admin/grants",
                    dict(
                        user_ids=[admin.uid],
                        template_ids=[agent["template_id"]],
                    ),
                    "PUT",
                )
            assert admin.agent()["authorized"]
            assert agent["channels"] == ["discord", "wechat"]
            assert not admin.agent()["enabled"]
            templates = admin.call("hub/admin/templates")
            assert len(templates) == 2
            template = next(
                t for t in templates if t["id"] == agent["template_id"]
            )
            grants = template["grants"]
            assert "private-wechat" not in str(grants)
            resources = {
                r["key"]: r for r in admin.call("hub/admin/resources")
            }
            for key in ("channel/wechat", "channel/telegram"):
                resource = resources[key]
                assert grants[resource["id"]] == dict(
                    enabled=True,
                    revision=resource["revision"],
                )
            # Saving an upgraded template must preserve implicit providers.
            admin.call(
                "hub/admin/templates/" + template["id"],
                template,
                "PUT",
            )
            assert admin.call("hub/admin/templates") == templates
    (saved,) = tmp_path.glob(
        f"*.pre-channels-*.files/{rid}/workspaces/default/agent.json",
    )
    assert saved.read_bytes() == native.read_bytes()
    assert (
        saved.parent / "wechat/wechat_bot_token"
    ).read_bytes() == token_file.read_bytes()


def test_upgrade_browser_conflict_and_retry(tmp_path):
    from qwenpaw.hub.capabilities import store_resources
    from qwenpaw.hub.control_app import create_hub_app

    hub = create_hub_app(root_dir=tmp_path)
    path = "hub/admin/templates"
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        login = (
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json()
        )
        admin = Member(client, login)
        first = admin.agent()["template_id"]
        second = admin.call(
            path,
            dict(name="Finance", language="zh", prompt="Finance"),
        )["id"]
        admin.call(
            "hub/admin/grants",
            dict(user_ids=[admin.uid], template_ids=[second]),
            "PUT",
        )

    def legacy_browser(experimental):
        return {
            "tool/browser": dict(
                enabled=True,
                config=dict(experimental=experimental),
            ),
        }

    store = hub.state.model_catalog.store
    with store.connect() as db:
        db.executescript(
            """
            DROP TABLE hub_resource_credentials;
            DROP TABLE hub_resources;
            DELETE FROM hub_migrations WHERE name='shared-resources';
            """,
        )
        store_resources(db, first, legacy_browser(False))
        store_resources(db, second, legacy_browser(True))
    with pytest.raises(ValueError, match="Conflicting browser settings"):
        create_hub_app(root_dir=tmp_path)
    assert list(tmp_path.glob("*.pre-resources-*.bak"))
    with store.connect() as db:
        store_resources(db, second, legacy_browser(False))

    for _ in range(2):
        with TestClient(
            create_hub_app(root_dir=tmp_path),
            client=("127.0.0.1", 1234),
        ) as client:
            admin = Member(client, login)
            assert admin.environment(admin)["browser_experimental"] is False
            templates = admin.call(path)
            assert {t["id"] for t in templates} == {first, second}
            for template in templates:
                assert admin.uid in template["user_ids"]
                (grant,) = template["grants"].values()
                assert grant["enabled"]
                assert "experimental" not in grant.get("config", {})
