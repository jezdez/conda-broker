"""Tests for parser configuration."""

from __future__ import annotations

import argparse
import json
from io import StringIO

import pytest
from rich.console import Console

from conda_broker import Broker, BrokerState, StatusSnapshot
from conda_broker.cli.main import execute_broker, generate_broker_parser
from conda_broker.cli.services.common import BrokerConsole
from conda_broker.exceptions import UnknownServiceError
from conda_broker.models import ServiceStatus


def test_console_preserves_service_text():
    stream = StringIO()
    output = BrokerConsole(Console(file=stream, width=15))
    message = "[red] literal :smile: text"
    output.json_line({"message": message})
    output.line(message)
    output.event({"timestamp": "now", "type": "log", "message": message})
    record, line, event = stream.getvalue().splitlines()
    assert json.loads(record)["message"] == message
    assert line == message
    assert event == f"now log {message}"


def test_status_accepts_top_level_json() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["--json", "status"])

    assert args.subcmd == "status"
    assert args.json is True


def test_status_accepts_subcommand_json() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["status", "--json"])

    assert args.subcmd == "status"
    assert args.json is True


def test_start_parser_args() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["start", "package-cache", "--timeout", "1"])

    assert args.subcmd == "start"
    assert args.services == ["package-cache"]
    assert args.timeout == 1


def test_start_without_services_starts_broker_only(
    monkeypatch,
    service_paths,
    capsys,
) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(
        [
            "start",
            "--json",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
        ]
    )
    calls: list[tuple[str, float | str | None]] = []

    def start(self: Broker, *, timeout_s: float = 5.0) -> BrokerState:
        calls.append(("start", timeout_s))
        return BrokerState(running=True, started=True)

    def status(self: Broker, service: str | None = None) -> StatusSnapshot:
        calls.append(("status", service))
        return StatusSnapshot(
            services=(
                ServiceStatus(
                    name="package-cache",
                    summary="Package metadata cache",
                    source="tests",
                    runtime="process",
                    enabled=True,
                    state="starting",
                ),
            ),
        )

    def start_services(self: Broker, *args, **kwargs) -> StatusSnapshot:
        raise AssertionError("bare cb start must not start every discovered service")

    monkeypatch.setattr(Broker, "start", start)
    monkeypatch.setattr(Broker, "status", status)
    monkeypatch.setattr(Broker, "start_services", start_services)

    assert execute_broker(args, parser=parser) == 0

    payload = json.loads(capsys.readouterr().out)
    assert calls == [("start", 5.0), ("status", None)]
    assert payload["broker"] == {"running": True, "started": True}
    assert [service["name"] for service in payload["services"]] == ["package-cache"]


@pytest.mark.parametrize(("final", "code"), [(True, 0), (False, 1)])
def test_start_wait_waits_for_each_service(
    monkeypatch, service_paths, capsys, final, code
) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(
        [
            "start",
            "api",
            "worker",
            "api",
            "--wait",
            "--json",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
        ]
    )
    waits: list[tuple[str, float]] = []

    def status(name: str, state: str, ready: bool) -> ServiceStatus:
        return ServiceStatus(
            name=name,
            summary="",
            source="tests",
            runtime="process",
            enabled=False,
            state=state,
            ready=ready,
        )

    def start_services(self: Broker, services, *, timeout_s: float) -> StatusSnapshot:
        assert timeout_s == 30.0
        return StatusSnapshot(
            services=tuple(status(name, "starting", False) for name in services)
        )

    def wait(self: Broker, service: str, *, timeout_s: float) -> StatusSnapshot:
        waits.append((service, timeout_s))
        # Each wait disagrees with the final status, which decides the result.
        return StatusSnapshot(
            services=(status(service, "starting" if final else "ready", not final),)
        )

    monkeypatch.setattr(Broker, "start_services", start_services)

    def snapshot(self):
        return StatusSnapshot(
            services=(
                status("api", "ready" if final else "stopped", final),
                status("worker", "ready", True),
                status("other", "ready", True),
            )
        )

    monkeypatch.setattr(Broker, "wait", wait)
    monkeypatch.setattr(Broker, "status", snapshot)

    assert execute_broker(args, parser=parser) == code

    payload = json.loads(capsys.readouterr().out)
    assert waits == [("api", 30.0), ("worker", 30.0)]
    assert [service["ready"] for service in payload["services"]] == [final, True]


