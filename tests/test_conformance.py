"""Tests for provider conformance helpers."""

from __future__ import annotations

import sys

from conda_broker.conformance import ConformanceSuite
from conda_broker.models import CondaService, EndpointSpec, HealthCheck, ProcessSpec
from conda_broker.registry import ServiceRegistry


def _sleeping_service(name: str, *, restart_policy: str = "on-failure") -> CondaService:
    return CondaService(
        name=name,
        summary=f"{name} service",
        source="tests",
        restart_policy=restart_policy,
        process=ProcessSpec(
            argv=(
                sys.executable,
                "-c",
                "import time; print('ready', flush=True); time.sleep(30)",
            ),
            grace_period_s=1,
        ),
        health_check=HealthCheck(type="process", interval_s=0.01),
    )


def _http_service(name: str, *, status: int = 200) -> CondaService:
    code = (
        "import http.server\n"
        "import os\n"
        "port = int(os.environ['PORT'])\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        f"        self.send_response({status})\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'ok')\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "print('ready', flush=True)\n"
        "http.server.ThreadingHTTPServer(\n"
        "    ('127.0.0.1', port), Handler\n"
        ").serve_forever()\n"
    )
    return CondaService(
        name=name,
        summary=f"{name} API",
        source="tests",
        process=ProcessSpec(argv=(sys.executable, "-c", code), grace_period_s=1),
        health_check=HealthCheck(
            type="http",
            endpoint="default",
            interval_s=0.05,
            timeout_s=1,
        ),
        endpoints=(EndpointSpec(protocol="http", path="/health", port_env="PORT"),),
    )


def test_validate_service_spec_passes() -> None:
    service = _sleeping_service("sleeper")
    registry = ServiceRegistry([service])

    result = ConformanceSuite(registry).validate("sleeper")

    assert result.ok is True
    assert {check.name for check in result.checks} >= {
        "service.discovered",
        "runtime.process",
        "process.argv",
        "health.type",
    }


def test_validate_rejects_file_as_working_directory():
    service = CondaService(
        "worker",
        "Worker",
        "tests",
        process=ProcessSpec((sys.executable,), cwd=sys.executable),
    )
    result = ConformanceSuite(ServiceRegistry([service])).validate("worker")

    assert not result.ok
    assert [check.name for check in result.checks if not check.ok] == ["process.cwd"]


def test_run_service_start_stop_captures_logs() -> None:
    service = _sleeping_service("runner")
    registry = ServiceRegistry([service])

    result = ConformanceSuite(registry).run(
        "runner",
        duration_s=0.1,
        timeout_s=3,
    )

    assert result.ok is True
    assert "ready" in result.logs
    assert {event["type"] for event in result.events} >= {
        "service.started",
        "service.stopped",
    }


def test_harness_keeps_service_and_probe_events_in_workspace(monkeypatch, tmp_path):
    for key in ("RUNTIME", "LOG"):
        monkeypatch.setenv(f"CONDA_BROKER_{key}_DIR", str(tmp_path / key))
    emit = "from conda_broker import Broker; Broker.current().emit_event"
    service = CondaService(
        "events",
        "Events",
        "tests",
        process=ProcessSpec(
            (
                sys.executable,
                "-c",
                f"{emit}('child.event'); import time; time.sleep(20)",
            )
        ),
        health_check=HealthCheck(
            type="exec", command=(sys.executable, "-c", f"{emit}('probe.event')")
        ),
    )
    result = ConformanceSuite(ServiceRegistry([service])).run(
        "events", duration_s=1, timeout_s=5
    )
    assert {"child.event", "probe.event"} <= {e["type"] for e in result.events}
    assert not (tmp_path / "RUNTIME").exists()
    assert not (tmp_path / "LOG").exists()


def test_run_service_checks_declared_endpoints() -> None:
    service = _http_service("api")
    registry = ServiceRegistry([service])

    result = ConformanceSuite(registry).run(
        "api",
        duration_s=0.1,
        timeout_s=3,
    )

    assert result.ok is True
    assert result.status is not None
    assert result.status["ready"] is True
    assert any(
        check.name == "endpoint.reachable" and check.status == "pass"
        for check in result.checks
    )


def test_http_endpoint_answering_401_is_reachable() -> None:
    from dataclasses import replace

    service = replace(
        _http_service("locked", status=401),
        health_check=HealthCheck(
            type="tcp", endpoint="default", interval_s=0.05, timeout_s=1
        ),
    )

    result = ConformanceSuite(ServiceRegistry([service])).run(
        "locked", duration_s=0.1, timeout_s=3
    )

    assert [c.status for c in result.checks if c.name == "endpoint.reachable"] == [
        "pass"
    ]


def test_report_fails_when_process_exits_during_observation():
    service = CondaService(
        "short",
        "Short lived",
        "tests",
        process=ProcessSpec(
            (sys.executable, "-c", "import time; time.sleep(.15); raise SystemExit(7)")
        ),
        restart_policy="never",
    )
    report = ConformanceSuite(ServiceRegistry([service])).report("short", timeout_s=1)
    assert not report["ok"]
    run = report["results"][1]
    assert not run["ok"]
    assert not run["status"]["running"]
    assert any(event["type"] == "service.exited" for event in run["events"])


def test_run_service_reports_start_failure() -> None:
    service = CondaService(
        name="missing-command",
        summary="Missing command",
        source="tests",
        process=ProcessSpec(argv=("conda-broker-missing-command-for-tests",)),
    )
    registry = ServiceRegistry([service])

    result = ConformanceSuite(registry).run(
        "missing-command",
        duration_s=0.1,
        timeout_s=1,
    )

    assert result.ok is False
    assert any(
        check.name == "runtime.start" and check.status == "fail"
        for check in result.checks
    )


def test_health_retries_during_startup(tmp_path):
    from dataclasses import replace

    marker = tmp_path / "ready"
    probe = (
        "import pathlib,sys; p=pathlib.Path(sys.argv[1]); "
        "ready=p.exists(); p.touch(); sys.exit(0 if ready else 1)"
    )
    service = replace(
        _sleeping_service("warming"),
        health_check=HealthCheck(
            type="exec", command=(sys.executable, "-c", probe, str(marker))
        ),
    )
    result = ConformanceSuite(ServiceRegistry([service])).test(
        "warming", scenario="health", timeout_s=3
    )
    assert result.ok


def test_health_scenario_observes_healthy_service() -> None:
    service = _sleeping_service("healthy")
    registry = ServiceRegistry([service])

    result = ConformanceSuite(registry).test(
        "healthy",
        scenario="health",
        timeout_s=3,
    )

    assert result.ok is True
    assert result.status is not None
    assert result.status["health"] == "healthy"


def test_crash_scenario_verifies_restart_policy() -> None:
    service = _sleeping_service("crashy")
    registry = ServiceRegistry([service])

    result = ConformanceSuite(registry).test(
        "crashy",
        scenario="crash",
        timeout_s=4,
    )

    assert result.ok is True
    assert result.status is not None
    assert result.status["running"] is True
    assert result.status["restart_count"] == 1
    assert any(event["type"] == "service.restart_scheduled" for event in result.events)


def test_report_runs_all_scenarios() -> None:
    service = _sleeping_service("reported")
    registry = ServiceRegistry([service])

    payload = ConformanceSuite(registry).report("reported", timeout_s=4)

    assert payload["ok"] is True
    assert [result["command"] for result in payload["results"]] == [
        "validate",
        "run",
        "test",
        "test",
    ]
