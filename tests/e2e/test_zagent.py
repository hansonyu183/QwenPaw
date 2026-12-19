# -*- coding: utf-8 -*-
"""Issue #5. Run only with native Local isolation and disposable Hub data."""
import base64
import io
import sys
import zipfile
from pathlib import Path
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
        print(self.uid[:6], verb, path, r.status_code, flush=True)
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

    def save(self, name, template):
        return self.call("p0/templates/" + name, template, "PUT")

    def bind(self, member, name):
        return self.call(
            "p0/members/" + member.uid,
            {"template": name},
            "PUT",
        )

    def agent(self):
        (item,) = self.call("hub/agents")["agents"]
        return item

    def reassign(self, user, key):
        rid = user.agent()["runtime_id"]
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
    tool = body["messages"][-1]["role"] == "user" and "CALL_PEER" in str(
        body["messages"][-1],
    )
    read = body["messages"][-1]["role"] == "user" and "CALL_READ" in str(
        body["messages"][-1],
    )
    if read:
        tool = True
        file = (
            "PROFILE.md" if "OTHER" in str(body["messages"][-1]) else "SOUL.md"
        )
    if tool:
        delta = {
            "role": "assistant",
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_lab",
                    "type": "function",
                    "function": {
                        "name": "read_file" if read else "lab__process_info",
                        "arguments": json.dumps({"file_path": file})
                        if read
                        else "{}",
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


def has_docx_skill(call):
    return "docx" in str(call["messages"])


def verify_mcp_credential(b, calls):
    observed = b.chat(calls, "Pro", "CALL_PEER")
    assert len(observed) == 2
    (result,) = [
        json.loads(m["content"])
        for m in observed[-1]["messages"]
        if m["role"] == "tool"
    ]
    assert result["has_controlled_env"] is True
    assert result["cwd"] == b.runtime()["working_dir"]
    print("MCP credential verified", result["pid"])


def check_controls(a, b, calls):
    print("P0-03")
    a.call("skills/docx/disable", {})
    a.call("tools/get_current_time/toggle", {}, "PATCH")
    a.call("mcp/toggle/lab", {}, "PATCH", denied=True)
    b.call("skills/docx/disable", {}, denied=True)
    b.call("tools/get_current_time/toggle", {}, "PATCH", denied=True)
    time.sleep(1)
    rejected = a.chat(calls, "Flash", "CALL_PEER")
    disabled = rejected[0]
    assert len(rejected) == 2
    (denied_result,) = [
        m["content"] for m in rejected[1]["messages"] if m["role"] == "tool"
    ]
    assert "ToolNotFoundError" in denied_result
    assert not has_docx_skill(disabled)
    assert not {"get_current_time", "lab__process_info"} & tools(disabled)
    a.call("skills/docx/enable", {})
    a.call("tools/get_current_time/toggle", {}, "PATCH")
    b.call("mcp/toggle/lab", {}, "PATCH")
    time.sleep(1)
    enabled = a.chat(calls, "Flash")[0]
    assert has_docx_skill(enabled) and "get_current_time" in tools(enabled)
    assert "lab__process_info" not in tools(b.chat(calls, "Pro")[0])
    b.call("mcp/lab", {"env": {"MCP_CONTROLLED_ENV": "present"}}, "PUT")
    b.call("mcp/toggle/lab", {}, "PATCH")
    zagent_hub.await_peer(
        lambda: b.client.get("/api/mcp/tools/lab", headers=b.headers),
    )
    verify_mcp_credential(b, calls)

    print("P0-04")

    def snapshot():
        return (
            a.runtime()["runtime_id"],
            [x["id"] for x in a.call("agents")["agents"]],
            [x["name"] for x in a.call("skills")],
            [x["id"] for x in a.call("models?view=stored")],
            a.call("workspace/files/SOUL.md"),
            b.call("workspace/files/SOUL.md"),
            b.runtime()["pid"],
        )

    previous = snapshot()
    for path, body, verb in [
        ("hub/runtimes", {"runtime_id": "extra"}, "POST"),
        ("agents", {"name": "extra"}, "POST"),
        ("agents/default/copy", {"name": "copy"}, "POST"),
        ("agents/default", None, "DELETE"),
        (
            "skills",
            {
                "name": "extra",
                "content": "---\nname: extra\ndescription: Example\n---\nExample",
            },
            "POST",
        ),
        ("models/custom-providers", {"id": "extra", "name": "Extra"}, "POST"),
        ("workspace/files/SOUL.md", {"content": "changed"}, "PUT"),
        ("p0/members/" + b.uid, {"template": "office"}, "PUT"),
    ]:
        a.call(path, body, verb, denied=True)
    assert snapshot() == previous


def check_retry(a, b, admin, calls, finance, monkeypatch):
    print("P0-08")
    assert admin.bind(a, "finance") == "verified"
    assert "lab__process_info" in tools(a.chat(calls, "Pro")[0])
    finance.update(prompt="Finance-revoked", mcp=False)
    original = zagent_hub.runtime_client

    def disconnected(record, vault):
        if record.owner_user_id == a.uid:
            raise httpx.ConnectError("simulated disconnect")
        return original(record, vault)

    with monkeypatch.context() as patch:
        patch.setattr(zagent_hub, "runtime_client", disconnected)
        results = admin.save("finance", finance)
    print("sync", results[a.uid], results[b.uid])
    assert results[b.uid] == "verified" and "ConnectError" in results[a.uid]
    status = "p0/members/" + a.uid
    assert admin.call(status) == results[a.uid]
    assert "lab__process_info" not in tools(b.chat(calls, "Pro")[0])
    assert "lab__process_info" in tools(a.chat(calls, "Pro")[0])
    stable = b.runtime()["pid"]
    assert admin.call(status + "/retry", {}) == "verified"
    assert admin.call(status) == "verified"
    assert "lab__process_info" not in tools(a.chat(calls, "Pro")[0])
    assert b.runtime()["pid"] == stable


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_managed_personal_agents(tmp_path, monkeypatch):
    calls: list[dict] = []
    lab = zagent_hub.create_lab(
        tmp_path,
        httpx.MockTransport(lambda r: upstream(r, calls)),
    )
    with TestClient(lab, client=("127.0.0.1", 1234)) as client:

        def login(name):
            credentials = {"username": name, "password": uuid4().hex}
            if name != "admin":
                admin.call("hub/admin/users", credentials)
            path = "register" if name == "admin" else "login"
            r = client.post("/api/auth/" + path, json=credentials)
            r.raise_for_status()
            return Member(client, r.json())

        admin = login("admin")
        a, b = login("office"), login("finance")
        models = configure_models(admin)
        install_peer(admin)
        admin.call("hub/admin/capabilities/skill/docx", {}, "PUT")
        admin.call("hub/admin/capabilities/tool/get_current_time", {}, "PUT")
        office: dict = {
            "prompt": "Office-P0",
            "language": "zh",
            "limit": 1000000,
            "pro": False,
            "mandatory": False,
            "tool": True,
            "mcp": False,
        }
        finance: dict = {
            "prompt": "Finance-P0",
            "language": "en",
            "limit": 3000000,
            "pro": True,
            "mandatory": True,
            "tool": False,
            "mcp": True,
        }

        print("P0-01")
        admin.save("office", office)
        admin.save("finance", finance)
        for user, name, template in [
            (a, "office", office),
            (b, "finance", finance),
        ]:
            assert admin.bind(user, name) == "verified"
            record = user.runtime()
            admin.call("hub/runtimes/" + record["runtime_id"] + "/start", {})
            assert record["security_level"].startswith("isolated-local")
            assert record["pid"] and user.runtime()["pid"] == record["pid"]
            (agent,) = user.call("agents")["agents"]
            assert agent["id"] == "default"
            assert (
                user.call("workspace/language")["language"]
                == template["language"]
            )
            assert (
                user.call("workspace/files/SOUL.md")["content"]
                == template["prompt"]
            )
            assert user.usage()["token_limit"] == template["limit"]
        left, right = a.runtime(), b.runtime()
        assert all(
            left[key] != right[key]
            for key in ("runtime_id", "working_dir", "pid", "secret_dir")
        )
        print("P0-02")
        credentials = {}
        for user in (a, b):
            for file in ("notes", "PROFILE", "MEMORY"):
                user.call(
                    f"workspace/files/{file}.md",
                    {"content": file + user.uid},
                    "PUT",
                )
            credentials[user] = {
                "name": "KEY_" + user.uid.upper(),
                "value": uuid4().hex,
            }
            admin.environment(
                user,
                **{credentials[user]["name"]: credentials[user]["value"]},
            )
        chats = {}
        for user, name, template in [
            (a, "Flash", office),
            (b, "Pro", finance),
        ]:
            first = user.chat(calls, name)[0]
            assert template["prompt"] in str(first["messages"])
            assert has_docx_skill(first)
            assert ("get_current_time" in tools(first)) == template["tool"]
            assert ("lab__process_info" in tools(first)) == template["mcp"]
            chats[user] = user.call("chats")[0]["id"]
        pro = {
            "provider_id": "hub-managed",
            "model": models["Pro"],
            "scope": "agent",
            "agent_id": "default",
        }
        a.call("models/active", pro, "PUT", denied=True)
        b.call("models/active", pro, "PUT")
        b.chat(calls, "Pro")
        assert (
            admin.call("hub/admin/model-policy")["default_model_id"]
            == models["Flash"]
        )
        assert {m["id"] for m in a.call("hub/me/models")["models"]} == {
            models["Flash"],
        }
        assert {m["id"] for m in b.call("hub/me/models")["models"]} == set(
            models.values(),
        )
        before = a.usage()
        office.update(limit=1200000)
        assert admin.save("office", office) == {a.uid: "verified"}
        after = a.usage()
        assert (
            after["actual"] == before["actual"]
            and after["token_limit"] == 1200000
        )
        check_controls(a, b, calls)
        print("P0-05")
        a.call("skills/docx/disable", {})

        def update_office(**changes):
            old = a.runtime()["pid"]
            office.update(changes)
            assert admin.save("office", office) == {a.uid: "verified"}
            assert old != a.runtime()["pid"]
            assert (
                a.call("workspace/files/SOUL.md")["content"]
                == office["prompt"]
            )

        b_pid = b.runtime()["pid"]
        b_config = b.call("agents/default")
        update_office(prompt="Office-revised")
        assert not has_docx_skill(a.chat(calls, "Flash")[0])
        update_office(mandatory=True)
        assert has_docx_skill(a.chat(calls, "Flash")[0])
        assert (
            b.runtime()["pid"] == b_pid
            and b.call("agents/default") == b_config
        )

        print("P0-06")
        saved = {user: personal_data(admin, user) for user in (a, b)}
        usage = b.usage()
        route = "hub/runtimes/" + b.runtime()["runtime_id"]
        admin.call(route + "/stop", {})
        finance.update(prompt="Finance-revised", mcp=False)
        assert admin.save("finance", finance) == {b.uid: "pending"}
        assert b.runtime()["state"] == "stopped"
        admin.call(route + "/start", {})
        assert personal_data(admin, b) == saved[b] and b.usage() == usage
        resumed = b.chat(calls, "Pro")[0]
        assert finance["prompt"] in str(resumed["messages"])
        assert "lab__process_info" not in tools(resumed)
        finance.update(mcp=True)
        assert admin.save("finance", finance) == {b.uid: "verified"}

        print("P0-07")
        assert (
            admin.call("p0/members/" + a.uid + "/extra", {}, "PUT")
            == "verified"
        )
        a.call("models/active", pro, "PUT")
        a.chat(calls, "Pro")
        update_office(prompt="Office-final")
        a.call("models/active", pro, "PUT")
        a.chat(calls, "Pro")
        usage = a.usage()
        assert admin.bind(a, "finance") == "verified"
        assert a.call("models/active")["active_llm"]["model"] == models["Pro"]
        assert admin.bind(a, "office") == "verified"
        assert a.usage() == usage
        assert {m["id"] for m in a.call("hub/me/models")["models"]} == {
            models["Flash"],
        }
        a.call("models/active", pro, "PUT", denied=True)
        assert "lab__process_info" not in tools(a.chat(calls, "Flash")[0])
        for user, other in ((a, b), (b, a)):
            assert personal_data(admin, user) == saved[user]
            assert saved[user][0] == [
                file + user.uid for file in ("notes", "PROFILE", "MEMORY")
            ]
            assert (
                "KEY_" + user.uid.upper() in saved[user][1]
                and "KEY_" + other.uid.upper() not in saved[user][1]
            )
            assert user.call("p0/me/credential", credentials[user])
            assert not user.call("p0/me/credential", credentials[other])
            assert user.call("chats/" + chats[user])["messages"]
            r = client.get("/api/chats/" + chats[other], headers=user.headers)
            assert r.status_code == 404
            r = client.get(
                "/api/hub/runtimes/" + other.runtime()["runtime_id"],
                headers=user.headers,
            )
            assert r.status_code in (403, 404)
        verify_mcp_credential(b, calls)

        check_retry(a, b, admin, calls, finance, monkeypatch)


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
        admin.call(url + "/" + key, {**body, "prompt": "current"}, "PUT")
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
                [item["name"] for item in a.call("skills")],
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


def install_peer(admin):
    catalog = "hub/admin/capabilities"
    root = Path(__file__).resolve().parents[2]
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED) as archive:
        source = root / "plugins/protocol/mcp"
        for file in source.rglob("*"):
            if file.is_file() and "__pycache__" not in file.parts:
                archive.write(file, file.relative_to(source))
        archive.write(
            root / "tests/fixtures/mcp/plugin_peer.py",
            "peer.py",
        )
    plugin = "plugin/qwenpaw-mcp"
    admin.call(
        catalog + "/" + plugin,
        {"archive": base64.b64encode(package.getvalue()).decode()},
        "PUT",
    )
    admin.call(
        catalog + "/mcp/lab",
        {
            "service": {
                "command": sys.executable,
                "args": [
                    "plugins/qwenpaw-mcp/peer.py",
                    "stdio",
                    "0",
                    "unused",
                ],
                "credentials": ["MCP_CONTROLLED_ENV"],
            },
        },
        "PUT",
    )
    return plugin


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
def test_capability_catalog(tmp_path, monkeypatch):
    from qwenpaw.hub.control_app import create_hub_app

    calls = []
    hub = create_hub_app(
        root_dir=tmp_path,
        model_transport=httpx.MockTransport(lambda r: upstream(r, calls)),
    )
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:

        def login(name, template_id=None):
            credentials = {"username": name, "password": uuid4().hex}
            if template_id:
                admin.call(
                    "hub/admin/users",
                    dict(credentials, template_id=template_id),
                )
            path = "login" if template_id else "register"
            r = client.post("/api/auth/" + path, json=credentials)
            return Member(client, r.raise_for_status().json())

        admin = login("owner")
        models = configure_models(admin)
        url = "hub/admin/templates"
        office = dict(
            name="Office",
            language="en",
            prompt="Office",
            policy=dict(
                model_ids=[models["Flash"]],
                default_model_id=models["Flash"],
                token_limit=1000000,
            ),
        )
        finance = dict(
            name="Finance",
            language="en",
            prompt="Finance",
            policy=dict(
                model_ids=list(models.values()),
                default_model_id=models["Pro"],
                token_limit=3000000,
            ),
        )
        catalog = "hub/admin/capabilities"

        def handbook(version):
            return f"---\nname: handbook\ndescription: handbook-{version}\n---\nHello"

        bundle = io.BytesIO()
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("SKILL.md", handbook("one"))
            archive.writestr("references/example.txt", "Example")
        admin.call(
            catalog + "/skill/handbook",
            {"archive": base64.b64encode(bundle.getvalue()).decode()},
            "PUT",
        )
        plugin = install_peer(admin)
        admin.call(
            catalog + "/tool/read_file",
            {"parameters": {"file_path": "SOUL.md"}},
            "PUT",
        )
        admin.call(catalog + "/tool/get_current_time", {}, "PUT")
        office["policy"]["capabilities"] = {
            "tool/read_file": "required",
            "skill/handbook": "allowed",
            "tool/get_current_time": "allowed",
        }
        finance["policy"]["capabilities"] = {
            plugin: "required",
            "mcp/lab": "allowed",
            "skill/handbook": "required",
            "tool/get_current_time": "forbidden",
        }
        office_id = admin.call(url, office)["id"]
        a = login("alice", office_id)
        key = admin.call(url, finance)["id"]
        b = login("bob", key)
        assert b.call("hub/me/models")["default_model_id"] == models["Pro"]
        assert a.call("hub/me/models")["default_model_id"] == models["Flash"]
        for user in (a, b):
            admin.environment(user, NO_PROXY="127.0.0.1,localhost")
        first = a.chat(calls, "Flash")[0]
        assert "handbook-one" in str(first["messages"])
        assert "get_current_time" in tools(first)

        def read(text):
            result = a.chat(calls, "Flash", text)
            return next(
                m["content"]
                for m in result[-1]["messages"]
                if m["role"] == "tool"
            )

        assert "Office" in read("CALL_READ")
        assert "parameter" in read("CALL_READ_OTHER")
        a.call("tools/get_current_time/toggle", {}, "PATCH")
        b.call("tools/get_current_time/toggle", {}, "PATCH", denied=True)
        b.call("skills/handbook/disable", {}, denied=True)
        a.call(catalog + "/tool/get_current_time", {}, "PUT", denied=True)

        def loaded(user):
            return any(
                p["id"] == "qwenpaw-mcp" and p["loaded"]
                for p in user.call("plugins")
            )

        zagent_hub.await_peer(
            lambda: b.client.get("/api/mcp/tools/lab", headers=b.headers),
        )
        assert loaded(b) and not loaded(a)
        b.call("plugins/qwenpaw-mcp/enabled", {"enabled": False}, denied=True)
        a.call("mcp/toggle/lab", {}, "PATCH", denied=True)
        denied = a.chat(calls, "Flash", "CALL_PEER")
        assert "ToolNotFoundError" in str(denied[-1]["messages"])
        credential = {"env": {"MCP_CONTROLLED_ENV": "present"}}
        a.call("mcp/lab", credential, "PUT", denied=True)
        b.call("mcp/lab", {"env": {"PATH": "bad"}}, "PUT", denied=True)
        b.call("mcp/toggle/lab", {}, "PATCH")
        b.call("mcp/lab", credential, "PUT")
        b.call("mcp/toggle/lab", {}, "PATCH")
        zagent_hub.await_peer(
            lambda: b.client.get("/api/mcp/tools/lab", headers=b.headers),
        )
        verify_mcp_credential(b, calls)
        admin.call(
            catalog + "/skill/handbook",
            {"content": handbook("two")},
            "PUT",
        )
        verify_mcp_credential(b, calls)
        for user, model in [(a, "Flash"), (b, "Pro")]:
            observed = user.chat(calls, model)[0]
            assert "handbook-two" in str(observed["messages"])
            assert "get_current_time" not in tools(observed)
        a.call("skills/handbook/disable", {})
        time.sleep(1)
        assert "handbook-two" not in str(a.chat(calls, "Flash")[0]["messages"])
        a.call(
            "models/active",
            dict(
                provider_id="hub-managed",
                model=models["Pro"],
                scope="agent",
                agent_id="default",
            ),
            "PUT",
            denied=True,
        )

        def select(model):
            b.call(
                "models/active",
                dict(
                    provider_id="hub-managed",
                    model=models[model],
                    scope="agent",
                    agent_id="default",
                ),
                "PUT",
            )

        select("Flash")
        before = b.usage()
        assert before["token_limit"] == 3000000
        finance["policy"]["default_model_id"] = models["Flash"]
        finance["policy"]["token_limit"] = 4000000
        admin.call(url + "/" + key, finance, "PUT")
        after = b.usage()
        assert after["actual"] == before["actual"] > 0
        assert after["token_limit"] == 4000000
        finance["policy"]["default_model_id"] = models["Pro"]
        admin.call(url + "/" + key, finance, "PUT")
        b.chat(calls, "Flash")
        select("Pro")
        admin.reassign(a, key)
        zagent_hub.await_peer(
            lambda: a.client.get("/api/mcp/tools/lab", headers=a.headers),
        )
        observed = a.chat(calls, "Pro", "CALL_PEER")
        assert not next(
            json.loads(m["content"])["has_controlled_env"]
            for m in observed[-1]["messages"]
            if m["role"] == "tool"
        )
        verify_mcp_credential(b, calls)
        admin.reassign(b, office_id)
        revoked = b.chat(calls, "Flash", "CALL_PEER")
        assert "ToolNotFoundError" in str(revoked[-1]["messages"])
        assert not loaded(b)
        b.call("plugins/qwenpaw-mcp/enabled", {"enabled": True}, denied=True)
        assert (
            b.call("tools/assignments")["skill/handbook"]["mode"] == "allowed"
        )
        admin.reassign(a, office_id)
        restored = a.chat(calls, "Flash")[0]
        assert "handbook-two" not in str(restored["messages"])
        assert "get_current_time" not in tools(restored)

        print("P3 authenticated delivery")
        alice = url + "/members/" + a.uid
        bob = url + "/members/" + b.uid
        stable = b.runtime()["pid"]
        before = a.usage()
        delta = dict(
            template_id=office_id,
            models={models["Pro"]: True},
            capabilities={"skill/handbook": "required"},
            token_limit=2000000,
        )
        admin.call(alice, delta, "PUT")
        view = admin.call(alice)
        assert (
            a.agent()["sync"] == "verified"
            and view["usage"]["actual"] == before["actual"]
        )
        assert a.usage()["token_limit"] == 2000000
        assert b.runtime()["pid"] == stable
        a.call(
            "models/active",
            dict(
                provider_id="hub-managed",
                model=models["Pro"],
                scope="agent",
                agent_id="default",
            ),
            "PUT",
        )
        assert "handbook-two" in str(a.chat(calls, "Pro")[0]["messages"])
        office["prompt"] = "Office revised"
        admin.call(url + "/" + office_id, office, "PUT")
        assert "Office revised" in str(a.chat(calls, "Pro")[0]["messages"])
        assert admin.call(alice)["exceptions"]["models"] == delta["models"]
        admin.reassign(a, key)
        admin.reassign(a, office_id)
        assert admin.call(alice)["exceptions"] == {"token_limit": 2000000}
        assert "handbook-two" not in str(a.chat(calls, "Flash")[0]["messages"])
        assert [m["id"] for m in a.call("hub/me/models")["models"]] == [
            models["Flash"],
        ]
        service = hub.state.runtime_service
        rid = a.agent()["runtime_id"]
        original = service.status

        def disconnected(uid):
            if uid == rid:
                raise httpx.ConnectError("private credential")
            return original(uid)

        office["policy"]["capabilities"]["tool/read_file"] = "forbidden"
        with monkeypatch.context() as patch:
            patch.setattr(service, "status", disconnected)
            response = client.put(
                "/api/" + url + "/" + office_id,
                headers=admin.headers,
                json=office,
            )
            assert response.status_code == 503
            assert list(response.json()["detail"]["restart_failed"]) == [rid]
            failed = a.agent()
            assert failed["runtime"] == "unavailable"
        assert (
            failed["sync"] == "failed" and "ConnectError" in failed["reason"]
        )
        assert b.agent()["sync"] == "verified"
        assert "read_file" not in tools(b.chat(calls, "Flash")[0])
        assert "read_file" in tools(a.chat(calls, "Flash")[0])
        stable = b.runtime()["pid"]
        admin.call(url + "/agents/" + rid + "/retry", {})
        assert a.agent()["sync"] == "verified"
        assert "read_file" not in tools(a.chat(calls, "Flash")[0])
        assert b.runtime()["pid"] == stable
        events = admin.call("hub/admin/audit?page_size=100")["items"]
        assert "private credential" not in str(events) and office[
            "prompt"
        ] not in str(events)
        assert any(
            e["action"] == "agent.retry" and e["resource_id"] == rid
            for e in events
        )
        assert any(
            e["action"] == "agent.sync" and e["outcome"] == "failure"
            for e in events
        )
        route = "hub/runtimes/" + b.runtime()["runtime_id"]
        admin.call(route + "/stop", {})
        admin.call(
            bob,
            dict(
                template_id=office_id,
                capabilities={"skill/handbook": "required"},
            ),
            "PUT",
        )
        assert (
            b.agent()["sync"] == "pending"
            and b.runtime()["state"] == "stopped"
        )
        admin.call(route + "/start", {})
        assert "handbook-two" in str(b.chat(calls, "Flash")[0]["messages"])
        assert b.agent()["sync"] == "verified"


def test_member_exceptions(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app

    with TestClient(
        create_hub_app(root_dir=tmp_path),
        client=("127.0.0.1", 1234),
    ) as client:
        owner = client.post(
            "/api/auth/register",
            json=dict(username="owner", password=uuid4().hex),
        )
        admin = Member(client, owner.raise_for_status().json())
        models = configure_models(admin)
        url = "hub/admin/templates"
        template = dict(
            name="Office",
            language="en",
            prompt="private prompt",
            policy=dict(model_ids=list(models.values()), token_limit=3000000),
        )
        key = admin.call(url, template)["id"]
        login = dict(username="member", password=uuid4().hex)
        admin.call("hub/admin/users", dict(login, template_id=key))
        user = Member(
            client,
            client.post("/api/auth/login", json=login).json(),
        )
        path = url + "/members/" + user.uid
        user.call(path, denied=True)
        delta = dict(
            template_id=key,
            models={models["Flash"]: False},
            token_limit=0,
        )
        user.call(path, delta, "PUT", denied=True)
        admin.call(path, delta, "PUT")
        view = admin.call(path)
        assert user.agent()["sync"] == "pending"
        assert view["effective"]["model_ids"] == [models["Pro"]]
        assert user.usage()["token_limit"] == 0
        assert [m["id"] for m in user.call("hub/me/models")["models"]] == [
            models["Pro"],
        ]
        admin.call(path, dict(template_id=key), "PUT")
        assert user.usage()["token_limit"] == 3000000
        assert len(user.call("hub/me/models")["models"]) == 2
        events = admin.call("hub/admin/audit")["items"]
        assert any(
            e["action"] == "member.exceptions"
            and e["resource_id"] == user.uid
            and e["actor_user_id"] == admin.uid
            for e in events
        )
        assert template["prompt"] not in str(events)

        pro = next(
            m
            for m in admin.call("hub/admin/models")
            if m["id"] == models["Pro"]
        )
        pro_id = pro.pop("id")
        deny = dict(template_id=key, models={pro_id: False})
        admin.call(path, deny, "PUT")
        admin.call(
            "hub/admin/models/" + pro_id,
            dict(pro, enabled=False),
            "PUT",
        )
        admin.call(path, dict(deny, token_limit=123), "PUT")
        assert user.usage()["token_limit"] == 123
        assert admin.call(path)["exceptions"]["models"] == {pro_id: False}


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
        second = a.call(url)["agents"][-1]["runtime_id"]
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
        copy = a.call(url)["agents"][-1]["runtime_id"]
        a.headers["X-Hub-Agent-Id"] = first["runtime_id"]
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
        a.headers["X-Hub-Agent-Id"] = second
        a.call("workspace/files/notes.md", denied=True)
        admin.call(grants, dict(template_ids=[base, office, finance]), "PUT")
        assert a.call("workspace/files/notes.md")["content"] == "private"
        assert any(j["id"] == job["id"] for j in a.call("cron/jobs"))
        assert a.usage()["actual"] == used
        assert not a.call(url)["agents"][-1]["enabled"]
        a.call(url + "/" + copy, method="DELETE")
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
        rid = user.agent()["runtime_id"]
        invite = user.call(
            "hub/admin/invite-batches",
            dict(request_id=uuid4().hex),
        )["codes"][0]["code"]

    # Reproduce the legacy control plane around the real personal workspace.
    with hub.state.model_catalog.store.connect() as db:
        db.executescript(
            """
            CREATE TABLE hub_member_sync AS
                SELECT user_id,receipt,status,reason FROM hub_agent_sync JOIN hub_agents USING(runtime_id);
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
            assert user.agent()["runtime_id"] == rid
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
        rid = first["runtime_id"]
        admin.environment(a, SHARED_TEST="first")
        a.call("workspace/files/SOUL.md")
        a.call(
            "hub/agents",
            dict(name="Second", template_id=first["template_id"]),
        )
        second = a.call("hub/agents")["agents"][-1]["runtime_id"]
        admin.call("workspace/files/SOUL.md")
        service = hub.state.runtime_service

        def value(runtime):
            return (
                psutil.Process(service.get(runtime).pid)
                .environ()
                .get("SHARED_TEST")
            )

        assert value(rid) == value(second) == "first"
        assert value(admin.agent()["runtime_id"]) is None
        original = service.status

        def disconnected(target):
            if target == second:
                raise httpx.ConnectError("private-value")
            return original(target)

        with monkeypatch.context() as patch:
            patch.setattr(service, "status", disconnected)
            result = admin.environment(a, SHARED_TEST="private-value")
        assert "private-value" not in str(result)
        assert {r["runtime_id"]: r["sync"] for r in result["agents"]} == {
            rid: "verified",
            second: "failed",
        }
        assert value(rid) == "private-value" and value(second) == "first"
        stable = service.get(rid).pid
        admin.call(f"hub/admin/users/{a.uid}/environment/{second}/restart", {})
        assert (
            service.get(rid).pid == stable and value(second) == "private-value"
        )
        admin.call(f"hub/runtimes/{second}/stop", {})
        admin.environment(a, SHARED_TEST=None)
        assert value(rid) is None and service.get(second).pid is None
        admin.call(f"hub/runtimes/{second}/start", {})
        assert value(second) is None
        assert "private-value" not in str(
            admin.call("hub/admin/audit?page_size=100"),
        )
