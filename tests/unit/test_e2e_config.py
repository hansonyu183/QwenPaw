# -*- coding: utf-8 -*-
"""Load the real E2E configuration without a browser or server."""
import runpy
from pathlib import Path
from shutil import copyfile

import pytest


def test_e2e_paths_and_overrides(tmp_path, monkeypatch):
    # Loading settings creates its report tree alongside the module.
    root = tmp_path / "e2e"
    settings = root / "config/settings.py"
    settings.parent.mkdir(parents=True)
    copyfile(
        Path(__file__).resolve().parents[2] / "e2e/config/settings.py",
        settings,
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for key, value in {
        "QWENPAW_BASE_URL": "http://127.0.0.1:9000",
        "QWENPAW_HEADLESS": "false",
        "PLAYWRIGHT_SLOW_MO": "500",
        "QWENPAW_TIMEOUT": "60000",
        "QWENPAW_CHANNEL": "test",
        "QWENPAW_USER_ID": "fixture",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("QWENPAW_WORKING_DIR", raising=False)
    config = runpy.run_path(str(settings))["config"]
    assert config.base_url == "http://127.0.0.1:9000"
    assert not config.browser.headless
    assert config.browser.slow_mo == 500
    assert config.browser.timeout == config.server.timeout == 60000
    assert (config.test.user_id, config.test.channel) == ("fixture", "test")
    assert config.paths.logs_dir == root / "reports/logs"
    assert config.paths.allure_dir == root / "reports/allure-results"
    for path in (config.paths.logs_dir, config.paths.allure_dir):
        assert path.is_dir()
    with pytest.raises(RuntimeError, match="not set"):
        _ = config.working_dir
    monkeypatch.setenv("QWENPAW_WORKING_DIR", str(home / ".qwenpaw"))
    with pytest.raises(RuntimeError, match="inside the user"):
        _ = config.working_dir
    isolated = tmp_path / "isolated"
    monkeypatch.setenv("QWENPAW_WORKING_DIR", str(isolated))
    assert config.working_dir == isolated.resolve()
