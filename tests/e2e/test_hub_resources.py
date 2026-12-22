# -*- coding: utf-8 -*-
"""Resource ownership through the public Hub API."""
import os
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient

from .test_zagent import Member


@pytest.fixture
def admin(tmp_path):
    from qwenpaw.hub.control_app import create_hub_app

    with TestClient(
        create_hub_app(root_dir=tmp_path),
        client=("127.0.0.1", 1234),
    ) as client:
        yield Member(
            client,
            client.post(
                "/api/auth/register",
                json=dict(username="owner", password=uuid4().hex),
            )
            .raise_for_status()
            .json(),
        )


RESOURCES = "hub/admin/resources"
TEMPLATES = "hub/admin/templates"


def test_shared_resource(admin):
    tool = next(
        r for r in admin.call(RESOURCES) if r["key"] == "tool/web_search"
    )
    (base,) = admin.call(TEMPLATES)
    grant = {
        tool["id"]: dict(
            enabled=True,
            revision=tool["revision"],
            config=dict(provider="tavily"),
        ),
    }
    admin.call(TEMPLATES + "/" + base["id"], dict(base, grants=grant), "PUT")
    (current,) = admin.call(TEMPLATES)
    assert current["grants"] == grant
    admin.call(
        TEMPLATES,
        dict(current, source=current["id"], name="Copy", is_default=False),
    )
    url = "/api/" + RESOURCES + "/" + tool["id"]
    blocked = admin.client.delete(
        url,
        params={"revision": tool["revision"]},
        headers=admin.headers,
    )
    assert blocked.status_code == 409 and "Copy" in blocked.text
    changed = dict(
        revision=tool["revision"],
        definition=tool["definition"],
        enabled=False,
    )
    admin.client.put(
        url,
        headers=admin.headers,
        json=changed,
    ).raise_for_status()
    assert (
        admin.client.put(url, headers=admin.headers, json=changed).status_code
        == 409
    )
    assert (
        admin.client.put(
            "/api/" + TEMPLATES + "/" + base["id"],
            headers=admin.headers,
            json=current,
        ).status_code
        == 409
    )

    preserved = next(t for t in admin.call(TEMPLATES) if t["id"] == base["id"])
    admin.call(
        TEMPLATES + "/" + base["id"],
        dict(preserved, description="Retained"),
        "PUT",
    )
    assert admin.agent()["missing_resources"] == ["tool/web_search"]


def test_credential_binding_and_scope(admin):
    spec = dict(
        auth="user",
        service=dict(
            transport="streamable_http",
            url="https://one.example/api",
        ),
        tools=["read", "write"],
    )
    service = admin.call(RESOURCES, dict(key="mcp/ledger", definition=spec))
    rid = service["id"]
    path = RESOURCES + "/" + rid
    url = path + "/credentials/" + admin.uid
    stale = admin.call(url)
    secret = uuid4().hex
    change = dict(revision=stale["revision"], values={"Authorization": secret})
    current = admin.call(url, change, "PUT")
    assert current["configured"] and secret not in str(current)
    assert (
        admin.client.put(
            "/api/" + url,
            headers=admin.headers,
            json=change,
        ).status_code
        == 409
    )
    assert (
        admin.client.get(
            "/api/" + path + "/credentials/platform",
            headers=admin.headers,
        ).status_code
        == 422
    )
    (base,) = admin.call(TEMPLATES)
    tpl = TEMPLATES + "/" + base["id"]
    grant = dict(
        revision=service["revision"],
        enabled=True,
        allowed_tools=["read"],
    )
    admin.call(tpl, dict(base, grants={rid: grant}), "PUT")
    assert not admin.agent()["missing_resources"]
    spec["service"]["http_timeout"] = 45
    service = admin.call(
        path,
        dict(revision=service["revision"], enabled=True, definition=spec),
        "PUT",
    )
    assert admin.call(url)["configured"]
    spec["service"]["url"] = "https://two.example/api"
    spec["tools"].append("new")
    admin.call(
        path,
        dict(revision=service["revision"], enabled=True, definition=spec),
        "PUT",
    )
    assert not admin.call(url)["configured"]
    assert admin.agent()["missing_resources"] == ["mcp/ledger"]
    (updated,) = admin.call(TEMPLATES)
    assert updated["grants"][rid]["allowed_tools"] == ["read"]
    assert secret not in str(
        [updated, admin.call(RESOURCES), admin.call("hub/admin/audit")],
    )
    admin.call(
        tpl,
        dict(
            updated,
            grants={k: v for k, v in updated["grants"].items() if k != rid},
        ),
        "PUT",
    )
    assert admin.call(TEMPLATES)[0]["grants"] == {}


