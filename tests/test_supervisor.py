"""Tests for real subprocess supervision."""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import TYPE_CHECKING

import psutil
import pytest

import conda_broker.supervisor as supervisor_module
from conda_broker.exceptions import RuntimeUnavailableError, UnknownServiceError
from conda_broker.models import CondaService, EndpointSpec, HealthCheck, ProcessSpec
from conda_broker.registry import ServiceRegistry
from conda_broker.runtimes import process as process_runtime
from conda_broker.runtimes.process import ProcessRuntime
from conda_broker.state import StateStore
from conda_broker.supervisor import ManagedProcess, ServiceSupervisor

if TYPE_CHECKING:
    from pathlib import Path

    from conda_broker.paths import ServicePaths


def _sleeping_service(name: str, *, dependencies: tuple[str, ...] = ()) -> CondaService:
    return CondaService(
        name=name,
        summary=f"{name} service",
        source="tests",
        dependencies=dependencies,
        process=ProcessSpec(
            argv=(
                sys.executable,
                "-c",
                "import time; print('ready', flush=True); time.sleep(30)",
            ),
            grace_period_s=1,
        ),
    )


def require_process(supervisor: ServiceSupervisor, name: str) -> ManagedProcess:
    managed = supervisor.process(name)
    assert managed is not None
    return managed


def _flaky_service(
    name: str,
    count_file: Path,
    *,
    restart_policy: str,
) -> CondaService:
    code = (
        "import pathlib, sys, time; "
        f"p = pathlib.Path({str(count_file)!r}); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        "sys.exit(7) if n == 0 else time.sleep(30)"
    )
    return CondaService(
        name=name,
        summary=f"{name} service",
        source="tests",
        restart_policy=restart_policy,
        process=ProcessSpec(argv=(sys.executable, "-c", code), grace_period_s=1),
    )


def _http_service(name: str) -> CondaService:
    code = (
        "import http.server\n"
        "import os\n"
        "port = int(os.environ['PORT'])\n"
        "url = os.environ['URL']\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'ok')\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "print(f'serving {port} {url}', flush=True)\n"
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
        endpoints=(
            EndpointSpec(
                protocol="http",
                path="/health",
                port_env="PORT",
                url_env="URL",
            ),
        ),
    )


