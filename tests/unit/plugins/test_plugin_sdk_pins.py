# -*- coding: utf-8 -*-
"""Installation extras and plugins must resolve the same pinned SDK."""

import json
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).parents[3]


def _pin(lines, package):
    (requirement,) = (
        req
        for req in map(Requirement, lines)
        if canonicalize_name(req.name) == package
    )
    (spec,) = requirement.specifier
    assert spec.operator == "==" and "*" not in spec.version
    return requirement


@pytest.mark.parametrize(
    ("extra", "package"),
    [
        ("channels", "wecom-aibot-python-sdk"),
        ("codex", "openai-codex"),
        ("qoder", "qoder-agent-sdk"),
    ],
)
def test_plugin_sdk_pin(extra, package):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
    extras = project["project"]["optional-dependencies"]
    if extra == "channels":
        path = ROOT / "plugins/channel/wecom/plugin.json"
        plugin = json.loads(path.read_text("utf-8"))
        lines = plugin["optional_dependencies"]["transport"]
    else:
        path = ROOT / "plugins/harness" / extra / "requirements.txt"
        lines = path.read_text("utf-8").splitlines()
    assert _pin(lines, package) == _pin(extras[extra], package)
