# -*- coding: utf-8 -*-
"""Authorization tests for QwenPaw Hub control-plane APIs."""

from collections.abc import AsyncIterator, Iterator, Mapping
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import patch
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect
from starlette.websockets import WebSocketDisconnect
from websockets.sync.server import ServerConnection, serve

from qwenpaw.__version__ import __version__
from qwenpaw.hub.auth import HubAuthService, HubUser
from qwenpaw.app.routers import files
from qwenpaw.hub.config import (
    AccessSecurityConfig,
    ControlPlaneConfig,
    HubConfig,
    RateLimitConfig,
    RuntimeProxyConfig,
)
from qwenpaw.hub.control_app import create_hub_app, run_hub_app
from qwenpaw.hub.credentials import TenantCredentialVault
from qwenpaw.hub.invitations import InvitationError, InvitationService
from qwenpaw.hub.model_service.api_models import ConnectionBody
from qwenpaw.hub.model_service.gateway import ModelGateway
from qwenpaw.hub.model_service.listener import ModelListener
from qwenpaw.hub.model_service.storage import GovernanceStore
from qwenpaw.hub.provisioner import (
    RuntimeModelNetwork,
    RuntimeProvisioner,
    RuntimeProvisionerAvailability,
)
from qwenpaw.hub.models import RuntimeRecord, RuntimeState
from qwenpaw.hub.registry import RuntimeRegistry
from qwenpaw.hub.member_sync import MemberSync
from qwenpaw.hub.service import RuntimeService


class _FakeProvisioner(RuntimeProvisioner):
    name = "local"
    security_level = "isolated-local"

    def __init__(self, available: bool = True, port: int = 0) -> None:
        self.available = available
        self.port = port

    def preflight(self, root_dir: Path) -> RuntimeProvisionerAvailability:
        del root_dir
        return RuntimeProvisionerAvailability(
            available=self.available,
            reason=None if self.available else "sandbox unavailable",
        )

    def start(
        self,
        record: RuntimeRecord,
        credentials: Mapping[str, str],
    ) -> RuntimeRecord:
        del credentials
        return RuntimeRecord(
            **{
                **record.__dict__,
                "state": RuntimeState.RUNNING,
                "pid": 100,
                "port": self.port or record.port,
            },
        )

    def stop(self, record: RuntimeRecord) -> RuntimeRecord:
        return RuntimeRecord(
            **{
                **record.__dict__,
                "state": RuntimeState.STOPPED,
                "pid": None,
            },
        )

    def status(self, record: RuntimeRecord) -> RuntimeRecord:
        return record

    def close(self) -> None:
        return None


class _ProxyStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'{"product":"QwenPaw"}'


def _client(
    tmp_path: Path,
    proxy_transport: httpx.AsyncBaseTransport | None = None,
    hub_config: HubConfig | None = None,
    provisioner_available: bool = True,
    runtime_port: int = 0,
    runtime_provisioner: RuntimeProvisioner | None = None,
    client_address: tuple[str, int] = ("testclient", 50000),
) -> TestClient:
    database = tmp_path / "control.db"
    registry = RuntimeRegistry(database)
    vault = TenantCredentialVault(
        database,
        tmp_path / "secrets" / ".vault_key",
    )

    def runtime_environment(record: RuntimeRecord) -> dict[str, str]:
        token = vault.get_or_create_runtime_secret(
            tenant_id=record.tenant_id,
            runtime_id=record.runtime_id,
            name="QWENPAW_RUNTIME_INTERNAL_TOKEN",
        )
        return {"QWENPAW_RUNTIME_INTERNAL_TOKEN": token}

    provisioner = runtime_provisioner or _FakeProvisioner(
        provisioner_available,
        runtime_port,
    )
    service = RuntimeService(
        root_dir=tmp_path,
        registry=registry,
        provisioners={"local": provisioner},
        credential_provider=runtime_environment,
        hub_config=hub_config,
    )
    auth = HubAuthService(database, vault)
    return TestClient(
        create_hub_app(
            service,
            auth,
            proxy_transport=proxy_transport,
            hub_config=hub_config,
        ),
        client=client_address,
    )


def _register(client: TestClient, username: str) -> str:
    response = client.post(
        "/api/auth/register",
        json={"username": username, "password": "safe-password"},
    )
    assert response.status_code == 200
    return str(response.json()["token"])


def _first_agent(client: TestClient, token: str) -> str:
    response = client.get("/api/hub/agents", headers=_headers(token))
    return response.raise_for_status().json()["agents"][0]["agent_id"]


def _create_user(client: TestClient, username: str) -> tuple[HubUser, str]:
    auth = client.app.state.auth_service
    user = auth.create_user(
        username=username,
        password="safe-password",
    )
    _, token = auth.authenticate(username, "safe-password")
    return user, token


@pytest.fixture(name="hub_client")
def _hub_client(tmp_path: Path) -> Iterator[TestClient]:
    with _client(tmp_path) as client:
        yield client


@pytest.fixture(name="admin_client")
def _admin_client(hub_client: TestClient) -> tuple[TestClient, str]:
    return hub_client, _register(hub_client, "owner")


