"""Tests for IPC server metadata handling."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading

import pytest

from conda_broker.exceptions import BrokerNotRunningError, IpcError
from conda_broker.ipc import MAX_MESSAGE_BYTES, IpcClient, ServerInfo


@pytest.mark.parametrize(
    "data",
    [
        "null",
        "[]",
        '{"host":"127.0.0.1","port":null}',
        '{"host":"127.0.0.1","port":1e999}',
    ],
)
def test_invalid_metadata_allows_optional_fallback(service_paths, data):
    from conda_broker import Broker

    service_paths.server_file.write_text(data, encoding="utf-8")
    check = Broker.current(service_paths).service("example").check()
    assert check.reason == "broker-unavailable"
    assert not service_paths.pid_file.exists()


def test_read_server_info_accepts_loopback_hosts(service_paths) -> None:
    server_file = service_paths.server_file
    ServerInfo(host="127.0.0.1", port=12345, token="secret", pid=1).write(service_paths)

    assert ServerInfo.read(server_file).host == "127.0.0.1"


@pytest.mark.parametrize("host", ["example.com", "192.0.2.1"])
def test_read_server_info_rejects_non_loopback_hosts(service_paths, host: str) -> None:
    server_file = service_paths.server_file
    ServerInfo(host=host, port=12345, token="secret", pid=1).write(service_paths)

    with pytest.raises(BrokerNotRunningError):
        ServerInfo.read(server_file)


@pytest.mark.parametrize("port", [0, 65536])
def test_read_server_info_rejects_invalid_ports(service_paths, port: int) -> None:
    server_file = service_paths.server_file
    ServerInfo(host="127.0.0.1", port=port, token="secret", pid=1).write(service_paths)

    with pytest.raises(BrokerNotRunningError):
        ServerInfo.read(server_file)


def test_release_dependencies_waits_for_each_stop(service_paths) -> None:
    import time

    listener = socket.create_server(("127.0.0.1", 0))

    def reply_after_a_stop() -> None:
        connection, _ = listener.accept()
        with connection, connection.makefile("rwb") as stream:
            stream.readline()
            time.sleep(0.5)
            stream.write(b'{"ok": true, "result": {}, "instance_id": "mine"}\n')

    thread = threading.Thread(target=reply_after_a_stop, daemon=True)
    thread.start()
    ServerInfo(
        host="127.0.0.1",
        port=listener.getsockname()[1],
        token="secret",
        pid=1,
        instance_id="mine",
        max_grace_period_s=0,
    ).write(service_paths)
    try:
        result = IpcClient(service_paths.server_file).call(
            "release_dependencies", {"launches": {"db": "first"}}, timeout=0.2
        )
    finally:
        listener.close()
        thread.join(timeout=5)

    assert result == {}


def test_call_rejects_oversized_request_before_connecting(service_paths) -> None:
    server_file = service_paths.server_file
    ServerInfo(host="127.0.0.1", port=1, token="secret", pid=1).write(service_paths)

    with pytest.raises(IpcError, match="request is too large"):
        IpcClient(server_file).call(
            "emit_event",
            {"payload": "x" * MAX_MESSAGE_BYTES},
        )


def _reply_once(service_paths, reply: bytes, *, pid: int) -> threading.Thread:
    """Listen where server.json points and answer one request with ``reply``."""
    listener = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        with listener:
            connection, _ = listener.accept()
            with connection, connection.makefile("rwb") as stream:
                stream.readline()
                stream.write(reply)

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    ServerInfo(
        host="127.0.0.1",
        port=listener.getsockname()[1],
        token="secret",
        pid=pid,
        instance_id="mine",
    ).write(service_paths)
    return thread


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


@pytest.mark.parametrize(
    ("reply", "pid"),
    [
        (b'{"ok": true, "result": {}, "instance_id": "other"}\n', os.getpid()),
        (b'{"ok": true, "result": {}}\n', None),
    ],
    ids=["wrong-instance", "no-instance-dead-pid"],
)
def test_call_rejects_listener_on_stale_port(service_paths, reply, pid) -> None:
    thread = _reply_once(service_paths, reply, pid=pid or _dead_pid())

    with pytest.raises(BrokerNotRunningError):
        IpcClient(service_paths.server_file).call("status")
    thread.join(timeout=5)


def test_call_accepts_old_broker_run_by_this_user(service_paths) -> None:
    # 0.1.x brokers send no instance ID; the live PID in server.json vouches.
    thread = _reply_once(
        service_paths, b'{"ok": true, "result": {"a": 1}}\n', pid=os.getpid()
    )

    assert IpcClient(service_paths.server_file).call("status") == {"a": 1}
    thread.join(timeout=5)