def test_role_cannot_inject_instance_fields_or_secrets(admin):
    resources = {r["key"]: r for r in admin.call(RESOURCES)}
    for key, field in [
        ("tool/browser", "experimental"),
        ("tool/web_search", "api_key"),
    ]:
        row = resources[key]
        result = admin.client.put(
            "/api/" + RESOURCES + "/" + row["id"],
            headers=admin.headers,
            json=dict(
                enabled=True,
                revision=row["revision"],
                definition=dict(parameters=[field]),
            ),
        )
        assert result.status_code == 422
    response = admin.client.post(
        "/api/" + RESOURCES,
        headers=admin.headers,
        json=dict(
            key="mcp/example",
            definition=dict(
                service=dict(
                    transport="sse",
                    url="https://user:private@example.com",
                ),
            ),
        ),
    )
    assert response.status_code == 422 and "private" not in response.text


def test_plugin_inventory_without_local_startup(admin, monkeypatch):
    from qwenpaw.hub.template_drafts import Draft
    from qwenpaw.plugins import download_catalog

    monkeypatch.setattr(Draft, "start", lambda self: pytest.fail("cold start"))
    monkeypatch.setattr(
        download_catalog,
        "_build_remote_plugin_catalog",
        lambda installed: {"plugins": []},
    )
    draft = admin.call(TEMPLATES + "/drafts", {"plugins": True})["id"]
    api = f"{TEMPLATES}/drafts/{draft}/api/plugins"
    plugins = {p["id"]: p for p in admin.call(api)}
    mcp = plugins["qwenpaw-mcp"]
    assert mcp["enabled"] and not mcp["loaded"]
    catalog = admin.call(api + "/catalog")["plugins"]
    assert any(
        p["plugin_id"] == "qwenpaw-mcp"
        and p["installed_version"] == mcp["version"]
        for p in catalog
    )


@pytest.mark.skipif(
    os.getenv("QWENPAW_LOCAL_RUNTIME_E2E") != "1",
    reason="requires native Local sandbox",
)
def test_platform_plugin_lifecycle(admin):
    def open_plugins():
        draft = admin.call(TEMPLATES + "/drafts", {"plugins": True})["id"]
        return draft, f"{TEMPLATES}/drafts/{draft}/api/plugins"

    draft, api = open_plugins()
    assert "qwenpaw-mcp" in {r["id"] for r in admin.call(api)}
    official = {
        r["plugin_id"]: r
        for r in admin.call(api + "/catalog")["plugins"]
        if r["install_url"].startswith("bundled:")
    }
    assert official["qwenpaw-mcp"]["installed"]
    admin.call(
        api + "/install",
        dict(source=official["wechat"]["install_url"]),
    )
    admin.call(RESOURCES + "/import", dict(draft_id=draft))
    resources = {r["key"]: r for r in admin.call(RESOURCES)}
    channel = resources["channel/wechat"]
    assert (
        resources["plugin/wechat"]["id"]
        in channel["definition"]["dependencies"]
    )
    (base,) = admin.call(TEMPLATES)
    tpl = TEMPLATES + "/" + base["id"]
    admin.call(
        tpl,
        dict(
            base,
            grants={
                channel["id"]: dict(
                    enabled=True,
                    revision=channel["revision"],
                ),
            },
        ),
        "PUT",
    )
    assert "wechat" in admin.agent()["allowed_channels"]
    draft, api = open_plugins()
    assert "wechat" in {r["id"] for r in admin.call(api)}
    admin.call(api + "/wechat", method="DELETE")
    response = admin.client.post(
        "/api/" + RESOURCES + "/import",
        headers=admin.headers,
        json=dict(draft_id=draft),
    )
    assert response.status_code == 409 and base["name"] in response.text
    admin.call(tpl, dict(admin.call(TEMPLATES)[0], grants={}), "PUT")
    admin.call(RESOURCES + "/import", dict(draft_id=draft))
    assert "plugin/wechat" not in {r["key"] for r in admin.call(RESOURCES)}
    draft, api = open_plugins()
    admin.call(api + "/qwenpaw-mcp", method="DELETE")
    admin.call(RESOURCES + "/import", dict(draft_id=draft))
    blocked = admin.client.post(
        "/api/" + RESOURCES,
        headers=admin.headers,
        json=dict(
            key="mcp/removed",
            definition=dict(service=dict(transport="stdio", command="server")),
        ),
    )
    assert blocked.status_code == 409
    assert "plugin/qwenpaw-mcp" not in {
        r["key"] for r in admin.call(RESOURCES)
    }


