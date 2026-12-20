"""Tests for conda plugin registration."""

from __future__ import annotations

import pytest


def test_installed_discovery_keeps_broker_implementation_unloaded(tmp_path):
    import subprocess
    import sys

    pytest.importorskip("conda")
    script = """
import argparse
import sys
from conda.plugins.manager import CondaPluginManager
from conda.plugins.hookspec import CondaSpecs

manager = CondaPluginManager()
manager.add_hookspecs(CondaSpecs)
assert manager.load_entrypoints("conda", name="conda-broker") == 1
assert "conda_broker.cli" not in sys.modules
command, = manager.get_hook_results("subcommands")
command.configure_parser(argparse.ArgumentParser())
for name in ("api", "registry", "state", "supervisor", "cli.services.common"):
    assert f"conda_broker.{name}" not in sys.modules, name

from conda_broker import Broker
from conda_broker.api import Broker as Implementation
assert Broker is Implementation
"""
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, check=True)


def test_conda_subcommand_registration() -> None:
    pytest.importorskip("conda")
    from conda_broker.plugin import conda_subcommands

    items = {item.name: item for item in conda_subcommands()}
    assert "broker" in items
    assert callable(items["broker"].action)
    assert callable(items["broker"].configure_parser)


def test_conda_settings_registration() -> None:
    pytest.importorskip("conda")
    from conda_broker.plugin import conda_settings

    items = {item.name: item for item in conda_settings()}
    assert "broker_runtime_dir" in items
    assert "broker_log_dir" in items


@pytest.mark.parametrize("command", [("conda", "broker"), ("conda_broker",)])
def test_installed_commands_honor_plugin_paths(tmp_path, monkeypatch, command):
    import json
    import subprocess
    import sys

    pytest.importorskip("conda")
    config = tmp_path / "condarc"
    config.write_text(
        "plugins:\n  broker_runtime_dir: runtime\n  broker_log_dir: logs\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONDARC", str(config))
    for key in ("RUNTIME_DIR", "LOG_DIR"):
        monkeypatch.delenv(f"CONDA_BROKER_{key}", raising=False)
        monkeypatch.delenv(f"CONDA_PLUGINS_BROKER_{key}", raising=False)
    result = subprocess.run(
        [sys.executable, "-m", *command, "doctor", "--json"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        check=True,
    )
    doctor = json.loads(result.stdout)["doctor"]
    assert doctor["runtime_dir"] == str(tmp_path.resolve() / "runtime")
    assert doctor["log_dir"] == str(tmp_path.resolve() / "logs")
    assert not doctor["broker_running"]


def test_standalone_client_reads_condarc_without_resetting_context(
    tmp_path, monkeypatch
):
    import subprocess
    import sys

    pytest.importorskip("conda")
    config = tmp_path / "condarc"
    config.write_text(
        "plugins:\n  broker_runtime_dir: runtime\n  broker_log_dir: logs\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CONDARC", str(config))
    for key in ("RUNTIME_DIR", "LOG_DIR"):
        monkeypatch.delenv(f"CONDA_BROKER_{key}", raising=False)
        monkeypatch.delenv(f"CONDA_PLUGINS_BROKER_{key}", raising=False)
    script = """
from pathlib import Path
from conda.base.context import context
from conda_broker import Broker

before = context.config_files
paths = Broker.current().paths
assert paths.runtime_dir == Path.cwd() / "runtime"
assert paths.log_dir == Path.cwd() / "logs"
assert context.config_files == before
"""
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, check=True)


def test_provider_hookspec_uses_broker_name() -> None:
    from conda_broker import hookspec

    assert hasattr(hookspec, "conda_broker_services")


def test_conda_global_json_reaches_broker_status(tmp_path, monkeypatch):
    import json
    import subprocess
    import sys

    pytest.importorskip("conda")
    monkeypatch.setenv("CONDA_BROKER_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("CONDA_BROKER_LOG_DIR", str(tmp_path / "logs"))
    result = subprocess.run(
        [sys.executable, "-m", "conda", "--json", "broker", "status"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert json.loads(result.stdout)["broker"]["running"] is False