def _process_is_alive(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


@pytest.mark.parametrize(
    ("force", "expected"),
    [
        (False, ["taskkill", "/PID", "42", "/T"]),
        (True, ["taskkill", "/PID", "42", "/T", "/F"]),
    ],
)
def test_windows_taskkill_targets_process_tree(
    monkeypatch,
    force: bool,
    expected: list[str],
) -> None:
    commands: list[list[str]] = []

    class Result:
        returncode = 0

    def run(command, **kwargs):
        commands.append(command)
        return Result()

    monkeypatch.setattr(process_runtime.subprocess, "run", run)

    assert ProcessRuntime.taskkill(42, force=force) is True
    assert commands == [expected]


def test_background_commands_cannot_read_callers_input(tmp_path):
    import subprocess

    script = """
import sys
from pathlib import Path
from conda_broker.models import CondaService, ProcessSpec, HealthCheck
from conda_broker.paths import ServicePaths
from conda_broker.registry import ServiceRegistry
from conda_broker.state import StateStore
from conda_broker.supervisor import ServiceSupervisor

paths = ServicePaths(Path("runtime"), Path("logs"))
probe = (sys.executable, "-c", "import os,sys; sys.exit(bool(os.read(0,1)))")
reader = "import os,time; print(bool(os.read(0,1)), flush=True); time.sleep(10)"
service = CondaService(
    "reader", "Reader", "tests",
    process=ProcessSpec((sys.executable, "-c", reader)),
    health_check=HealthCheck(type="exec", command=probe),
)
supervisor = ServiceSupervisor(ServiceRegistry([service]), StateStore(paths), paths)
try:
    supervisor.start_services(["reader"])
    supervisor.monitor_once()
    print(supervisor.is_ready("reader"))
    import time
    for _ in range(100):
        if supervisor.logs.read_lines("reader"):
            break
        time.sleep(0.01)
    print(supervisor.logs.read_lines("reader"))
finally:
    supervisor.shutdown()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        input="caller input\\nmore input\\n",
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout.splitlines() == ["True", "['False']"]


def test_windows_break_keeps_workers_when_parent_exits(monkeypatch):
    from types import SimpleNamespace

    worker = object()
    events = []

    def children(*, recursive):
        assert recursive
        events.append("children")
        return [worker]

    parent = SimpleNamespace(
        pid=42, poll=lambda: None, send_signal=lambda sig: events.append("break")
    )
    service = CondaService(
        "worker",
        "Worker",
        "tests",
        process=ProcessSpec((sys.executable,), stop_signal="BREAK"),
    )
    monkeypatch.setattr(process_runtime, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        psutil, "Process", lambda pid: SimpleNamespace(children=children)
    )
    assert ProcessRuntime().stop(parent, service) == [worker]
    assert events == ["children", "break"]


def test_windows_stop_retries_the_whole_tree_when_taskkill_fails(monkeypatch):
    from types import SimpleNamespace

    attempts = []
    runtime = ProcessRuntime()

    def taskkill(pid, *, force):
        attempts.append((pid, force))
        return force

    process = SimpleNamespace(
        pid=42,
        poll=lambda: 0 if (42, True) in attempts else None,
        terminate=lambda: pytest.fail("terminated the parent alone"),
    )
    monkeypatch.setattr(runtime, "taskkill", taskkill)
    monkeypatch.setattr(process_runtime, "os", SimpleNamespace(name="nt"))
    runtime.stop(process, _sleeping_service("worker"))
    assert attempts == [(42, False), (42, True)]


def test_supervisor_start_stop_real_process(service_paths: ServicePaths) -> None:
    service = _sleeping_service("sleeper")
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        statuses = supervisor.start_services(["sleeper"])
        assert statuses[0].running is True
        assert supervisor.is_running("sleeper") is True

        deadline = time.monotonic() + 3
        lines = []
        while time.monotonic() < deadline:
            lines = supervisor.logs.read_lines("sleeper", lines=10)
            if "ready" in lines:
                break
            time.sleep(0.1)
        assert "ready" in lines
    finally:
        statuses = supervisor.stop_services(["sleeper"])

    assert statuses[0].running is False
    assert supervisor.is_running("sleeper") is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
@pytest.mark.parametrize("inherit_pipe", [True, False])
def test_parent_exit_reaps_worker_without_blocking_status(
    service_paths, tmp_path, inherit_pipe
):
    pid_file = tmp_path / "pid"
    code = (
        "import pathlib, subprocess, sys; "
        "worker = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(5)'], "
        f"stdout={'None' if inherit_pipe else 'subprocess.DEVNULL'}, "
        "stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(worker.pid)); "
        "sys.exit(7)"
    )
    service = CondaService(
        "parent",
        "Parent",
        "tests",
        process=ProcessSpec((sys.executable, "-c", code)),
        restart_policy="never",
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    supervisor.start_services(["parent"])
    managed = require_process(supervisor, "parent")
    try:
        assert managed.process.wait(timeout=3) == 7
        pid = int(pid_file.read_text())
        observer = threading.Thread(target=supervisor.monitor_once)
        observer.start()
        observer.join(timeout=1)
        assert not observer.is_alive()
        deadline = time.monotonic() + 2
        while _process_is_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not _process_is_alive(pid)
        assert supervisor.status_many()[0].state == "stopped"
    finally:
        managed.kill()
        supervisor.shutdown()


def test_supervisor_stops_process_tree(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    child_pid_file = tmp_path / "child.pid"
    code = (
        "import pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(30)']); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid)); "
        "time.sleep(30)"
    )
    service = CondaService(
        name="process-tree",
        summary="Process tree",
        source="tests",
        process=ProcessSpec(
            argv=(sys.executable, "-c", code),
            grace_period_s=1,
        ),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        supervisor.start_services([service.name])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not child_pid_file.exists():
            time.sleep(0.05)
        child_pid = int(child_pid_file.read_text())

        supervisor.stop_services([service.name])

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and _process_is_alive(child_pid):
            time.sleep(0.05)
        assert _process_is_alive(child_pid) is False
    finally:
        supervisor.stop_services([service.name])


def _wait_for_unreaped_exit(pid: int) -> None:
    # psutil reads the status without reaping, so the leader stays a zombie.
    deadline = time.monotonic() + 5
    while psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_stop_after_unobserved_exit(service_paths, tmp_path):
    exit_now = tmp_path / "exit"
    code = (
        f"import os, time\nwhile not os.path.exists({str(exit_now)!r}): "
        "time.sleep(0.01)"
    )
    service = CondaService(
        "quick",
        "Quick",
        "tests",
        restart_policy="never",
        process=ProcessSpec((sys.executable, "-c", code)),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        supervisor.start_services([service.name])
        # Exit only now: the status start_services returns polls and reaps.
        exit_now.touch()
        _wait_for_unreaped_exit(require_process(supervisor, service.name).process.pid)

        status = supervisor.stop_services([service.name])[0]

        assert status.state == "stopped"
    finally:
        supervisor.shutdown()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_exit_during_failed_health_check_still_restarts(service_paths):
    service = CondaService(
        "dying",
        "Dying",
        "tests",
        process=ProcessSpec(
            (sys.executable, "-c", "import time; time.sleep(0.3)"),
            grace_period_s=1,
        ),
        health_check=HealthCheck(
            type="exec",
            command=(sys.executable, "-c", "import time; time.sleep(1.5); exit(1)"),
            start_period_s=0,
            timeout_s=5,
        ),
    )
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)
    try:
        supervisor.start_services([service.name])
        supervisor.monitor_once()

        assert any(
            event["type"] == "service.restart_scheduled"
            and event["data"]["reason"] == "health"
            for event in state.read_events()
        )
    finally:
        supervisor.shutdown()


@pytest.mark.parametrize("operation", ["stop_services", "restart_services"])
def test_invalid_batch_keeps_service_ready(service_paths, operation):
    registry = ServiceRegistry([_sleeping_service("live")])
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        supervisor.start_services(["live"])
        supervisor.monitor_once()
        with pytest.raises(UnknownServiceError):
            getattr(supervisor, operation)(["live", "typo"])
        assert supervisor.is_ready("live")
    finally:
        supervisor.shutdown()


def test_shutdown_between_stop_and_restart_prevents_relaunch(service_paths):
    class ShutdownDuringRestart(ServiceSupervisor):
        def stop_services(self, names=None, **kwargs):
            result = super().stop_services(names, **kwargs)
            if names is not None:
                self.shutdown()
            return result

    registry = ServiceRegistry([_sleeping_service("worker")])
    supervisor = ShutdownDuringRestart(
        registry, StateStore(service_paths), service_paths
    )
    try:
        supervisor.start_services(["worker"])
        with pytest.raises(RuntimeError, match="shutting down"):
            supervisor.restart_services(["worker"])
        assert supervisor.process("worker") is None
    finally:
        supervisor.shutdown()


def test_restart_checks_runtime_before_stopping(service_paths):
    registry = ServiceRegistry(
        [
            _sleeping_service("live"),
            CondaService("unsupported", "Other", "tests", runtime="other"),
        ]
    )
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        supervisor.start_services(["live"])
        with pytest.raises(RuntimeUnavailableError):
            supervisor.restart_services(["live", "unsupported"])
        assert supervisor.is_running("live")
    finally:
        supervisor.shutdown()


def test_stop_services_continues_after_one_stop_fails(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    first = _sleeping_service("first")
    second = _sleeping_service("second")
    supervisor = ServiceSupervisor(
        ServiceRegistry([first, second]),
        StateStore(service_paths),
        service_paths,
    )
    original_stop = ManagedProcess.stop

    def fail_first(managed: ManagedProcess) -> int | None:
        if managed.service.name == first.name:
            raise RuntimeError("stop failed")
        return original_stop(managed)

    try:
        supervisor.start_services([first.name, second.name])
        monkeypatch.setattr(ManagedProcess, "stop", fail_first)

        with pytest.raises(RuntimeError, match="stop failed"):
            supervisor.stop_services([first.name, second.name])

        assert supervisor.is_running(first.name) is True
        assert supervisor.is_running(second.name) is False
        supervisor.monitor_once()
        assert supervisor.is_ready(first.name)
        supervisor.start_services([first.name])
        assert any(
            event["type"] == "service.stop_failed"
            for event in supervisor.state.read_events()
        )
    finally:
        monkeypatch.setattr(ManagedProcess, "stop", original_stop)
        supervisor.stop_services()


def test_failed_health_stop_resumes_monitoring(service_paths, monkeypatch):
    registry = ServiceRegistry([_sleeping_service("worker")])
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        supervisor.start_services(["worker"])
        managed = require_process(supervisor, "worker")

        def fail_stop():
            raise OSError("stop failed")

        with monkeypatch.context() as patch:
            patch.setattr(managed, "stop", fail_stop)
            with pytest.raises(OSError, match="stop failed"):
                supervisor.record_health(
                    "worker", managed, managed.started_monotonic + 10, False
                )
        supervisor.monitor_once()
        assert supervisor.is_ready("worker")
    finally:
        supervisor.shutdown()


def test_supervisor_reports_endpoint_readiness(
    monkeypatch, service_paths: ServicePaths
) -> None:
    # Health checks must reach the local endpoint directly, never via a proxy.
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    service = _http_service("api")
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        statuses = supervisor.start_services(["api"])

        assert statuses[0].state == "starting"
        supervisor.start_monitor()
        status = supervisor.wait_until_ready("api", timeout_s=3)

        endpoint = status.endpoints["default"]
        assert status.ready is True
        assert status.state == "ready"
        assert status.health == "healthy"
        assert endpoint["protocol"] == "http"
        assert endpoint["port"] is not None
        assert endpoint["url"] == f"http://127.0.0.1:{endpoint['port']}/health"
        assert supervisor.is_ready("api") is True
        assert any(
            event["type"] == "service.started"
            and "default" in event["data"]["endpoints"]
            for event in state.read_events(limit=None)
        )
    finally:
        supervisor.shutdown()


def test_health_events_are_emitted_only_on_transitions(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    service = CondaService(
        name="transitions",
        summary="Health transitions",
        source="tests",
        restart_policy="never",
        process=ProcessSpec(
            argv=(sys.executable, "-c", "import time; time.sleep(30)"),
            grace_period_s=1,
        ),
        health_check=HealthCheck(interval_s=0.01, start_period_s=0),
    )
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)
    outcomes = iter((True, True, False, False, True))
    monkeypatch.setattr(ManagedProcess, "check_health", lambda managed: next(outcomes))

    try:
        supervisor.start_services([service.name])
        for _ in range(5):
            require_process(supervisor, service.name).last_health_check = 0
            supervisor.monitor_once()

        transitions = [
            event["type"]
            for event in state.read_events()
            if event["type"] in {"service.healthy", "service.unhealthy"}
        ]
        assert transitions == [
            "service.healthy",
            "service.unhealthy",
            "service.healthy",
        ]
    finally:
        supervisor.stop_services([service.name])


def test_restart_backoff_resets_only_after_healthy_runtime(
    service_paths: ServicePaths,
) -> None:
    service = _sleeping_service("backoff-health")
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        supervisor.start_services([service.name])
        managed = require_process(supervisor, service.name)
        managed.backoff_s = 8
        managed.started_monotonic = time.monotonic() - 600

        supervisor.schedule_restart(service.name, managed, reason="test")
        managed.healthy_since_monotonic = time.monotonic() - 301
        supervisor.schedule_restart(service.name, managed, reason="test")

        delays = [
            event["data"]["delay_s"]
            for event in state.read_events()
            if event["type"] == "service.restart_scheduled"
        ]
        assert delays == [8, 1.0]
    finally:
        supervisor.stop_services([service.name])


def test_health_failure_preserves_runtime_for_backoff_reset(
    service_paths: ServicePaths,
) -> None:
    service = _sleeping_service("health-backoff-reset")
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        supervisor.start_services([service.name])
        managed = require_process(supervisor, service.name)
        managed.health = "healthy"
        managed.backoff_s = 8
        now = time.monotonic()
        managed.started_monotonic = now - 301
        managed.healthy_since_monotonic = now - 301

        supervisor.record_health(service.name, managed, now, False)

        scheduled = [
            event
            for event in state.read_events()
            if event["type"] == "service.restart_scheduled"
        ]
        assert scheduled[-1]["data"]["delay_s"] == 1.0
    finally:
        supervisor.stop_services([service.name])


def test_exec_health_check_inherits_service_environment_and_cwd(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    code = (
        "import os, pathlib, sys; "
        f"expected = pathlib.Path({str(tmp_path)!r}); "
        "ok = (pathlib.Path.cwd() == expected "
        "and os.environ.get('SERVICE_FLAG') == 'yes' "
        "and os.environ.get('CONDA_BROKER_ENDPOINT_API_PORT')); "
        "sys.exit(0 if ok else 1)"
    )
    service = CondaService(
        name="exec-health-env",
        summary="Exec health environment",
        source="tests",
        process=ProcessSpec(
            argv=(sys.executable, "-c", "import time; time.sleep(30)"),
            env={"SERVICE_FLAG": "yes"},
            cwd=str(tmp_path),
            grace_period_s=1,
        ),
        health_check=HealthCheck(
            type="exec",
            command=(sys.executable, "-c", code),
            interval_s=0.01,
            start_period_s=0,
        ),
        endpoints=(EndpointSpec(name="api"),),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        supervisor.start_services([service.name])
        supervisor.start_monitor()
        status = supervisor.wait_until_ready(service.name, timeout_s=2)

        assert status.ready is True
    finally:
        supervisor.shutdown()


@pytest.mark.parametrize(
    ("status_code", "healthy"),
    [(200, True), (302, True), (399, True), (400, False), (500, False)],
)
def test_http_health_uses_first_response(service_paths, status_code, healthy):
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, HTTPServer

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(status_code if len(requests) == 1 else 404)
            if status_code == 302:
                self.send_header("Location", "/missing")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/health?brief=1"
        service = replace(
            _sleeping_service("worker"),
            health_check=HealthCheck(type="http", url=url),
        )
        supervisor = ServiceSupervisor(
            ServiceRegistry([service]), StateStore(service_paths), service_paths
        )
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        try:
            supervisor.start_services(["worker"])
            assert require_process(supervisor, "worker").check_health() is healthy
            assert requests == ["/health?brief=1"]
        finally:
            server.shutdown()
            thread.join()
            supervisor.shutdown()


def test_supervisor_restarts_failed_process(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    service = _flaky_service(
        "flaky",
        tmp_path / "flaky-count.txt",
        restart_policy="on-failure",
    )
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        supervisor.start_services(["flaky"])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            supervisor.monitor_once()
            if state.read_events(limit=1)[-1]["type"] == "service.restart_scheduled":
                break
            time.sleep(0.05)
        time.sleep(1.1)
        supervisor.monitor_once()

        status = supervisor.status_many(["flaky"])[0]
        assert status.running is True
        assert status.restart_count == 1
    finally:
        supervisor.stop_services(["flaky"])


def test_explicit_start_replaces_unobserved_exited_process(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    service = _flaky_service(
        "explicit-restart",
        tmp_path / "explicit-restart-count.txt",
        restart_policy="never",
    )
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        supervisor.start_services([service.name])
        first = require_process(supervisor, service.name).process
        first.wait(timeout=2)

        status = supervisor.start_services([service.name])[0]

        assert status.running is True
        assert status.pid != first.pid
        assert any(event["type"] == "service.exited" for event in state.read_events())
    finally:
        supervisor.stop_services([service.name])


def test_failed_start_bookkeeping_terminates_child(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    service = _sleeping_service("bookkeeping-failure")
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)
    original = state.set_managed_process
    launched_pid: list[int] = []

    def fail_write(name, process, *, instance_id=None):
        if process is not None:
            launched_pid.append(int(process["pid"]))
            raise OSError("state write failed")
        return original(name, process, instance_id=instance_id)

    monkeypatch.setattr(state, "set_managed_process", fail_write)

    with pytest.raises(OSError, match="state write failed"):
        supervisor.start_services([service.name])

    assert launched_pid
    assert psutil.pid_exists(launched_pid[0]) is False
    assert supervisor.status_many([service.name])[0].running is False
    assert state.managed_processes() == {}


def test_failed_process_identity_capture_terminates_child(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    class RecordingRuntime(ProcessRuntime):
        def __init__(self) -> None:
            self.pids: list[int] = []

        def start(self, *args, **kwargs):
            process = super().start(*args, **kwargs)
            self.pids.append(process.pid)
            return process

    def deny_process(_pid: int):
        raise psutil.AccessDenied(_pid)

    service = _sleeping_service("identity-failure")
    runtime = RecordingRuntime()
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
        runtime=runtime,
    )
    monkeypatch.setattr(supervisor_module.psutil, "Process", deny_process)

    with pytest.raises(RuntimeError, match="record process identity"):
        supervisor.start_services([service.name])

    assert runtime.pids
    assert psutil.pid_exists(runtime.pids[0]) is False


def test_multi_service_start_rolls_back_after_launch_failure(
    service_paths: ServicePaths,
) -> None:
    class FailingSecondRuntime(ProcessRuntime):
        def __init__(self) -> None:
            self.starts = 0

        def start(self, *args, **kwargs):
            self.starts += 1
            if self.starts == 2:
                raise OSError("second launch failed")
            return super().start(*args, **kwargs)

    first = _sleeping_service("first")
    second = _sleeping_service("second")
    supervisor = ServiceSupervisor(
        ServiceRegistry([first, second]),
        StateStore(service_paths),
        service_paths,
        runtime=FailingSecondRuntime(),
    )

    with pytest.raises(OSError, match="second launch failed"):
        supervisor.start_services([first.name, second.name])

    assert supervisor.is_running(first.name) is False
    assert supervisor.is_running(second.name) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal timing")
def test_status_reports_stopping_during_grace_period(
    service_paths: ServicePaths,
) -> None:
    code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(30)"
    )
    service = CondaService(
        name="slow-stop",
        summary="Slow stop",
        source="tests",
        process=ProcessSpec(
            argv=(sys.executable, "-c", code),
            grace_period_s=1,
        ),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )
    supervisor.start_services([service.name])
    supervisor.monitor_once()
    time.sleep(0.2)
    stop = threading.Thread(target=supervisor.stop_services, args=([service.name],))

    stop.start()
    deadline = time.monotonic() + 1
    while (
        time.monotonic() < deadline
        and require_process(supervisor, service.name).stop_reason is None
    ):
        time.sleep(0.01)
    status = supervisor.status_many([service.name])[0]

    assert status.state == "stopping"
    assert status.running is True
    assert status.ready is False
    stop.join(timeout=3)
    assert not stop.is_alive()


def test_monitor_survives_failed_restart_launch(
    service_paths: ServicePaths,
) -> None:
    class FailingRestartRuntime(ProcessRuntime):
        def __init__(self) -> None:
            self.starts = 0

        def start(self, *args, **kwargs):
            self.starts += 1
            if self.starts > 1:
                raise OSError("simulated restart failure")
            return super().start(*args, **kwargs)

    service = CondaService(
        name="restart-launch-failure",
        summary="Fails while relaunching",
        source="tests",
        process=ProcessSpec(argv=(sys.executable, "-c", "raise SystemExit(1)")),
    )
    state = StateStore(service_paths)
    runtime = FailingRestartRuntime()
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        state,
        service_paths,
        runtime=runtime,
    )

    try:
        supervisor.start_services([service.name])
        supervisor.start_monitor()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if any(
                event["type"] == "service.start_failed" for event in state.read_events()
            ):
                break
            time.sleep(0.05)

        assert supervisor.monitor_running is True
        assert runtime.starts >= 2
        assert supervisor.status_many([service.name])[0].state == "backing-off"
    finally:
        supervisor.shutdown()


@pytest.mark.parametrize(
    ("policy", "exit_code", "state"),
    [
        ("always", 0, "stopped"),
        ("on-failure", 7, "stopped"),
        ("on-failure", 0, "failed"),
        ("never", 7, "failed"),
    ],
)
def test_wait_sees_restart_policy_before_monitor_reaps_exit(
    service_paths, policy, exit_code, state, monkeypatch
):
    service = CondaService(
        "worker",
        "Worker",
        "tests",
        process=ProcessSpec((sys.executable, "-c", f"raise SystemExit({exit_code})")),
        restart_policy=policy,
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        supervisor.start_services(["worker"])
        require_process(supervisor, "worker").process.wait(timeout=5)
        # The child exited between monitor passes. No retry is scheduled yet.
        assert supervisor.status_many(["worker"])[0].state == "failed"

        def monitor_and_stop(_delay):
            supervisor.monitor_once()
            assert supervisor.status_many(["worker"])[0].state == "backing-off"
            supervisor.stop_services(["worker"])

        monkeypatch.setattr(supervisor_module.time, "sleep", monitor_and_stop)
        result = supervisor.wait_until_ready("worker", timeout_s=5)
        assert result.state == state
    finally:
        supervisor.shutdown()


def test_wait_does_not_run_another_services_probe(service_paths):
    registry = ServiceRegistry([_sleeping_service("ready"), _sleeping_service("new")])
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        supervisor.start_services(["ready"])
        supervisor.monitor_once()
        supervisor.start_services(["new"])
        assert supervisor.wait_until_ready("ready", timeout_s=0.1).ready
        assert not supervisor.is_ready("new")
    finally:
        supervisor.shutdown()


def test_health_check_does_not_block_status(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "health-started"
    health_code = (
        f"import pathlib, time; pathlib.Path({str(marker)!r}).touch(); time.sleep(1)"
    )
    service = CondaService(
        name="slow-health",
        summary="Slow health check",
        source="tests",
        process=ProcessSpec(
            argv=(sys.executable, "-c", "import time; time.sleep(30)"),
            grace_period_s=1,
        ),
        health_check=HealthCheck(
            type="exec",
            command=(sys.executable, "-c", health_code),
            interval_s=0.01,
            timeout_s=2,
        ),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        supervisor.start_services([service.name])
        monitor = threading.Thread(target=supervisor.monitor_once)
        monitor.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.01)

        started = time.monotonic()
        status = supervisor.status_many([service.name])[0]
        elapsed = time.monotonic() - started

        assert marker.exists()
        assert status.running is True
        assert elapsed < 0.2
        monitor.join(timeout=2)
        assert not monitor.is_alive()
    finally:
        supervisor.stop_services([service.name])


def test_supervisor_never_restart_policy_does_not_restart(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    service = _flaky_service(
        "never",
        tmp_path / "never-count.txt",
        restart_policy="never",
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    supervisor.start_services(["never"])
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        supervisor.monitor_once()
        if not supervisor.is_running("never"):
            break
        time.sleep(0.05)

    status = supervisor.status_many(["never"])[0]
    assert status.running is False
    assert status.restart_count == 0


def test_supervisor_always_restarts_clean_exit(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    count_file = tmp_path / "always-count.txt"
    code = (
        "import pathlib, sys, time; "
        f"p = pathlib.Path({str(count_file)!r}); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        "sys.exit(0) if n == 0 else time.sleep(30)"
    )
    service = CondaService(
        name="always",
        summary="Always restart",
        source="tests",
        restart_policy="always",
        process=ProcessSpec(argv=(sys.executable, "-c", code), grace_period_s=1),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        supervisor.start_services(["always"])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            supervisor.monitor_once()
            if supervisor.status_many(["always"])[0].state == "backing-off":
                break
            time.sleep(0.05)
        time.sleep(1.1)
        supervisor.monitor_once()

        assert supervisor.status_many(["always"])[0].running is True
    finally:
        supervisor.stop_services(["always"])


def test_supervisor_starts_dependencies(service_paths: ServicePaths) -> None:
    dependency = _sleeping_service("dependency")
    service = _sleeping_service("app", dependencies=("dependency",))
    supervisor = ServiceSupervisor(
        ServiceRegistry([dependency, service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        statuses = supervisor.start_services(["app"])

        assert statuses[0].running is True
        assert supervisor.is_running("dependency") is True
        assert supervisor.is_running("app") is True
    finally:
        supervisor.stop_services(["app", "dependency"])


def _crash(supervisor: ServiceSupervisor, name: str) -> None:
    process = require_process(supervisor, name).process
    process.kill()
    process.wait()
    supervisor.monitor_once()
    assert supervisor.status_many([name])[0].state == "backing-off"


@pytest.mark.parametrize("restarted", [False, True])
def test_context_owner_stops_its_service_after_a_crash(service_paths, restarted):
    service = _sleeping_service("owned")
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        statuses, _, _ = supervisor.start_services_with_ownership([service.name])
        _crash(supervisor, service.name)
        if restarted:
            supervisor.start_due_restarts(time.monotonic() + 60)
            assert supervisor.is_running(service.name)

        supervisor.stop_services([service.name], started_at=statuses[0].started_at)

        assert supervisor.status_many([service.name])[0].state == "stopped"
    finally:
        supervisor.shutdown()


def test_failed_batch_preserves_pending_restart(service_paths, tmp_path):
    registry = ServiceRegistry(
        [
            _sleeping_service("worker"),
            CondaService(
                "broken",
                "Missing executable",
                "tests",
                process=ProcessSpec((str(tmp_path / "absent"),)),
            ),
        ]
    )
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        (original,) = supervisor.start_services(["worker"])
        _crash(supervisor, "worker")

        with pytest.raises(OSError):
            supervisor.start_services(["worker", "broken"])

        (status,) = supervisor.status_many(["worker"])
        assert status.state == "backing-off"
        assert status.restart_count == 1
        supervisor.start_due_restarts(time.monotonic() + 60)
        assert supervisor.is_running("worker")
        supervisor.stop_services(["worker"], started_at=original.started_at)
        assert not supervisor.is_running("worker")
    finally:
        supervisor.shutdown()


@pytest.mark.parametrize("replace", [False, True])
def test_shared_temporary_dependency_outlives_only_its_consumers(
    service_paths, replace
):
    registry = ServiceRegistry(
        [
            _sleeping_service("cache"),
            _sleeping_service("left", dependencies=("cache",)),
            _sleeping_service("right", dependencies=("cache",)),
        ]
    )
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        _, _, left = supervisor.start_services_with_ownership(["left"])
        _, _, right = supervisor.start_services_with_ownership(["right"])
        assert set(left) == {"cache"}
        assert not right
        supervisor.stop_services(["left"])
        supervisor.release_dependencies(left)
        supervisor.monitor_once()
        assert supervisor.is_running("cache")

        if replace:
            supervisor.restart_services(["cache"])
        supervisor.stop_services(["right"])
        supervisor.monitor_once()
        assert supervisor.is_running("cache") is replace
    finally:
        supervisor.shutdown()


def test_relaunch_by_another_client_keeps_the_first_owner(service_paths):
    service = _sleeping_service("shared")
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        statuses, _, _ = supervisor.start_services_with_ownership([service.name])
        _crash(supervisor, service.name)
        _, started, _ = supervisor.start_services_with_ownership([service.name])
        assert started == []

        supervisor.stop_services([service.name], started_at=statuses[0].started_at)

        assert supervisor.status_many([service.name])[0].state == "stopped"
    finally:
        supervisor.shutdown()


def test_stop_matches_the_current_launch_after_a_restart(service_paths):
    service = _sleeping_service("restarted")
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        supervisor.start_services([service.name])
        _crash(supervisor, service.name)
        supervisor.start_due_restarts(time.monotonic() + 60)
        current = supervisor.status_many([service.name])[0].started_at

        supervisor.stop_services([service.name], started_at=current)

        assert supervisor.status_many([service.name])[0].state == "stopped"
    finally:
        supervisor.shutdown()


def test_context_does_not_claim_an_unreaped_crash(service_paths):
    registry = ServiceRegistry([_sleeping_service("x"), _sleeping_service("y")])
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        supervisor.start_services(["x"])
        process = require_process(supervisor, "x").process
        process.kill()
        process.wait()

        _, started, dependencies = supervisor.start_services_with_ownership(["y"])

        assert started == ["y"]
        assert dependencies == {}
    finally:
        supervisor.shutdown()


def test_service_without_cwd_starts_in_runtime_dir(service_paths):
    service = CondaService(
        name="where",
        summary="Report the working directory",
        source="tests",
        process=ProcessSpec(
            argv=(
                sys.executable,
                "-c",
                "import os, time; print(os.getcwd(), flush=True); time.sleep(30)",
            ),
            grace_period_s=1,
        ),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        supervisor.start_services([service.name])
        deadline = time.monotonic() + 5
        lines: list[str] = []
        while not lines and time.monotonic() < deadline:
            lines = supervisor.logs.read_lines(service.name, lines=1)
            time.sleep(0.05)

        assert lines
        assert os.path.realpath(lines[0]) == os.path.realpath(service_paths.runtime_dir)
    finally:
        supervisor.shutdown()


def test_context_does_not_claim_backing_off_services(service_paths):
    registry = ServiceRegistry(
        [_sleeping_service("db"), _sleeping_service("app", dependencies=("db",))]
    )
    supervisor = ServiceSupervisor(registry, StateStore(service_paths), service_paths)
    try:
        supervisor.start_services(["db"])
        _crash(supervisor, "db")

        _, started, dependencies = supervisor.start_services_with_ownership(["app"])

        assert started == ["app"]
        assert dependencies == {}
    finally:
        supervisor.shutdown()


def test_supervisor_rejects_unavailable_runtime(
    service_paths: ServicePaths,
) -> None:
    service = CondaService(
        name="containerized",
        summary="Future runtime",
        source="tests",
        runtime="docker",
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    with pytest.raises(RuntimeUnavailableError, match="docker"):
        supervisor.start_services([service.name])


def test_dynamic_endpoint_ports_are_unique(service_paths: ServicePaths) -> None:
    service = CondaService(
        name="multi-endpoint",
        summary="Two dynamic ports",
        source="tests",
        process=ProcessSpec(
            argv=(sys.executable, "-c", "import time; time.sleep(30)"),
            grace_period_s=1,
        ),
        endpoints=(EndpointSpec(name="api"), EndpointSpec(name="metrics")),
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]),
        StateStore(service_paths),
        service_paths,
    )

    try:
        status = supervisor.start_services([service.name])[0]
        ports = {endpoint["port"] for endpoint in status.endpoints.values()}

        assert len(ports) == 2
        assert None not in ports
    finally:
        supervisor.stop_services([service.name])


def test_start_enabled_services_ignores_stale_enabled_entries(
    service_paths: ServicePaths,
) -> None:
    service = _sleeping_service("known")
    state = StateStore(service_paths)
    state.set_enabled(["known", "missing"], True)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        statuses = supervisor.start_enabled_services()

        assert [status.name for status in statuses] == ["known"]
        assert supervisor.is_running("known") is True
    finally:
        supervisor.stop_services(["known"])


def test_start_enabled_services_isolates_failures(
    service_paths: ServicePaths,
) -> None:
    unavailable = CondaService(
        name="a-unavailable",
        summary="Unavailable runtime",
        source="tests",
        runtime="docker",
    )
    healthy = _sleeping_service("z-healthy")
    state = StateStore(service_paths)
    state.set_enabled([unavailable.name, healthy.name], True)
    supervisor = ServiceSupervisor(
        ServiceRegistry([unavailable, healthy]),
        state,
        service_paths,
    )

    try:
        statuses = supervisor.start_enabled_services()

        assert [status.name for status in statuses] == [healthy.name]
        assert supervisor.is_running(healthy.name) is True
        assert any(
            event["type"] == "service.start_failed"
            and event["service"] == unavailable.name
            and event["data"]["reason"] == "autostart"
            for event in state.read_events()
        )
    finally:
        supervisor.stop_services([healthy.name])


def test_supervisor_reaps_process_from_previous_broker(
    service_paths: ServicePaths,
) -> None:
    service = _sleeping_service("orphan")
    state = StateStore(service_paths)
    old = ServiceSupervisor(
        ServiceRegistry([service]),
        state,
        service_paths,
        instance_id="old",
    )
    new = ServiceSupervisor(
        ServiceRegistry([service]),
        state,
        service_paths,
        instance_id="new",
    )

    old.start_services(["orphan"])
    pid = old.status_many(["orphan"])[0].pid
    assert pid is not None

    try:
        new.reconcile_stale_processes()

        assert psutil.pid_exists(pid) is False
        assert state.managed_processes() == {}
        assert any(
            event["type"] == "service.orphan_reaped" for event in state.read_events()
        )
    finally:
        old.stop_services(["orphan"])


def test_supervisor_does_not_kill_reused_pid_record(
    service_paths: ServicePaths,
) -> None:
    state = StateStore(service_paths)
    state.set_managed_process(
        "stale",
        {
            "pid": os.getpid(),
            "create_time": psutil.Process().create_time() + 1,
            "instance_id": "old",
        },
    )
    supervisor = ServiceSupervisor(
        ServiceRegistry(),
        state,
        service_paths,
        instance_id="new",
    )

    supervisor.reconcile_stale_processes()

    assert psutil.pid_exists(os.getpid()) is True
    assert state.managed_processes() == {}


def test_first_probe_does_not_depend_on_machine_uptime(monkeypatch, service_paths):
    from types import SimpleNamespace

    service = _sleeping_service("fresh")
    supervisor = ServiceSupervisor(
        ServiceRegistry([service]), StateStore(service_paths), service_paths
    )
    try:
        supervisor.start_services(["fresh"])
        with monkeypatch.context() as patch:
            patch.setattr(
                supervisor_module, "time", SimpleNamespace(monotonic=lambda: 0.5)
            )
            supervisor.monitor_once()
        assert supervisor.status_many()[0].health == "healthy"
    finally:
        supervisor.shutdown()


def test_supervisor_health_failure_restarts(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "health-marker"
    health_code = (
        "import pathlib, sys; "
        f"p = pathlib.Path({str(marker)!r}); "
        "ok = p.exists(); "
        "p.touch(); "
        "sys.exit(0 if ok else 1)"
    )
    service = CondaService(
        name="unhealthy",
        summary="Fails health once",
        source="tests",
        process=ProcessSpec(
            argv=(sys.executable, "-c", "import time; time.sleep(30)"),
            grace_period_s=1,
        ),
        health_check=HealthCheck(
            type="exec",
            interval_s=0.01,
            timeout_s=1,
            start_period_s=0,
            command=(sys.executable, "-c", health_code),
        ),
    )
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        supervisor.start_services(["unhealthy"])
        supervisor.monitor_once()

        assert any(
            event["type"] == "service.unhealthy"
            for event in state.read_events(limit=None)
        )

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            supervisor.monitor_once()
            if supervisor.status_many(["unhealthy"])[0].state == "backing-off":
                break
            time.sleep(0.05)
        time.sleep(1.1)
        supervisor.monitor_once()

        status = supervisor.status_many(["unhealthy"])[0]
        assert status.running is True
        assert status.restart_count == 1
    finally:
        supervisor.stop_services(["unhealthy"])


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows terminate does not run the Python SIGTERM handler.",
)
def test_health_failure_restarts_even_when_stop_exits_cleanly(
    service_paths: ServicePaths,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "health-marker"
    health_code = (
        "import pathlib, sys; "
        f"p = pathlib.Path({str(marker)!r}); "
        "ok = p.exists(); "
        "p.touch(); "
        "sys.exit(0 if ok else 1)"
    )
    service_code = (
        "import signal, sys, time; "
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); "
        "time.sleep(30)"
    )
    service = CondaService(
        name="clean-health-restart",
        summary="Health failure restarts after clean stop",
        source="tests",
        restart_policy="on-failure",
        process=ProcessSpec(
            argv=(sys.executable, "-c", service_code),
            grace_period_s=1,
        ),
        health_check=HealthCheck(
            type="exec",
            interval_s=0.01,
            timeout_s=1,
            start_period_s=0,
            command=(sys.executable, "-c", health_code),
        ),
    )
    state = StateStore(service_paths)
    supervisor = ServiceSupervisor(ServiceRegistry([service]), state, service_paths)

    try:
        supervisor.start_services(["clean-health-restart"])
        supervisor.monitor_once()

        restart_events = [
            event
            for event in state.read_events(limit=None)
            if event["type"] == "service.restart_scheduled"
        ]
        assert restart_events
        assert restart_events[-1]["data"]["reason"] == "health"
        assert restart_events[-1]["data"]["exit_code"] == 0

        time.sleep(1.1)
        supervisor.monitor_once()

        status = supervisor.status_many(["clean-health-restart"])[0]
        assert status.running is True
        assert status.restart_count == 1
    finally:
        supervisor.stop_services(["clean-health-restart"])