def test_plugin_upgrade_preserves_restricted_parameters(admin, tmp_path):
    import json

    from qwenpaw.hub.capabilities import package
    from qwenpaw.hub.database import connect_hub_database
    from qwenpaw.hub.resource_routes import publish_plugin

    root = tmp_path / "reporting"
    root.mkdir()

    def publish(version, names, enabled):
        fields = [dict(name=n, type="text") for n in names]
        manifest = dict(
            id="reporting",
            version=version,
            type="tool",
            meta=dict(tools=[dict(name="reports", config_fields=fields)]),
        )
        (root / "plugin.json").write_text(json.dumps(manifest))
        with connect_hub_database(tmp_path / "control.db") as db:
            publish_plugin(
                db,
                "plugin/reporting",
                dict(archive=package(root), enabled=enabled),
                set(),
            )
        return next(
            r for r in admin.call(RESOURCES) if r["key"] == "tool/reports"
        )

    tool = publish("1.0.0", ["format", "region", "limit"], True)
    admin.call(
        RESOURCES + "/" + tool["id"],
        dict(
            revision=tool["revision"],
            enabled=True,
            definition=dict(
                tool["definition"],
                parameters=["format", "limit"],
            ),
        ),
        "PUT",
    )
    disabled = publish("1.0.0", ["format", "region", "limit"], False)
    assert disabled["definition"]["parameters"] == ["format", "limit"]
    upgraded = publish("2.0.0", ["format", "region", "order"], True)
    assert upgraded["definition"]["parameters"] == ["format"]


def test_channel_defaults_exclude_account_fields_and_enablement(admin):
    channel = next(
        r for r in admin.call(RESOURCES) if r["key"] == "channel/console"
    )
    for field, value in [
        ("enabled", False),
        ("dm_policy", "open"),
        ("allow_from", "other"),
    ]:
        response = admin.client.put(
            "/api/" + RESOURCES + "/" + channel["id"],
            headers=admin.headers,
            json=dict(
                revision=channel["revision"],
                enabled=True,
                definition=dict(config={field: value}),
            ),
        )
        assert response.status_code == 422


def test_template_save_rejects_obsolete_draft_without_side_effects(admin):
    (base,) = admin.call(TEMPLATES)
    response = admin.client.put(
        "/api/" + TEMPLATES + "/" + base["id"],
        headers=admin.headers,
        json=dict(base, draft_id="obsolete", description="invalid"),
    )
    assert response.status_code == 422
    assert admin.call(TEMPLATES) == [base]


