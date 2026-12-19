# -*- coding: utf-8 -*-
"""Managed environment commands cannot change local files."""

import pytest
from click.testing import CliRunner

from qwenpaw.cli import env_cmd, plugin_commands


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setenv("QWENPAW_RUNTIME_ID", "user-runtime")
    monkeypatch.setenv("QWENPAW_RUNTIME_INTERNAL_TOKEN", "internal")
    monkeypatch.setenv("QWENPAW_RUNTIME_API_URL", "http://127.0.0.1:9001")
    monkeypatch.setenv("QWENPAW_RUNTIME_PROVISIONER", "local")


@pytest.mark.usefixtures("managed")
@pytest.mark.parametrize(
    "args",
    [["list"], ["set", "MY_VALUE", "private"], ["delete", "MY_VALUE"]],
)
def test_managed_env_requires_hub(args):
    result = CliRunner().invoke(env_cmd.env_group, args)
    assert result.exit_code != 0
    assert "managed by Hub" in result.output
    assert "private" not in result.output


@pytest.mark.usefixtures("managed")
def test_managed_plugin_does_not_use_offline_install(monkeypatch):
    monkeypatch.setattr(plugin_commands, "read_runtime_api", lambda: None)
    result = CliRunner().invoke(
        plugin_commands.plugin,
        ["install", "https://example.test/app.zip"],
    )
    assert result.exit_code != 0
    assert "endpoint is unavailable" in result.output


@pytest.mark.usefixtures("managed")
def test_managed_init_skips_environment_prompts():
    import click

    command = click.command()(env_cmd.configure_env_interactive)
    result = CliRunner().invoke(command, input="APP_KEY\n\n")
    assert result.exit_code == 0
    assert result.output == ""
