"""End-to-end tests through a detached broker process."""

from __future__ import annotations

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import psutil
import pytest

from conda_broker import Broker, BrokerState
from conda_broker.exceptions import BrokerNotRunningError, UnknownServiceError
from conda_broker.ipc import MAX_MESSAGE_BYTES, ServerInfo
from conda_broker.state import StateStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from conda_broker.paths import ServicePaths


@pytest.fixture
def integration_provider(monkeypatch) -> Path:
    root = Path(__file__).parent / "fixtures" / "integration-provider"
    pythonpath = os.environ.get("PYTHONPATH")
    value = str(root) if not pythonpath else f"{root}{os.pathsep}{pythonpath}"
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("PYTHONPATH", value)
    # Clients check service names locally before they launch a broker.
    monkeypatch.syspath_prepend(str(root))
    return root


def _run_cli(paths: ServicePaths, *args: str) -> dict[str, object]:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "conda_broker",
            "--runtime-dir",
            str(paths.runtime_dir),
            "--log-dir",
            str(paths.log_dir),
            "--json",
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def _wait_until(predicate: Callable[[], bool], *, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition did not become true before timeout")


def _service_has_logged(paths: ServicePaths) -> bool:
    path = paths.log_dir / "integration-heartbeat.log"
    try:
        return "integration heartbeat ready" in path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False


def test_full_cli_broker_lifecycle(
    integration_provider: Path,
    service_paths: ServicePaths,
) -> None:
    broker = Broker.current(service_paths)
    try:
        started = _run_cli(
            service_paths,
            "start",
            "integration-heartbeat",
            "--timeout",
            "10",
        )
        assert started["broker"] == {"running": True, "started": True}
        assert started["started"] == ["integration-heartbeat"]

        waited = _run_cli(
            service_paths,
            "wait",
            "integration-heartbeat",
            "--timeout",
            "10",
        )
        first_pid = waited["services"][0]["pid"]
        assert waited["services"][0]["ready"] is True

        with pytest.raises(UnknownServiceError):
            broker.status("missing")

        _wait_until(lambda: _service_has_logged(service_paths))
        logs = _run_cli(
            service_paths,
            "logs",
            "integration-heartbeat",
            "--lines",
            "5",
        )
        assert any("heartbeat" in line for line in logs["lines"])

        _run_cli(service_paths, "restart", "integration-heartbeat", "--timeout", "10")
        restarted = _run_cli(
            service_paths,
            "wait",
            "integration-heartbeat",
            "--timeout",
            "10",
        )
        assert restarted["services"][0]["pid"] != first_pid

        stopped = _run_cli(service_paths, "stop", "integration-heartbeat")
        assert stopped["services"][0]["running"] is False
        _run_cli(service_paths, "stop")
    finally:
        if broker.running():
            broker.stop(timeout_s=10)

    assert service_paths.lock_available(service_paths.lock_file) is True
    assert not service_paths.server_file.exists()
    assert not service_paths.pid_file.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX graceful stop")
@pytest.mark.parametrize("operation", ["stop", "restart"])
def test_slow_service_shutdown(
    integration_provider, service_paths, monkeypatch, operation
):
    monkeypatch.setenv("INTEGRATION_SLOW_STOP", "1")
    broker = Broker.current(service_paths)
    service = broker.service("integration-heartbeat")
    with broker.started(timeout_s=10):
        first = service.start().services[0]
        _wait_until(lambda: _service_has_logged(service_paths))
        status = getattr(service, operation)().services[0]
        assert status.pid != first.pid
        assert status.running == (operation == "restart")


@pytest.mark.skipif(os.name == "nt", reason="POSIX graceful stop")
def test_stop_waits_for_slow_service_shutdown(
    integration_provider, service_paths, monkeypatch
):
    monkeypatch.setenv("INTEGRATION_SLOW_STOP", "1")
    broker = Broker.current(service_paths)
    try:
        broker.start_services("integration-heartbeat", timeout_s=10)
        _wait_until(lambda: _service_has_logged(service_paths))

        assert broker.stop(timeout_s=1) == {"stopping": True}
        assert service_paths.lock_available(service_paths.lock_file)
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


@pytest.mark.parametrize("command", [("conda_broker",), ("conda", "broker")])
def test_provider_output_does_not_break_json(
    integration_provider, service_paths, monkeypatch, command
):
    monkeypatch.setenv("INTEGRATION_PRINT_DIAGNOSTIC", "1")
    monkeypatch.setenv("CONDA_BROKER_RUNTIME_DIR", str(service_paths.runtime_dir))
    monkeypatch.setenv("CONDA_BROKER_LOG_DIR", str(service_paths.log_dir))
    result = subprocess.run(
        [sys.executable, "-m", *command, "list", "--json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert "provider loaded" in result.stderr
    assert "integration-heartbeat" in {
        s["name"] for s in json.loads(result.stdout)["services"]
    }


def test_break_stop_reaches_service(integration_provider, service_paths, monkeypatch):
    # On Windows the event only arrives if the service shares the broker's console.
    monkeypatch.setenv("INTEGRATION_BREAK_STOP", "1")
    log = service_paths.log_dir / "integration-heartbeat.log"
    broker = Broker.current(service_paths)
    service = broker.service("integration-heartbeat")
    with broker.started(timeout_s=10):
        service.start()
        _wait_until(lambda: _service_has_logged(service_paths))
        if os.name == "nt":
            marker = service_paths.runtime_dir / "break-worker"
            _wait_until(lambda: marker.exists() and marker.stat().st_size > 0)
            worker = psutil.Process(int(marker.read_text()))
        service.stop()
        if os.name == "nt":
            assert not worker.is_running()
        _wait_until(
            lambda: "integration heartbeat stopped" in log.read_text(encoding="utf-8")
        )


def test_broker_ignores_modules_in_caller_directory(
    tmp_path, service_paths, monkeypatch
):
    caller = tmp_path / "checkout"
    caller.mkdir()
    marker = tmp_path / "imported"
    (caller / "psutil.py").write_text(
        f"open({str(marker)!r}, 'w').close()\nraise ImportError('planted')\n"
    )
    monkeypatch.chdir(caller)
    broker = Broker.current(service_paths)
    try:
        broker.start(timeout_s=10)
    finally:
        if broker.running():
            broker.stop(timeout_s=10)

    assert not marker.exists()


def test_concurrent_broker_start_has_one_owner(
    integration_provider: Path,
    service_paths: ServicePaths,
) -> None:
    del integration_provider
    broker = Broker.current(service_paths)
    barrier = threading.Barrier(3)
    results: queue.Queue[object] = queue.Queue()

    def start() -> None:
        barrier.wait()
        try:
            results.put(broker.start(timeout_s=10))
        except BaseException as exc:
            results.put(exc)

    threads = [threading.Thread(target=start) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=15)

        states = [results.get_nowait() for _ in threads]
        assert all(isinstance(state, BrokerState) for state in states)
        ownership = [
            state.started for state in states if isinstance(state, BrokerState)
        ]
        assert ownership.count(True) == 1
        assert ownership.count(False) == 1
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


def test_context_leaves_successor_broker_running(service_paths):
    broker = Broker.current(service_paths)
    try:
        with broker.started(timeout_s=10):
            replacement = Broker.current(service_paths)
            replacement.restart(timeout_s=10)
        assert replacement.running()
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


def test_service_context_leaves_replacement_running(
    integration_provider, service_paths
):
    broker = Broker.current(service_paths)
    with broker.started(timeout_s=10):
        service = broker.service("integration-heartbeat")
        with service.started():
            replacement = service.restart().services[0]
        assert service.running()
        assert broker.status(service.name).services[0].pid == replacement.pid


def test_disappearing_broker_does_not_mask_context_error(
    integration_provider, service_paths
):
    broker = Broker.current(service_paths)
    with pytest.raises(ValueError, match="caller"):
        with broker.service("integration-heartbeat").started():
            broker.stop(timeout_s=10)
            raise ValueError("caller")


def test_broker_rejects_oversized_ipc_request(
    integration_provider: Path,
    service_paths: ServicePaths,
) -> None:
    del integration_provider
    broker = Broker.current(service_paths)
    try:
        broker.start(timeout_s=10)
        info = ServerInfo.read(service_paths.server_file)
        with socket.create_connection((info.host, info.port), timeout=2) as connection:
            connection.sendall(b"x" * (MAX_MESSAGE_BYTES + 1) + b"\n")
            with connection.makefile("rb") as stream:
                response = json.loads(stream.readline())

        assert response["ok"] is False
        assert response["error"]["message"] == "IPC request is too large"
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


def test_broker_drops_client_that_trickles_its_request(
    service_paths: ServicePaths,
) -> None:
    broker = Broker.current(service_paths)
    try:
        broker.start(timeout_s=10)
        info = ServerInfo.read(service_paths.server_file)
        start = time.monotonic()
        received = b""
        with socket.create_connection((info.host, info.port), timeout=1) as client:
            # One byte a second never trips a per-read timeout. Sending stops
            # before the deadline so no byte races the reply, which Windows
            # would turn into a reset that drops it.
            while time.monotonic() - start < 10:
                try:
                    if time.monotonic() - start < 4:
                        client.sendall(b" ")
                    chunk = client.recv(65536)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                received += chunk

        assert time.monotonic() - start < 6.5
        assert b"timed out" in received
        assert broker.running()
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal lifecycle")
def test_broker_sigterm_stops_managed_processes(
    integration_provider: Path,
    service_paths: ServicePaths,
) -> None:
    broker = Broker.current(service_paths)
    service = broker.service("integration-heartbeat")
    try:
        service.start(timeout_s=10)
        status = service.wait(timeout_s=10).services[0]
        assert status.pid is not None
        _wait_until(lambda: _service_has_logged(service_paths))
        broker_pid = json.loads(service_paths.pid_file.read_text(encoding="utf-8"))[
            "pid"
        ]

        os.kill(broker_pid, signal.SIGTERM)

        _wait_until(lambda: not broker.running())
        _wait_until(lambda: not psutil.pid_exists(status.pid))
        _wait_until(lambda: service_paths.lock_available(service_paths.lock_file))
        assert StateStore(service_paths).managed_processes() == {}
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


@pytest.mark.skipif(os.name == "nt", reason="POSIX crash signal")
def test_new_broker_reaps_processes_after_broker_crash(
    integration_provider: Path,
    service_paths: ServicePaths,
) -> None:
    broker = Broker.current(service_paths)
    service = broker.service("integration-heartbeat")
    try:
        service.start(timeout_s=10)
        status = service.wait(timeout_s=10).services[0]
        assert status.pid is not None
        _wait_until(lambda: _service_has_logged(service_paths))
        broker_pid = json.loads(service_paths.pid_file.read_text(encoding="utf-8"))[
            "pid"
        ]

        os.kill(broker_pid, signal.SIGKILL)
        _wait_until(lambda: not broker.running())
        assert psutil.pid_exists(status.pid) is True

        broker.start(timeout_s=10)

        _wait_until(lambda: not psutil.pid_exists(status.pid))
        assert StateStore(service_paths).managed_processes() == {}
        assert any(
            event["type"] == "service.orphan_reaped"
            for event in broker.events()["events"]
        )
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


# Stands in for a Windows venv python.exe, which runs the real interpreter
# as a child process.
LAUNCHER = "import subprocess, sys; sys.exit(subprocess.call(sys.argv[1:]))"


@pytest.fixture
def through_launcher(monkeypatch, tmp_path) -> Callable[..., None]:
    launcher = tmp_path / "launcher.py"
    launcher.write_text(LAUNCHER, encoding="utf-8")
    interpreter = Broker._interpreter

    def use(*extra: str) -> None:
        def launch(self: Broker) -> tuple[list[str], dict[str, str]]:
            python, env = interpreter(self)
            return [sys.executable, str(launcher), *python, *extra], env

        monkeypatch.setattr(Broker, "_interpreter", launch)

    return use


def test_start_through_launcher_reports_started(
    service_paths: ServicePaths, through_launcher
) -> None:
    through_launcher()
    broker = Broker.current(service_paths)
    try:
        state = broker.start(timeout_s=10)

        owner = ServerInfo.read(service_paths.server_file)
        assert psutil.Process(owner.pid).ppid() != os.getpid()
        assert state.started is True
        assert state.instance_id == owner.instance_id
        # The instance ID proves IPC replies, so other users must not see it.
        cmdline = " ".join(psutil.Process(owner.pid).cmdline())
        assert owner.instance_id not in cmdline
    finally:
        if broker.running():
            broker.stop(timeout_s=10)


HANGING_BROKER = """
import json, os, sys, time
args = sys.argv
runtime_dir = args[args.index("--runtime-dir") + 1]
launch_id = args[args.index("--launch-id") + 1]
with open(os.path.join(runtime_dir, "broker.pid"), "w") as stream:
    json.dump({"pid": os.getpid(), "instance_id": "x", "launch_id": launch_id}, stream)
time.sleep(60)
"""


def test_start_timeout_stops_broker_behind_launcher(
    service_paths: ServicePaths, through_launcher
) -> None:
    through_launcher("-c", HANGING_BROKER)
    broker = Broker.current(service_paths)

    with pytest.raises(BrokerNotRunningError, match="Timed out"):
        broker.start(timeout_s=2)

    pid = json.loads(service_paths.pid_file.read_text(encoding="utf-8"))["pid"]
    try:
        _wait_until(lambda: not psutil.pid_exists(pid), timeout_s=5)
    finally:
        if psutil.pid_exists(pid):
            psutil.Process(pid).kill()
