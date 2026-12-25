# -*- coding: utf-8 -*-
"""Installation extras and plugins must resolve the same pinned SDK."""

import json
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from qwenpaw.plugins.dependency_gate import parse_requirements_file

ROOT = Path(__file__).parents[3]


def _pin(requirements, package):
    (requirement,) = (
        req for req in requirements if canonicalize_name(req.name) == package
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
        requirements = map(
            Requirement,
            plugin["optional_dependencies"]["transport"],
        )
    else:
        path = ROOT / "plugins/harness" / extra / "requirements.txt"
        requirements = parse_requirements_file(path).requirements
    expected = _pin(map(Requirement, extras[extra]), package)
    assert _pin(requirements, package) == expected
