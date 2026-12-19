"""Tests for broker dispatch behavior."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from conda_broker.broker import BrokerLease, BrokerServer, _RpcHandler, _RpcServer
from conda_broker.exceptions import (
    IpcAuthError,
    ServiceValidationError,
    UnknownServiceError,
)
from conda_broker.models import CondaService, EndpointSpec, HealthCheck, ProcessSpec
from conda_broker.registry import ServiceRegistry
from conda_broker.state import StateStore

if TYPE_CHECKING:
    from collections.abc import Iterator

    from conda_broker.paths import ServicePaths


def _sleeping_service() -> CondaService:
    return CondaService(
        name="api",
        summary="API",
        source="tests",
        process=ProcessSpec(
            argv=(
                sys.executable,
                "-c",
                "import time; print('ready', flush=True); time.sleep(30)",
            ),
            grace_period_s=1,
        ),
        health_check=HealthCheck(type="process", interval_s=0.01),
        endpoints=(
            EndpointSpec(
                protocol="http",
                host="127.0.0.1",
                port=8765,
                path="/health",
            ),
        ),
    )


def test_dispatch_rejects_bad_token(service_paths: ServicePaths) -> None:
    broker = BrokerServer(service_paths)

    with pytest.raises(IpcAuthError):
        broker.dispatch({"token": "bad", "method": "ping", "params": {}})


def test_dispatch_ping(service_paths: ServicePaths) -> None:
    broker = BrokerServer(service_paths)

    assert broker.dispatch({"token": broker.token, "method": "ping"}) == {
        "status": "ok"
    }


def test_dispatch_status_uses_broker_payload(service_paths: ServicePaths) -> None:
    broker = BrokerServer(service_paths)

    payload = broker.dispatch({"token": broker.token, "method": "status"})

    assert payload["broker"] == {"running": True}
    assert payload["services"] == []


def test_dispatch_endpoint_reports_static_endpoint(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    registry = ServiceRegistry([_sleeping_service()])
    monkeypatch.setattr(
        ServiceRegistry,
        "discover",
        classmethod(lambda cls: registry),
    )
    broker = BrokerServer(service_paths)

    payload = broker.dispatch(
        {
            "token": broker.token,
            "method": "endpoint",
            "params": {"service": "api", "endpoint": "default"},
        }
    )

    assert payload["endpoint"]["url"] == "http://127.0.0.1:8765/health"
    missing = broker.dispatch(
        {
            "token": broker.token,
            "method": "endpoint",
            "params": {"service": "api", "endpoint": "missing"},
        }
    )
    assert missing == {
        "service": "api",
        "endpoint": None,
        "endpoints": payload["endpoints"],
    }


def test_dispatch_wait_service_reports_ready(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    registry = ServiceRegistry([_sleeping_service()])
    monkeypatch.setattr(
        ServiceRegistry,
        "discover",
        classmethod(lambda cls: registry),
    )
    broker = BrokerServer(service_paths)

    try:
        broker.dispatch(
            {
                "token": broker.token,
                "method": "start_services",
                "params": {"services": ["api"]},
            }
        )
        broker.supervisor.start_monitor()
        payload = broker.dispatch(
            {
                "token": broker.token,
                "method": "wait_service",
                "params": {"service": "api", "timeout_s": 3},
            }
        )

        assert payload["services"][0]["ready"] is True
    finally:
        broker.supervisor.shutdown()


@pytest.mark.parametrize(
    "existing,shared", [(False, False), (True, False), (False, True)]
)
def test_context_releases_only_unused_dependencies(
    monkeypatch, service_paths, existing, shared
):
    from dataclasses import replace

    from conda_broker import Broker
    from conda_broker.ipc import IpcClient

    base = _sleeping_service()
    registry = ServiceRegistry(
        [
            base,
            replace(base, name="web", dependencies=(base.name,)),
            replace(base, name="other", dependencies=(base.name,)),
        ]
    )
    monkeypatch.setattr(ServiceRegistry, "discover", classmethod(lambda cls: registry))
    server = BrokerServer(service_paths)

    def call(self, method, params=None, **kwargs):
        return server.dispatch(
            {"token": server.token, "method": method, "params": params}
        )

    monkeypatch.setattr(IpcClient, "call", call)
    broker = Broker.current(service_paths)
    try:
        if existing:
            broker.start_services(base.name)
        with broker.service("web").started():
            assert server.supervisor.is_running(base.name)
            if shared:
                broker.start_services("other")
        assert not server.supervisor.is_running("web")
        assert server.supervisor.is_running(base.name) == (existing or shared)
    finally:
        server.supervisor.shutdown()


@pytest.mark.parametrize(
    "params",
    [{}, {"launches": ["api"]}, {"launches": {"api": 1}}, {"launches": {"../x": "t"}}],
)
def test_dispatch_rejects_malformed_dependency_launches(service_paths, params):
    broker = BrokerServer(service_paths)

    with pytest.raises(ServiceValidationError):
        broker.dispatch(
            {"token": broker.token, "method": "release_dependencies", "params": params}
        )


@pytest.mark.parametrize("method", ["stop_services", "restart_services"])
@pytest.mark.parametrize("params", [{}, {"services": []}])
def test_dispatch_never_treats_no_services_as_all(
    monkeypatch, service_paths, method, params
):
    registry = ServiceRegistry([_sleeping_service()])
    monkeypatch.setattr(ServiceRegistry, "discover", classmethod(lambda cls: registry))
    broker = BrokerServer(service_paths)

    try:
        broker.dispatch(
            {
                "token": broker.token,
                "method": "start_services",
                "params": {"services": ["api"]},
            }
        )
        with pytest.raises(ServiceValidationError, match="at least one service"):
            broker.dispatch({"token": broker.token, "method": method, "params": params})
        assert broker.supervisor.is_running("api")
    finally:
        broker.supervisor.shutdown()


def test_shutdown_reports_services_left_to_stop(monkeypatch, service_paths):
    registry = ServiceRegistry([_sleeping_service()])
    monkeypatch.setattr(ServiceRegistry, "discover", classmethod(lambda cls: registry))
    broker = BrokerServer(service_paths)

    try:
        broker.dispatch(
            {
                "token": broker.token,
                "method": "start_services",
                "params": {"services": ["api"]},
            }
        )
        payload = broker.dispatch({"token": broker.token, "method": "shutdown"})
    finally:
        broker.supervisor.shutdown()

    assert payload == {"stopping": True, "services": 1}


def test_dispatch_rejects_unknown_service_enable(service_paths: ServicePaths) -> None:
    broker = BrokerServer(service_paths)

    with pytest.raises(UnknownServiceError):
        broker.dispatch(
            {
                "token": broker.token,
                "method": "set_enabled",
                "params": {"services": ["missing"], "enabled": True},
            }
        )

    assert StateStore(service_paths).enabled_services() == set()


def test_unheld_stale_lock_is_recovered(service_paths: ServicePaths) -> None:
    service_paths.lock_file.write_text("stale\n", encoding="utf-8")
    lease = BrokerLease(service_paths, "current")

    try:
        lease.acquire()

        assert service_paths.lock_file.exists()
    finally:
        lease.release()

    assert service_paths.lock_file.exists()
    assert lease.instance_id in service_paths.lock_file.read_text(encoding="utf-8")


def test_held_lock_prevents_second_broker(service_paths: ServicePaths) -> None:
    lock = service_paths.lock(service_paths.lock_file, blocking=False).acquire()
    lease = BrokerLease(service_paths, "current")

    try:
        with pytest.raises(SystemExit):
            lease.acquire()
    finally:
        lock.release()
        lease.release()


def test_cleanup_does_not_remove_successor_metadata(
    service_paths: ServicePaths,
) -> None:
    old = BrokerLease(service_paths, "old")
    new = BrokerLease(service_paths, "new")
    old.acquire()
    assert old.lock is not None
    old.lock.release()
    old.lock = None

    new.acquire()
    service_paths.write_json(
        service_paths.pid_file,
        {"pid": os.getpid(), "instance_id": new.instance_id},
    )
    service_paths.write_json(
        service_paths.server_file,
        {"instance_id": new.instance_id},
    )

    try:
        old.release()

        assert service_paths.pid_file.exists()
        assert service_paths.server_file.exists()
    finally:
        new.release()


@pytest.fixture
def rpc_server(service_paths: ServicePaths) -> Iterator[tuple[BrokerServer, tuple]]:
    broker = BrokerServer(service_paths)
    server = _RpcServer(("127.0.0.1", 0), _RpcHandler)
    server.broker_ref = broker
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield broker, server.server_address
    finally:
        server.shutdown()
        server.server_close()


def _rpc(address: tuple, request: dict) -> dict:
    with socket.create_connection(address, timeout=5) as connection:
        connection.sendall(json.dumps(request).encode("utf-8") + b"\n")
        with connection.makefile("rb") as stream:
            return json.loads(stream.readline())


def test_rpc_names_instance_only_to_token_holders(rpc_server) -> None:
    broker, address = rpc_server

    reply = _rpc(address, {"token": broker.token, "method": "ping"})
    failed = _rpc(address, {"token": broker.token, "method": "nope"})
    rejected = _rpc(address, {"token": "wrong", "method": "ping"})

    assert reply == {
        "ok": True,
        "result": {"status": "ok"},
        "instance_id": broker.instance_id,
    }
    assert failed["ok"] is False
    assert failed["instance_id"] == broker.instance_id
    assert rejected["error"]["code"] == "unauthorized"
    assert "instance_id" not in rejected