def test_start_wait_needs_services(monkeypatch, service_paths, capsys) -> None:
    args = generate_broker_parser().parse_args(
        [
            "start",
            "--wait",
            "--json",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
        ]
    )

    def start(self: Broker, *, timeout_s: float = 5.0) -> BrokerState:
        raise AssertionError("cb start --wait without services must not start")

    monkeypatch.setattr(Broker, "start", start)

    assert execute_broker(args) == 1
    assert json.loads(capsys.readouterr().out)["error"] == (
        "Choose the services to wait for"
    )


def test_status_shows_only_the_named_services(
    monkeypatch, service_paths, capsys
) -> None:
    def status(self: Broker, service: str | None = None) -> StatusSnapshot:
        return StatusSnapshot(
            services=tuple(
                ServiceStatus(
                    name=name,
                    summary="",
                    source="tests",
                    runtime="process",
                    enabled=False,
                    state="stopped",
                )
                for name in ("api", "cache", "worker")
            )
        )

    monkeypatch.setattr(Broker, "status", status)
    paths = [
        "--json",
        "--runtime-dir",
        str(service_paths.runtime_dir),
        "--log-dir",
        str(service_paths.log_dir),
    ]
    parser = generate_broker_parser()

    assert execute_broker(parser.parse_args(["status", "worker", "api", *paths])) == 0
    services = json.loads(capsys.readouterr().out)["services"]
    assert [service["name"] for service in services] == ["api", "worker"]

    assert execute_broker(parser.parse_args(["status", "api", "typo", *paths])) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "Unknown service: typo"


def test_logs_rejects_an_unknown_service_without_a_log(
    monkeypatch, service_paths, capsys
) -> None:
    def status(self: Broker, service: str | None = None) -> StatusSnapshot:
        if service != "heartbeat":
            raise UnknownServiceError(f"Unknown service: {service}")
        return StatusSnapshot()

    monkeypatch.setattr(Broker, "status", status)
    # A service whose provider was removed keeps its old log readable.
    (service_paths.log_dir / "removed.log").write_text("last words\n")
    parser = generate_broker_parser()

    def logs(service: str) -> int:
        return execute_broker(
            parser.parse_args(
                [
                    "logs",
                    service,
                    "--json",
                    "--runtime-dir",
                    str(service_paths.runtime_dir),
                    "--log-dir",
                    str(service_paths.log_dir),
                ]
            )
        )

    assert logs("removed") == 0
    assert json.loads(capsys.readouterr().out)["lines"] == ["last words"]
    assert logs("heartbeat") == 0
    assert json.loads(capsys.readouterr().out)["lines"] == []
    service_paths.broker_log_file.write_text("daemon output\n")
    assert logs("broker") == 1
    assert json.loads(capsys.readouterr().out)["error"] == "Unknown service: broker"
    assert logs("typo") == 1
    assert json.loads(capsys.readouterr().out)["error"] == "Unknown service: typo"


@pytest.mark.parametrize(("errors", "code"), [([], 0), ([{"error": "boom"}], 1)])
def test_doctor_fails_on_provider_errors(
    monkeypatch, service_paths, capsys, errors, code
) -> None:
    monkeypatch.setattr(
        Broker,
        "list_services",
        lambda self: {"services": [], "enabled": [], "provider_errors": errors},
    )
    args = generate_broker_parser().parse_args(
        [
            "doctor",
            "--json",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
        ]
    )

    assert execute_broker(args) == code
    assert json.loads(capsys.readouterr().out)["doctor"]["provider_errors"] == errors


