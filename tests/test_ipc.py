"""Tests for IPC server metadata handling."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from conda_broker.exceptions import BrokerNotRunningError, IpcError
from conda_broker.ipc import MAX_MESSAGE_BYTES, IpcClient, ServerInfo

if TYPE_CHECKING:
    from collections.abc import Iterator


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


def _reply_once(
    service_paths, reply: dict, *, pid: int, instance_id: str = "mine"
) -> threading.Thread:
    """Listen where server.json points and answer one request with ``reply``."""
    listener = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        with listener:
            connection, _ = listener.accept()
            with connection, connection.makefile("rwb") as stream:
                stream.readline()
                stream.write(json.dumps(reply).encode("utf-8") + b"\n")

    thread = threading.Thread(target=answer, daemon=True)
    thread.start()
    ServerInfo(
        host="127.0.0.1",
        port=listener.getsockname()[1],
        token="secret",
        pid=pid,
        instance_id=instance_id,
    ).write(service_paths)
    return thread


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    yield process
    process.kill()
    process.wait()


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


@pytest.mark.parametrize(
    ("extra", "server_id", "owner"),
    [
        ({"instance_id": "other"}, "mine", "self"),
        ({"instance_id": ""}, "", "self"),
        ({"instance_id": None}, "mine", "self"),
        ({}, "mine", "dead"),
        ({}, "mine", "not-listening"),
    ],
    ids=["wrong-id", "empty-ids", "null-id", "no-id-dead-pid", "no-id-not-listening"],
)
def test_call_rejects_listener_on_stale_port(
    service_paths, sleeper, extra, server_id, owner
) -> None:
    pid = {"self": os.getpid(), "dead": _dead_pid(), "not-listening": sleeper.pid}
    reply = {"ok": True, "result": {}, **extra}
    thread = _reply_once(service_paths, reply, pid=pid[owner], instance_id=server_id)

    with pytest.raises(BrokerNotRunningError):
        IpcClient(service_paths.server_file).call("status")
    thread.join(timeout=5)


LEGACY_BROKER = """
import socket, time
with socket.create_server(("127.0.0.1", 0)) as listener:
    print(listener.getsockname()[1], flush=True)
    connection, _ = listener.accept()
    with connection, connection.makefile("rwb") as stream:
        stream.readline()
        stream.write(b'{"ok": true, "result": {"a": 1}}\\n')
    time.sleep(30)
"""


def test_call_accepts_old_broker_listening_on_its_port(service_paths) -> None:
    # 0.1.x brokers send no instance ID; the PID in server.json must be ours
    # and listen on the port.
    process = subprocess.Popen(
        [sys.executable, "-c", LEGACY_BROKER], stdout=subprocess.PIPE, text=True
    )
    try:
        assert process.stdout is not None
        port = int(process.stdout.readline())
        ServerInfo(
            host="127.0.0.1",
            port=port,
            token="secret",
            pid=process.pid,
            instance_id="old",
        ).write(service_paths)

        assert IpcClient(service_paths.server_file).call("status") == {"a": 1}
    finally:
        process.kill()
        process.wait()
