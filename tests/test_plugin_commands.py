"""Tests for plugin-owned broker service command helpers."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys

import pytest

from conda_broker import Broker, BrokerState, StatusSnapshot
from conda_broker.models import ServiceStatus
from conda_broker.plugin_commands import BrokerServiceCommands


def test_plugin_service_commands_create_conda_subcommand() -> None:
    pytest.importorskip("conda")
    commands = BrokerServiceCommands(("plugin.api",))

    item = commands.conda_subcommand(
        "my-plugin",
        summary="Manage my-plugin services.",
    )

    assert item.name == "my-plugin"
    assert item.summary == "Manage my-plugin services."
    assert item.action == commands.execute
    assert item.configure_parser == commands.configure_parser


def test_plugin_service_commands_configure_parser() -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)

    args = parser.parse_args(["services", "start", "--timeout", "1"])

    assert args.broker_command == "services"
    assert args.services == []
    assert args.timeout == 1
    assert args.handler == commands.execute

    with pytest.raises(SystemExit):
        parser.parse_args(["start"])


@pytest.mark.parametrize("value", ["nan", "inf", "1e10"])
def test_plugin_timeout_must_be_finite(value):
    parser = argparse.ArgumentParser()
    BrokerServiceCommands(("example",)).configure_parser(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["services", "wait", "example", "--timeout", value])


def test_plugin_service_commands_reject_foreign_service() -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(["services", "status", "other.api"])


def test_plugin_services_preserve_global_json():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    BrokerServiceCommands(("example",)).configure_parser(parser)
    assert parser.parse_args(["--json", "services", "status"]).json is True


def test_plugin_service_commands_can_be_mounted_directly() -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    subcommands = parser.add_subparsers(dest="command")
    run = subcommands.add_parser("run")
    run.set_defaults(handler=lambda args: 7)
    commands.add_commands_to_subparsers(subcommands)

    run_args = parser.parse_args(["run"])
    status_args = parser.parse_args(["status"])

    assert run_args.handler(run_args) == 7
    assert status_args.handler == commands.execute


def test_plugin_service_commands_configure_direct_commands_parser() -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin services")
    commands.configure_commands_parser(parser)

    args = parser.parse_args(["status"])

    assert args.service_command == "status"
    assert args.services == []
    assert args.handler == commands.execute


def test_plugin_service_commands_can_be_grouped_to_avoid_collisions() -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    subcommands = parser.add_subparsers(dest="command")
    status = subcommands.add_parser("status")
    status.set_defaults(handler=lambda args: 3)
    commands.add_group_to_subparsers(subcommands)

    plugin_status_args = parser.parse_args(["status"])
    broker_status_args = parser.parse_args(["services", "status"])

    assert plugin_status_args.handler(plugin_status_args) == 3
    assert broker_status_args.command == "services"
    assert broker_status_args.services == []
    assert broker_status_args.handler == commands.execute


def test_grouped_plugin_service_commands_reject_foreign_service() -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    subcommands = parser.add_subparsers(dest="command")
    commands.add_group_to_subparsers(subcommands, name="broker")

    with pytest.raises(SystemExit):
        parser.parse_args(["broker", "start", "other.api"])


def test_plugin_service_status_filters_to_plugin_services(
    monkeypatch,
    capsys,
) -> None:
    commands = BrokerServiceCommands(("plugin.api",), source="plugin")
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)
    args = parser.parse_args(["services", "status", "--json"])

    def status(self: Broker, service: str | None = None) -> StatusSnapshot:
        return StatusSnapshot(
            services=(
                ServiceStatus(
                    name="plugin.api",
                    summary="Plugin API",
                    source="plugin",
                    runtime="process",
                    enabled=True,
                    state="running",
                    running=True,
                    ready=True,
                    health="healthy",
                ),
                ServiceStatus(
                    name="other.api",
                    summary="Other API",
                    source="other",
                    runtime="process",
                    enabled=True,
                    state="running",
                    running=True,
                    ready=True,
                    health="healthy",
                ),
            ),
        )

    monkeypatch.setattr(Broker, "status", status)

    assert commands.execute(args) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [service["name"] for service in payload["services"]] == ["plugin.api"]


def test_plugin_stop_skips_unregistered_services(monkeypatch, capsys) -> None:
    from conda_broker.exceptions import UnknownServiceError

    commands = BrokerServiceCommands(("plugin.api", "plugin.gone"))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)
    args = parser.parse_args(["services", "stop", "--json"])
    stopped: list[str] = []

    def status(self: Broker, service: str | None = None) -> StatusSnapshot:
        row = ServiceStatus(
            name="plugin.api",
            summary="Plugin API",
            source="plugin",
            runtime="process",
            enabled=False,
            state="stopped" if stopped else "ready",
            running=not stopped,
        )
        return StatusSnapshot(broker=BrokerState(running=True), services=(row,))

    def stop_services(self: Broker, services, *, started_at=None) -> StatusSnapshot:
        unknown = sorted(set(services) - {"plugin.api"})
        if unknown:
            raise UnknownServiceError(f"Unknown service: {unknown[0]}")
        stopped.extend(services)
        return StatusSnapshot()

    monkeypatch.setattr(Broker, "running", lambda self: True)
    monkeypatch.setattr(Broker, "status", status)
    monkeypatch.setattr(Broker, "stop_services", stop_services)

    assert commands.execute(args) == 0

    assert stopped == ["plugin.api"]
    rows = json.loads(capsys.readouterr().out)["services"]
    assert {row["name"]: row["state"] for row in rows} == {
        "plugin.api": "stopped",
        "plugin.gone": "unknown-service",
    }


@pytest.mark.parametrize("command", ["stop", "start"])
def test_plugin_errors_go_to_stderr(monkeypatch, capsys, command) -> None:
    from conda_broker.exceptions import CondaBrokerError

    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)
    args = parser.parse_args(["services", command])

    def fail(self: Broker, *args, **kwargs) -> StatusSnapshot:
        raise CondaBrokerError("broker [failed]")

    monkeypatch.setattr(Broker, "status", fail)
    monkeypatch.setattr(Broker, "start_services", fail)

    assert commands.execute(args) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "broker [failed]" in captured.err


def test_plugin_parser_does_not_import_broker_runtime() -> None:
    code = (
        "import argparse, sys\n"
        "from conda_broker.plugin_commands import BrokerServiceCommands\n"
        "BrokerServiceCommands(('example',)).configure_parser("
        "argparse.ArgumentParser())\n"
        "print(sorted(m for m in ('conda_broker.api', 'rich') if m in sys.modules))\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "[]"


def test_plugin_target_prefix_does_not_select_another_broker(monkeypatch, tmp_path):
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix")
    BrokerServiceCommands(("plugin.api",)).configure_parser(parser)
    args = parser.parse_args(["--prefix", str(tmp_path), "services", "start", "--json"])

    def start_services(self, services, *, timeout_s):
        assert self.prefix is None
        return StatusSnapshot()

    monkeypatch.setattr(Broker, "start_services", start_services)
    assert args.handler(args) == 0
    assert args.prefix == str(tmp_path)


def test_plugin_service_start_defaults_to_all_plugin_services(
    monkeypatch,
    capsys,
) -> None:
    commands = BrokerServiceCommands(("plugin.api", "plugin.worker"))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)
    args = parser.parse_args(["services", "start", "--json", "--timeout", "2"])
    calls: list[tuple[tuple[str, ...], float]] = []

    def start_services(
        self: Broker,
        services: str | list[str] | tuple[str, ...] = (),
        *,
        timeout_s: float = 5.0,
    ) -> StatusSnapshot:
        assert not isinstance(services, str)
        calls.append((tuple(services), timeout_s))
        return StatusSnapshot(
            services=(
                ServiceStatus(
                    name="plugin.api",
                    summary="Plugin API",
                    source="plugin",
                    runtime="process",
                    enabled=False,
                    state="running",
                    running=True,
                    ready=True,
                ),
            ),
        )

    monkeypatch.setattr(Broker, "start_services", start_services)

    assert commands.execute(args) == 0

    assert calls == [(("plugin.api", "plugin.worker"), 2.0)]
    payload = json.loads(capsys.readouterr().out)
    assert payload["services"][0]["name"] == "plugin.api"


def test_plugin_service_logs_defaults_for_single_service(
    service_paths,
    capsys,
) -> None:
    commands = BrokerServiceCommands(("plugin.api",))
    parser = argparse.ArgumentParser(prog="conda my-plugin")
    commands.configure_parser(parser)
    args = parser.parse_args(
        [
            "services",
            "logs",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
            "--json",
        ]
    )
    service_paths.log_dir.mkdir(parents=True, exist_ok=True)
    (service_paths.log_dir / "plugin.api.log").write_text("ready\n", encoding="utf-8")

    assert commands.execute(args) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload == {"service": "plugin.api", "lines": ["ready"]}


@pytest.mark.parametrize("argv", [[], ["services"]])
def test_incomplete_service_group_prints_usage(argv, capsys):
    parser = argparse.ArgumentParser(prog="my-plugin")
    BrokerServiceCommands(("example",)).configure_parser(parser)
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("plugin", [False, True])
def test_disable_stop_while_offline(monkeypatch, service_paths, plugin, capsys):
    import sys

    from conda_broker.cli.main import execute_broker, generate_broker_parser
    from conda_broker.models import CondaService, ProcessSpec
    from conda_broker.registry import ServiceRegistry
    from conda_broker.state import StateStore

    service = CondaService(
        "example", "Example", "tests", process=ProcessSpec((sys.executable,))
    )
    monkeypatch.setattr(ServiceRegistry, "discover", lambda: ServiceRegistry([service]))
    state = StateStore(service_paths)
    state.set_enabled(["example"], True)
    argv = [
        "disable",
        "example",
        "--stop",
        "--json",
        "--runtime-dir",
        str(service_paths.runtime_dir),
        "--log-dir",
        str(service_paths.log_dir),
    ]
    if plugin:
        parser = argparse.ArgumentParser()
        BrokerServiceCommands(("example",)).configure_parser(parser)
        args = parser.parse_args(["services", *argv])
        result = args.handler(args)
    else:
        result = execute_broker(generate_broker_parser().parse_args(argv))
    assert result == 0
    assert json.loads(capsys.readouterr().out)["enabled"] == []
    assert not state.enabled_services()
