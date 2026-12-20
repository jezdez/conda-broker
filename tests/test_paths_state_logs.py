"""Tests for path, state, and log helpers."""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

from conda_broker import logs as logs_module
from conda_broker import paths as paths_module
from conda_broker.files import FileLock
from conda_broker.logs import LogManager
from conda_broker.paths import ServicePaths
from conda_broker.state import StateStore


def test_default_paths_use_conda_broker_namespace() -> None:
    paths = ServicePaths.resolve()

    assert paths.runtime_dir == ServicePaths.default_runtime_dir()
    assert paths.log_dir == ServicePaths.default_log_dir()
    assert paths.runtime_dir.name == "broker"
    assert paths.log_dir.name == "broker"
    assert "conda" in paths.runtime_dir.parts
    assert "conda" in paths.log_dir.parts


def test_service_paths_are_absolute_and_expand_user(monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)

    relative = ServicePaths.resolve("runtime/../broker", "~/conda-broker-logs")

    assert relative.runtime_dir == tmp_path / "broker"
    assert relative.log_dir.is_absolute()
    assert "~" not in relative.log_dir.parts


class NoCondaSettings:
    def __getattr__(self, name: str) -> object:
        raise AssertionError("loaded conda settings, which imports every conda plugin")


def test_set_paths_skip_conda_settings(monkeypatch, tmp_path) -> None:
    monkeypatch.setitem(sys.modules, "conda.base.context", NoCondaSettings())
    monkeypatch.setenv("CONDA_BROKER_LOG_DIR", str(tmp_path / "logs"))

    paths = ServicePaths.resolve(tmp_path / "runtime")

    assert paths.runtime_dir == tmp_path / "runtime"
    assert paths.log_dir == tmp_path / "logs"


def test_service_paths_reject_insecure_existing_directory(tmp_path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not stable on Windows")
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o755)
    paths = ServicePaths(runtime, tmp_path / "logs")

    with pytest.raises(PermissionError, match="mode 0700"):
        paths.ensure()


