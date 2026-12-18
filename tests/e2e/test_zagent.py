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
        print(self.uid[:6], verb, path, r.status_code, flush=True)
        if denied:
            assert r.status_code == 403
            return None
        r.raise_for_status()
        return r.json() if r.content else None

    def save(self, name, template):
        return self.call("p0/templates/" + name, template, "PUT")

    def bind(self, member, name):
        return self.call(
            "p0/members/" + member.uid,
            {"template": name},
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
    if tool:
        delta = {
            "role": "assistant",
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_lab",
                    "type": "function",
                    "function": {
                        "name": "lab__process_info",
                        "arguments": "{}",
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


def personal_data(user):
    return (
        [
            user.call(f"workspace/files/{file}.md")["content"]
            for file in ("notes", "PROFILE", "MEMORY")
        ],
        [c["name"] for c in user.call("hub/credentials")["items"]],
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
            user.call("hub/credentials", credentials[user], "PUT")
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
        saved = {user: personal_data(user) for user in (a, b)}
        usage = b.usage()
        route = "hub/runtimes/" + b.runtime()["runtime_id"]
        admin.call(route + "/stop", {})
        finance.update(prompt="Finance-revised", mcp=False)
        assert admin.save("finance", finance) == {b.uid: "pending"}
        assert b.runtime()["state"] == "stopped"
        admin.call(route + "/start", {})
        assert personal_data(b) == saved[b] and b.usage() == usage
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
            assert personal_data(user) == saved[user]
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
            user.call(
                "hub/credentials",
                {"name": "PERSONAL_KEY", "value": uuid4().hex},
                "PUT",
            )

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
                url + "/assign",
                "PUT",
                {"template_id": base["id"], "user_ids": [b.uid]},
            ),
        ]:
            a.call(path, data, method, denied=True)
        assert protected_state() == before
        data_before = [personal_data(user) for user in (a, b)]
        pid_b = b.runtime()["pid"]
        admin.call(
            url + "/assign",
            {"template_id": key, "user_ids": [a.uid]},
            "PUT",
        )
        assert snapshot(a) == (["default"], "en", "current")
        assert b.runtime()["pid"] == pid_b
        admin.call(
            url + "/assign",
            {"template_id": base["id"], "user_ids": [a.uid, b.uid]},
            "PUT",
        )
        a.call("hub/me/runtime/restart", {})
        for user in (a, b):
            assert snapshot(user) == (
                ["default"],
                base["language"],
                base["prompt"],
            )
            user.runtime()
        assert [personal_data(user) for user in (a, b)] == data_before
