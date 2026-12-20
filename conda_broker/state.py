"""Persistent broker state and event storage."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from os.path import samestat
from typing import TYPE_CHECKING

from .models import ServiceEvent

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path
    from typing import Any

    from .paths import ServicePaths


class StateStore:
    """Small JSON-backed state store for enabled services and events."""

    def __init__(
        self, paths: ServicePaths, *, max_event_bytes: int = 5_000_000
    ) -> None:
        self.paths = paths
        self.max_event_bytes = max_event_bytes
        self._lock = threading.Lock()
        self.paths.ensure()

    def enabled_services(self) -> set[str]:
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                return self._read_enabled()

    def set_enabled(self, services: Iterable[str], enabled: bool) -> set[str]:
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                current = self._read_enabled()
                seeded = self._read_enabled("seeded")
                for service in services:
                    if enabled:
                        current.add(service)
                    else:
                        current.discard(service)
                        seeded.add(service)
                self.paths.write_json(
                    self.paths.enabled_file,
                    {
                        "enabled": sorted(current),
                        "seeded": sorted(seeded),
                    },
                )
                return current

    def seed_enabled_defaults(self, services: Iterable[str]) -> None:
        """Enable each provider default once, the first time a broker sees it.

        A user's later ``cb disable`` sticks because the service stays seeded.
        """
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                seeded = self._read_enabled("seeded")
                new = set(services) - seeded
                if not new:
                    return
                self.paths.write_json(
                    self.paths.enabled_file,
                    {
                        "enabled": sorted(self._read_enabled() | new),
                        "seeded": sorted(seeded | new),
                    },
                )

    def managed_processes(self) -> dict[str, dict[str, Any]]:
        """Return process identities persisted by the broker."""
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                return self._read_managed_processes()

    def set_managed_process(
        self,
        service: str,
        process: dict[str, Any] | None,
        *,
        instance_id: str | None = None,
    ) -> None:
        """Persist or clear one service process identity."""
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                current = self._read_managed_processes()
                if process is not None:
                    current[service] = dict(process)
                else:
                    existing = current.get(service)
                    if existing is None:
                        return
                    if instance_id and existing.get("instance_id") != instance_id:
                        return
                    current.pop(service, None)
                self.paths.write_json(
                    self.paths.processes_file,
                    {"processes": current},
                )

    def emit(
        self,
        event_type: str,
        *,
        service: str | None = None,
        message: str = "",
        data: dict[str, Any] | None = None,
    ) -> ServiceEvent:
        event = ServiceEvent(
            type=event_type,
            service=service,
            message=message,
            data=data or {},
        )
        line = json.dumps(event.to_dict(), sort_keys=True)
        # Provider events can also be written offline, after a service exits.
        if "cbsvc_" in line:
            line = re.sub(r"cbsvc_[A-Za-z0-9_-]{43}", "[redacted]", line)
            event = ServiceEvent.from_dict(json.loads(line))
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                self.paths.rotate(
                    self.paths.events_file,
                    max_bytes=self.max_event_bytes,
                )
                with self.paths.events_file.open("a", encoding="utf-8") as stream:
                    self.paths.secure(self.paths.events_file)
                    stream.write(line + "\n")
        return event

    def read_events(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            with self.paths.lock(self.paths.state_lock_file):
                return self._read_events_unlocked(
                    self._event_paths(),
                    limit=limit,
                )

    def follow_events(self, *, limit: int | None = None) -> Iterator[dict[str, Any]]:
        """Yield the initial history, then every new record still on disk."""
        previous, current = self._event_paths()
        cursor = None
        while True:
            with self._lock, self.paths.lock(self.paths.state_lock_file):
                active = current.stat() if current.exists() else None
                paths = [previous, current]
                offset = 0
                if cursor is not None:
                    if active is not None and samestat(cursor, active):
                        paths = [current]
                        if active.st_size >= cursor.st_size:
                            offset = cursor.st_size
                    elif previous.exists() and samestat(cursor, previous.stat()):
                        offset = cursor.st_size
                rows = self._read_events_unlocked(paths, limit=limit, offset=offset)
                cursor = active
                limit = None
            if rows:
                yield from rows
            else:
                time.sleep(0.25)

    def _read_enabled(self, key: str = "enabled") -> set[str]:
        path = self.paths.enabled_file
        if not path.exists():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return set()
        if not isinstance(data, dict):
            return set()
        names = data.get(key, [])
        if not isinstance(names, list):
            return set()
        return {str(item) for item in names}

    def _read_managed_processes(self) -> dict[str, dict[str, Any]]:
        path = self.paths.processes_file
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        processes = data.get("processes")
        if not isinstance(processes, dict):
            return {}
        return {
            str(name): dict(process)
            for name, process in processes.items()
            if isinstance(process, dict)
        }

    @staticmethod
    def _read_events_unlocked(
        paths: Iterable[Path],
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if limit is not None and limit <= 0:
            return []
        rows: deque[dict[str, Any]] = deque(maxlen=limit)
        for path in paths:
            if not path.exists():
                continue
            with path.open(encoding="utf-8") as stream:
                stream.seek(offset)
                offset = 0
                for line in stream:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        return list(rows)

    def _event_paths(self) -> list[Path]:
        previous = self.paths.events_file.with_name(f"{self.paths.events_file.name}.1")
        return [previous, self.paths.events_file]
