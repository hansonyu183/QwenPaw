# -*- coding: utf-8 -*-
"""Verify Hub resource grants against Local runtimes and actual MCP peers."""
import os
import sys
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from .test_zagent import Member, configure_models, tools, upstream


PEER = """
import os
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("lab")

@mcp.tool()
def process_info() -> str:
    # Report an identity marker, never the credential.
    return "peer:" + {"first": "one", "second": "two"}.get(os.getenv("LAB_KEY"), "missing")

@mcp.tool()
def new_operation() -> str:
    return "new-operation"

@mcp.tool()
def future_operation() -> str:
    return "undisclosed"

mcp.run(transport="stdio")
"""


pytestmark = pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)


@pytest.fixture
def runtime(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app

    calls = []
    hub = create_hub_app(
        root_dir=tmp_path,
        model_transport=httpx.MockTransport(lambda r: upstream(r, calls)),
    )
    with TestClient(hub, client=("127.0.0.1", 1234)) as client:
        owner = Member(
            client,
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json(),
        )
        configure_models(owner)
        owner.environment(owner, NO_PROXY="127.0.0.1,localhost")
        yield owner, calls, hub


def create_lab(owner, allowed):
    return owner.call(
        "hub/admin/resources",
        dict(
            key="mcp/lab",
            definition=dict(
                auth="user",
                service=dict(
                    transport="stdio",
                    command=sys.executable,
                    args=["-c", PEER],
                ),
                tools=allowed,
            ),
        ),
    )


def set_lab_key(admin, service, member, key):
    path = f"hub/admin/resources/{service['id']}/credentials/{member.uid}"
    result = admin.call(
        path,
        dict(
            revision=admin.call(path)["revision"],
            values=None if key is None else dict(LAB_KEY=key),
        ),
        "PUT",
    )
    assert "LAB_KEY" not in str(result)


def test_managed_mcp_credentials_and_scope(runtime):
    owner, calls, _ = runtime
    service = create_lab(owner, ["process_info"])
    templates = "hub/admin/templates"
    (template,) = owner.call(templates)
    owner.call(
        templates + "/" + template["id"],
        dict(
            template,
            grants={
                service["id"]: dict(
                    enabled=True,
                    revision=service["revision"],
                    allowed_tools=["process_info"],
                ),
            },
        ),
        "PUT",
    )

    assert "lab__process_info" not in tools(owner.chat(calls, "Flash")[0])
    for value, marker in (("first", "one"), ("second", "two")):
        set_lab_key(owner, service, owner, value)
        observed = owner.chat(calls, "Flash", "CALL_PEER")
        assert "lab__process_info" in tools(observed[0])
        assert "lab__new_operation" not in tools(observed[0])
        assert "peer:" + marker in str(observed)
    set_lab_key(owner, service, owner, None)
    assert "lab__process_info" not in tools(owner.chat(calls, "Flash")[0])


@contextmanager
def unavailable_sync(hub, monkeypatch):
    submit = hub.state.runtime_service.submit

    def fail_sync(operation, *args, **kwargs):
        if operation == "sync":
            raise OSError("restart unavailable")
        return submit(operation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(hub.state.runtime_service, "submit", fail_sync)
        yield


def test_skill_credentials_are_scoped_to_an_authorized_skill(
    runtime,
    monkeypatch,
):
    owner, calls, hub = runtime
    resources = "hub/admin/resources"
    skill = owner.call(
        resources,
        dict(
            key="skill/manual",
            definition=dict(
                auth="user",
                content="""---
name: manual
description: Team manual
metadata:
  qwenpaw:
    requires:
      env: [MANUAL_KEY]
---
Use cwd skills/manual to run the manual.
""",
            ),
        ),
    )
    shell = next(
        r
        for r in owner.call(resources)
        if r["key"] == "tool/execute_shell_command"
    )
    templates = "hub/admin/templates"
    (template,) = owner.call(templates)
    owner.call(
        templates + "/" + template["id"],
        dict(
            template,
            grants={
                r["id"]: dict(enabled=True, revision=r["revision"])
                for r in (shell, skill)
            },
        ),
        "PUT",
    )
    path = resources + "/" + skill["id"] + "/credentials/" + owner.uid
    secret = uuid4().hex
    owner.call(
        path,
        dict(
            revision=owner.call(path)["revision"],
            values={"MANUAL_KEY": secret},
        ),
        "PUT",
    )
    assert "manual" in [s["name"] for s in owner.call("console/skills")]
    for request, marker in (
        ("CALL_SKILL", "present"),
        ("CALL_SKILL OTHER", "absent"),
    ):
        observed = owner.chat(calls, "Flash", request)
        assert marker in str(observed[-1]["messages"][-1])
        assert secret not in str(observed)
    with unavailable_sync(hub, monkeypatch):
        result = owner.client.put(
            "/api/" + path,
            headers=owner.headers,
            json=dict(revision=owner.call(path)["revision"], values=None),
        )
        assert result.status_code == 503
    assert "manual" not in [s["name"] for s in owner.call("console/skills")]


@pytest.mark.asyncio
async def test_http_peer_sessions_follow_agent_grants(
    runtime,
    tmp_path,
    monkeypatch,
):
    from tests.integration.test_mcp_plugin import local_peer
    from .zagent_hub import allow_test_peer

    admin, calls, _ = runtime
    async with local_peer(tmp_path / "managed", "streamable_http") as endpoint:
        allow_test_peer(monkeypatch, httpx.URL(endpoint["url"]).port)
        base = endpoint["url"].removesuffix("/mcp")
        service = admin.call(
            "hub/admin/resources",
            dict(
                key="mcp/lab",
                definition=dict(
                    auth="platform",
                    service=endpoint,
                    tools=["process_info", "echo"],
                ),
            ),
        )
        path = "hub/admin/resources/" + service["id"] + "/credentials/platform"
        secret = "Bearer " + uuid4().hex
        admin.call(
            path,
            dict(
                revision=admin.call(path)["revision"],
                values={"Authorization": secret},
            ),
            "PUT",
        )

        def scope(tool):
            return {
                service["id"]: dict(
                    revision=service["revision"],
                    enabled=True,
                    allowed_tools=[tool],
                ),
            }

        templates = "hub/admin/templates"
        (first,) = admin.call(templates)
        admin.call(
            templates + "/" + first["id"],
            dict(first, grants=scope("process_info")),
            "PUT",
        )
        second = admin.call(
            templates,
            dict(
                name="Echo",
                prompt="Test",
                language="en",
                grants=scope("echo"),
            ),
        )["id"]
        observed = admin.chat(calls, "Flash", "CALL_PEER")
        assert "has_controlled_env" in str(observed)
        assert "lab__echo" not in tools(observed[0])
        other = admin.call(
            "hub/agents",
            dict(name="Second", template_id=second, grant=True),
        )["agent_id"]
        admin.headers["X-Hub-Agent-Id"] = other
        exposed = tools(admin.chat(calls, "Flash")[0])
        assert "lab__echo" in exposed and "lab__process_info" not in exposed
        sessions = (
            httpx.get(base + "/sessions", trust_env=False)
            .raise_for_status()
            .json()
        )
        assert len({s["id"] for s in sessions if s["delete"] is None}) == 2
        requests = (
            httpx.get(base + "/requests", trust_env=False)
            .raise_for_status()
            .json()
        )
        assert requests and set(requests) == {secret}
        denied = admin.chat(calls, "Flash", "CALL_PEER")
        assert "has_controlled_env" not in str(denied)
        assert (
            httpx.get(base + "/requests", trust_env=False).json() == requests
        )
        assert secret not in str(calls)
        admin.call(
            "hub/runtimes/" + admin.runtime()["runtime_id"] + "/stop",
            {},
        )


def set_global(admin, resource, enabled):
    updated = admin.call(
        f"hub/admin/resources/{resource['id']}/global",
        dict(revision=resource["revision"], global_enabled=enabled),
        "PUT",
    )
    assert updated["global_enabled"] is enabled
    return updated


def test_global_mcp_follows_user_credentials_and_role_scope(runtime):
    admin, calls, _ = runtime

    def lab_tools(observed):
        return {t for t in tools(observed[0]) if t.startswith("lab__")}

    lab = create_lab(admin, ["process_info", "new_operation"])
    restricted = admin.call(
        "hub/admin/templates",
        dict(
            name="Restricted",
            language="en",
            prompt="Team",
            grants={
                lab["id"]: dict(
                    revision=lab["revision"],
                    enabled=True,
                    allowed_tools=["new_operation"],
                ),
            },
        ),
    )["id"]

    set_lab_key(admin, lab, admin, "first")
    lab = set_global(admin, lab, True)
    observed = admin.chat(calls, "Flash", "CALL_PEER")
    assert "peer:one" in str(observed)
    assert lab_tools(observed) == {"lab__process_info", "lab__new_operation"}

    login = dict(username="alice", password=uuid4().hex)
    admin.call("hub/admin/users", login)
    user = Member(
        admin.client,
        admin.client.post("/api/auth/login", json=login)
        .raise_for_status()
        .json(),
    )
    admin.environment(user, NO_PROXY="127.0.0.1,localhost")
    assert not lab_tools(user.chat(calls, "Flash"))
    set_lab_key(admin, lab, user, "second")
    assert "peer:two" in str(user.chat(calls, "Flash", "CALL_PEER"))
    other = admin.call(
        "hub/agents",
        dict(name="Future", template_id=restricted, grant=True),
    )["agent_id"]
    admin.headers["X-Hub-Agent-Id"] = other
    denied = admin.chat(calls, "Flash", "CALL_PEER")
    assert lab_tools(denied) == {"lab__new_operation"}
    assert "peer:" not in str(denied)

    set_global(admin, lab, False)
    assert lab_tools(admin.chat(calls, "Flash")) == {"lab__new_operation"}
    revoked = user.chat(calls, "Flash", "CALL_PEER")
    assert not lab_tools(revoked)
    assert "peer:" not in str(revoked)


def test_global_resources_follow_shared_runtime_lifecycle(
    runtime,
    monkeypatch,
):
    admin, calls, hub = runtime
    resources = "hub/admin/resources"
    reader = next(
        r for r in admin.call(resources) if r["key"] == "tool/read_file"
    )
    skill = admin.call(
        resources,
        dict(
            key="skill/manual",
            definition=dict(
                content="---\nname: manual\ndescription: Team manual\n---\nHello",
            ),
        ),
    )
    first = admin.agent()
    admin.call(
        "hub/agents",
        dict(name="Second", template_id=first["template_id"]),
    )
    assert "read_file" not in tools(admin.chat(calls, "Flash")[0])
    shared = admin.runtime()
    runtime_id = shared["runtime_id"]
    service = hub.state.runtime_service
    original = service.submit
    restarts = []

    def count(operation, target, **kwargs):
        if operation == "sync":
            restarts.append(target)
        return original(operation, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service, "submit", count)
        reader = set_global(admin, reader, True)
    assert restarts == [runtime_id]
    assert admin.runtime()["pid"] != shared["pid"]
    agents = admin.call("hub/agents")["agents"]
    assert len(agents) == 2 and all(a["sync"] == "verified" for a in agents)
    admin.headers["X-Hub-Agent-Id"] = agents[-1]["agent_id"]
    marker = uuid4().hex
    admin.call("workspace/files/PROFILE.md", dict(content=marker), "PUT")

    def read_profile(allowed):
        observed = admin.chat(calls, "Flash", "CALL_READ OTHER")
        assert ("read_file" in tools(observed[0])) is allowed
        outputs = [
            m for c in observed for m in c["messages"] if m["role"] == "tool"
        ]
        assert (marker in str(outputs)) is allowed

    read_profile(True)
    before = admin.runtime()["pid"]
    with unavailable_sync(hub, monkeypatch):
        result = admin.client.put(
            f"/api/{resources}/{reader['id']}/global",
            headers=admin.headers,
            json=dict(revision=reader["revision"], global_enabled=False),
        )
        assert result.status_code == 503 and result.json()["detail"]["saved"]
    assert admin.runtime()["pid"] == before
    read_profile(False)

    path = f"hub/runtimes/{runtime_id}/"
    admin.call(path + "stop", {})
    skill = set_global(admin, skill, True)
    assert admin.runtime()["state"] == "stopped"
    admin.call(path + "start", {})
    read_profile(False)
    assert "manual" in [s["name"] for s in admin.call("console/skills")]
    set_global(admin, skill, False)
    assert "manual" not in [s["name"] for s in admin.call("console/skills")]
