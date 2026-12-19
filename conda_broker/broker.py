"""Broker entry point and JSON-RPC method dispatch."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import socketserver
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from .exceptions import (
    CondaBrokerError,
    IpcAuthError,
    ServiceValidationError,
)
from .ipc import HOST, MAX_MESSAGE_BYTES, ServerInfo
from .models import ServiceName
from .paths import ServicePaths
from .registry import ServiceRegistry
from .state import StateStore
from .supervisor import ServiceSupervisor

if TYPE_CHECKING:
    from typing import Any

    from .files import FileLock


class _RpcServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    broker_ref: BrokerServer


class _RpcHandler(socketserver.StreamRequestHandler):
    def read_request(self) -> bytes:
        """Read one request line, all of it within five seconds.

        A per-read timeout would let a client that sends a byte every few
        seconds hold a handler thread forever.
        """
        deadline = time.monotonic() + 5.0
        data = bytearray()
        try:
            while b"\n" not in data and len(data) <= MAX_MESSAGE_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("IPC request timed out")
                self.connection.settimeout(remaining)
                chunk = self.connection.recv(65536)
                if not chunk:
                    break
                data += chunk
        finally:
            self.connection.settimeout(5.0)
        line = bytes(data).partition(b"\n")[0]
        if len(line) > MAX_MESSAGE_BYTES:
            raise ValueError("IPC request is too large")
        return line

    def handle(self) -> None:
        broker = cast("_RpcServer", self.server).broker_ref
        # Clients check this ID to tell their broker from another process that
        # took over a dead broker's port. Only token holders learn it.
        proof: dict[str, str] = {}
        try:
            request = json.loads(self.read_request().decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("IPC request must be a JSON object")
            BrokerRequest.authenticate(request, broker.token)
            proof = {"instance_id": broker.instance_id}
            response = {"ok": True, "result": broker.dispatch(request), **proof}
        except Exception as exc:
            response = {
                "ok": False,
                "error": {
                    "code": (
                        exc.code if isinstance(exc, CondaBrokerError) else "error"
                    ),
                    "message": str(exc),
                },
                **proof,
            }
        payload = json.dumps(response).encode("utf-8") + b"\n"
        if len(payload) > MAX_MESSAGE_BYTES:
            payload = (
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "error",
                            "message": "IPC response is too large",
                        },
                        **proof,
                    }
                ).encode("utf-8")
                + b"\n"
            )
        self.wfile.write(payload)


@dataclass(frozen=True)
class BrokerRequest:
    """One authenticated and normalized broker RPC request."""

    method: str
    params: dict[str, Any]

    @classmethod
    def authenticate(
        cls,
        payload: dict[str, Any],
        token: str,
    ) -> BrokerRequest:
        supplied_token = payload.get("token")
        if not isinstance(supplied_token, str) or not secrets.compare_digest(
            supplied_token, token
        ):
            raise IpcAuthError("Invalid broker token")
        params = payload.get("params") or {}
        return cls(
            method=str(payload.get("method", "")),
            params=params if isinstance(params, dict) else {},
        )

    def service_names(self) -> list[str]:
        value = self.params.get("services")
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [str(item) for item in value]
        return []


@dataclass
class BrokerLease:
    """Single-instance lock and ownership-tagged broker metadata."""

    paths: ServicePaths
    instance_id: str
    lock: FileLock | None = field(default=None, init=False)

    def acquire(self) -> BrokerLease:
        lock = self.paths.lock(self.paths.lock_file, blocking=False)
        try:
            lock.acquire()
        except BlockingIOError:
            raise SystemExit("conda-broker broker is already running") from None
        try:
            stream = lock.stream
            stream.seek(0)
            stream.truncate()
            json.dump(
                {
                    "pid": os.getpid(),
                    "instance_id": self.instance_id,
                    "runtime_dir": str(self.paths.runtime_dir),
                },
                stream,
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            lock.release()
            raise
        self.lock = lock
        return self

    def release(self) -> None:
        for path in (self.paths.server_file, self.paths.pid_file):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("instance_id") == self.instance_id:
                    path.unlink()
            except (AttributeError, FileNotFoundError, json.JSONDecodeError, OSError):
                continue
        if self.lock is not None:
            self.lock.release()
            self.lock = None

    def __enter__(self) -> BrokerLease:
        return self.acquire()

    def __exit__(self, *exc_info: object) -> None:
        self.release()


class BrokerServer:
    """Owns the service registry, supervisor, and JSON-RPC server."""

    def __init__(self, paths: ServicePaths, *, launch_id: str = "") -> None:
        self.paths = paths
        self.registry = ServiceRegistry.discover()
        self.state = StateStore(paths)
        for error in self.registry.provider_errors:
            self.state.emit("provider.failed", data=error)
        self.state.seed_enabled_defaults(self.registry.enabled_defaults())
        # The instance ID proves replies come from this broker, so it stays in
        # private files. The launch ID only tells a client that it started us.
        self.instance_id = uuid.uuid4().hex
        self.launch_id = launch_id
        self.supervisor = ServiceSupervisor(
            self.registry,
            self.state,
            paths,
            instance_id=self.instance_id,
        )
        self.token = secrets.token_urlsafe(32)
        self.server: _RpcServer | None = None
        self.lease = BrokerLease(paths, self.instance_id)
        self._stopping = threading.Event()

    def run(self) -> int:
        self.paths.ensure()
        started = False
        signal_handlers: dict[int, Any] = {}
        with self.lease:
            try:
                self.paths.write_json(
                    self.paths.pid_file,
                    {
                        "pid": os.getpid(),
                        "instance_id": self.instance_id,
                        "launch_id": self.launch_id,
                    },
                )
                self.supervisor.reconcile_stale_processes()
                with _RpcServer((HOST, 0), _RpcHandler) as server:
                    self.server = server
                    server.broker_ref = self
                    for signum in (signal.SIGINT, signal.SIGTERM):
                        try:
                            signal_handlers[signum] = signal.getsignal(signum)
                            signal.signal(signum, self.stop)
                        except (OSError, ValueError):
                            continue
                    port = int(server.server_address[1])
                    ServerInfo(
                        host=HOST,
                        port=port,
                        token=self.token,
                        pid=os.getpid(),
                        instance_id=self.instance_id,
                        launch_id=self.launch_id,
                        max_grace_period_s=max(
                            (
                                s.process.grace_period_s
                                for s in self.registry.all()
                                if s.process
                            ),
                            default=5.0,
                        ),
                    ).write(self.paths)
                    self.state.emit(
                        "broker.started",
                        data={
                            "pid": os.getpid(),
                            "port": port,
                            "instance_id": self.instance_id,
                        },
                    )
                    started = True
                    self.supervisor.start_monitor()
                    self.supervisor.start_enabled_services()
                    server.serve_forever(poll_interval=0.5)
            finally:
                for signum, handler in signal_handlers.items():
                    try:
                        signal.signal(signum, handler)
                    except (OSError, ValueError):
                        continue
                self.supervisor.shutdown()
                if started:
                    self.state.emit(
                        "broker.stopped",
                        data={
                            "pid": os.getpid(),
                            "instance_id": self.instance_id,
                        },
                    )
        return 0

    def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        rpc = BrokerRequest.authenticate(request, self.token)
        method = rpc.method
        params = rpc.params

        if method == "ping":
            return {"status": "ok"}
        if method == "status":
            return self.supervisor.status(params.get("service"))
        if method == "service_token":
            managed = self.supervisor.process(str(params.get("service", "")))
            if managed and managed.running and not managed.stop_reason:
                return {"token": managed.service_token}
            return {"token": None}
        if method == "wait_service":
            service = str(params.get("service", ""))
            timeout_s = float(params.get("timeout_s", 30.0))
            status = self.supervisor.wait_until_ready(service, timeout_s=timeout_s)
            return {"services": [status.to_dict()]}
        if method == "endpoint":
            service = str(params.get("service", ""))
            endpoint = str(params.get("endpoint", "default"))
            status = self.supervisor.status_many([service])[0]
            selected = status.endpoint(endpoint)
            return {
                "service": service,
                "endpoint": selected.to_dict() if selected else None,
                "endpoints": status.endpoints,
            }
        if method == "list_services":
            return {
                "services": [service.to_dict() for service in self.registry.all()],
                "enabled": sorted(self.state.enabled_services()),
                "provider_errors": list(self.registry.provider_errors),
            }
        if method == "start_services":
            names = rpc.service_names()
            if not names:
                raise ServiceValidationError("Choose at least one service to start")
            statuses, started, dependencies = (
                self.supervisor.start_services_with_ownership(names)
            )
            return {
                "services": [status.to_dict() for status in statuses],
                "started": started,
                "started_dependencies": dependencies,
            }
        if method == "release_dependencies":
            launches = params.get("launches")
            if not isinstance(launches, dict) or not all(
                isinstance(name, str) and isinstance(started_at, str)
                for name, started_at in launches.items()
            ):
                raise ServiceValidationError(
                    "Dependency launches must map service names to start times"
                )
            for name in launches:
                ServiceName(name)
            self.supervisor.release_dependencies(launches)
            return {}
        if method == "stop_services":
            names = rpc.service_names()
            if not names:
                raise ServiceValidationError("Choose at least one service to stop")
            statuses = self.supervisor.stop_services(
                names, started_at=params.get("started_at")
            )
            return {"services": [status.to_dict() for status in statuses]}
        if method == "restart_services":
            names = rpc.service_names()
            if not names:
                raise ServiceValidationError("Choose at least one service to restart")
            statuses = self.supervisor.restart_services(names)
            return {"services": [status.to_dict() for status in statuses]}
        if method == "set_enabled":
            services = rpc.service_names() or []
            for service in services:
                self.registry.get(service)
            enabled = bool(params.get("enabled"))
            self.state.set_enabled(services, enabled)
            for service in services:
                self.state.emit(
                    "service.enabled" if enabled else "service.disabled",
                    service=service,
                )
            return {"enabled": sorted(self.state.enabled_services())}
        if method == "events":
            return {"events": self.state.read_events(limit=params.get("limit"))}
        if method == "emit_event":
            event = self.state.emit(
                str(params.get("type", "plugin.event")),
                service=params.get("service"),
                message=str(params.get("message", "")),
                data=params.get("data") if isinstance(params.get("data"), dict) else {},
            )
            return {"event": event.to_dict()}
        if method == "shutdown":
            # 0.2.0 clients guard shutdown with the instance ID.
            if params.get("instance_id") not in (None, self.instance_id) or params.get(
                "launch_id"
            ) not in (None, self.launch_id):
                return {"stopping": False}
            # Clients wait longer for each service the shutdown still stops.
            running = sum(status.running for status in self.supervisor.status_many())
            self.stop()
            return {"stopping": True, "services": running}
        raise ValueError(f"Unknown broker method: {method}")

    def stop(self, *_signal_args: object) -> None:
        if not self._stopping.is_set() and self.server is not None:
            self._stopping.set()
            threading.Thread(target=self.server.shutdown, daemon=True).start()


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the conda-broker broker.")
    parser.add_argument("--runtime-dir", type=Path, default=None)
    parser.add_argument("--log-dir", type=Path, default=None)
    parsed = parser.parse_args(args)
    paths = ServicePaths.resolve(parsed.runtime_dir, parsed.log_dir)
    # Services must not inherit the launch ID.
    launch_id = os.environ.pop("CONDA_BROKER_LAUNCH_ID", "")
    return BrokerServer(paths, launch_id=launch_id).run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