def test_global_switch_enables_resource_and_restores_role(admin):
    tool = next(
        r for r in admin.call(RESOURCES) if r["key"] == "tool/web_search"
    )
    assert not tool["global_enabled"]
    path = RESOURCES + "/" + tool["id"]
    (base,) = admin.call(TEMPLATES)
    role = dict(
        enabled=False,
        revision=tool["revision"],
        config=dict(provider="tavily"),
    )
    admin.call(
        TEMPLATES + "/" + base["id"],
        dict(base, grants={tool["id"]: role}),
        "PUT",
    )

    def enable(row, flag):
        return admin.call(
            path,
            dict(
                revision=row["revision"],
                enabled=flag,
                definition=row["definition"],
            ),
            "PUT",
        )

    def toggle(row, flag):
        return admin.call(
            path + "/global",
            dict(revision=row["revision"], global_enabled=flag),
            "PUT",
        )

    off = enable(tool, False)
    public = toggle(off, True)
    assert public["global_enabled"] and public["enabled"]
    assert (
        admin.client.put(
            "/api/" + path + "/global",
            headers=admin.headers,
            json=dict(revision=off["revision"], global_enabled=False),
        ).status_code
        == 409
    )
    paused = enable(public, False)
    assert paused["global_enabled"] and admin.agent()["missing_resources"] == [
        tool["key"],
    ]
    restored = toggle(enable(paused, True), False)
    assert not restored["global_enabled"] and restored["enabled"]
    (current,) = admin.call(TEMPLATES)
    assert current["grants"] == {
        tool["id"]: dict(role, revision=restored["revision"]),
    }


def test_global_scope_rejects_unsupported_and_unbounded_resources(admin):
    service = admin.call(
        RESOURCES,
        dict(
            key="mcp/empty",
            definition=dict(service=dict(transport="stdio", command="lab")),
        ),
    )
    for row in admin.call(RESOURCES):
        if row["id"] == service["id"] or row["key"].startswith(
            ("plugin/", "channel/"),
        ):
            assert (
                admin.client.put(
                    "/api/" + RESOURCES + "/" + row["id"] + "/global",
                    headers=admin.headers,
                    json=dict(revision=row["revision"], global_enabled=True),
                ).status_code
                == 422
            )


def test_global_grants_are_frozen_even_when_copying(admin):
    (base,) = admin.call(TEMPLATES)
    tool = next(
        r for r in admin.call(RESOURCES) if r["key"] == "tool/web_search"
    )
    rid = tool["id"]
    grant = dict(
        enabled=True,
        revision=tool["revision"],
        config=dict(provider="tavily"),
    )
    admin.call(
        TEMPLATES + "/" + base["id"],
        dict(base, grants={rid: grant}),
        "PUT",
    )
    row = admin.call(
        RESOURCES + "/" + rid + "/global",
        dict(revision=tool["revision"], global_enabled=True),
        "PUT",
    )
    grant["revision"] = row["revision"]
    (current,) = admin.call(TEMPLATES)
    url = "/api/" + TEMPLATES
    copy = dict(current, source=current["id"], name="Copy", is_default=False)
    for grants in [
        {},
        {rid: dict(grant, enabled=False)},
        {rid: dict(grant, config={})},
    ]:
        assert (
            admin.client.put(
                url + "/" + current["id"],
                json=dict(current, grants=grants),
                headers=admin.headers,
            ).status_code
            == 409
        )
        assert (
            admin.client.post(
                url,
                json=dict(copy, grants=grants),
                headers=admin.headers,
            ).status_code
            == 409
        )
    assert (
        admin.client.post(
            url,
            json=dict(copy, source=None, baseline=None),
            headers=admin.headers,
        ).status_code
        == 409
    )
    admin.call(TEMPLATES, copy)
    admin.call(
        TEMPLATES + "/" + current["id"],
        dict(current, description="unchanged grants"),
        "PUT",
    )
    assert [t["grants"] for t in admin.call(TEMPLATES)] == [{rid: grant}] * 2


def test_upgrade_keeps_resources_template_only(admin, tmp_path):
    from qwenpaw.hub.model_service.storage import GovernanceStore

    path = tmp_path / "control.db"
    store = GovernanceStore(path)
    before = admin.call(TEMPLATES)
    with store.connect() as db:
        db.execute("DROP VIEW hub_resource_scope")
        db.execute("ALTER TABLE hub_resources DROP COLUMN global_enabled")
    GovernanceStore(path)
    GovernanceStore(path)
    assert len(list(tmp_path.glob("*.pre-global-resources-*.bak"))) == 1
    assert admin.call(TEMPLATES) == before
    assert not any(row["global_enabled"] for row in admin.call(RESOURCES))


