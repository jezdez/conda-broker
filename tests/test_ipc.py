"""Tests for IPC server metadata handling."""

from __future__ import annotations

import json
import os
import socket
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


def _reply_once(
    service_paths, reply: dict, *, instance_id: str = "mine"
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
        pid=os.getpid(),
        instance_id=instance_id,
    ).write(service_paths)
    return thread


@pytest.mark.parametrize(
    ("extra", "server_id"),
    [
        ({"instance_id": "other"}, "mine"),
        ({"instance_id": ""}, ""),
        ({"instance_id": None}, "mine"),
        ({}, "mine"),
    ],
    ids=["wrong-id", "empty-ids", "null-id", "no-id"],
)
def test_call_rejects_listener_on_stale_port(service_paths, extra, server_id) -> None:
    reply = {"ok": True, "result": {}, **extra}
    thread = _reply_once(service_paths, reply, instance_id=server_id)

    with pytest.raises(BrokerNotRunningError):
        IpcClient(service_paths.server_file).call("status")
    thread.join(timeout=5)