def test_service_paths_ensure_restricts_state_directories(
    service_paths: ServicePaths,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not stable on Windows")

    assert service_paths.runtime_dir.stat().st_mode & 0o777 == 0o700
    assert service_paths.log_dir.stat().st_mode & 0o777 == 0o700


def test_broker_runtime_file_names(service_paths: ServicePaths) -> None:
    assert service_paths.pid_file.name == "broker.pid"
    assert service_paths.lock_file.name == "broker.lock"
    assert service_paths.startup_lock_file.name == "broker.start.lock"
    assert service_paths.state_lock_file.name == "state.lock"
    assert service_paths.processes_file.name == "processes.json"
    assert service_paths.broker_log_file.name == "broker.log"


def test_atomic_write_helpers_restrict_file_permissions(tmp_path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not stable on Windows")
    paths = ServicePaths(tmp_path / "runtime", tmp_path / "logs")
    data_file = paths.runtime_dir / "state.json"
    text_file = paths.runtime_dir / "broker.pid"

    paths.write_json(data_file, {"enabled": ["package-cache"]})
    paths.write_text(text_file, "123\n")

    assert json.loads(data_file.read_text(encoding="utf-8")) == {
        "enabled": ["package-cache"]
    }
    assert text_file.read_text(encoding="utf-8") == "123\n"
    assert data_file.stat().st_mode & 0o777 == 0o600
    assert text_file.stat().st_mode & 0o777 == 0o600


def test_atomic_write_syncs_before_replace(monkeypatch, service_paths) -> None:
    target = service_paths.runtime_dir / "enabled.json"
    synced: list[bool] = []
    monkeypatch.setattr(
        paths_module.os, "fsync", lambda _fd: synced.append(target.exists())
    )

    service_paths.write_json(target, {"enabled": []})

    assert synced == [False]


def test_failed_rotation_keeps_previous_generation(monkeypatch, service_paths):
    path = service_paths.log_dir / "package-cache.log"
    previous = path.with_name(f"{path.name}.1")
    path.write_text("current\n", encoding="utf-8")
    previous.write_text("previous\n", encoding="utf-8")

    def open_elsewhere(self, target):
        raise PermissionError("file is open in another process")

    monkeypatch.setattr(type(path), "replace", open_elsewhere)

    assert service_paths.rotate(path, max_bytes=1) is None
    assert previous.read_text(encoding="utf-8") == "previous\n"


def test_file_lock_restricts_lock_file_permissions(tmp_path) -> None:
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not stable on Windows")
    lock_file = tmp_path / "runtime" / "state.lock"

    with FileLock(lock_file):
        assert lock_file.exists()

    assert lock_file.stat().st_mode & 0o777 == 0o600


def test_file_lock_availability(service_paths: ServicePaths) -> None:
    assert service_paths.lock_available(service_paths.lock_file) is True
    lock = service_paths.lock(service_paths.lock_file, blocking=False).acquire()
    try:
        assert service_paths.lock_available(service_paths.lock_file) is False
    finally:
        lock.release()


def test_managed_processes_round_trip(service_paths: ServicePaths) -> None:
    state = StateStore(service_paths)
    process = {"pid": 42, "create_time": 12.5, "instance_id": "old"}

    state.set_managed_process("worker", process)
    assert state.managed_processes() == {"worker": process}
    state.set_managed_process("worker", None, instance_id="other")
    assert state.managed_processes() == {"worker": process}
    state.set_managed_process("worker", None, instance_id="old")
    assert state.managed_processes() == {}


def test_enabled_services_round_trip(service_paths: ServicePaths) -> None:
    state = StateStore(service_paths)

    assert state.set_enabled(["package-cache"], True) == {"package-cache"}
    assert state.enabled_services() == {"package-cache"}
    assert state.set_enabled(["package-cache"], False) == set()
    assert state.enabled_services() == set()


def test_disable_before_first_start_overrides_provider_default(service_paths):
    state = StateStore(service_paths)
    state.set_enabled(iter(["cache"]), False)

    state.seed_enabled_defaults(["cache", "index"])
    assert state.enabled_services() == {"index"}


def test_provider_defaults_are_seeded_once_per_service(service_paths) -> None:
    state = StateStore(service_paths)
    # cb enable before the first broker start creates the enabled file.
    state.set_enabled(["heartbeat"], True)

    state.seed_enabled_defaults(["package-cache"])
    assert state.enabled_services() == {"heartbeat", "package-cache"}

    state.set_enabled(["package-cache"], False)
    state.seed_enabled_defaults(["package-cache", "index"])
    assert state.enabled_services() == {"heartbeat", "index"}


def test_events_round_trip(service_paths: ServicePaths) -> None:
    state = StateStore(service_paths)

    event = state.emit("plugin.event", service="package-cache", message="hello")

    events = state.read_events(limit=1)
    assert events == [event.to_dict()]


def test_follow_events_recovers_burst_across_rotation(service_paths, monkeypatch):
    from conda_broker import state as state_module

    state = StateStore(service_paths)
    state.emit("old")
    first = state.emit("first")
    events = state.follow_events(limit=1)
    assert next(events) == first.to_dict()
    expected = [state.emit("same").to_dict() for _ in range(60)]
    state.max_event_bytes = 1
    expected.append(state.emit("rotated").to_dict())
    monkeypatch.setattr(
        state_module.time, "sleep", lambda _: pytest.fail("lost events")
    )
    assert [next(events) for _ in expected] == expected


def test_active_broker_reads_large_history_locally(service_paths, monkeypatch):
    from conda_broker import Broker
    from conda_broker.ipc import MAX_MESSAGE_BYTES, IpcClient

    state = StateStore(service_paths)
    event = state.emit("large", message="x" * MAX_MESSAGE_BYTES)
    monkeypatch.setattr(IpcClient, "ping", lambda self: True)
    monkeypatch.setattr(
        IpcClient, "call", lambda *args: pytest.fail("event history went over IPC")
    )
    assert Broker.current(service_paths).events()["events"] == [event.to_dict()]


def test_events_rotate_and_read_previous_file(service_paths: ServicePaths) -> None:
    state = StateStore(service_paths, max_event_bytes=1)

    first = state.emit("plugin.first", service="package-cache")
    second = state.emit("plugin.second", service="package-cache")

    assert service_paths.events_file.with_name("events.jsonl.1").exists()
    assert state.read_events() == [first.to_dict(), second.to_dict()]
    assert state.read_events(limit=1) == [second.to_dict()]


def test_events_restrict_active_and_rotated_file_permissions(
    service_paths: ServicePaths,
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not stable on Windows")
    state = StateStore(service_paths, max_event_bytes=1)

    state.emit("plugin.first", service="package-cache")
    state.emit("plugin.second", service="package-cache")

    assert service_paths.events_file.stat().st_mode & 0o777 == 0o600
    assert (
        service_paths.events_file.with_name("events.jsonl.1").stat().st_mode & 0o777
        == 0o600
    )


def test_non_positive_event_limit_returns_no_events(
    service_paths: ServicePaths,
) -> None:
    state = StateStore(service_paths)
    state.emit("plugin.event", service="package-cache")

    assert state.read_events(limit=0) == []
    assert state.read_events(limit=-1) == []


@pytest.mark.parametrize("name", ["broker", "Broker"])
def test_broker_service_log_is_separate_from_daemon(service_paths, name):
    logs = LogManager(service_paths, max_bytes=1)
    service_paths.broker_log_file.write_text("daemon\n")
    for line in ("first", "second"):
        with logs.open_for_service(name) as stream:
            stream.write(line + "\n")

    assert logs.read_lines(name, include_previous=True) == ["first", "second"]
    assert service_paths.broker_log_file.read_text() == "daemon\n"


def test_log_lines(service_paths: ServicePaths) -> None:
    logs = LogManager(service_paths)
    with logs.open_for_service("package-cache") as stream:
        stream.write("one\n")
        stream.write("two\n")

    assert logs.read_lines("package-cache", lines=1) == ["two"]


def test_log_rotation_reads_previous_file(service_paths: ServicePaths) -> None:
    logs = LogManager(service_paths, max_bytes=1)
    with logs.open_for_service("package-cache") as stream:
        stream.write("one\n")
    with logs.open_for_service("package-cache") as stream:
        stream.write("two\n")

    assert logs.read_lines("package-cache", lines=5, include_previous=True) == [
        "one",
        "two",
    ]


def test_active_log_capture_rotates(service_paths: ServicePaths) -> None:
    logs = LogManager(service_paths, max_bytes=4)

    capture = logs.start_capture("package-cache", io.BytesIO(b"one\ntwo\n"))
    capture.join(timeout=1)

    current = logs.path_for("package-cache")
    previous = current.with_name(f"{current.name}.1")
    assert not capture.is_alive()
    assert current.stat().st_size <= 4
    assert previous.exists()
    assert logs.read_lines(
        "package-cache",
        lines=5,
        include_previous=True,
    ) == ["one", "two"]


def test_log_capture_replaces_invalid_utf8(service_paths: ServicePaths) -> None:
    logs = LogManager(service_paths)

    capture = logs.start_capture("package-cache", io.BytesIO(b"bad: \xff\n"))
    capture.join(timeout=1)

    assert logs.read_lines("package-cache") == ["bad: \ufffd"]


def test_log_capture_drains_source_when_writer_cannot_open(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    class Source:
        def __init__(self) -> None:
            self.chunks = [b"output", b""]
            self.reads = 0
            self.closed = False

        def read(self, _size: int) -> bytes:
            self.reads += 1
            return self.chunks.pop(0)

        def close(self) -> None:
            self.closed = True

    class FailingWriter:
        def __init__(self, *args, **kwargs) -> None:
            raise OSError("log unavailable")

    source = Source()
    monkeypatch.setattr(logs_module, "RotatingLog", FailingWriter)
    monkeypatch.setattr(logs_module.traceback, "print_exc", lambda: None)

    capture = LogManager(service_paths).start_capture("package-cache", source)
    capture.join(timeout=1)

    assert not capture.is_alive()
    assert source.reads == 2
    assert source.closed is True


def test_log_writer_appends_when_rotation_fails(
    monkeypatch,
    service_paths: ServicePaths,
) -> None:
    path = service_paths.log_dir / "package-cache.log"
    path.write_bytes(b"full")
    monkeypatch.setattr(ServicePaths, "rotate", lambda *args, **kwargs: None)
    writer = logs_module.RotatingLog(
        path,
        max_bytes=4,
        paths=service_paths,
    )

    writer.write(b" output")
    writer.close()

    assert path.read_bytes() == b"full output"


def test_log_follow_yields_before_reading_the_rest_of_a_burst(
    service_paths, monkeypatch
):
    def burst(self, stream):
        yield "first"
        pytest.fail("read ahead before yielding the first line")

    monkeypatch.setattr(logs_module.LineReader, "lines", burst)
    follower = LogManager(service_paths).follow("worker")
    try:
        assert next(follower) == "first"
    finally:
        follower.close()


def test_log_follow_replaces_invalid_utf8(service_paths, monkeypatch):
    logs = LogManager(service_paths)
    path = logs.path_for("example")

    def append(_):
        with path.open("ab") as stream:
            stream.write(b"bad \xff\n")

    monkeypatch.setattr(logs_module.time, "sleep", append)
    follower = logs.follow("example")
    try:
        assert next(follower) == "bad \ufffd"
        assert logs.read_lines("example") == ["bad \ufffd"]
    finally:
        follower.close()


def test_log_follow_joins_a_line_written_in_two_chunks(service_paths, monkeypatch):
    logs = LogManager(service_paths)
    path = logs.path_for("example")
    chunks = [b"hel", b"lo\n"]

    def append(_):
        with path.open("ab") as stream:
            stream.write(chunks.pop(0))

    monkeypatch.setattr(logs_module.time, "sleep", append)
    follower = logs.follow("example")
    try:
        assert next(follower) == "hello"
    finally:
        follower.close()


def test_log_follow_joins_a_character_written_in_two_chunks(service_paths, monkeypatch):
    logs = LogManager(service_paths)
    path = logs.path_for("example")
    chunks = [b"h\xc3", b"\xa9llo\r\n"]

    def append(_):
        with path.open("ab") as stream:
            stream.write(chunks.pop(0))

    monkeypatch.setattr(logs_module.time, "sleep", append)
    follower = logs.follow("example")
    try:
        assert next(follower) == "h\u00e9llo"
    finally:
        follower.close()


def test_log_lines_join_across_rotation_and_split_endless_lines(service_paths):
    logs = LogManager(service_paths)
    path = logs.path_for("example")
    path.with_name("example.log.1").write_bytes(b"one\ntw")
    path.write_bytes(b"o\n" + b"x" * (logs_module.MAX_LINE_BYTES + 3))

    assert logs.read_lines("example", lines=4, include_previous=True) == [
        "one",
        "two",
        "x" * logs_module.MAX_LINE_BYTES,
        "xxx",
    ]


def test_log_follow_starts_with_last_lines(service_paths, monkeypatch):
    logs = LogManager(service_paths)
    path = logs.path_for("example")
    path.with_name("example.log.1").write_text("old\nzero\n", encoding="utf-8")
    path.write_text("one\ntwo\nthr", encoding="utf-8")

    def append(_):
        with path.open("a", encoding="utf-8") as stream:
            stream.write("ee\n")

    monkeypatch.setattr(logs_module.time, "sleep", append)
    follower = logs.follow("example", lines=3, include_previous=True)
    try:
        assert [next(follower) for _ in range(4)] == ["zero", "one", "two", "three"]
    finally:
        follower.close()


def test_log_follow_reopens_after_rotation(
    service_paths: ServicePaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("Windows does not allow replacing a log file held open")
    logs = LogManager(service_paths)
    path = logs.path_for("package-cache")
    with logs.open_for_service("package-cache") as stream:
        stream.write("old\n")
    follower = logs.follow("package-cache")
    calls = {"count": 0}

    def rotate_once(_seconds: float) -> None:
        calls["count"] += 1
        if calls["count"] > 1:
            raise AssertionError("log follower did not reopen the active file")
        path.replace(path.with_name(f"{path.name}.1"))
        path.write_text("new\n", encoding="utf-8")

    monkeypatch.setattr(logs_module.time, "sleep", rotate_once)
    try:
        assert next(follower) == "new"
    finally:
        follower.close()


def test_non_positive_log_line_count_returns_no_lines(
    service_paths: ServicePaths,
) -> None:
    logs = LogManager(service_paths)
    with logs.open_for_service("package-cache") as stream:
        stream.write("one\n")

    assert logs.read_lines("package-cache", lines=0) == []
    assert logs.read_lines("package-cache", lines=-1) == []