def test_global_service_can_be_paused_while_plugin_is_disabled(
    admin,
    tmp_path,
):
    from qwenpaw.hub.database import connect_hub_database
    from qwenpaw.hub.resource_routes import update_resource

    service = admin.call(
        RESOURCES,
        dict(
            key="mcp/reports",
            definition=dict(
                service=dict(transport="stdio", command="lab"),
                tools=["read"],
            ),
        ),
    )
    path = RESOURCES + "/" + service["id"]
    shared = admin.call(
        path + "/global",
        dict(revision=service["revision"], global_enabled=True),
        "PUT",
    )
    plugin = next(
        row
        for row in admin.call(RESOURCES)
        if row["key"] == "plugin/qwenpaw-mcp"
    )
    with connect_hub_database(tmp_path / "control.db") as db:
        update_resource(db, plugin, plugin["definition"], False)
    body = dict(
        revision=shared["revision"],
        definition=shared["definition"],
        enabled=False,
    )
    paused = admin.call(path, body, "PUT")
    assert paused["global_enabled"] and not paused["enabled"]
    assert (
        admin.client.put(
            "/api/" + path,
            headers=admin.headers,
            json=dict(body, revision=paused["revision"], enabled=True),
        ).status_code
        == 422
    )


def test_plugin_admin_is_bound_to_enabled_resource_revision(admin, tmp_path):
    from qwenpaw.hub.database import connect_hub_database
    from qwenpaw.hub.plugin_admin import PluginAdmin

    client = admin.client
    registry = client.app.state.plugin_admins
    plugin = next(
        row
        for row in admin.call(RESOURCES)
        if row["key"] == "plugin/qwenpaw-mcp"
    )
    assert "admin_page" not in plugin
    registry.register(
        PluginAdmin(
            "qwenpaw-mcp",
            "<title>Example</title>",
            lambda actor, data: {"actor": actor, "value": data},
            credentials=lambda actor, uid, data: {"actor": actor, "uid": uid},
        ),
    )
    rows = admin.call(RESOURCES)
    assert [r["id"] for r in rows if r.get("credential_page")] == [
        plugin["id"],
    ]
    assert [r["id"] for r in rows if r.get("admin_page")] == [plugin["id"]]
    base = "/api/" + RESOURCES + "/" + plugin["id"] + "/admin"
    params = {"revision": plugin["revision"]}
    page = client.get(base + "/page", params=params, headers=admin.headers)
    assert page.json() == {"html": "<title>Example</title>"}
    assert page.headers["cache-control"] == "no-store"
    assert client.get(base, headers=admin.headers, params=params).json() == {
        "actor": admin.uid,
        "value": None,
    }
    auth = client.app.state.auth_service
    password = uuid4().hex
    auth.create_user(username="reader", password=password)
    _, token = auth.authenticate("reader", password)
    for method, path, body in (
        ("GET", base + "/page", None),
        ("GET", base, None),
        ("POST", base, {"actor": "spoof"}),
    ):
        denied = client.request(
            method,
            path,
            headers={"Authorization": "Bearer " + token},
            params=params,
            json=body,
        )
        assert denied.status_code == 403
    scoped = dict(params, user_id=admin.uid)
    assert client.post(
        base,
        headers=admin.headers,
        params=scoped,
        json={"user_id": "other"},
    ).json() == {"actor": admin.uid, "uid": admin.uid}
    assert (
        client.get(
            base,
            headers={"Authorization": "Bearer " + token},
            params=scoped,
        ).status_code
        == 403
    )
    saved = client.post(
        base,
        headers=admin.headers,
        params=params,
        json={"actor": "spoof"},
    )
    assert saved.json() == {"actor": admin.uid, "value": {"actor": "spoof"}}
    with connect_hub_database(tmp_path / "control.db") as db:
        db.execute(
            "UPDATE hub_resources SET enabled=0,revision='new' WHERE id=?",
            (plugin["id"],),
        )
    assert not any(row.get("admin_page") for row in admin.call(RESOURCES))
    for revision, status in [(plugin["revision"], 409), ("new", 404)]:
        response = client.post(
            base,
            params={"revision": revision},
            headers=admin.headers,
            json={},
        )
        assert response.status_code == status