def test_login_rate_limit_returns_retry_after(tmp_path: Path) -> None:
    config = HubConfig(
        control_plane=ControlPlaneConfig(
            security=AccessSecurityConfig(
                login_rate_limit=RateLimitConfig(
                    max_attempts=2,
                    window_seconds=60,
                    block_seconds=30,
                ),
            ),
        ),
    )
    with _client(tmp_path, hub_config=config) as client:
        _register(client, "owner")
        for _ in range(2):
            response = client.post(
                "/api/auth/login",
                json={"username": "owner", "password": "wrong-pass"},
            )
            assert response.status_code == 401

        blocked = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "wrong-pass"},
        )

        assert blocked.status_code == 429
        assert blocked.headers["Retry-After"] == "30"


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_websocket_proxy_requires_hub_authentication(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect("/api/ws/chrome"):
                pass

    assert caught.value.code == 4401


def test_websocket_proxy_relays_real_text_and_binary_frames(
    tmp_path: Path,
) -> None:
    upstream_path = ""
    upstream_headers: dict[str, str] = {}

    def echo(connection: ServerConnection) -> None:
        nonlocal upstream_path
        upstream_path = connection.request.path
        upstream_headers.update(connection.request.headers)
        for message in connection:
            connection.send(message)

    with serve(echo, "127.0.0.1", 0) as server:
        port = int(server.socket.getsockname()[1])
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with _client(tmp_path, runtime_port=port) as client:
                token = _register(client, "owner")
                with client.websocket_connect(
                    "/api/ws/echo?mode=test",
                    headers=_headers(token),
                ) as websocket:
                    websocket.send_text("hello")
                    assert websocket.receive_text() == "hello"
                    websocket.send_bytes(b"binary")
                    assert websocket.receive_bytes() == b"binary"
                    runtime = client.get(
                        "/api/hub/runtimes",
                        headers=_headers(token),
                    ).json()["items"][0]
                    client.put(
                        f"/api/hub/admin/users/{runtime['owner_user_id']}/grants",
                        headers=_headers(token),
                        json={"template_ids": [], "confirm_count": 1},
                    ).raise_for_status()
                    for path in [
                        f"/api/hub/runtimes/{runtime['runtime_id']}/start",
                        f"/api/hub/runtimes/{runtime['runtime_id']}/rebuild",
                        "/api/hub/me/runtime/restart",
                    ]:
                        assert (
                            client.post(
                                path,
                                headers=_headers(token),
                            ).status_code
                            == 403
                        )
                    websocket.send_text("stale connection")
                    with pytest.raises(WebSocketDisconnect):
                        websocket.receive_text()
        finally:
            server.shutdown()
            thread.join(timeout=2)

    assert upstream_path == "/api/ws/echo?mode=test"
    assert upstream_headers["x-qwenpaw-runtime-token"]


def test_websocket_proxy_rejects_unavailable_runtime(tmp_path: Path) -> None:
    with _client(tmp_path, provisioner_available=False) as client:
        token = _register(client, "owner")
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect(
                "/api/ws/chrome",
                headers=_headers(token),
            ):
                pass

    assert caught.value.code == 1013


def test_explicit_agent_selection_cannot_fall_back_to_another_runtime(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        owner = _register(client, "owner")
        member, _ = _create_user(client, "member")
        foreign_id = f"personal-{member.user_id[:24]}"
        headers = {**_headers(owner), "X-Hub-Agent-Id": foreign_id}
        for path in ["/api/hub/healthz", "/api/chats", "/api/hub/me/models"]:
            assert client.get(path, headers=headers).status_code == 403
        assert (
            client.post(
                f"/api/hub/me/runtime/restart?hub_agent_id={foreign_id}",
                headers=_headers(owner),
            ).status_code
            == 403
        )
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect(
                f"/api/ws/chrome?hub_agent_id={foreign_id}",
                headers=_headers(owner),
            ):
                pass
        assert caught.value.code == 4403
        assert (
            client.post(
                "/api/hub/runtimes",
                headers=_headers(owner),
                json={"runtime_id": foreign_id, "auto_start": True},
            ).status_code
            == 403
        )
        assert client.app.state.runtime_service.registry.list() == []


@patch.object(MemberSync, "reconcile", new=lambda *_: None)
def test_hub_restart_restores_running_agents_only(tmp_path):
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        client.headers.update(_headers(token))
        first = client.post("/api/hub/me/runtime/restart").json()["runtime_id"]
        second, paused = [
            client.post(
                "/api/hub/agents",
                json=dict(name=name, template_id="default"),
            )
            .raise_for_status()
            .json()["agent_id"]
            for name in ["Work", "Paused"]
        ]
        client.patch(
            f"/api/hub/agents/{paused}",
            json=dict(enabled=False),
        ).raise_for_status()

    with _client(tmp_path) as client:
        items = client.get(
            "/api/hub/runtimes",
            headers=_headers(token),
        ).json()["items"]
        assert {r["runtime_id"]: r["state"] for r in items} == {
            first: "running",
        }
        agents = client.get("/api/hub/agents", headers=_headers(token)).json()[
            "agents"
        ]
        assert {a["agent_id"]: a["enabled"] for a in agents} == {
            first: True,
            second: True,
            paused: False,
        }
        service = client.app.state.runtime_service
        uid = items[0]["owner_user_id"]
        with patch.object(service, "stop", wraps=service.stop) as stop:
            client.put(
                f"/api/hub/admin/users/{uid}/grants",
                headers=_headers(token),
                json={"template_ids": [], "confirm_count": 3},
            ).raise_for_status()
            stop.assert_called_once()


def test_public_version_does_not_create_runtime(
    hub_client: TestClient,
) -> None:
    response = hub_client.get("/api/version")

    assert response.status_code == 200
    assert response.json() == {"version": __version__}
    assert hub_client.app.state.runtime_service.registry.list() == []


@pytest.mark.asyncio
async def test_slow_auth_status_does_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    with _client(tmp_path) as client:
        auth = client.app.state.auth_service

        def slow_status() -> dict[str, object]:
            started.set()
            release.wait(timeout=2)
            return {"enabled": True}

        monkeypatch.setattr(auth, "status", slow_status)
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as async_client:
            blocked = asyncio.create_task(
                async_client.get("/api/auth/status"),
            )
            assert await asyncio.to_thread(started.wait, 1)
            responsive = await asyncio.wait_for(
                async_client.get("/api/version"),
                timeout=0.2,
            )
            release.set()
            status = await blocked

    assert responsive.status_code == 200
    assert status.json() == {"enabled": True}


def test_docker_image_management_is_admin_only(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        admin_token = _register(client, "admin")
        auth = client.app.state.auth_service
        auth.create_user(
            username="member",
            password="safe-password",
            role="user",
        )
        _, member_token = auth.authenticate("member", "safe-password")

        admin_response = client.get(
            "/api/hub/images",
            headers=_headers(admin_token),
        )
        member_response = client.get(
            "/api/hub/images",
            headers=_headers(member_token),
        )

    assert admin_response.status_code == 200
    assert admin_response.json()["available"] is False
    assert member_response.status_code == 403


def test_environment_inheritance_and_browser_scope(admin_client):
    client, token = admin_client
    user, member = _create_user(client, "member")
    headers = _headers(token)
    global_path = "/api/hub/admin/environment"
    personal = f"/api/hub/admin/users/{user.user_id}/environment"

    def read(path):
        return client.get(path, headers=headers).raise_for_status().json()

    def change(path, changes, **settings):
        return (
            client.put(
                path,
                headers=headers,
                json=dict(
                    revision=read(path)["revision"],
                    changes=changes,
                    **settings,
                ),
            )
            .raise_for_status()
            .json()
        )

    assert client.get(global_path, headers=_headers(member)).status_code == 403
    stale = read(personal)
    timeout = "QWENPAW_LLM_STREAM_IDLE_TIMEOUT"
    assert stale["effective"][timeout] == {"source": "builtin", "value": "30"}
    result = change(global_path, {"TOKEN": "private-global", timeout: "15"})
    assert "private-global" not in str(result)
    current = read(personal)
    assert current["effective"]["TOKEN"] == {
        "source": "global",
        "value": "••••••••",
    }
    assert current["effective"][timeout] == {"source": "global", "value": "15"}
    assert (
        client.put(
            personal,
            headers=headers,
            json=dict(revision=stale["revision"], changes={}),
        ).status_code
        == 409
    )
    current = change(personal, {"TOKEN": ""}, browser_experimental=False)
    assert current["effective"]["TOKEN"]["source"] == "user"
    assert current["browser_experimental"] is False
    assert "browser_experimental" not in read(global_path)
    for key in ("QWENPAW_WORKING_DIR", "token"):
        assert (
            client.put(
                global_path,
                headers=headers,
                json=dict(
                    revision=read(global_path)["revision"],
                    changes={key: "secret"},
                ),
            ).status_code
            == 400
        )
    assert (
        change(personal, {"TOKEN": None})["effective"]["TOKEN"]["source"]
        == "global"
    )
    result = change(global_path, {"TOKEN": None, timeout: None})
    assert "TOKEN" not in result["effective"]
    assert read(personal)["effective"][timeout]["source"] == "builtin"


def test_admin_preconfigures_personal_environment(admin_client):
    client, token = admin_client
    user, member = _create_user(client, "member")
    path = f"/api/hub/admin/users/{user.user_id}/environment"
    headers = _headers(token)
    assert client.get(path, headers=_headers(member)).status_code == 403
    initial = client.get(path, headers=headers).raise_for_status().json()
    specs = {s["key"]: s for s in initial["catalog"]}
    assert specs["QWENPAW_LLM_STREAM_IDLE_TIMEOUT"]["default"] == "30"
    assert specs["QWENPAW_LLM_STREAM_IDLE_TIMEOUT"]["editable"]
    assert specs["QWENPAW_LLM_MAX_RETRIES"]["default"] == "3"
    assert not specs["QWENPAW_LLM_MAX_RETRIES"]["editable"]
    assert initial["keys"] == []
    body = dict(
        revision=initial["revision"],
        changes={"API_TOKEN": "private-value"},
    )
    saved = client.put(path, headers=headers, json=body)
    assert saved.raise_for_status().json()["keys"] == ["API_TOKEN"]
    assert "private-value" not in saved.text
    assert client.put(path, headers=headers, json=body).status_code == 409
    for key in ("PATH", "PYTHONPATH", "QWENPAW_RUNTIME_INTERNAL_TOKEN"):
        response = client.put(
            path,
            headers=headers,
            json=dict(
                revision=saved.json()["revision"],
                changes={key: "private-value"},
            ),
        )
        assert response.status_code == 400
        assert "private-value" not in response.text
    for route in (
        "envs",
        "envs/catalog",
        "hub/credentials",
        "agents/default/envs",
    ):
        assert client.get(
            "/api/" + route,
            headers=_headers(member),
        ).status_code in (403, 404)


def test_runtime_create_rejects_backend_overrides(
    admin_client: tuple[TestClient, str],
) -> None:
    client, token = admin_client
    top_level = client.post(
        "/api/hub/runtimes",
        json={"runtime_id": "top-level", "provisioner": "docker"},
        headers=_headers(token),
    )
    metadata = client.post(
        "/api/hub/runtimes",
        json={
            "runtime_id": "metadata",
            "metadata": {"docker": {"image": "attacker/image"}},
        },
        headers=_headers(token),
    )

    assert top_level.status_code == 422
    assert metadata.status_code == 400


def test_console_assets_use_precompression_and_immutable_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    static_dir = tmp_path / "console"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    source = b"const product = 'QwenPaw';" * 100
    asset = assets_dir / "index-contenthash.js"
    small_source = b"export const ready = true;"
    small_asset = assets_dir / "small-contenthash.js"
    asset.write_bytes(source)
    small_asset.write_bytes(small_source)
    asset.with_suffix(".js.br").write_bytes(b"brotli-placeholder")
    asset.with_suffix(".js.gz").write_bytes(gzip.compress(source))
    (static_dir / "index.html").write_text(
        "<div id='root'></div>",
        encoding="utf-8",
    )
    monkeypatch.setenv("QWENPAW_CONSOLE_STATIC_DIR", str(static_dir))

    with _client(tmp_path) as client:
        compressed = client.get(
            "/assets/index-contenthash.js",
            headers={"Accept-Encoding": "br;q=0, gzip;q=1"},
        )
        identity = client.get(
            "/assets/index-contenthash.js",
            headers={"Accept-Encoding": "identity"},
        )
        small_fallback = client.get(
            "/assets/small-contenthash.js",
            headers={"Accept-Encoding": "br, gzip"},
        )

    assert compressed.status_code == 200
    assert compressed.content == source
    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.headers["vary"] == "Accept-Encoding"
    assert "immutable" in compressed.headers["cache-control"]
    assert identity.status_code == 200
    assert identity.content == source
    assert "content-encoding" not in identity.headers
    assert small_fallback.status_code == 200
    assert small_fallback.content == small_source
    assert "content-encoding" not in small_fallback.headers


def test_public_bind_requires_initialized_admin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QWENPAW_HUB_DIR", str(tmp_path))

    with pytest.raises(ValueError, match="initialized, enabled administrator"):
        run_hub_app(
            host="0.0.0.0",
            port=8088,
            log_level="info",
            force_public=True,
        )


def test_public_bind_starts_after_admin_initialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QWENPAW_HUB_DIR", str(tmp_path))
    database = tmp_path / "control.db"
    vault = TenantCredentialVault(
        database,
        tmp_path / "secrets" / ".vault_key",
    )
    HubAuthService(database, vault).register("owner", "safe-password")
    config_path = tmp_path / "hub.yaml"
    config_path.write_text(
        "version: 1\ncontrol_plane:\n"
        "  public_base_url: http://qwenpaw.example.com",
        encoding="utf-8",
    )

    with (
        patch("qwenpaw.hub.control_app.create_hub_app") as create_app,
        patch("qwenpaw.hub.control_app.uvicorn.run") as uvicorn_run,
    ):
        run_hub_app(
            host="::",
            port=8088,
            log_level="info",
            config_path=config_path,
            force_public=True,
        )

    uvicorn_run.assert_called_once()
    assert uvicorn_run.call_args.kwargs["host"] == "::"
    create_app.assert_called_once()


def test_public_bind_requires_public_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QWENPAW_HUB_DIR", str(tmp_path))
    database = tmp_path / "control.db"
    vault = TenantCredentialVault(
        database,
        tmp_path / "secrets" / ".vault_key",
    )
    HubAuthService(database, vault).register("owner", "safe-password")

    with pytest.raises(ValueError, match="public_base_url"):
        run_hub_app(
            host="0.0.0.0",
            port=8088,
            log_level="info",
            force_public=True,
        )


def test_unavailable_provisioner_keeps_control_plane_in_safe_mode(
    tmp_path: Path,
) -> None:
    with _client(tmp_path, provisioner_available=False) as client:
        anonymous_health = client.get("/api/hub/healthz")
        token = _register(client, "owner")
        health = client.get(
            "/api/hub/healthz",
            headers=_headers(token),
        )
        created = client.post(
            "/api/hub/runtimes",
            json={"runtime_id": _first_agent(client, token)},
            headers=_headers(token),
        )
        proxied = client.get(
            "/api/runtime-probe",
            headers=_headers(token),
        )

        assert anonymous_health.status_code == 401
        assert health.status_code == 200
        assert health.json()["status"] == "degraded"
        assert health.json()["runtime_available"] is False
        assert health.json()["provisioner_statuses"]["local"] == {
            "available": False,
            "reason": "sandbox unavailable",
            "security_level": "isolated-local",
        }
        assert created.status_code == 503
        assert proxied.status_code == 503
        assert client.app.state.runtime_service.registry.list() == []


@pytest.mark.parametrize("start_fails", [False, True])
def test_health_starts_runtime_once_without_blocking_control_plane(
    tmp_path: Path,
    start_fails: bool,
) -> None:
    provisioner = _FakeProvisioner()
    entered = threading.Event()
    release = threading.Event()

    def slow_start(
        record: RuntimeRecord,
        credentials: Mapping[str, str],
    ) -> RuntimeRecord:
        del credentials
        entered.set()
        assert release.wait(timeout=3)
        if start_fails:
            raise RuntimeError("Runtime image is incompatible")
        return replace(record, state=RuntimeState.RUNNING, pid=100)

    with (
        patch.object(provisioner, "start", side_effect=slow_start) as start,
        _client(tmp_path, runtime_provisioner=provisioner) as client,
    ):
        headers = _headers(_register(client, "owner"))

        first = client.get("/api/hub/healthz", headers=headers)
        assert first.status_code == 200
        assert first.json()["runtime_state"] == "starting"
        assert entered.wait(timeout=1)

        version = client.get("/api/version")
        second = client.get("/api/hub/healthz", headers=headers)

        assert version.status_code == 200
        assert second.status_code == 200
        assert second.json()["runtime_state"] == "starting"
        assert start.call_count == 1

        release.set()
        deadline = time.monotonic() + 1
        service = client.app.state.runtime_service
        runtime_id = service.registry.list()[0].runtime_id
        while service.active_operation(runtime_id):
            if time.monotonic() >= deadline:
                pytest.fail("Runtime start operation did not finish")
            time.sleep(0.01)

        ready = client.get("/api/hub/healthz", headers=headers)
        assert ready.json()["runtime_state"] == (
            "failed" if start_fails else "running"
        )
        if start_fails:
            for _ in range(2):
                response = client.get("/api/agents", headers=headers)
                assert response.status_code == 503
                assert "image is incompatible" in response.json()["detail"]
            assert start.call_count == 1
            items = client.get(
                "/api/hub/runtimes",
                headers=headers,
            ).json()["items"]
            assert items[0]["state"] == "failed"
            assert items[0]["endpoint"] == ""

        event_loop_threads: list[int] = []
        registry_read_threads: list[int] = []
        runtime_available = service.runtime_available
        get_runtime = service.get

        def track_event_loop() -> bool:
            event_loop_threads.append(threading.get_ident())
            return runtime_available()

        def track_registry_read(runtime_id: str) -> RuntimeRecord:
            registry_read_threads.append(threading.get_ident())
            return get_runtime(runtime_id)

        with (
            patch.object(service, "runtime_available", track_event_loop),
            patch.object(service, "get", track_registry_read),
        ):
            checked = client.get("/api/hub/healthz", headers=headers)

        assert checked.status_code == 200
        assert registry_read_threads
        assert event_loop_threads[0] not in registry_read_threads


def test_runtime_ownership_and_admin_user_management(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        admin_token = _register(client, "owner")
        current_settings = client.get(
            "/api/hub/admin/settings",
            headers=_headers(admin_token),
        )
        payload = current_settings.json()
        payload["config"]["control_plane"]["registration"]["mode"] = "open"
        settings = client.put(
            "/api/hub/admin/settings",
            json={
                "revision": payload["revision"],
                "config": payload["config"],
            },
            headers=_headers(admin_token),
        )
        assert settings.status_code == 200
        assert settings.json()["revision"] == payload["revision"] + 1
        user_token = _register(client, "member")

        created = client.post(
            "/api/hub/runtimes",
            json={"runtime_id": _first_agent(client, admin_token)},
            headers=_headers(admin_token),
        )
        assert created.status_code == 201

        forbidden = client.get(
            f"/api/hub/runtimes/{_first_agent(client, admin_token)}",
            headers=_headers(user_token),
        )
        assert forbidden.status_code == 404

        own = client.post(
            "/api/hub/runtimes",
            json={"runtime_id": "member-runtime"},
            headers=_headers(user_token),
        )
        assert own.status_code == 403
        user_list = client.get(
            "/api/hub/runtimes",
            headers=_headers(user_token),
        )
        assert user_list.json()["items"] == []
        admin_list = client.get(
            "/api/hub/runtimes",
            headers=_headers(admin_token),
        )
        assert {item["runtime_id"] for item in admin_list.json()["items"]} == {
            _first_agent(client, admin_token),
        }

        denied_users = client.get(
            "/api/hub/admin/users",
            headers=_headers(user_token),
        )
        assert denied_users.status_code == 403

        current = client.get(
            "/api/hub/me",
            headers=_headers(admin_token),
        )
        user_id = current.json()["user_id"]
        demoted = client.patch(
            f"/api/hub/admin/users/{user_id}",
            json={"role": "user"},
            headers=_headers(admin_token),
        )
        assert demoted.status_code == 409
        assert current.json()["profile"]["workspace_dir"] == "/workspace"
        updated = client.patch(
            f"/api/hub/admin/users/{user_id}",
            json={"profile": {"workspace_dir": "/data/owner"}},
            headers=_headers(admin_token),
        )
        assert updated.status_code == 200
        assert updated.json()["profile"]["workspace_dir"] == "/data/owner"


def test_settings_apply_immediately_and_reject_stale_revision(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        admin_token = _register(client, "owner")
        current = client.get(
            "/api/hub/admin/settings",
            headers=_headers(admin_token),
        )
        assert current.status_code == 200
        payload = current.json()
        payload["config"]["capacity"] = {
            "max_running_runtimes": 0,
        }

        updated = client.put(
            "/api/hub/admin/settings",
            json={
                "revision": payload["revision"],
                "config": payload["config"],
            },
            headers=_headers(admin_token),
        )
        blocked = client.post(
            "/api/hub/runtimes",
            json={
                "runtime_id": _first_agent(client, admin_token),
                "auto_start": True,
            },
            headers=_headers(admin_token),
        )
        stale = client.put(
            "/api/hub/admin/settings",
            json={
                "revision": payload["revision"],
                "config": payload["config"],
            },
            headers=_headers(admin_token),
        )

        assert updated.status_code == 200
        assert updated.json()["revision"] == payload["revision"] + 1
        assert blocked.status_code == 409
        assert "runtime limit reached" in blocked.json()["detail"]
        assert stale.status_code == 409
        assert "changed concurrently" in stale.json()["detail"]


def test_settings_return_422_for_non_finite_proxy_timeout(
    admin_client: tuple[TestClient, str],
) -> None:
    """Hub validation errors use the shared JSON-safe response handler."""
    client, admin_token = admin_client
    current = client.get(
        "/api/hub/admin/settings",
        headers=_headers(admin_token),
    )
    payload = current.json()
    payload["config"]["control_plane"]["proxy"][
        "request_idle_timeout_seconds"
    ] = float("nan")

    response = client.put(
        "/api/hub/admin/settings",
        content=json.dumps(
            {
                "revision": payload["revision"],
                "config": payload["config"],
            },
        ),
        headers={
            **_headers(admin_token),
            "content-type": "application/json",
        },
    )

    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert error["loc"] == [
        "body",
        "config",
        "control_plane",
        "proxy",
        "request_idle_timeout_seconds",
    ]
    assert error["input"] == "NaN"


def test_standard_api_proxies_to_personal_runtime(tmp_path: Path) -> None:
    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/runtime-probe"
        assert request.headers["X-QwenPaw-Runtime-Token"]
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            stream=_ProxyStream(),
            headers={"Content-Type": "application/json"},
        )

    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport) as client:
        token = _register(client, "owner")
        response = client.get(
            "/api/runtime-probe",
            headers=_headers(token),
        )

        assert response.status_code == 200
        assert response.json() == {"product": "QwenPaw"}
        runtimes = client.get(
            "/api/hub/runtimes",
            headers=_headers(token),
        ).json()
        assert runtimes["total"] == 1
        assert runtimes["items"][0]["state"] == "running"
        assert runtimes["items"][0]["owner_user_id"]
        assert runtimes["items"][0]["runtime_id"] == _first_agent(
            client,
            token,
        )


@pytest.mark.parametrize("path", ["runtime-probe", "models"])
def test_personal_api_without_model_capability(
    tmp_path: Path,
    path: str,
) -> None:
    """An already-running runtime needs no model token for personal APIs."""
    calls = []

    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, stream=_ProxyStream())

    with _client(tmp_path, httpx.MockTransport(proxy_handler)) as client:
        token = _register(client, "owner")
        assert (
            client.get(
                "/api/runtime-probe",
                headers=_headers(token),
            ).status_code
            == 200
        )
        store = client.app.state.model_catalog.store
        with store.connect() as db:
            db.execute("DELETE FROM hub_model_runtime_tokens")
        response = client.get(f"/api/{path}", headers=_headers(token))

        assert response.status_code == 200
        assert calls == ["/api/runtime-probe", f"/api/{path}"]
        with store.connect() as db:
            assert (
                db.execute(
                    "SELECT COUNT(*) FROM hub_model_runtime_tokens",
                ).fetchone()[0]
                == 0
            )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "catalog"),
        ("POST", "v1/chat/completions"),
    ],
)
def test_model_routes_only_exist_on_model_listener(
    tmp_path: Path,
    method: str,
    path: str,
) -> None:
    """Model capabilities cannot reach control routes or bypass isolation."""
    calls = []

    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, stream=_ProxyStream())

    with _client(tmp_path, httpx.MockTransport(proxy_handler)) as client:
        token = _register(client, "owner")
        client.get("/api/runtime-probe", headers=_headers(token))
        state = client.app.state
        record = state.runtime_service.registry.list()[0]
        capability = state.model_catalog.issue_token(record)
        calls.clear()
        url = f"/api/hub/model-runtime/{path}"
        for credential in (token, capability):
            response = client.request(
                method,
                url,
                headers=_headers(credential),
                json={},
            )
            assert response.status_code in (401, 404)
        assert not calls

        with TestClient(state.model_listener.app) as model_client:
            for credential in ("", token):
                response = model_client.request(
                    method,
                    url,
                    headers=_headers(credential),
                    json={},
                )
                assert response.status_code == 401
            response = model_client.request(
                method,
                url,
                headers=_headers(capability),
                json={},
            )
            assert response.status_code == (200 if method == "GET" else 422)
            for control_path in ("admin/model-policy", "me/models"):
                assert (
                    model_client.get(
                        f"/api/hub/{control_path}",
                        headers=_headers(capability),
                    ).status_code
                    == 404
                )


