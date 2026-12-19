# -*- coding: utf-8 -*-
"""Observe Hub MCP admission at the model and an actual stdio peer."""
import os
import sys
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
    return "peer:" + ("one" if os.getenv("LAB_KEY") == "first" else "two")

@mcp.tool()
def new_operation() -> str:
    return "new-operation"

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


def test_managed_mcp_credentials_and_scope(runtime):
    owner, calls, _ = runtime
    resources = "hub/admin/resources"
    service = owner.call(
        resources,
        dict(
            key="mcp/lab",
            definition=dict(
                auth="user",
                service=dict(
                    transport="stdio",
                    command=sys.executable,
                    args=["-c", PEER],
                ),
                tools=["process_info"],
            ),
        ),
    )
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

    def credential(values):
        path = resources + "/" + service["id"] + "/credentials/" + owner.uid
        result = owner.call(
            path,
            dict(revision=owner.call(path)["revision"], values=values),
            "PUT",
        )
        assert "LAB_KEY" not in str(result)

    assert "lab__process_info" not in tools(owner.chat(calls, "Flash")[0])
    for value, marker in (("first", "one"), ("second", "two")):
        credential(dict(LAB_KEY=value))
        observed = owner.chat(calls, "Flash", "CALL_PEER")
        assert "lab__process_info" in tools(observed[0])
        assert "lab__new_operation" not in tools(observed[0])
        assert "peer:" + marker in str(observed)
    credential(None)
    assert "lab__process_info" not in tools(owner.chat(calls, "Flash")[0])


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
    submit = hub.state.runtime_service.submit

    def fail_sync(operation, *args, **kwargs):
        if operation == "sync":
            raise OSError("restart unavailable")
        return submit(operation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(hub.state.runtime_service, "submit", fail_sync)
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
