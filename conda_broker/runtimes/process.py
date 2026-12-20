"""Host process runtime backend."""

from __future__ import annotations

import os
import signal
import subprocess
from typing import TYPE_CHECKING

import psutil

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from ..models import CondaService


class ProcessRuntime:
    """Start and stop services as local child processes."""

    # Services without their own cwd start here, not in the caller's cwd.
    cwd: Path | None = None

    def __init__(self, *, cwd: Path | None = None) -> None:
        self.cwd = cwd

    def start(
        self,
        service: CondaService,
        *,
        extra_env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[bytes]:
        spec = service.merged_process()
        env = os.environ.copy()
        env.pop("CONDA_BROKER_SERVICE_TOKEN", None)
        env.update(spec.env)
        env.update(extra_env or {})
        if os.name != "nt":
            return subprocess.Popen(
                spec.argv,
                cwd=spec.cwd or self.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        return subprocess.Popen(
            spec.argv,
            cwd=spec.cwd or self.cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )

    def stop(
        self, process: subprocess.Popen[bytes], service: CondaService
    ) -> list[psutil.Process] | None:
        """Request a stop and return workers we must track after their parent exits."""
        spec = service.merged_process()
        if os.name != "nt":
            self.signal_group(process, spec.signal_number)
            return
        if process.poll() is not None:
            return
        if spec.signal_name == "BREAK":
            try:
                # Once the parent exits, taskkill /T can no longer find its tree.
                workers = psutil.Process(process.pid).children(recursive=True)
                process.send_signal(spec.signal_number)
                return workers
            except (psutil.Error, AttributeError, ValueError, OSError):
                pass
        if not self.taskkill(process.pid, force=False):
            # Console processes may require /F. Keep the parent around until
            # taskkill has had a chance to find and stop its descendants.
            self.kill(process)

    def kill(self, process: subprocess.Popen[bytes]) -> None:
        if os.name != "nt":
            self.signal_group(process, signal.SIGKILL)
            return
        if process.poll() is not None:
            return
        self.taskkill(process.pid, force=True)
        if process.poll() is None:
            process.kill()

    def is_active(self, process: subprocess.Popen[bytes]) -> bool:
        """Return whether the managed process tree is still present."""
        if os.name == "nt":
            return process.poll() is None
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    def signal_group(process: subprocess.Popen[bytes], signum: int) -> None:
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass
        except PermissionError:
            # macOS refuses to signal a group whose only member is an unreaped zombie.
            if process.poll() is None:
                raise

    @staticmethod
    def taskkill(pid: int, *, force: bool) -> bool:
        command = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            command.append("/F")
        result = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