def test_model_network_snapshot_is_reused_for_credentials(
    tmp_path: Path,
) -> None:
    """Binding and runtime injection share one provisioner discovery."""
    provisioner = _FakeProvisioner()
    network = RuntimeModelNetwork("127.0.0.1", "runtime-host.example")

    async def proxy_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_ProxyStream())

    with (
        patch.object(
            provisioner,
            "model_network",
            return_value=network,
        ) as discover,
        patch.object(provisioner, "start", wraps=provisioner.start) as start,
        _client(
            tmp_path,
            httpx.MockTransport(proxy_handler),
            runtime_provisioner=provisioner,
        ) as client,
    ):
        token = _register(client, "owner")
        assert (
            client.get(
                "/api/runtime-probe",
                headers=_headers(token),
            ).status_code
            == 200
        )
        discover.assert_called_once_with()
        credentials = start.call_args.args[1]
        assert credentials["QWENPAW_HUB_MODEL_URL"] == network.url(
            client.app.state.model_listener.port,
        )


def test_admin_model_test_keeps_shared_gateway(
    admin_client: tuple[TestClient, str],
) -> None:
    """Listener separation preserves administrator model test requests."""
    client, token = admin_client
    with patch.object(
        client.app.state.model_gateway,
        "call",
        return_value={"ok": True},
    ) as call:
        response = client.post(
            "/api/hub/admin/models/model-a/test",
            headers=_headers(token),
        )
    assert response.status_code == 200
    call.assert_awaited_once()
    identity, body = call.call_args.args
    assert identity["runtime_id"] == "admin-test"
    assert body["model"] == "model-a"


def test_model_startup_io_runs_outside_event_loop(tmp_path: Path) -> None:
    """Recovery and listener binding must not block the Hub event loop."""
    checked = []
    recover = ModelGateway.recover
    bind = ModelListener._bind  # pylint: disable=protected-access
    discover = _FakeProvisioner.model_network

    def assert_worker(name: str) -> None:
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        checked.append(name)

    def recover_off_loop(gateway: ModelGateway) -> None:
        assert_worker("recover")
        recover(gateway)

    def bind_off_loop(listener: ModelListener, hosts):
        assert_worker("bind")
        return bind(listener, hosts)

    def discover_off_loop(provisioner: _FakeProvisioner):
        assert_worker("discover")
        return discover(provisioner)

    with (
        patch.object(ModelGateway, "recover", recover_off_loop),
        patch.object(ModelListener, "_bind", bind_off_loop),
        patch.object(_FakeProvisioner, "model_network", discover_off_loop),
        _client(tmp_path),
    ):
        assert checked == ["recover", "discover", "bind"]