def test_dev_parser_args() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(
        ["dev", "test", "package-cache", "--scenario", "crash", "--timeout", "2"]
    )

    assert args.subcmd == "dev"
    assert args.devcmd == "test"
    assert args.service == "package-cache"
    assert args.scenario == "crash"
    assert args.timeout == 2


def test_endpoint_parser_args() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["endpoint", "package-cache", "api"])

    assert args.subcmd == "endpoint"
    assert args.service == "package-cache"
    assert args.endpoint == "api"


def test_wait_parser_args() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["wait", "package-cache", "--timeout", "2", "--start"])

    assert args.subcmd == "wait"
    assert args.service == "package-cache"
    assert args.timeout == 2
    assert args.start is True


@pytest.mark.parametrize(
    "argv",
    [
        ["start", "--timeout", "0"],
        ["restart", "--timeout", "-1"],
        ["wait", "package-cache", "--timeout", "0"],
        ["logs", "package-cache", "--lines", "0"],
        ["events", "--lines", "-1"],
        ["wait", "example", "--timeout", "nan"],
        ["dev", "run", "example", "--duration", "inf"],
        ["wait", "example", "--timeout", "1e10"],
        ["logs", "example", "--lines", "10000000"],
    ],
)
def test_parser_rejects_non_positive_numeric_options(argv: list[str]) -> None:
    parser = generate_broker_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(argv)


def test_invalid_log_name_reports_json_error(service_paths, capsys):
    args = generate_broker_parser().parse_args(
        [
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
            "logs",
            "bad/name",
            "--json",
        ]
    )
    assert execute_broker(args) == 1
    assert "bad/name" in json.loads(capsys.readouterr().out)["error"]


def test_plugin_without_subcommand_prints_help(capsys):
    args = generate_broker_parser().parse_args([])
    assert execute_broker(args) == 0
    assert "status" in capsys.readouterr().out


def test_no_subcommand_prints_help(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args([])

    assert execute_broker(args, parser=parser) == 0
    assert "conda-broker" in capsys.readouterr().out


def test_rich_status_output_uses_broker_term(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["status"])
    console = Console(file=None, force_terminal=False, color_system=None, width=120)

    BrokerConsole(console).emit(
        args,
        {
            "broker": {"running": False},
            "services": [
                {
                    "name": "package-cache",
                    "state": "stopped",
                    "health": "unknown",
                    "ready": False,
                    "enabled": True,
                    "pid": None,
                    "restart_count": 0,
                    "endpoints": {
                        "default": {
                            "name": "default",
                            "protocol": "http",
                            "host": "127.0.0.1",
                            "port": 8000,
                            "path": "/",
                            "url": "http://127.0.0.1:8000/",
                        }
                    },
                    "source": "tests",
                }
            ],
        },
    )

    output = capsys.readouterr().out
    assert "conda-broker" in output
    assert "package-cache" in output
    assert "http://127.0.0.1:8000/" in output


def test_rich_service_output_omits_empty_endpoint_column(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["start", "package-cache"])

    BrokerConsole().emit(
        args,
        {
            "broker": {"running": True, "started": True},
            "services": [
                {
                    "name": "package-cache",
                    "state": "starting",
                    "health": "unknown",
                    "ready": False,
                    "enabled": False,
                    "pid": 123,
                    "restart_count": 0,
                    "endpoints": {},
                    "source": "tests",
                }
            ],
        },
    )

    output = capsys.readouterr().out
    assert "conda-broker: running (started now)" in output
    assert "Endpoint" not in output


def test_rich_list_output_uses_service_catalog_columns(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["list"])

    BrokerConsole().emit(
        args,
        {
            "services": [
                {
                    "name": "package-cache",
                    "summary": "Package metadata cache",
                    "source": "tests",
                    "runtime": "process",
                    "start_policy": "enabled",
                }
            ],
            "enabled": ["package-cache"],
            "provider_errors": [],
        },
    )

    output = capsys.readouterr().out
    assert "Start policy" in output
    assert "│ enabled " in output
    assert "Summary" in output
    assert "Package metadata" in output
    assert "Health" not in output
    assert "PID" not in output


def test_rich_list_output_shows_escaped_provider_errors(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["list"])

    BrokerConsole().emit(
        args,
        {
            "services": [],
            "enabled": [],
            "provider_errors": [
                {
                    "provider": "broken[provider]",
                    "phase": "services",
                    "error": "bad [service]",
                }
            ],
        },
    )

    output = capsys.readouterr().out
    assert "Provider errors" in output
    assert "broken[provider]" in output
    assert "bad [service]" in output


def test_rich_endpoint_output(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["endpoint", "package-cache"])
    console = Console(file=None, force_terminal=False, color_system=None, width=120)

    BrokerConsole(console).emit(
        args,
        {
            "service": "package-cache",
            "endpoint_name": "default",
            "endpoint": {
                "name": "default",
                "protocol": "http",
                "host": "127.0.0.1",
                "port": 8000,
                "path": "/health",
                "url": "http://127.0.0.1:8000/health",
            },
            "endpoints": {},
        },
    )

    output = capsys.readouterr().out
    assert "package-cache" in output
    assert "http://127.0.0.1:8000/health" in output


def test_broker_console_json_is_parseable(capsys) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["status", "--json"])

    BrokerConsole().emit(args, {"broker": {"running": False}})

    assert json.loads(capsys.readouterr().out) == {"broker": {"running": False}}


