"""Authenticated localhost JSON-RPC helpers."""

from __future__ import annotations

import json
import secrets
import socket
from dataclasses import dataclass
from ipaddress import ip_address
from typing import TYPE_CHECKING

from .exceptions import (
    BrokerNotRunningError,
    IpcAuthError,
    IpcError,
    RuntimeUnavailableError,
    ServiceValidationError,
    UnknownServiceError,
)

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

    from .paths import ServicePaths

HOST = "127.0.0.1"
MAX_MESSAGE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ServerInfo:
    """Connection details written by the broker."""

    host: str
    port: int
    token: str
    pid: int
    instance_id: str = ""
    max_grace_period_s: float = 5.0
    launch_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "token": self.token,
            "pid": self.pid,
            "instance_id": self.instance_id,
            "max_grace_period_s": self.max_grace_period_s,
            "launch_id": self.launch_id,
        }

    @classmethod
    def read(cls, path: Path) -> ServerInfo:
        if not path.exists():
            raise BrokerNotRunningError("conda-broker broker is not running")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise BrokerNotRunningError("Invalid broker metadata")
        host = str(data["host"])
        try:
            loopback = host == "localhost" or ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise BrokerNotRunningError(
                "conda-broker broker server file does not point to localhost"
            )
        port = int(data["port"])
        if not 0 < port <= 65535:
            raise BrokerNotRunningError(
                "conda-broker broker server file contains an invalid port"
            )
        return cls(
            host=host,
            port=port,
            token=str(data["token"]),
            pid=int(data["pid"]),
            instance_id=str(data.get("instance_id", "")),
            max_grace_period_s=float(data.get("max_grace_period_s", 5.0)),
            launch_id=str(data.get("launch_id", "")),
        )

    def write(self, paths: ServicePaths) -> None:
        paths.write_json(paths.server_file, self.to_dict())

    def stop_allowance(self, count: int) -> float:
        """Return extra seconds for stopping ``count`` services in sequence."""
        # Each stop may use the grace period, a forced kill and a log drain.
        return count * (self.max_grace_period_s + 7)


@dataclass(frozen=True)
class IpcClient:
    """Authenticated JSON-RPC client for one broker server file."""

    server_file: Path

    def server_info(self) -> ServerInfo:
        try:
            return ServerInfo.read(self.server_file)
        except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise BrokerNotRunningError("conda-broker broker is not reachable") from exc

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 2.0,
    ) -> dict[str, Any]:
        info = self.server_info()
        request = {
            "token": info.token,
            "method": method,
            "params": params or {},
        }
        payload = json.dumps(request).encode("utf-8") + b"\n"
        if len(payload) > MAX_MESSAGE_BYTES:
            raise IpcError("IPC request is too large")
        try:
            with socket.create_connection(
                (info.host, info.port),
                timeout=timeout,
            ) as connection:
                connection.sendall(payload)
                if method in {
                    "stop_services",
                    "restart_services",
                    "release_dependencies",
                }:
                    # The reply waits for each service to stop in turn.
                    sent = request["params"]
                    count = len(sent.get("services") or sent.get("launches") or ())
                    connection.settimeout(timeout + info.stop_allowance(count))
                with connection.makefile("r", encoding="utf-8") as stream:
                    try:
                        line = stream.readline(MAX_MESSAGE_BYTES + 1)
                    except TimeoutError as exc:
                        raise IpcError(
                            f"Timed out waiting for {method} response"
                        ) from exc
                    if len(line) > MAX_MESSAGE_BYTES:
                        raise IpcError("IPC response is too large")
                    response = json.loads(line)
        except OSError as exc:
            raise BrokerNotRunningError("conda-broker broker is not reachable") from exc
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise IpcError("conda-broker broker returned invalid JSON") from exc

        if not isinstance(response, dict):
            raise IpcError("conda-broker broker returned an invalid response")
        if not self.answered_by(info, response):
            raise BrokerNotRunningError("conda-broker broker is not reachable")
        if response.get("ok"):
            result = response.get("result", {})
            return result if isinstance(result, dict) else {"result": result}

        error = response.get("error", {})
        code = error.get("code", "error") if isinstance(error, dict) else "error"
        message = (
            error.get("message", "IPC request failed")
            if isinstance(error, dict)
            else str(error)
        )
        errors = {
            "unauthorized": IpcAuthError,
            "unknown-service": UnknownServiceError,
            "runtime-unavailable": RuntimeUnavailableError,
            "service-validation": ServiceValidationError,
        }
        raise errors.get(code, IpcError)(message)

    @staticmethod
    def answered_by(info: ServerInfo, response: dict[str, Any]) -> bool:
        """Return whether a reply came from the broker in the server file.

        Another process can listen on a dead broker's port, so a reply must
        carry the instance ID that the broker wrote next to its token.
        """
        if "instance_id" in response:
            supplied = response["instance_id"]
            return (
                isinstance(supplied, str)
                and bool(supplied and info.instance_id)
                and secrets.compare_digest(
                    supplied.encode("utf-8"), info.instance_id.encode("utf-8")
                )
            )
        # 0.1.x brokers send no ID. Trust the reply only if the process in the
        # server file runs as this user and listens on the port we reached.
        import psutil

        try:
            process = psutil.Process(info.pid)
            if process.status() == psutil.STATUS_ZOMBIE:
                return False
            if process.username() != psutil.Process().username():
                return False
            # psutil < 6 names this method connections().
            connections = getattr(process, "net_connections", None)
            connections = connections or process.connections
            return any(
                connection.status == psutil.CONN_LISTEN
                and connection.laddr
                and connection.laddr.port == info.port
                for connection in connections(kind="tcp")
            )
        except psutil.Error:
            return False

    def ping(self) -> bool:
        try:
            self.call("ping", timeout=0.5)
        except (BrokerNotRunningError, IpcAuthError, IpcError):
            return False
        return True