def test_model_secret_cleanup_log_is_redacted(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cleanup failure cannot leak keys or vault references via errors."""
    with _client(tmp_path) as client:
        catalog = client.app.state.model_catalog
        body = ConnectionBody(
            name="Provider",
            base_url="https://example.com/v1",
            api_key="test-sensitive-key",
            quota_scope="provider",
        )
        with (
            patch.object(
                catalog,
                "_validate_default",
                side_effect=ValueError("invalid default"),
            ),
            patch.object(
                catalog.vault,
                "delete",
                side_effect=RuntimeError("MODEL_reference test-sensitive-key"),
            ),
            pytest.raises(ValueError, match="invalid default"),
        ):
            catalog.save_connection(body)
        assert "Could not remove unused model secret" in caplog.text
        assert "MODEL_" not in caplog.text
        assert body.api_key not in caplog.text


def test_runtime_create_rejects_endpoint_overrides(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        response = client.post(
            "/api/hub/runtimes",
            json={
                "runtime_id": "external-runtime",
                "host": "192.0.2.10",
                "port": 8088,
            },
            headers=_headers(token),
        )

    assert response.status_code == 422


def test_proxy_rejects_non_loopback_runtime_record(tmp_path: Path) -> None:
    calls = 0

    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return httpx.Response(200, stream=_ProxyStream())

    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport) as client:
        token = _register(client, "owner")
        headers = _headers(token)
        assert client.get("/api/probe", headers=headers).status_code == 200
        service = client.app.state.runtime_service
        record = service.registry.list()[0]
        service.registry.save(replace(record, host="192.0.2.10"))

        response = client.get("/api/probe", headers=headers)

    assert response.status_code == 503
    assert "loopback-only" in response.json()["detail"]
    assert calls == 1


def test_proxy_rejects_declared_request_body_over_limit(
    tmp_path: Path,
) -> None:
    called = False

    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        del request
        called = True
        return httpx.Response(200, stream=_ProxyStream())

    config = HubConfig(
        control_plane=ControlPlaneConfig(
            proxy=RuntimeProxyConfig(max_request_size_mb=1),
        ),
    )
    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport, hub_config=config) as client:
        token = _register(client, "owner")
        response = client.post(
            "/api/runtime-probe",
            content=b"x" * (1024 * 1024 + 1),
            headers=_headers(token),
        )

    assert response.status_code == 413
    assert called is False


def test_proxy_times_out_waiting_for_response_headers(
    tmp_path: Path,
) -> None:
    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        await asyncio.sleep(0.05)
        return httpx.Response(200, stream=_ProxyStream())

    config = HubConfig(
        control_plane=ControlPlaneConfig(
            proxy=RuntimeProxyConfig(
                response_header_timeout_seconds=0.01,
            ),
        ),
    )
    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport, hub_config=config) as client:
        token = _register(client, "owner")
        response = client.post(
            "/api/runtime-probe",
            content=b"request",
            headers=_headers(token),
        )

    assert response.status_code == 504


def test_proxy_does_not_time_out_stream_after_response_headers(
    tmp_path: Path,
) -> None:
    class _SlowResponseStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await asyncio.sleep(0.05)
            yield b"event: complete\n\n"

    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            stream=_SlowResponseStream(),
            headers={"Content-Type": "text/event-stream"},
        )

    config = HubConfig(
        control_plane=ControlPlaneConfig(
            proxy=RuntimeProxyConfig(
                response_header_timeout_seconds=0.01,
            ),
        ),
    )
    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport, hub_config=config) as client:
        token = _register(client, "owner")
        response = client.get(
            "/api/runtime-events",
            headers=_headers(token),
        )

    assert response.status_code == 200
    assert response.text == "event: complete\n\n"


def test_deleted_personal_runtime_is_recreated_on_explicit_restart(
    tmp_path: Path,
) -> None:
    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, stream=_ProxyStream())

    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport) as client:
        admin_token = _register(client, "owner")
        member, member_token = _create_user(client, "member")
        member_headers = _headers(member_token)
        assert (
            client.get("/api/probe", headers=member_headers).status_code == 200
        )
        runtime_id = f"personal-{member.user_id[:24]}"
        original = client.app.state.runtime_service.get(runtime_id)
        marker = original.working_dir / "retained.txt"
        marker.write_text("retained", encoding="utf-8")

        stopped = client.post(
            f"/api/hub/runtimes/{runtime_id}/stop",
            headers=_headers(admin_token),
        )
        deleted = client.delete(
            f"/api/hub/runtimes/{runtime_id}",
            headers=_headers(admin_token),
        )
        assert (
            client.get("/api/probe", headers=member_headers).status_code == 423
        )
        recreated_response = client.post(
            "/api/hub/me/runtime/restart",
            headers=member_headers,
        )
        recreated = client.app.state.runtime_service.get(runtime_id)

        assert stopped.status_code == 200
        assert deleted.status_code == 204
        assert recreated_response.status_code == 200
        assert recreated.runtime_id == runtime_id
        assert recreated.owner_user_id == member.user_id
        assert recreated.state is RuntimeState.RUNNING
        assert marker.read_text(encoding="utf-8") == "retained"


def test_proxy_closes_upstream_client_when_request_disconnects(
    tmp_path: Path,
) -> None:
    class _DisconnectingClient:
        closed = False

        def build_request(self, *_: object, **__: object) -> object:
            return object()

        async def send(self, *_: object, **__: object) -> None:
            raise ClientDisconnect()

        async def aclose(self) -> None:
            self.closed = True

    upstream_client = _DisconnectingClient()
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        with patch(
            "qwenpaw.hub.control_app.httpx.AsyncClient",
            return_value=upstream_client,
        ):
            response = client.post(
                "/api/runtime-probe",
                content=b"partial request",
                headers=_headers(token),
            )

    assert response.status_code == 499
    assert response.content == b""
    assert upstream_client.closed is True


def test_authenticated_user_changes_only_their_password(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        old_token = _register(client, "owner")

        changed = client.post(
            "/api/hub/me/password",
            json={"new_password": "new-safe-password"},
            headers=_headers(old_token),
        )

        assert changed.status_code == 200
        assert changed.json()["username"] == "owner"
        assert "token" not in changed.json()
        assert (
            client.get(
                "/api/hub/me",
                headers=_headers(old_token),
            ).status_code
            == 401
        )
        login = client.post(
            "/api/auth/login",
            json={
                "username": "owner",
                "password": "new-safe-password",
            },
        )
        assert login.status_code == 200
        new_token = login.json()["token"]
        assert (
            client.get(
                "/api/hub/me",
                headers=_headers(new_token),
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/auth/login",
                json={"username": "owner", "password": "safe-password"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/auth/login",
                json={
                    "username": "owner",
                    "password": "new-safe-password",
                },
            ).status_code
            == 200
        )


def test_authenticated_user_restarts_only_their_personal_runtime(
    tmp_path: Path,
) -> None:
    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, stream=_ProxyStream())

    with _client(tmp_path, httpx.MockTransport(proxy_handler)) as client:
        admin_token = _register(client, "owner")
        member, member_token = _create_user(client, "member")
        client.get("/api/probe", headers=_headers(admin_token))
        client.get("/api/probe", headers=_headers(member_token))

        restarted = client.post(
            "/api/hub/me/runtime/restart",
            headers=_headers(member_token),
        )
        audit = client.get(
            "/api/hub/admin/audit?action=runtime.restart",
            headers=_headers(admin_token),
        )

        assert restarted.status_code == 200
        assert restarted.json()["owner_user_id"] == member.user_id
        assert restarted.json()["runtime_id"].startswith(
            f"personal-{member.user_id[:24]}",
        )
        assert audit.status_code == 200
        assert audit.json()["total"] == 1
        assert audit.json()["items"][0]["actor_user_id"] == member.user_id


def test_admin_stop_and_disable_have_distinct_owner_recovery(
    tmp_path: Path,
) -> None:
    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, stream=_ProxyStream())

    with _client(tmp_path, httpx.MockTransport(proxy_handler)) as client:
        admin_token = _register(client, "owner")
        member, member_token = _create_user(client, "member")
        member_headers = _headers(member_token)
        assert (
            client.get("/api/probe", headers=member_headers).status_code == 200
        )
        runtime_id = f"personal-{member.user_id[:24]}"

        stopped = client.post(
            f"/api/hub/runtimes/{runtime_id}/stop",
            headers=_headers(admin_token),
        )
        health = client.get("/api/hub/healthz", headers=member_headers)
        blocked_proxy = client.get("/api/probe", headers=member_headers)

        assert stopped.status_code == 200
        assert stopped.json()["desired_state"] == "stopped"
        assert stopped.json()["start_policy"] == "owner_allowed"
        assert health.json()["runtime_desired_state"] == "stopped"
        assert health.json()["runtime_start_policy"] == "owner_allowed"
        assert blocked_proxy.status_code == 423
        assert (
            client.app.state.runtime_service.get(
                runtime_id,
            ).state
            is RuntimeState.STOPPED
        )

        restarted = client.post(
            "/api/hub/me/runtime/restart",
            headers=member_headers,
        )
        assert restarted.status_code == 200
        assert restarted.json()["state"] == "running"

        disabled = client.post(
            f"/api/hub/runtimes/{runtime_id}/disable",
            headers=_headers(admin_token),
        )
        denied_delete = client.delete(
            f"/api/hub/runtimes/{runtime_id}",
            headers=member_headers,
        )
        retained = client.get(
            f"/api/hub/runtimes/{runtime_id}",
            headers=member_headers,
        )
        denied_restart = client.post(
            "/api/hub/me/runtime/restart",
            headers=member_headers,
        )
        denied_start = client.post(
            f"/api/hub/runtimes/{runtime_id}/start",
            headers=member_headers,
        )

        assert disabled.status_code == 200
        assert disabled.json()["start_policy"] == "admin_only"
        assert denied_delete.status_code == 403
        assert retained.status_code == 200
        assert retained.json()["start_policy"] == "admin_only"
        assert denied_restart.status_code == 423
        assert denied_start.status_code == 403

        enabled = client.post(
            f"/api/hub/runtimes/{runtime_id}/start",
            headers=_headers(admin_token),
        )
        assert enabled.status_code == 200
        assert enabled.json()["start_policy"] == "owner_allowed"
        assert (
            client.get("/api/probe", headers=member_headers).status_code == 200
        )
        assert (
            client.post(
                f"/api/hub/runtimes/{runtime_id}/stop",
                headers=_headers(admin_token),
            ).status_code
            == 200
        )
        assert (
            client.delete(
                f"/api/hub/runtimes/{runtime_id}",
                headers=_headers(admin_token),
            ).status_code
            == 204
        )


def test_hub_lists_use_server_side_pagination_and_filters(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        auth = client.app.state.auth_service
        for index in range(4):
            runtime_token = token
            if index:
                username = f"member-{index}"
                auth.create_user(
                    username=username,
                    password="safe-password",
                )
                _, runtime_token = auth.authenticate(
                    username,
                    "safe-password",
                )
            created = client.post(
                "/api/hub/me/runtime/restart",
                headers=_headers(runtime_token),
            )
            runtime_id = created.raise_for_status().json()["runtime_id"]

        page = client.get(
            "/api/hub/runtimes?page=2&page_size=2",
            headers=_headers(token),
        )
        filtered = client.get(
            f"/api/hub/runtimes?q={runtime_id}&state=running",
            headers=_headers(token),
        )

        assert page.status_code == 200
        assert page.json()["total"] == 4
        assert page.json()["pages"] == 2
        assert len(page.json()["items"]) == 2
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["runtime_id"] == runtime_id
        assert filtered.json()["items"][0]["owner_username"] == "member-3"
        assert filtered.json()["items"][0]["owner_role"] == "user"

        username_search = client.get(
            "/api/hub/runtimes?q=owner",
            headers=_headers(token),
        )
        username_filter = client.get(
            "/api/hub/runtimes?owner=owner",
            headers=_headers(token),
        )

        assert username_search.status_code == 200
        assert username_search.json()["total"] == 1
        assert username_filter.status_code == 200
        assert username_filter.json()["total"] == 1


def test_deleted_runtime_owner_returns_no_username(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        admin_token = _register(client, "owner")
        auth = client.app.state.auth_service
        member, member_token = _create_user(client, "former-member")
        created = client.post(
            "/api/hub/me/runtime/restart",
            headers=_headers(member_token),
        )
        with closing(sqlite3.connect(auth.database_path)) as connection:
            with connection:
                connection.execute(
                    "UPDATE hub_users SET deleted_at = ? WHERE user_id = ?",
                    ("2026-01-01T00:00:00Z", member.user_id),
                )
        runtimes = client.get(
            f"/api/hub/runtimes?q=personal-{member.user_id[:24]}",
            headers=_headers(admin_token),
        )

    assert created.status_code == 200
    assert created.json()["owner_username"] == "former-member"
    assert runtimes.status_code == 200
    assert runtimes.json()["items"][0]["owner_username"] is None
    assert runtimes.json()["items"][0]["owner_role"] is None


def test_operations_overview_and_audit_are_real_and_sanitized(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        uid = client.app.state.auth_service.list_users()[0].user_id
        path = f"/api/hub/admin/users/{uid}/environment"
        revision = client.get(path, headers=_headers(token)).json()["revision"]
        stored = client.put(
            path,
            headers=_headers(token),
            json=dict(
                revision=revision,
                changes={"OPENAI_API_KEY": "must-never-be-audited"},
            ),
        )
        created = client.post(
            "/api/hub/runtimes",
            json={"runtime_id": _first_agent(client, token)},
            headers=_headers(token),
        )

        overview = client.get(
            "/api/hub/admin/overview",
            headers=_headers(token),
        )
        audit = client.get(
            "/api/hub/admin/audit?page_size=10",
            headers=_headers(token),
        )

        assert stored.status_code == 200
        assert created.status_code == 201
        assert overview.status_code == 200
        assert overview.json()["total_runtimes"] == 1
        assert overview.json()["runtime_counts"]["created"] == 1
        assert overview.json()["total_users"] == 1
        assert set(overview.json()["host"]) == {
            "cpu_percent",
            "memory_percent",
            "disk_percent",
            "memory_used",
            "memory_total",
            "memory_available",
            "disk_used",
            "disk_total",
            "disk_free",
            "disk_path",
        }
        assert audit.status_code == 200
        assert audit.json()["total"] == 3
        assert "must-never-be-audited" not in audit.text
        assert {event["action"] for event in audit.json()["items"]} == {
            "auth.register",
            "environment.update",
            "runtime.create",
        }


def test_login_attempts_are_audited_with_outcome_and_source(
    tmp_path: Path,
) -> None:
    """Granted and rejected logins must both reach the audit log."""
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        granted = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "safe-password"},
        )
        rejected = client.post(
            "/api/auth/login",
            json={"username": "owner", "password": "wrong-password"},
        )

        audit = client.get(
            "/api/hub/admin/audit?action=auth.login&page_size=10",
            headers=_headers(token),
        )
        events = audit.json()["items"]

        assert granted.status_code == 200
        assert rejected.status_code == 401
        assert audit.json()["total"] == 2
        assert {event["outcome"] for event in events} == {
            "failure",
            "success",
        }
        failure = next(
            event for event in events if event["outcome"] == "failure"
        )
        success = next(
            event for event in events if event["outcome"] == "success"
        )
        assert failure["actor_username"] == "owner"
        assert failure["remote_address"]
        assert failure["detail"]["reason"]
        assert success["actor_user_id"]
        assert "wrong-password" not in audit.text


def test_rejected_registration_is_audited(tmp_path: Path) -> None:
    """A denied registration attempt must leave an audit trail."""
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        duplicate = client.post(
            "/api/auth/register",
            json={"username": "owner", "password": "safe-password"},
        )

        audit = client.get(
            "/api/hub/admin/audit?action=auth.register",
            headers=_headers(token),
        )
        events = audit.json()["items"]

        assert duplicate.status_code in (403, 409)
        assert audit.json()["total"] == 2
        denied = next(
            event for event in events if event["outcome"] == "failure"
        )
        assert denied["actor_username"] == "owner"
        assert denied["detail"]["reason"]


def test_invitation_failures_map_to_distinct_statuses(
    tmp_path: Path,
) -> None:
    """Each invitation rejection reason keeps its own HTTP semantics."""
    config = HubConfig(
        control_plane=ControlPlaneConfig(
            security=AccessSecurityConfig(
                registration_rate_limit=RateLimitConfig(
                    max_attempts=100,
                    window_seconds=3600,
                    block_seconds=3600,
                ),
            ),
        ),
    )
    with _client(tmp_path, hub_config=config) as client:
        admin_token = _register(client, "owner")
        database = tmp_path / "control.db"
        with closing(sqlite3.connect(database)) as connection:
            with connection:
                connection.execute(
                    "UPDATE hub_settings SET value_json = ? WHERE key = ?",
                    ('"invite"', "registration_mode"),
                )
        invitations = InvitationService(
            GovernanceStore(database),
            client.app.state.auth_service,
        )

        def issue(**overrides) -> dict:
            values = {
                "template_id": None,
                "max_uses": 1,
                "valid_days": 7,
                "request_id": uuid.uuid4().hex,
                "model_ids": [],
                "count": 1,
                "note": "support batch",
                "token_limit": None,
                "inherit_budget": True,
            }
            values.update(overrides)
            return invitations.create(
                "owner",
                SimpleNamespace(**values),
            )

        def attempt(username: str, code: str):
            return client.post(
                "/api/auth/register",
                json={
                    "username": username,
                    "password": "safe-password",
                    "invite_code": code,
                },
            )

        missing = attempt("u-missing", "forged-code")
        assert missing.status_code == 404
        assert missing.json()["detail"] == ("Invitation code not found")

        revoked_batch = issue()
        invitations.revoke(revoked_batch["id"])
        revoked = attempt(
            "u-revoked",
            revoked_batch["codes"][0]["code"],
        )
        assert revoked.status_code == 410
        assert revoked.json()["detail"] == "Invitation revoked"

        used_code = issue()["codes"][0]["code"]
        assert attempt("u-first", used_code).status_code == 200
        replay = attempt("u-replay", used_code)
        assert replay.status_code == 409
        assert replay.json()["detail"] == "Invitation already used"

        expired_batch = issue()
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        with closing(sqlite3.connect(database)) as connection:
            with connection:
                connection.execute(
                    "UPDATE hub_invites SET expires_at = ? WHERE id = ?",
                    (past, expired_batch["codes"][0]["id"]),
                )
        expired = attempt(
            "u-expired",
            expired_batch["codes"][0]["code"],
        )
        assert expired.status_code == 410
        assert expired.json()["detail"] == "Invitation expired"

        # The endpoint short-circuits non-invite modes, so the
        # registration_closed branch is only reachable through a
        # mode flip racing the request; force it deterministically.
        race_batch = issue()
        with patch.object(
            InvitationService,
            "redeem",
            side_effect=InvitationError("registration_closed"),
        ):
            race = attempt(
                "u-race",
                race_batch["codes"][0]["code"],
            )
        assert race.status_code == 403
        assert race.json()["detail"] == ("Invitation registration disabled")

        audit = client.get(
            "/api/hub/admin/audit?action=auth.register",
            headers=_headers(admin_token),
        )
        reasons = [
            event["detail"]["reason"]
            for event in audit.json()["items"]
            if event["outcome"] == "failure"
        ]
        assert set(reasons) == {
            "invitation.not_found",
            "invitation.revoked",
            "invitation.already_used",
            "invitation.expired",
            "invitation.registration_closed",
        }


def test_failed_runtime_creation_is_audited(tmp_path: Path) -> None:
    """A rejected runtime creation must be audited, not silently lost."""
    with _client(tmp_path, provisioner_available=False) as client:
        token = _register(client, "owner")
        created = client.post(
            "/api/hub/runtimes",
            json={"runtime_id": _first_agent(client, token)},
            headers=_headers(token),
        )

        audit = client.get(
            "/api/hub/admin/audit?action=runtime.create",
            headers=_headers(token),
        )
        events = audit.json()["items"]

        assert created.status_code == 503
        assert audit.json()["total"] == 1
        assert events[0]["outcome"] == "failure"
        assert events[0]["resource_id"] == _first_agent(client, token)
        assert "sandbox unavailable" in events[0]["detail"]["reason"]


def test_reserved_metadata_rejection_is_audited(tmp_path: Path) -> None:
    """A denied backend override must be audited like other denials."""
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        rejected = client.post(
            "/api/hub/runtimes",
            json={
                "runtime_id": "blocked",
                "metadata": {"docker": {"image": "attacker/image"}},
            },
            headers=_headers(token),
        )

        audit = client.get(
            "/api/hub/admin/audit?action=runtime.create&outcome=failure",
            headers=_headers(token),
        )
        events = audit.json()["items"]

        assert rejected.status_code == 400
        assert audit.json()["total"] == 1
        assert events[0]["resource_id"] == "blocked"
        assert "administrator-controlled" in events[0]["detail"]["reason"]
        assert "docker" in events[0]["detail"]["reason"]
        assert "attacker/image" not in audit.text


def test_audit_store_failure_never_blocks_authentication(
    tmp_path: Path,
) -> None:
    """Broken telemetry must not mask the real authentication result."""
    with _client(tmp_path) as client:
        _register(client, "owner")
        with patch.object(
            client.app.state.operations,
            "record",
            side_effect=RuntimeError("database is locked"),
        ):
            granted = client.post(
                "/api/auth/login",
                json={"username": "owner", "password": "safe-password"},
            )
            rejected = client.post(
                "/api/auth/login",
                json={"username": "owner", "password": "wrong-password"},
            )

        assert granted.status_code == 200
        assert granted.json()["token"]
        assert rejected.status_code == 401


def test_audit_store_failure_keeps_runtime_error_status(
    tmp_path: Path,
) -> None:
    """Broken telemetry must not replace the real runtime error status."""
    with _client(tmp_path, provisioner_available=False) as client:
        token = _register(client, "owner")
        with patch.object(
            client.app.state.operations,
            "record",
            side_effect=RuntimeError("database is locked"),
        ):
            created = client.post(
                "/api/hub/runtimes",
                json={"runtime_id": _first_agent(client, token)},
                headers=_headers(token),
            )

        assert created.status_code == 503
        assert "sandbox unavailable" in created.json()["detail"]


@pytest.mark.parametrize(
    ("start_path", "callback_path"),
    [
        (
            "/api/providers/openrouter/oauth/start",
            "/api/providers/openrouter/oauth/callback",
        ),
        (
            "/api/agents/default/mcp/oauth/start/test-client",
            "/api/mcp/oauth/callback",
        ),
    ],
)
def test_oauth_callback_route_is_stable_and_runtime_scoped(
    tmp_path: Path,
    start_path: str,
    callback_path: str,
) -> None:
    callback_urls: list[str] = []

    async def proxy_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            callback_url = request.headers["X-QwenPaw-Hub-OAuth-Callback-Url"]
            callback_urls.append(callback_url)
            assert callback_url.startswith(
                "https://qwenpaw.example.com/base/",
            )
            assert callback_url != "https://attacker.example/callback"
            return httpx.Response(
                200,
                stream=_ProxyStream(),
                headers={"Content-Type": "application/json"},
            )
        assert request.url.path == callback_path
        assert request.url.query == b"code=code-value&state=state-value"
        assert request.headers["X-QwenPaw-Runtime-Token"]
        return httpx.Response(
            200,
            text="callback complete",
            headers={"Content-Type": "text/html"},
        )

    config = HubConfig(
        control_plane=ControlPlaneConfig(
            public_base_url="https://qwenpaw.example.com/base",
        ),
    )
    transport = httpx.MockTransport(proxy_handler)
    with _client(tmp_path, transport, hub_config=config) as client:
        token = _register(client, "owner")
        started = client.post(
            start_path,
            headers={
                **_headers(token),
                "X-QwenPaw-Hub-OAuth-Callback-Url": (
                    "https://attacker.example/callback"
                ),
            },
        )
        if "/mcp/" in start_path:
            assert started.status_code == 403
            return
        assert started.status_code == 200

        relay_url = urlsplit(callback_urls[0])
        relay_path = relay_url.path.removeprefix("/base")
        assert "personal-" in relay_path
        callback = client.get(
            f"{relay_path}?code=code-value&state=state-value",
        )
        repeated = client.get(
            f"{relay_path}?code=code-value&state=state-value",
        )

        assert callback.status_code == 200
        assert callback.text == "callback complete"
        assert repeated.status_code == 200


def test_regular_runtime_callback_still_requires_login(
    hub_client: TestClient,
) -> None:
    response = hub_client.get(
        "/api/providers/openrouter/oauth/callback",
        params={"code": "value"},
    )

    assert response.status_code == 401


@pytest.mark.parametrize(f"protocol", [f"responses", f"anthropic"])
def test_hub_native_provider_dispatch_and_settlement(admin_client, protocol):
    client, token = admin_client
    headers = _headers(token)
    received = []

    def upstream(request):
        received.append(request)
        body = json.loads(request.content)
        if protocol == f"anthropic":
            assert request.url.path.endswith(f"/messages")
            assert request.headers[f"x-api-key"] == f"isolated-key"
            assert body[f"max_tokens"] == 16
            payload = {
                f"id": f"msg-1",
                f"content": [{f"type": f"text", f"text": f"OK"}],
                f"stop_reason": f"end_turn",
                f"usage": {
                    f"input_tokens": 3,
                    f"output_tokens": 1,
                    f"cache_read_input_tokens": 10,
                },
            }
        else:
            assert request.url.path.endswith(f"/responses")
            assert request.headers[f"authorization"] == f"Bearer isolated-key"
            assert body[f"max_output_tokens"] == 16
            payload = {
                f"id": f"resp-1",
                f"status": f"completed",
                f"output": [
                    {
                        f"type": f"message",
                        f"content": [
                            {f"type": f"output_text", f"text": f"OK"},
                        ],
                    },
                ],
                f"usage": {f"input_tokens": 13, f"output_tokens": 1},
            }
        return httpx.Response(200, json=payload)

    client.app.state.model_gateway.transport = httpx.MockTransport(upstream)
    connection = client.post(
        f"/api/hub/admin/model-connections",
        headers=headers,
        json={
            f"name": f"Custom",
            f"protocol": protocol,
            f"base_url": f"https://custom.example/v1",
            f"api_key": f"isolated-key",
            f"quota_scope": f"custom",
        },
    )
    assert connection.status_code == 200, connection.text
    model = client.post(
        f"/api/hub/admin/models",
        headers=headers,
        json={
            f"connection_id": connection.json()[f"id"],
            f"upstream_model": f"private-model",
            f"name": f"Shared model",
            f"input_token_limit": 4000,
            f"output_token_limit": 128,
            f"budget_verified": True,
        },
    )
    assert model.status_code == 200, model.text
    response = client.post(
        f"/api/hub/admin/models/{model.json()['id']}/test",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()[f"usage"][f"total_tokens"] == 14
    assert response.json()[f"choices"][0][f"message"][f"content"] == f"OK"
    assert len(received) == 1
    with client.app.state.model_catalog.store.connect() as db:
        row = db.execute(f"SELECT status FROM hub_model_requests").fetchone()
        assert row[f"status"] != f"dispatched"


def test_pawapp_cleanup_cors_uses_explicit_origins(tmp_path):
    origin = "http://localhost:5173"
    with patch("qwenpaw.hub.control_app.CORS_ORIGINS", origin):
        with _client(tmp_path) as client:
            headers = {
                "Origin": origin,
                "Access-Control-Request-Method": "DELETE",
            }
            allowed = client.options(
                "/api/hub/pawapps/sessions",
                headers=headers,
            )
            assert allowed.status_code == 200
            assert allowed.headers["access-control-allow-origin"] == origin
            assert (
                allowed.headers["access-control-allow-credentials"] == "true"
            )
            headers["Origin"] = "https://untrusted.example"
            denied = client.options(
                "/api/hub/pawapps/sessions",
                headers=headers,
            )
            assert denied.status_code == 400
            assert "access-control-allow-origin" not in denied.headers


def test_preview_query_auth_reaches_real_file_route(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "preview 中文.html"
    target.write_text("<html>preview-ok</html>", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    monkeypatch.setattr(files, "_ALLOWED_ROOT", workspace)
    monkeypatch.setattr(
        files,
        "_is_preview_outside_workspace_allowed",
        lambda: False,
    )
    runtime = FastAPI()
    runtime.include_router(files.router, prefix="/api")
    with _client(tmp_path, httpx.ASGITransport(app=runtime)) as client:
        token = _register(client, "owner")
        url = f"/api/files/preview/{target}"
        assert client.get(url).status_code == 401
        assert client.get(url, params={"token": "invalid"}).status_code == 401
        response = client.get(url, params={"token": token})
        assert response.status_code == 200
        assert response.text == "<html>preview-ok</html>"
        assert client.head(url, params={"token": token}).status_code == 200
        assert (
            client.get(
                url,
                params={"token": token},
                headers={"Authorization": "Bearer invalid"},
            ).status_code
            == 401
        )
        assert (
            client.get(
                f"/api/files/preview/{outside}",
                params={"token": token},
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/agents",
                params={"token": token},
            ).status_code
            == 401
        )


def test_legacy_pawapp_grant_is_static_only(tmp_path):
    async def proxy_handler(request):
        if request.url.path == "/api/pawapps/old_app":
            return httpx.Response(200, json={"id": "old_app"})
        assert request.url.path == "/api/pawapps/old_app/static/index.html"
        return httpx.Response(200, stream=_ProxyStream())

    with _client(tmp_path, httpx.MockTransport(proxy_handler)) as client:
        token = _register(client, "owner")
        granted = client.post(
            "/api/hub/pawapps/old_app/session",
            headers=_headers(token),
        )
        assert granted.status_code == 200
        assert client.get(
            "/api/pawapps/old_app/static/index.html",
        ).json() == {"product": "QwenPaw"}
        assert client.get("/api/agents").status_code == 401
        assert (
            client.get(
                "/api/pawapps/other/static/index.html",
            ).status_code
            == 401
        )


def test_hub_avatar_identity_is_scoped_to_authenticated_user(hub_client):
    """Avatar storage belongs to the Hub account, not its runtime."""
    owner_token = _register(hub_client, "avatar-owner")
    _, member_token = _create_user(hub_client, "avatar-member")
    endpoint = "/api/profile/avatars"
    data = (
        Path(__file__).resolve().parents[3]
        / "console/public/qwenpaw-avatar.gif"
    ).read_bytes()
    assert hub_client.get(endpoint).status_code == 401
    uploaded = hub_client.post(
        endpoint,
        content=data,
        headers=_headers(owner_token),
    )
    assert uploaded.status_code == 200
    identifier = uploaded.json()["selected"]
    assert (
        hub_client.get(
            f"{endpoint}/{identifier}",
            headers=_headers(owner_token),
        ).content
        == data
    )
    assert (
        hub_client.get(
            f"{endpoint}/{identifier}",
            headers=_headers(member_token),
        ).status_code
        == 404
    )
    assert (
        hub_client.put(
            f"{endpoint}/selection",
            json={"image_id": identifier},
            headers=_headers(member_token),
        ).status_code
        == 404
    )
    assert (
        hub_client.get(
            endpoint,
            headers=_headers(member_token),
        ).json()["history"]
        == []
    )
    assert (
        hub_client.put(
            f"{endpoint}/selection",
            json={"image_id": None},
            headers=_headers(owner_token),
        ).json()["selected"]
        is None
    )


@pytest.mark.parametrize(
    "entry",
    ["direct_https", "trusted_proxy", "untrusted_proxy", "http"],
)
def test_community_password_through_authenticated_hub(
    tmp_path,
    monkeypatch,
    entry,
):
    from unittest.mock import AsyncMock
    from qwenpaw.app import auth as runtime_auth
    from qwenpaw.app._app import app as production_app
    from qwenpaw.app.routers.community_connection import (
        router as community_router,
    )

    runtime = FastAPI(middleware=production_app.user_middleware)
    runtime.include_router(community_router, prefix="/api")
    service = SimpleNamespace(
        connect_password=AsyncMock(return_value={"connected": True}),
    )
    runtime.state.community_connection_service = service
    monkeypatch.setattr(runtime_auth, "is_auth_enabled", lambda: True)
    monkeypatch.setattr(runtime_auth, "has_registered_users", lambda: True)
    monkeypatch.setattr(
        runtime_auth,
        "_get_config_cached",
        lambda: (
            SimpleNamespace(
                security=SimpleNamespace(allow_no_auth_hosts=["127.0.0.1"]),
            ),
            [],
        ),
    )

    class Provisioner(_FakeProvisioner):
        def start(self, record, credentials):
            # Emulate the per-runtime token delivered by the real provisioner.
            monkeypatch.setenv(
                "QWENPAW_RUNTIME_INTERNAL_TOKEN",
                credentials["QWENPAW_RUNTIME_INTERNAL_TOKEN"],
            )
            return super().start(record, credentials)

    seen = []

    async def upstream(request):
        seen.append(request)
        assert request.url.host == "127.0.0.1"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=runtime,
                client=("127.0.0.1", 12345),
            ),
        ) as client:
            response = await client.post(
                str(request.url),
                headers=request.headers,
                content=await request.aread(),
            )

        class BodyStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield response.content

        return httpx.Response(
            response.status_code,
            stream=BodyStream(),
            headers={"Content-Type": "application/json"},
        )

    trusted = ["127.0.0.1/32"] if entry == "trusted_proxy" else []
    config = HubConfig(
        control_plane=ControlPlaneConfig(
            public_base_url="https://public.example/base",
            security=AccessSecurityConfig(trusted_proxy_ips=trusted),
        ),
    )
    transport = httpx.MockTransport(upstream)
    with _client(
        tmp_path,
        transport,
        hub_config=config,
        runtime_provisioner=Provisioner(),
        client_address=("127.0.0.1", 50000),
    ) as client:
        token = _register(client, "owner")
        url = (
            "https" if entry == "direct_https" else "http"
        ) + "://public.example/api/community/connection/password"
        headers = {
            **_headers(token),
            "Origin": "https://public.example",
            "X-Forwarded-Host": "attacker.example",
        }
        if entry in {"trusted_proxy", "untrusted_proxy"}:
            headers["X-Forwarded-Proto"] = "https"
        response = client.post(
            url,
            headers=headers,
            json={"account": "test@example.invalid", "password": "dummy"},
        )
        assert response.status_code == 200
        service.connect_password.assert_awaited_once_with(
            "test@example.invalid",
            "dummy",
        )
        denied = client.post(
            url,
            json={"account": "test@example.invalid", "password": "dummy"},
        )
        assert denied.status_code == 401
        assert service.connect_password.await_count == 1


def test_template_onboarding_and_additive_grants(admin_client):
    client, token = admin_client
    client.headers["Authorization"] = "Bearer " + token
    url = "/api/hub/admin/templates"
    (default,) = client.get(url).raise_for_status().json()
    assert default["is_default"]
    office = dict(name="Office", language="en", prompt="Assist office staff")
    template = client.post(url, json=office).raise_for_status().json()
    target = url + "/" + template["id"]

    def create(name, **options):
        return (
            client.post(
                "/api/hub/admin/users",
                json={
                    "username": name,
                    "password": "safe-password",
                    **options,
                },
            )
            .raise_for_status()
            .json()["user_id"]
        )

    a = create("alice", template_id=template["id"])
    b = create("bob")
    assert client.delete(target).status_code == 409
    client.put(
        target,
        json={
            **next(
                t for t in client.get(url).json() if t["id"] == template["id"]
            ),
            "is_default": True,
        },
    ).raise_for_status()
    c = create("carol")

    def members():
        return {t["name"]: set(t["user_ids"]) for t in client.get(url).json()}

    assert members()["Office"] == {a, c}
    client.put(
        "/api/hub/admin/grants",
        json={
            "template_ids": [template["id"]],
            "user_ids": [a, b, *default["user_ids"]],
        },
    ).raise_for_status()
    assert members()["Office"] == {a, b, c, *default["user_ids"]}
    assert client.delete(target).status_code == 409
    assert members()[default["name"]] == {b, *default["user_ids"]}
    assert client.delete(url + "/" + default["id"]).status_code == 409


def test_restart_does_not_regrant_after_revocation(tmp_path):
    url = "/api/hub/admin/templates"
    with _client(tmp_path) as client:
        headers = _headers(_register(client, "owner"))
        (first,) = client.get(url, headers=headers).json()
        user, _ = _create_user(client, "legacy")
        other = client.post(
            url,
            headers=headers,
            json={
                "name": "New",
                "prompt": "New staff",
                "language": "en",
                "is_default": True,
            },
        ).json()
        client.put(
            f"/api/hub/admin/users/{user.user_id}/grants",
            headers=headers,
            json={"template_ids": [], "confirm_count": 1},
        ).raise_for_status()
    with _client(tmp_path) as client:
        templates = client.get(url, headers=headers).raise_for_status().json()
        assigned = {item["id"]: item["user_ids"] for item in templates}
        assert assigned[other["id"]] == []
        assert assigned[first["id"]] == first["user_ids"]


def test_primary_template_change_preserves_member_budget(admin_client):
    client, token = admin_client
    client.headers.update(_headers(token))
    url = "/api/hub/admin/templates"
    (first,) = client.get(url).json()
    other = client.post(
        url,
        json={"name": "New", "language": "en", "prompt": "Office"},
    ).json()
    user, _ = _create_user(client, "member")
    client.put(
        "/api/hub/admin/budgets/" + user.user_id,
        json={"token_limit": 123},
    ).raise_for_status()

    def transfer(template_id):
        client.put(
            f"/api/hub/admin/users/{user.user_id}/grants",
            json={
                "template_ids": [first["id"], other["id"]],
                "primary_template_id": template_id,
            },
        ).raise_for_status()
        members = client.get("/api/hub/admin/usage").json()["members"]
        return next(
            item for item in members if item["user_id"] == user.user_id
        )

    assert transfer(first["id"])["token_limit"] == 123
    assert transfer(other["id"])["token_limit"] == 123


def test_template_rejects_invalid_grants_and_personal_secrets(admin_client):
    client, token = admin_client
    client.headers["Authorization"] = "Bearer " + token
    catalog = "/api/hub/admin/capabilities"
    assert client.get(catalog).status_code == 404
    url = "/api/hub/admin/templates"
    before = client.get(url).json()
    for policy in [
        {"default_model_id": "unassigned", "model_ids": []},
        {"capabilities": {"skill/unknown": "required"}},
        {"token_limit": -1},
    ]:
        response = client.post(
            url,
            json=dict(
                name="Invalid",
                language="en",
                prompt="Hello",
                policy=policy,
            ),
        )
        assert response.status_code == 422
    assert client.get(url).json() == before


def test_template_sync_targets_changed_agents(admin_client):
    client, token = admin_client
    client.headers.update(_headers(token))
    url = "/api/hub/admin/templates"
    _create_user(client, "member")
    (current,) = client.get(url).json()
    assert current["agent_count"] == len(current["user_ids"]) == 2
    target = url + "/" + current["id"]
    client.put(
        target,
        json={**current, "description": "Edited"},
    ).raise_for_status()
    (edited,) = client.get(url).json()
    assert edited["sync"] == current["sync"]
    assert (
        client.post(
            url,
            json={
                **current,
                "name": "Copy",
                "is_default": False,
                "source": current["id"],
            },
        ).status_code
        == 409
    )
    assert client.put(target, json=current).status_code == 409
    client.put(target, json={**edited, "prompt": "Revised"}).raise_for_status()
    (final,) = client.get(url).json()
    assert list(final["sync"].values()) == ["pending", "pending"]


def test_retry_changes_only_the_selected_agent_of_the_same_user(admin_client):
    client, token = admin_client
    client.headers.update(_headers(token))
    templates = "/api/hub/admin/templates"
    (primary,) = client.get(templates).json()
    first = _first_agent(client, token)
    second = (
        client.post(
            "/api/hub/agents",
            json=dict(name="Paused", template_id=primary["id"], enabled=False),
        )
        .raise_for_status()
        .json()["agent_id"]
    )
    service = client.app.state.runtime_service
    with patch.object(service, "status", side_effect=OSError("unavailable")):
        response = client.put(
            templates + "/" + primary["id"],
            json={**primary, "prompt": "Revised"},
        )
    assert response.status_code == 503
    assert set(response.json()["detail"]["restart_failed"]) == {first}
    retry = templates + "/agents/" + first + "/retry"
    client.post(retry).raise_for_status()
    assert client.post(retry).status_code == 409
    (template,) = client.get(templates).json()
    assert template["sync"] == {first: "pending", second: "pending"}


def test_stale_sync_failure_cannot_replace_a_newer_delivery(admin_client):
    from concurrent.futures import ThreadPoolExecutor

    client, token = admin_client
    client.headers.update(_headers(token))
    templates = "/api/hub/admin/templates"
    (default,) = client.get(templates).json()
    target = templates + "/" + default["id"]
    body = {
        k: default[k] for k in ("name", "language", "is_default", "baseline")
    }
    service = client.app.state.runtime_service
    status = service.status
    blocked = threading.Event()
    release = threading.Event()

    def delayed_failure(runtime_id):
        if not blocked.is_set():
            blocked.set()
            assert release.wait(10)
            raise OSError("obsolete")
        return status(runtime_id)

    with patch.object(
        service,
        "status",
        delayed_failure,
    ), ThreadPoolExecutor() as pool:
        old = pool.submit(client.put, target, json={**body, "prompt": "First"})
        try:
            assert blocked.wait(10)
            client.put(
                target,
                json={**client.get(templates).json()[0], "prompt": "Last"},
            ).raise_for_status()
        finally:
            release.set()
        old.result().raise_for_status()
    (template,) = client.get(templates).json()
    assert template["prompt"] == "Last"
    assert list(template["sync"].values()) == ["pending"]


@patch.object(MemberSync, "reconcile", new=lambda *_: None)
def test_runtime_gateway_uses_agent_models_and_shared_primary_limit(
    admin_client,
):
    client, token = admin_client
    client.headers.update(_headers(token))
    state = client.app.state
    admin = "/api/hub/admin/"
    (primary,) = client.get(admin + "templates").json()
    (uid,) = primary["user_ids"]
    connection = (
        client.post(
            admin + "model-connections",
            json=dict(
                name="Example",
                base_url="https://custom.example/v1",
                api_key="isolated-key",
                quota_scope="example",
            ),
        )
        .raise_for_status()
        .json()
    )
    first, second = [
        client.post(
            admin + "models",
            json=dict(
                connection_id=connection["id"],
                upstream_model=name,
                name=name,
                input_token_limit=1000,
                output_token_limit=100,
                budget_verified=True,
                user_ids=[uid],
            ),
        )
        .raise_for_status()
        .json()["id"]
        for name in ("one", "two")
    ]
    client.put(
        admin + "templates/" + primary["id"],
        json={**primary, "policy": dict(model_ids=[first], token_limit=1100)},
    ).raise_for_status()
    extra = (
        client.post(
            admin + "templates",
            json=dict(
                name="Other",
                language="en",
                prompt="Hello",
                policy=dict(model_ids=[second], token_limit=0),
            ),
        )
        .raise_for_status()
        .json()
    )
    a = (
        client.post("/api/hub/me/runtime/restart")
        .raise_for_status()
        .json()["runtime_id"]
    )
    b = (
        client.post(
            "/api/hub/agents",
            json=dict(name="Work", template_id=extra["id"], grant=True),
        )
        .raise_for_status()
        .json()["agent_id"]
    )
    token = state.model_catalog.issue_token(state.runtime_service.get(a))
    tokens = {a: _headers(token + ":default"), b: _headers(token + ":" + b)}
    state.model_gateway.transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            json=dict(
                id="result",
                choices=[],
                usage=dict(prompt_tokens=5, completion_tokens=3),
            ),
        ),
    )
    root = "/api/hub/model-runtime/"
    with TestClient(state.model_listener.app) as gateway:
        for rid, expected in [(a, first), (b, second)]:
            models = client.get(
                "/api/hub/me/models",
                params={"hub_agent_id": rid},
            ).json()
            assert [m["id"] for m in models["models"]] == [expected]
            assert (
                gateway.get(root + "catalog", headers=tokens[rid]).json()
                == models
            )

        def complete(rid, model):
            return gateway.post(
                root + "v1/chat/completions",
                headers=tokens[rid],
                json=dict(model=model, messages=[]),
            )

        assert complete(b, first).json()["detail"] == "hub_model_unavailable"
        complete(b, second).raise_for_status()
        assert complete(a, first).json()["detail"] == "hub_budget_exceeded"
        client.put(
            admin + f"budgets/{uid}",
            json={"token_limit": 5000},
        ).raise_for_status()
        client.put(
            admin + "budgets/organization",
            json={"token_limit": 1100},
        ).raise_for_status()
        assert complete(a, first).json()["detail"] == "hub_budget_exceeded"
        client.put(
            admin + f"users/{uid}/grants",
            json=dict(template_ids=[primary["id"]], confirm_count=1),
        ).raise_for_status()
        assert (
            gateway.get(root + "catalog", headers=tokens[b]).status_code == 401
        )
        assert client.get("/api/hub/me/usage").json()["member"]["actual"] == 8


@patch.object(MemberSync, "reconcile", new=lambda *_: None)
def test_agent_lifecycle_retry_after_capacity_and_stop_failure(tmp_path):
    with _client(tmp_path) as client:
        token = _register(client, "owner")
        client.headers.update(_headers(token))
        service = client.app.state.runtime_service
        service.hub_config.capacity.max_running_runtimes = 1
        first = (
            client.post("/api/hub/me/runtime/restart")
            .raise_for_status()
            .json()
        )
        agents = "/api/hub/agents"
        with patch.object(MemberSync, "reconcile", side_effect=OSError):
            response = client.post(
                agents,
                json=dict(name="Extra", template_id="default"),
            )
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["saved"]
        (rid,) = detail["restart_failed"]
        retry = f"/api/hub/admin/templates/agents/{rid}/retry"
        client.post(retry).raise_for_status()
        (runtime,) = service.registry.list()
        assert runtime.runtime_id == first["runtime_id"]
        assert runtime.state == RuntimeState.RUNNING
        client.patch(
            agents + "/" + first["runtime_id"],
            json=dict(enabled=False),
        ).raise_for_status()
        config = runtime.working_dir / "workspaces" / rid / "agent.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps(
                dict(
                    channels=dict(
                        feishu=dict(enabled=False, app_id="hidden"),
                        mqtt=dict(enabled=False, host="hidden"),
                        sip=dict(enabled=False, sip_username="hidden"),
                        onebot=dict(enabled=False, access_token="hidden"),
                        telegram=dict(enabled=False, bot_token=""),
                    ),
                ),
            ),
        )
        item = client.get(agents).json()["agents"][-1]
        assert item["channels"] == ["feishu", "mqtt", "sip", "onebot"]
        assert "hidden" not in str(item)
        with patch.object(
            service.provisioners["local"],
            "stop",
            side_effect=OSError,
        ):
            response = client.put(
                "/api/hub/admin/users/" + first["owner_user_id"] + "/grants",
                json=dict(template_ids=[], confirm_count=2),
            )
            assert response.status_code == 503
        assert (
            service.get(runtime.runtime_id).desired_state
            == RuntimeState.STOPPED
        )
        assert (
            client.get(
                "/api/agents",
                params=dict(hub_agent_id=rid),
            ).status_code
            == 403
        )
        client.post(retry).raise_for_status()
        assert service.get(runtime.runtime_id).state == RuntimeState.STOPPED


@pytest.mark.parametrize("revoked", [True, False])
def test_rebind_and_pause_keeps_agent_stopped(admin_client, revoked):
    client, token = admin_client
    client.headers.update(_headers(token))
    first = (
        client.post("/api/hub/me/runtime/restart").raise_for_status().json()
    )
    rid = first["runtime_id"]
    other = client.post(
        "/api/hub/admin/templates",
        json=dict(name="Office", language="en", prompt="New"),
    ).json()["id"]
    if revoked:
        client.put(
            "/api/hub/admin/users/" + first["owner_user_id"] + "/grants",
            json=dict(template_ids=[], confirm_count=1),
        ).raise_for_status()
    client.patch(
        "/api/hub/agents/" + rid,
        json=dict(template_id=other, grant=True, enabled=False),
    ).raise_for_status()
    (agent,) = client.get("/api/hub/agents").json()["agents"]
    assert agent["template_id"] == other and agent["authorized"]
    assert agent["sync"] == "pending"
    assert not agent["enabled"] and agent["runtime"] == "stopped"


def test_environment_upgrade_requires_explicit_private_source(tmp_path):
    import base64
    from cryptography.fernet import Fernet

    with _client(tmp_path) as client:
        token = _register(client, "owner")
        headers = _headers(token)
        rid = _first_agent(client, token)
        record = (
            client.post(
                "/api/hub/runtimes",
                headers=headers,
                json={"runtime_id": rid},
            )
            .raise_for_status()
            .json()
        )
        uid = record["owner_user_id"]
        vault = client.app.state.auth_service.credential_vault
        for scope, value in (
            ("tenant", "shared-value"),
            ("runtime:" + rid, "override-value"),
        ):
            vault.put(
                tenant_id=record["tenant_id"],
                scope=scope,
                name="APP_KEY",
                value=value,
                trusted=True,
            )
        secret = Path(record["secret_dir"])
        fkey = Fernet.generate_key()
        (secret / ".master_key").write_text(
            base64.urlsafe_b64decode(fkey).hex(),
        )
        local = secret / "envs.json"
        local.write_text(
            json.dumps(
                dict(
                    APP_KEY="ENC:"
                    + Fernet(fkey).encrypt(b"local-value").decode(),
                    PRIVATE="private-value",
                ),
            ),
        )
    path = f"/api/hub/admin/users/{uid}/environment"
    with _client(tmp_path) as client:
        response = client.get(path, headers=headers).raise_for_status()
        assert "-value" not in response.text
        data = response.json()
        assert set(data["conflicts"]) == {"APP_KEY", "PRIVATE"}
        assert data["conflicts"]["APP_KEY"] == [
            "tenant",
            "runtime:" + rid,
            "local:" + rid,
        ]
        assert client.post(
            f"/api/hub/runtimes/{rid}/start",
            headers=headers,
        ).is_error
        body = dict(
            changes={},
            revision=data["revision"],
            choices={"APP_KEY": "local:" + rid, "PRIVATE": "delete"},
        )
        saved = (
            client.put(path, headers=headers, json=body)
            .raise_for_status()
            .json()
        )
        assert not saved["conflicts"]
        assert vault.resolve_environment(tenant_id=record["tenant_id"]) == {
            "APP_KEY": "local-value",
        }
        assert not local.exists()
        client.put(
            path,
            headers=headers,
            json=dict(revision=saved["revision"], changes={"APP_KEY": None}),
        ).raise_for_status()
    with _client(tmp_path) as client:
        assert client.get(path, headers=headers).json()["keys"] == []
        assert len(list(tmp_path.glob("*.pre-environment-*.bak"))) == 1


def test_environment_archive_resumes_interrupted_cleanup(
    tmp_path,
    monkeypatch,
):
    import base64
    from cryptography.fernet import Fernet

    with _client(tmp_path) as client:
        token = _register(client, "owner")
        headers = _headers(token)
        rid = _first_agent(client, token)
        record = (
            client.post(
                "/api/hub/runtimes",
                headers=headers,
                json={"runtime_id": rid},
            )
            .raise_for_status()
            .json()
        )
        local = Path(record["secret_dir"]) / "envs.json"
        before = b'{"PRIVATE_KEY":"local-secret"}'
        local.write_bytes(before)
    original = Path.unlink

    def interrupted(path, *args, **kwargs):
        if path == local:
            raise PermissionError("interrupted")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", interrupted)
        with pytest.raises(PermissionError, match="interrupted"), _client(
            tmp_path,
        ):
            pytest.fail("cleanup should interrupt startup")
    assert local.read_bytes() == before
    with _client(tmp_path) as client:
        path = f"/api/hub/admin/users/{record['owner_user_id']}/environment"
        assert client.get(path, headers=headers).json()["conflicts"] == {
            "PRIVATE_KEY": ["local:" + rid],
        }
        assert not local.exists()
    (backup,) = tmp_path.glob("*.pre-environment-*.bak")
    archive = backup.with_suffix(".secrets")
    cipher = Fernet((archive / ".vault_key").read_bytes())
    files = json.loads(cipher.decrypt((archive / "files.enc").read_bytes()))
    assert base64.b64decode(files[str(local)]) == before
    with closing(sqlite3.connect(backup)) as source, closing(
        sqlite3.connect(tmp_path / "restored.db"),
    ) as target:
        source.backup(target)
        assert target.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert target.execute(
            "SELECT runtime_id FROM runtimes",
        ).fetchone() == (rid,)


def test_channel_template_gates_existing_accounts_without_replacing_them():
    from types import SimpleNamespace
    from qwenpaw.app.managed_capabilities import apply_channels
    from qwenpaw.config.config import ChannelConfig

    channels = ChannelConfig()
    channels.discord.enabled = True
    channels.discord.bot_token = "existing"
    profile = SimpleNamespace(channels=channels, hub_channel_intent={})
    shared = {
        "channel/discord": {"enabled": True, "show_thinking": False},
        "channel/telegram": {"enabled": True},
    }
    apply_channels(profile, shared)
    assert not profile.channels.discord.show_thinking
    assert not profile.channels.telegram.enabled
    apply_channels(profile, {})
    assert not profile.channels.discord.enabled
    apply_channels(profile, shared)
    assert profile.channels.discord.enabled
    assert profile.channels.discord.bot_token == "existing"


def test_personal_agent_cannot_override_template_channels(admin_client):
    client, token = admin_client
    for prefix in ("/api/", "/api/agents/default/"):
        response = client.put(
            prefix + "config/channels/console",
            headers=_headers(token),
            json={"show_thinking": False},
        )
        assert response.status_code == 403


def test_personal_channel_reads_are_managed(admin_client):
    client, token = admin_client
    for prefix in ("/api/", "/api/agents/default/"):
        for path in ("config/channels", "access-control/pending/all"):
            assert (
                client.get(prefix + path, headers=_headers(token)).status_code
                == 403
            )


def test_unassigned_channel_stays_off_until_allowed():
    from types import SimpleNamespace
    from qwenpaw.app.managed_capabilities import apply_channels
    from qwenpaw.config.config import ChannelConfig

    channels = ChannelConfig()
    channels.discord.enabled = True
    channels.discord.bot_prefix = "Old template"
    profile = SimpleNamespace(channels=channels, hub_channel_intent={})
    apply_channels(profile, {})
    assert not profile.channels.discord.enabled
    apply_channels(profile, {"channel/discord": {"enabled": True}})
    assert profile.channels.discord.enabled
    assert not profile.channels.discord.bot_prefix


def test_merge_per_agent_runtimes_preserves_native_workspace(tmp_path):
    from qwenpaw.hub.models import RuntimeSpec
    from qwenpaw.hub.agent_channels import account
    from qwenpaw.security.secret_store import secret_cipher

    with _client(tmp_path) as client:
        token = _register(client, "owner")
        client.headers.update(_headers(token))
        record = (
            client.post("/api/hub/me/runtime/restart")
            .raise_for_status()
            .json()
        )
        rid = record["runtime_id"]
        uid = record["owner_user_id"]
        other = (
            client.post(
                "/api/hub/agents",
                json=dict(name="Work", template_id="default", enabled=False),
            )
            .raise_for_status()
            .json()["agent_id"]
        )
        service = client.app.state.runtime_service
        secondary = service.create(
            RuntimeSpec(
                runtime_id=other,
                owner_user_id=uid,
                tenant_id=record["tenant_id"],
            ),
        )
        home = service.get(rid)
        old = secondary.working_dir / "workspaces/default"
        old.mkdir(parents=True)
        (old / "notes.md").write_text("keep my notes")
        (secondary.secret_dir / ".master_key").write_text("ab" * 32)
        (home.secret_dir / ".master_key").write_text("cd" * 32)
        cipher = secret_cipher(bytes.fromhex("ab" * 32))
        secret = "ENC:" + cipher.encrypt(b"channel-token").decode()
        (old / "agent.json").write_text(
            json.dumps(
                dict(
                    id="default",
                    name="Work",
                    workspace_dir=str(old),
                    channels=dict(telegram=dict(bot_token=secret)),
                ),
            ),
        )
    with sqlite3.connect(tmp_path / "control.db") as db:
        db.execute("DROP TABLE hub_user_runtimes")
        for table in ("hub_agents", "hub_agent_sync"):
            db.execute(
                f"ALTER TABLE {table} RENAME COLUMN agent_id TO runtime_id",
            )
    target = home.working_dir / "workspaces" / other
    target.mkdir(parents=True)
    with pytest.raises(ValueError, match="already exists"):
        with _client(tmp_path):
            pass
    target.rmdir()
    for _ in range(2):
        with _client(tmp_path) as client:
            (shared,) = client.app.state.runtime_service.registry.list()
            assert shared.runtime_id == rid
            assert (target / "notes.md").read_text() == "keep my notes"
            assert (
                json.loads((target / "agent.json").read_text())["id"] == other
            )
            assert (
                account(shared, other, "telegram")["bot_token"]
                == "channel-token"
            )
            assert secret in (old / "agent.json").read_text()
            assert (
                len(
                    client.get(
                        "/api/hub/agents",
                        headers=_headers(token),
                    ).json()["agents"],
                )
                == 2
            )
    assert list(tmp_path.glob("*.pre-shared-runtime-*.bak"))