def test_broker_console_json_has_no_terminal_color() -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["status", "--json"])
    output = StringIO()
    console = Console(file=output, force_terminal=True, color_system="standard")

    BrokerConsole(console).emit(args, {"broker": {"running": False}})

    assert "\x1b" not in output.getvalue()
    assert json.loads(output.getvalue()) == {"broker": {"running": False}}


def test_stop_is_idempotent_when_broker_is_not_running(
    monkeypatch,
    service_paths,
    capsys,
) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(
        [
            "stop",
            "--json",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
        ]
    )
    monkeypatch.setattr(Broker, "running", lambda self: False)

    assert execute_broker(args, parser=parser) == 0

    assert json.loads(capsys.readouterr().out) == {
        "broker": {"running": False, "stopping": False}
    }


def test_bare_stop_reports_broker_and_uses_timeout(
    monkeypatch,
    service_paths,
    capsys,
) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(
        [
            "stop",
            "--timeout",
            "12",
            "--json",
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
        ]
    )
    timeouts: list[float] = []

    def stop(self: Broker, *, timeout_s: float = 5.0, launch_id=None) -> dict:
        timeouts.append(timeout_s)
        return {"stopping": True}

    monkeypatch.setattr(Broker, "running", lambda self: True)
    monkeypatch.setattr(Broker, "stop", stop)

    assert execute_broker(args, parser=parser) == 0

    assert timeouts == [12.0]
    assert json.loads(capsys.readouterr().out) == {
        "broker": {"running": False, "stopping": True}
    }


def test_human_broker_only_output_has_no_raw_dict(capsys) -> None:
    args = generate_broker_parser().parse_args(["stop"])

    BrokerConsole().emit(args, {"broker": {"running": False, "stopping": False}})

    assert capsys.readouterr().out == "conda-broker: stopped\n"


def test_json_output_escapes_non_ascii() -> None:
    stream = StringIO()
    value = "caf\u00e9 \u2713 [red] :smile:"

    BrokerConsole(Console(file=stream, width=15)).json({"line": value})

    assert stream.getvalue().isascii()
    assert json.loads(stream.getvalue()) == {"line": value}


