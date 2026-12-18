# -*- coding: utf-8 -*-
"""Exercise the path selector independently of the application dependencies."""

import runpy
from pathlib import Path

import pytest

plan = runpy.run_path(
    str(Path(__file__).resolve().parents[3] / "scripts/test_plan.py"),
)
documentation = plan["documentation"]
select = plan["select"]


@pytest.mark.parametrize(
    "name",
    [
        "AGENTS.md",
        "docs/agents/domain.md",
        "tests/integration/README.md",
        "tests/unit/channels/README_zh.md",
        "website/public/docs/intro.md",
    ],
)
def test_docs_only(name):
    assert documentation(name)
    assert select([name]) == (0, [])


@pytest.mark.parametrize(
    "name",
    [
        "tests/fixtures/example/README.md",
        "src/qwenpaw/agents/md_files/en/AGENTS.md",
        "tests/fixtures/portability/codex-mini/memories/MEMORY.md",
    ],
)
def test_markdown_inputs(name):
    assert not documentation(name)
    assert select([name])[0] >= 2


def test_focused_and_deleted_tests():
    unit = "tests/unit/test_run_tests_script.py"
    assert select([unit, "README.md"]) == (1, [unit])
    assert select(["tests/unit/test_deleted.py", "docs/renamed.md"]) == (3, [])
    integration = "tests/integration/test_app_startup.py"
    assert select([integration]) == (2, [integration])


def test_backend_default_and_mixed_changes():
    level, targets = select(["src/qwenpaw/new_feature/service.py"])
    assert level == 2
    assert "tests/integration/test_app_startup.py" in targets
    level, targets = select(
        [
            "README.md",
            "src/qwenpaw/providers/base.py",
            "src/qwenpaw/backup/tool.py",
        ],
    )
    assert level == 2
    assert {
        "tests/unit/backup",
        "tests/unit/providers",
        "tests/contract/providers",
        "tests/integration/test_provider_switching.py",
    } <= set(targets)
    assert all(Path(p).exists() for p in targets)


@pytest.mark.parametrize(
    "name",
    [
        ".nvmrc",
        "pyproject.toml",
        "src/qwenpaw/runtime/foo.py",
        "src/qwenpaw/app/auth.py",
    ],
)
def test_core_wins(name):
    assert select(["docs/a.md", "src/qwenpaw/market/foo.py", name]) == (3, [])


def test_core_keeps_direct_p2_edits():
    edited = "tests/integration/test_version.py"
    assert select(["src/qwenpaw/runtime/a.py", edited]) == (3, [edited])


def test_app_does_not_select_approval_by_substring():
    level, targets = select(["src/qwenpaw/app/channels/foo.py"])
    assert level == 2
    assert "tests/contract/channels" in targets
    assert "tests/integration/test_approval.py" not in targets


def test_local_router_and_console():
    targets, console = plan["local_tests"](
        [
            "src/qwenpaw/app/routers/healthz.py",
            "console/src/pages/Hub/index.tsx",
            "console/README.md",
        ],
    )
    assert "tests/unit/app/routers/test_healthz.py" in targets
    assert "tests/integration/test_healthz_router.py" in targets
    assert "tests/integration/test_agents_router.py" not in targets
    assert console == ["src/pages/Hub/index.tsx"]


def test_local_core_and_e2e_stay_focused():
    targets, _ = plan["local_tests"](
        [
            "src/qwenpaw/app/_app.py",
            "tests/e2e/zagent_hub.py",
            "tests/unit/test_deleted.py",
        ],
    )
    assert targets == [
        "tests/e2e/test_zagent.py",
        "tests/integration/test_app_startup.py",
    ]


def test_local_changed_tests_only():
    files = ["tests/e2e/test_zagent.py", "tests/unit/hub/test_service.py"]
    assert plan["local_tests"](files + ["README.md"]) == (files, [])
