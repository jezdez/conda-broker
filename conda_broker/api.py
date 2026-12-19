"""Broker object API for conda-broker users and provider plugins."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING

from .exceptions import (
    BrokerNotRunningError,
    IpcError,
    ServiceNotReadyError,
    ServiceValidationError,
    UnknownServiceError,
)
from .ipc import IpcClient
from .models import EndpointSpec, ServiceEvent, ServiceName, ServiceStatus
from .paths import ServicePaths
from .registry import ServiceRegistry
from .state import StateStore

if TYPE_CHECKING:
    from typing import Any

    from .models import EndpointStatus


@dataclass(frozen=True)
class BrokerState:
    """Reachability state for the local broker process."""

    running: bool
    started: bool | None = None
    instance_id: str | None = field(default=None, repr=False, compare=False)
    launch_id: str | None = field(default=None, repr=False, compare=False)
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BrokerState:
        return cls(
            running=bool(data.get("running", False)),
            started=(
                bool(data["started"])
                if "started" in data and data["started"] is not None
                else None
            ),
            raw=dict(data),
        )

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.raw)
        data["running"] = self.running
        if self.started is not None or "started" in data:
            data["started"] = self.started
        return data


@dataclass(frozen=True)
class StatusSnapshot:
    """Broker and service status returned by API queries."""

    broker: BrokerState | None = None
    services: tuple[ServiceStatus, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatusSnapshot:
        broker_data = data.get("broker")
        services = data.get("services")
        return cls(
            broker=(
                BrokerState.from_dict(broker_data)
                if isinstance(broker_data, dict)
                else None
            ),
            services=tuple(
                ServiceStatus.from_dict(service)
                for service in (services if isinstance(services, list) else [])
                if isinstance(service, dict)
            ),
            raw=dict(data),
        )

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.raw)
        if self.broker is not None:
            data["broker"] = self.broker.to_dict()
        data["services"] = [service.to_dict() for service in self.services]
        return data


@dataclass(frozen=True)
class ServiceCheck:
    """Compact status report for plugin CLIs and optional integrations."""

    name: str
    available: bool
    running: bool = False
    ready: bool = False
    enabled: bool = False
    state: str = "unknown"
    health: str = "unknown"
    endpoint: EndpointStatus | None = None
    reason: str | None = None
    status: ServiceStatus | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "available": self.available,
            "running": self.running,
            "ready": self.ready,
            "enabled": self.enabled,
            "state": self.state,
            "health": self.health,
            "endpoint": self.endpoint.to_dict() if self.endpoint else None,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Broker:
    """Client for the current user's conda-broker process."""

    paths: ServicePaths = field(default_factory=ServicePaths.resolve)
    prefix: Path | None = field(default=None, kw_only=True)
    ipc: IpcClient = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.prefix is not None:
            prefix = Path(self.prefix).expanduser().resolve()
            key = hashlib.sha256(os.fsencode(os.path.normcase(prefix))).hexdigest()[:20]
            object.__setattr__(self, "prefix", prefix)
            # A prefix broker's services inherit the already keyed directories.
            if self.paths.runtime_dir.name != key:
                # Create the shared parent private before nesting a prefix in it.
                # Writes report errors later; queries must not fail here.
                with suppress(OSError):
                    self.paths.ensure()
                object.__setattr__(
                    self,
                    "paths",
                    ServicePaths(
                        self.paths.runtime_dir / key, self.paths.log_dir / key
                    ),
                )
        object.__setattr__(self, "ipc", IpcClient(self.paths.server_file))

    @staticmethod
    def validate_timeout(timeout_s: float) -> None:
        if not isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Timeout must be a positive finite number")

    @staticmethod
    def service_names(
        services: str | list[str] | tuple[str, ...],
    ) -> list[str]:
        names = (
            [services]
            if isinstance(services, str)
            else [str(name) for name in services]
        )
        for name in names:
            ServiceName(name)
        return list(dict.fromkeys(names))

    @classmethod
    def current(
        cls, paths: ServicePaths | None = None, *, prefix: str | Path | None = None
    ) -> Broker:
        """Select a broker by installation, or use the shared per-user default."""
        return cls(
            paths or ServicePaths.resolve(),
            prefix=Path(prefix) if prefix is not None else None,
        )

    def _interpreter(self) -> tuple[list[str], dict[str, str]]:
        env = {
            **os.environ,
            "CONDA_BROKER_RUNTIME_DIR": str(self.paths.runtime_dir),
            "CONDA_BROKER_LOG_DIR": str(self.paths.log_dir),
        }
        if self.prefix is None:
            return [sys.executable], env

        python = self.prefix / ("python.exe" if os.name == "nt" else "bin/python")
        if os.name == "nt" and not python.is_file():
            python = self.prefix / "Scripts/python.exe"
        if not python.is_file():
            raise ServiceValidationError(f"No Python interpreter in {self.prefix}")
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
        env["CONDA_PREFIX"] = str(self.prefix)
        env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
        return [str(python), "-I"], env

    def running(self) -> bool:
        """Return whether the broker is reachable without starting it."""
        return self.ipc.ping()

    def start(self, *, timeout_s: float = 5.0) -> BrokerState:
        """Start the broker if needed and wait until it accepts IPC."""
        self.validate_timeout(timeout_s)
        self.paths.ensure()
        if self.running():
            return BrokerState(running=True, started=False)

        deadline = time.monotonic() + timeout_s
        startup_lock = self.paths.lock(
            self.paths.startup_lock_file,
            blocking=False,
        )
        while True:
            try:
                startup_lock.acquire()
                break
            except BlockingIOError:
                if self.running():
                    return BrokerState(running=True, started=False)
                if time.monotonic() >= deadline:
                    raise BrokerNotRunningError(
                        "Timed out waiting for conda-broker broker"
                    ) from None
                time.sleep(0.1)

        # Ownership follows this nonce, not the PID: a launcher such as a
        # Windows venv's python.exe runs the broker as its child. It is not
        # secret, and it goes in the environment because 0.1.x brokers exit
        # on unknown command-line flags.
        launch_id = uuid.uuid4().hex
        process = None
        try:
            if self.running():
                return BrokerState(running=True, started=False)
            while not self.paths.lock_available(self.paths.lock_file):
                if self.running():
                    return BrokerState(running=True, started=False)
                if time.monotonic() >= deadline:
                    raise BrokerNotRunningError(
                        "Timed out waiting for conda-broker broker"
                    )
                time.sleep(0.1)

            python, env = self._interpreter()
            env.pop("CONDA_BROKER_SERVICE_TOKEN", None)
            env["CONDA_BROKER_LAUNCH_ID"] = launch_id
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(
                    subprocess,
                    "CREATE_NEW_PROCESS_GROUP",
                    0,
                ) | getattr(subprocess, "DETACHED_PROCESS", 0)
            with self.paths.broker_log_file.open("a", encoding="utf-8") as log:
                self.paths.secure(self.paths.broker_log_file)
                process = subprocess.Popen(
                    [
                        *python,
                        "-m",
                        "conda_broker.broker",
                        "--runtime-dir",
                        str(self.paths.runtime_dir),
                        "--log-dir",
                        str(self.paths.log_dir),
                    ],
                    env=env,
                    # `-m` puts the working directory on sys.path; use a private one.
                    cwd=self.paths.runtime_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=(os.name != "nt"),
                    creationflags=creationflags,
                )

            while time.monotonic() < deadline:
                exited = process.poll() is not None
                if self.running():
                    try:
                        owner = self.ipc.server_info()
                    except BrokerNotRunningError:
                        continue
                    return BrokerState(
                        running=True,
                        # A 0.1.x broker records no launch ID.
                        started=(
                            owner.launch_id == launch_id
                            if owner.launch_id
                            else owner.pid == process.pid
                        ),
                        instance_id=owner.instance_id,
                        launch_id=launch_id,
                    )
                if exited:
                    raise BrokerNotRunningError(
                        "Broker exited before startup completed"
                    )
                time.sleep(0.1)
            raise BrokerNotRunningError("Timed out waiting for conda-broker broker")
        except BaseException:
            if process is not None:
                self._stop_launch(process, launch_id)
            raise
        finally:
            startup_lock.release()

    def _stop_launch(self, process: subprocess.Popen[bytes], launch_id: str) -> None:
        """Stop a broker that failed to start, and any launcher in front of it."""
        import psutil

        try:
            owner = json.loads(self.paths.pid_file.read_text(encoding="utf-8"))
            if owner["launch_id"] == launch_id and owner["pid"] != process.pid:
                broker = psutil.Process(int(owner["pid"]))
                # The PID may belong to another process once the broker died.
                if broker.ppid() == process.pid:
                    broker.terminate()
        except (OSError, LookupError, TypeError, ValueError, psutil.Error):
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def started(
        self,
        *,
        timeout_s: float = 5.0,
        stop_timeout_s: float = 5.0,
    ) -> BrokerContext:
        """Return a context manager that keeps the broker running.

        The context manager stops the broker on exit only when it started the
        broker on entry.
        """
        return BrokerContext(
            self,
            timeout_s=timeout_s,
            stop_timeout_s=stop_timeout_s,
        )

    def stop(
        self, *, timeout_s: float = 5.0, launch_id: str | None = None
    ) -> dict[str, Any]:
        """Stop the broker process and wait for lifecycle ownership to release."""
        self.validate_timeout(timeout_s)
        info = self.ipc.server_info()
        # The launch ID guards the call; the secret instance ID never leaves
        # this process, even if the port changed hands since the last ping.
        result = self.ipc.call("shutdown", {"launch_id": launch_id})
        # The broker exits after it has stopped each running service in turn.
        count = result.pop("services", 0)
        if not result.get("stopping"):
            return result
        deadline = time.monotonic() + timeout_s + info.stop_allowance(int(count))
        while time.monotonic() < deadline:
            if not self.running() and self.paths.lock_available(self.paths.lock_file):
                return result
            time.sleep(0.1)
        raise BrokerNotRunningError("Timed out waiting for conda-broker broker to stop")

    def restart(self, *, timeout_s: float = 5.0) -> BrokerState:
        """Restart the broker process."""
        if self.running():
            self.stop(timeout_s=timeout_s)
        return self.start(timeout_s=timeout_s)

    def status(self, service: str | None = None) -> StatusSnapshot:
        """Return broker and service status without starting the broker."""
        try:
            payload = self.ipc.call(
                "status",
                {"service": service} if service else {},
            )
        except BrokerNotRunningError:
            catalog = self.list_services()
            services = []
            for definition in catalog["services"]:
                name = definition["name"]
                if service is not None and name != service:
                    continue
                services.append(
                    {
                        **definition,
                        "enabled": name in catalog["enabled"],
                        "state": "stopped",
                        "running": False,
                        "pid": None,
                        "health": "unknown",
                        "ready": False,
                        "endpoints": {
                            spec["name"]: EndpointSpec(**spec).resolve().to_dict()
                            for spec in definition["endpoints"]
                        },
                    }
                )
            if service is not None and not services:
                raise UnknownServiceError(f"Unknown service: {service}") from None
            payload = {"broker": {"running": False}, "services": services}
        return StatusSnapshot.from_dict(payload)

    def service(self, name: str) -> Service:
        """Return a lightweight handle for one service name."""
        ServiceName(name)
        return Service(self, name)

    def list_services(self) -> dict[str, Any]:
        """List discovered service definitions."""
        try:
            return self.ipc.call("list_services")
        except BrokerNotRunningError:
            if self.prefix is not None:
                python, env = self._interpreter()
                try:
                    result = subprocess.run(
                        [*python, "-m", "conda_broker", "list", "--json"],
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except subprocess.TimeoutExpired:
                    raise ServiceValidationError(
                        f"Timed out listing services in {self.prefix}"
                    ) from None
                if result.returncode:
                    raise ServiceValidationError(
                        f"Cannot list services in {self.prefix}. "
                        "Is conda-broker installed?"
                    )
                try:
                    return json.loads(result.stdout)
                except json.JSONDecodeError as exc:
                    raise ServiceValidationError(
                        "Invalid service list from selected Python"
                    ) from exc
            registry = ServiceRegistry.discover()
            return {
                "services": [service.to_dict() for service in registry.all()],
                "enabled": sorted(StateStore(self.paths).enabled_services()),
                "provider_errors": list(registry.provider_errors),
            }

    def _require_known(self, names: list[str]) -> None:
        available = {row["name"] for row in self.list_services()["services"]}
        for service in names:
            if service not in available:
                raise UnknownServiceError(f"Unknown service: {service}")

    def start_services(
        self,
        services: str | list[str] | tuple[str, ...],
        *,
        timeout_s: float = 5.0,
    ) -> StatusSnapshot:
        """Start selected services, starting the broker first if needed."""
        names = self.service_names(services)
        if not names:
            raise ServiceValidationError("Choose at least one service to start")
        if not self.running():
            # Reject a typo before launching a broker for it.
            self._require_known(names)
        broker = self.start(timeout_s=timeout_s).to_dict()
        result = self.ipc.call(
            "start_services",
            {"services": names},
        )
        return StatusSnapshot.from_dict({"broker": broker, **result})

    def stop_services(
        self,
        services: str | list[str] | tuple[str, ...],
        *,
        started_at: str | None = None,
    ) -> StatusSnapshot:
        """Stop selected services without stopping the broker."""
        names = self.service_names(services)
        if not names:
            raise ServiceValidationError("Choose at least one service to stop")
        result = self.ipc.call(
            "stop_services",
            {"services": names, "started_at": started_at},
        )
        return StatusSnapshot.from_dict(result)

    def restart_services(
        self,
        services: str | list[str] | tuple[str, ...],
        *,
        timeout_s: float = 5.0,
    ) -> StatusSnapshot:
        """Restart selected services, starting the broker first if needed."""
        names = self.service_names(services)
        if not names:
            raise ServiceValidationError("Choose at least one service to restart")
        if not self.running():
            self._require_known(names)
        self.start(timeout_s=timeout_s)
        result = self.ipc.call(
            "restart_services",
            {"services": names},
            timeout=timeout_s,
        )
        return StatusSnapshot.from_dict(result)

    def wait(
        self,
        service: str,
        *,
        timeout_s: float = 30.0,
        start_service: bool = False,
    ) -> StatusSnapshot:
        """Wait for one service to become ready.

        The broker is only started when ``start_service`` is true.
        """
        self.validate_timeout(timeout_s)
        if start_service:
            self.start_services(service, timeout_s=timeout_s)
        result = self.ipc.call(
            "wait_service",
            {"service": service, "timeout_s": timeout_s},
            timeout=timeout_s + 1.0,
        )
        return StatusSnapshot.from_dict(result)

    def set_enabled(
        self,
        services: str | list[str] | tuple[str, ...],
        enabled: bool,
    ) -> dict[str, Any]:
        """Enable or disable services for broker startup."""
        names = self.service_names(services)
        if self.running():
            try:
                return self.ipc.call(
                    "set_enabled",
                    {"services": names, "enabled": enabled},
                )
            except BrokerNotRunningError:
                pass
        self._require_known(names)
        state = StateStore(self.paths)
        state.set_enabled(names, enabled)
        for service in names:
            state.emit(
                "service.enabled" if enabled else "service.disabled",
                service=service,
            )
        return {"enabled": sorted(state.enabled_services())}

    def events(self, *, limit: int | None = None) -> dict[str, Any]:
        """Read broker and service events without starting the broker."""
        return {"events": StateStore(self.paths).read_events(limit=limit)}

    def emit_event(
        self,
        event_type: str,
        *,
        service: str | None = None,
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> ServiceEvent:
        """Record a provider event without forcing broker startup."""
        if self.running():
            try:
                event = self.ipc.call(
                    "emit_event",
                    {
                        "type": event_type,
                        "service": service,
                        "message": message,
                        "data": data or {},
                    },
                )["event"]
                if isinstance(event, dict):
                    return ServiceEvent.from_dict(event)
            except (BrokerNotRunningError, IpcError):
                pass
        return StateStore(self.paths).emit(
            event_type,
            service=service,
            message=message,
            data=data,
        )


@dataclass(frozen=True)
class Service:
    """Handle for one broker-managed service."""

    broker: Broker
    name: str

    def status(self) -> ServiceStatus | None:
        """Return service status, or ``None`` when unavailable.

        This query never starts the broker and is safe for opportunistic plugin
        fast paths.
        """
        if not self.broker.running():
            return None
        try:
            snapshot = self.broker.status(self.name)
        except (BrokerNotRunningError, IpcError, UnknownServiceError):
            return None
        return snapshot.services[0] if snapshot.services else None

    def check(self, endpoint: str = "default") -> ServiceCheck:
        """Return a compact service report without starting the broker.

        This is intended for plugin ``status`` or ``doctor`` commands that want
        stable JSON and human output without reimplementing broker-state logic.
        """
        if not self.broker.running():
            return ServiceCheck(
                name=self.name,
                available=False,
                reason="broker-unavailable",
            )
        try:
            snapshot = self.broker.status(self.name)
        except UnknownServiceError:
            return ServiceCheck(
                name=self.name,
                available=False,
                reason="unknown-service",
            )
        except (BrokerNotRunningError, IpcError):
            return ServiceCheck(
                name=self.name,
                available=False,
                reason="broker-unavailable",
            )
        if not snapshot.services:
            return ServiceCheck(
                name=self.name,
                available=False,
                reason="unknown-service",
            )

        status = snapshot.services[0]
        reason = None if status.ready else status.state
        return ServiceCheck(
            name=self.name,
            available=True,
            running=status.running,
            ready=status.ready,
            enabled=status.enabled,
            state=status.state,
            health=status.health,
            endpoint=status.endpoint(endpoint),
            reason=reason,
            status=status,
        )

    def running(self) -> bool:
        """Return whether the service process is running."""
        status = self.status()
        return bool(status and status.running)

    def ready(self) -> bool:
        """Return whether the service is ready for use."""
        status = self.status()
        return bool(status and status.ready)

    def token(self) -> str | None:
        """Get this launch's private credential without starting the service."""
        try:
            result = self.broker.ipc.call("service_token", {"service": self.name})
        except BrokerNotRunningError:
            return None
        token = result.get("token")
        return token if isinstance(token, str) else None

    def endpoint(
        self,
        name: str = "default",
        *,
        ready: bool = False,
    ) -> EndpointStatus | None:
        """Return a resolved endpoint.

        When ``ready`` is true, this returns ``None`` unless the service is
        already ready and the selected endpoint has a resolved URL.
        """
        status = self.status()
        if status is None or (ready and not status.ready):
            return None
        endpoint = status.endpoint(name)
        if ready and (endpoint is None or endpoint.url is None):
            return None
        return endpoint

    def start(self, *, timeout_s: float = 5.0) -> StatusSnapshot:
        """Start this service, starting the broker first if needed."""
        return self.broker.start_services(self.name, timeout_s=timeout_s)

    def started(
        self,
        *,
        timeout_s: float = 5.0,
        wait: bool = False,
        wait_timeout_s: float = 30.0,
        stop_timeout_s: float = 5.0,
    ) -> ServiceContext:
        """Return a context manager that keeps this service running.

        The context manager stops the service on exit only when it started the
        service on entry. If starting the service also started the broker, the
        broker is stopped on exit as well.
        """
        return ServiceContext(
            self,
            timeout_s=timeout_s,
            wait=wait,
            wait_timeout_s=wait_timeout_s,
            stop_timeout_s=stop_timeout_s,
        )

    def stop(self, *, started_at: str | None = None) -> StatusSnapshot:
        """Stop this service, optionally only for a particular launch."""
        return self.broker.stop_services(self.name, started_at=started_at)

    def restart(self, *, timeout_s: float = 5.0) -> StatusSnapshot:
        """Restart this service, starting the broker first if needed."""
        return self.broker.restart_services(self.name, timeout_s=timeout_s)

    def wait(
        self,
        *,
        timeout_s: float = 30.0,
        start: bool = False,
    ) -> StatusSnapshot:
        """Wait for this service to become ready."""
        return self.broker.wait(
            self.name,
            timeout_s=timeout_s,
            start_service=start,
        )

    def enable(self) -> dict[str, Any]:
        """Enable this service for broker startup."""
        return self.broker.set_enabled(self.name, True)

    def disable(self) -> dict[str, Any]:
        """Disable this service for broker startup."""
        return self.broker.set_enabled(self.name, False)

    def emit_event(
        self,
        event_type: str,
        *,
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> ServiceEvent:
        """Record an event for this service without forcing broker startup."""
        return self.broker.emit_event(
            event_type,
            service=self.name,
            message=message,
            data=data,
        )


@dataclass
class BrokerContext:
    """Context manager returned by ``Broker.started()``."""

    broker: Broker
    timeout_s: float = 5.0
    stop_timeout_s: float = 5.0
    _launch_id: str | None = field(default=None, init=False)

    def __enter__(self) -> Broker:
        self.broker.validate_timeout(self.timeout_s)
        self.broker.validate_timeout(self.stop_timeout_s)
        state = self.broker.start(timeout_s=self.timeout_s)
        self._launch_id = state.launch_id if state.started else None
        return self.broker

    def __exit__(self, *exc_info: object) -> None:
        if self._launch_id and self.broker.running():
            self.broker.stop(timeout_s=self.stop_timeout_s, launch_id=self._launch_id)


@dataclass
class ServiceContext:
    """Context manager returned by ``Service.started()``."""

    service: Service
    timeout_s: float = 5.0
    wait: bool = False
    wait_timeout_s: float = 30.0
    stop_timeout_s: float = 5.0
    _launch_id: str | None = field(default=None, init=False)
    _started_at: str | None = field(default=None, init=False)
    _dependencies: dict[str, str] = field(default_factory=dict, init=False)

    def __enter__(self) -> Service:
        self.service.broker.validate_timeout(self.timeout_s)
        self.service.broker.validate_timeout(self.stop_timeout_s)
        if self.wait:
            self.service.broker.validate_timeout(self.wait_timeout_s)
        broker_state = self.service.broker.start(timeout_s=self.timeout_s)
        self._launch_id = broker_state.launch_id if broker_state.started else None
        self._started_at = None
        try:
            snapshot = self.service.start(timeout_s=self.timeout_s)
            self._dependencies = snapshot.raw.get("started_dependencies", {})
            started = snapshot.raw.get("started", [])
            if self.service.name in started and snapshot.services:
                self._started_at = snapshot.services[0].started_at
            if self.wait:
                waited = self.service.wait(timeout_s=self.wait_timeout_s)
                if not waited.services or not waited.services[0].ready:
                    raise ServiceNotReadyError(
                        f"Service {self.service.name!r} did not become ready"
                    )
        except BaseException:
            self.close()
            raise
        return self.service

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Release lifecycle ownership acquired on entry."""
        try:
            if self._started_at:
                with suppress(BrokerNotRunningError):
                    self.service.stop(started_at=self._started_at)
            if self._dependencies:
                with suppress(BrokerNotRunningError):
                    self.service.broker.ipc.call(
                        "release_dependencies", {"launches": self._dependencies}
                    )
        finally:
            if self._launch_id and self.service.broker.running():
                self.service.broker.stop(
                    timeout_s=self.stop_timeout_s, launch_id=self._launch_id
                )