def test_follow_interrupt_exits_without_traceback(
    monkeypatch,
    service_paths,
) -> None:
    from conda_broker.state import StateStore

    def interrupted(self, *, limit=None):
        raise KeyboardInterrupt
        yield

    monkeypatch.setattr(StateStore, "follow_events", interrupted)
    args = generate_broker_parser().parse_args(
        [
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
            "events",
            "--follow",
        ]
    )

    try:
        result = execute_broker(args)
    except KeyboardInterrupt:
        pytest.fail("KeyboardInterrupt escaped the CLI")
    assert result == 130


def test_logs_follow_prints_last_lines_first(monkeypatch, service_paths, capsys):
    from conda_broker import logs as logs_module

    path = service_paths.log_dir / "example.log"
    path.write_text("one\ntwo\nthree\n", encoding="utf-8")

    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(logs_module.time, "sleep", interrupt)
    args = generate_broker_parser().parse_args(
        [
            "--runtime-dir",
            str(service_paths.runtime_dir),
            "--log-dir",
            str(service_paths.log_dir),
            "logs",
            "example",
            "--follow",
            "--lines",
            "2",
        ]
    )

    assert execute_broker(args) == 130
    assert capsys.readouterr().out.splitlines() == ["two", "three"]


@pytest.mark.parametrize("command", ["missing", "common", "missing.module"])
def test_unknown_command_reports_error(service_paths, capsys, command) -> None:
    args = argparse.Namespace(
        subcmd=command,
        json=True,
        runtime_dir=service_paths.runtime_dir,
        log_dir=service_paths.log_dir,
    )

    assert execute_broker(args) == 1
    assert json.loads(capsys.readouterr().out) == {
        "error": f"Unknown broker command: {command}",
        "ok": False,
    }


def test_status_table_never_cuts_values_at_80_columns() -> None:
    stream = StringIO()
    name = "conda-package-cache.metadata-api"

    BrokerConsole(Console(file=stream, width=80)).services(
        [
            {
                "name": name,
                "state": "ready",
                "health": "healthy",
                "ready": True,
                "enabled": True,
                "pid": 12345,
                "restart_count": 0,
                "endpoints": {"default": {"url": "http://127.0.0.1:17654/"}},
                "source": "conda-package-cache",
            }
        ]
    )

    output = stream.getvalue()
    assert "…" not in output
    assert "Ready" not in output
    rows = output.splitlines()[2:]
    assert "".join(row.split("│")[0].strip() for row in rows) == name
    for value in ("ready", "healthy", "12345"):
        assert value in rows[0]


def test_dev_commands_accept_only_json() -> None:
    parser = generate_broker_parser()

    assert parser.parse_args(["dev", "validate", "example", "--json"]).json is True
    with pytest.raises(SystemExit):
        parser.parse_args(["dev", "run", "example", "--runtime-dir", "elsewhere"])


@pytest.mark.parametrize("option", ["--prefix", "--runtime-dir", "--log-dir"])
def test_dev_rejects_path_options_before_the_command(tmp_path, capsys, option):
    args = generate_broker_parser().parse_args(
        [option, str(tmp_path), "dev", "validate", "example", "--json"]
    )

    assert execute_broker(args) == 1
    assert "own temporary workspace" in json.loads(capsys.readouterr().out)["error"]


def test_cli_renders_filesystem_errors_without_traceback(
    monkeypatch,
    capsys,
) -> None:
    parser = generate_broker_parser()
    args = parser.parse_args(["status"])

    def fail_status(self: Broker, service: str | None = None) -> StatusSnapshot:
        raise PermissionError("unsafe [runtime]")

    monkeypatch.setattr(Broker, "status", fail_status)

    assert execute_broker(args, parser=parser) == 1

    error = capsys.readouterr().err
    assert "unsafe [runtime]" in error
    assert "Traceback" not in error
