# -*- coding: utf-8 -*-
"""Effective settings when a workspace receives a new Hub assignment."""

from dataclasses import asdict

from qwenpaw.agents.skill_system.store import read_skill_manifest
from qwenpaw.app.managed_capabilities import apply_services, apply_skills
from qwenpaw.drivers.adapters.mcp_card_builder import build_mcp_driver_card
from qwenpaw.drivers.credentials.types import CredentialRecord
from qwenpaw.drivers.storage import card_path, dump_card, load_card
from qwenpaw.hub.capabilities import package, resource_digest


def test_rebind_skill_clears_omitted_role_fields(tmp_path):
    source = tmp_path / "manual"
    source.mkdir()
    (source / "SKILL.md").write_text(
        "---\nname: manual\ndescription: Team manual\n---\nRead me.\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    plain = dict(enabled=True, archive=package(source))
    customized = dict(
        plain,
        preload=True,
        channels=["wechat"],
        tags=["sales"],
        config={"region": "east"},
    )
    for assignment in (customized, plain):
        apply_skills(workspace, {"skill/manual": assignment})
        saved = read_skill_manifest(workspace)["skills"]["manual"]
        assert resource_digest(
            "skill",
            dict(saved, archive=plain["archive"]),
        ) == resource_digest("skill", assignment)
    assert saved["channels"] == ["all"]
    assert not saved["preload"] and not saved["config"] and not saved["tags"]


def test_migrated_mcp_credentials_follow_target_not_timeout(tmp_path):
    endpoint = dict(transport="streamable_http", url="https://one.example/mcp")
    previous = build_mcp_driver_card(
        "lab",
        dict(endpoint, headers={"Authorization": "test-only"}),
        "local",
        credential_record=CredentialRecord(
            "local",
            "static",
            secrets={"Authorization": "test-only"},
        ),
    )
    path = card_path(tmp_path / "drivers", "lab", "mcp")
    dump_card(previous, path)
    assert previous.credentials

    def deliver():
        card = build_mcp_driver_card("lab", endpoint, "")
        apply_services(
            tmp_path,
            {
                "mcp/lab": dict(
                    enabled=True,
                    preserve_local=True,
                    card=asdict(card),
                ),
            },
            None,
        )
        return load_card(path)

    endpoint["http_timeout"] = 45
    live = deliver()
    assert live.endpoint["http_timeout"] == 45
    assert live.credentials == previous.credentials
    assert live.endpoint["headers"] == previous.endpoint["headers"]
    endpoint["url"] = "https://two.example/mcp"
    live = deliver()
    assert not live.credentials and not live.endpoint["headers"]
