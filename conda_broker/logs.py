"""Service log file helpers."""

from __future__ import annotations

import os
import threading
import time
import traceback
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .models import ServiceName

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from typing import IO, TextIO

    from .paths import ServicePaths


MAX_LINE_BYTES = 1024 * 1024


@dataclass
class LineReader:
    """Read complete lines from one byte stream after another.

    Bytes after the last newline wait in ``pending`` for the rest of their
    line, so a line or a UTF-8 character split across writes or files comes
    out whole. A line longer than ``MAX_LINE_BYTES`` is cut into pieces, so
    output that never ends a line cannot fill memory.
    """

    pending: bytes = b""

    def lines(self, stream: IO[bytes]) -> Iterator[str]:
        """Yield each complete line read up to the end of ``stream``."""
        while chunk := stream.readline(MAX_LINE_BYTES - len(self.pending)):
            self.pending += chunk
            if self.pending.endswith(b"\n") or len(self.pending) >= MAX_LINE_BYTES:
                line = self.pending.removesuffix(b"\n").removesuffix(b"\r")
                self.pending = b""
                yield line.decode("utf-8", "replace")


class LogManager:
    """Per-service log files with simple size-based rotation."""

    def __init__(self, paths: ServicePaths, *, max_bytes: int = 5_000_000) -> None:
        self.paths = paths
        self.max_bytes = max_bytes
        self.paths.ensure()

    def path_for(self, service: str) -> Path:
        ServiceName(service)
        # Reserve broker.log for the daemon, including on case-insensitive volumes.
        if service.casefold() == "broker":
            return self.paths.log_dir / f"_{service}.log"
        return self.paths.log_dir / f"{service}.log"

    def open_for_service(self, service: str) -> TextIO:
        path = self.path_for(service)
        self.paths.ensure()
        self.paths.rotate(path, max_bytes=self.max_bytes)
        stream = path.open("a", encoding="utf-8")
        self.paths.secure(path)
        return stream

    def start_capture(
        self, service: str, source: IO[bytes], *, token: str | None = None
    ) -> threading.Thread:
        """Copy process output into a rotating service log on a background thread."""
        thread = threading.Thread(
            target=self.capture,
            args=(service, source),
            kwargs={"token": token},
            name=f"conda-broker-log-{service}",
            daemon=True,
        )
        thread.start()
        return thread

    def capture(
        self, service: str, source: IO[bytes], *, token: str | None = None
    ) -> None:
        read = getattr(source, "read1", source.read)
        writer: RotatingLog | None = None
        try:
            writer = RotatingLog(
                self.path_for(service),
                max_bytes=self.max_bytes,
                paths=self.paths,
            )
            secret = token.encode() if token else None
            pending = b""
            while True:
                chunk = read(64 * 1024)
                eof = not chunk
                if secret:
                    chunk = (pending + chunk).replace(secret, b"[redacted]")
                    pending = b""
                    if not eof:
                        # Hold a partial token until the next read, before rotation.
                        for size in range(len(secret) - 1, 0, -1):
                            if chunk.endswith(secret[:size]):
                                pending = chunk[-size:]
                                chunk = chunk[:-size]
                                break
                if chunk:
                    writer.write(chunk)
                if eof:
                    return
        except (OSError, ValueError):
            traceback.print_exc()
            if writer is not None:
                with suppress(OSError):
                    writer.close()
                writer = None
            # Keep reading so the service never blocks on a full pipe.
            with suppress(OSError, ValueError):
                while read(64 * 1024):
                    pass
        finally:
            if writer is not None:
                with suppress(OSError):
                    writer.close()
            with suppress(OSError, ValueError):
                source.close()

    def read_lines(
        self,
        service: str,
        *,
        lines: int = 50,
        include_previous: bool = False,
    ) -> list[str]:
        if lines <= 0:
            return []
        paths = []
        current = self.path_for(service)
        previous = current.with_suffix(".log.1")
        if include_previous and previous.exists():
            paths.append(previous)
        paths.append(current)

        buffer: deque[str] = deque(maxlen=lines)
        reader = LineReader()
        for path in paths:
            if not path.exists():
                continue
            with path.open("rb") as stream:
                buffer.extend(reader.lines(stream))
        if reader.pending:
            buffer.append(reader.pending.decode("utf-8", "replace"))
        return list(buffer)

    def follow(
        self,
        service: str,
        *,
        lines: int = 0,
        include_previous: bool = False,
    ) -> Iterator[str]:
        """Yield the last ``lines`` complete lines, then each new complete line.

        Text without a trailing newline is held until the rest of the line
        arrives, including across rotation.
        """
        path = self.path_for(service)
        self.paths.ensure()
        # Bytes, so a character split across two writes is decoded whole.
        stream = path.open("a+b")
        reader = LineReader()
        try:
            self.paths.secure(path)
            if lines > 0:
                history: deque[str] = deque(maxlen=lines)
                previous = path.with_suffix(".log.1")
                if include_previous and previous.exists():
                    with previous.open("rb") as old:
                        history.extend(reader.lines(old))
                stream.seek(0)
                history.extend(reader.lines(stream))
                yield from history
            else:
                stream.seek(0, 2)
            while True:
                if new := list(reader.lines(stream)):
                    yield from new
                    continue
                # Reopen once the file was rotated away or truncated.
                try:
                    current = path.stat()
                    rotated = (
                        not os.path.samestat(current, os.fstat(stream.fileno()))
                        or current.st_size < stream.tell()
                    )
                except OSError:
                    rotated = True
                if rotated:
                    stream.close()
                    self.paths.ensure()
                    stream = path.open("a+b")
                    self.paths.secure(path)
                    stream.seek(0)
                else:
                    time.sleep(0.25)
        finally:
            stream.close()


class RotatingLog:
    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int,
        paths: ServicePaths,
    ) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.paths = paths
        paths.ensure()
        paths.rotate(path, max_bytes=max_bytes)
        self._stream = path.open("ab", buffering=0)
        paths.secure(path)
        self._size = path.stat().st_size

    def write(self, data: bytes) -> None:
        if self.max_bytes <= 0:
            self._stream.write(data)
            self._size += len(data)
            return
        offset = 0
        while offset < len(data):
            if self._size >= self.max_bytes and not self.rotate():
                chunk = data[offset:]
                self._stream.write(chunk)
                self._size += len(chunk)
                return
            remaining = self.max_bytes - self._size
            chunk = data[offset : offset + remaining]
            self._stream.write(chunk)
            self._size += len(chunk)
            offset += len(chunk)

    def close(self) -> None:
        if not self._stream.closed:
            self._stream.close()

    def rotate(self) -> bool:
        self._stream.close()
        rotated = self.paths.rotate(self.path, max_bytes=self.max_bytes)
        self._stream = self.path.open("ab", buffering=0)
        self.paths.secure(self.path)
        self._size = self.path.stat().st_size
        return rotated is not None
