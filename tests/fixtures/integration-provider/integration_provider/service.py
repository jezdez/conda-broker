"""Small long-running process used by broker integration tests."""

from __future__ import annotations

import os
import signal
import sys
import time

if os.getenv("INTEGRATION_SLOW_STOP"):

    def stop(*args):
        time.sleep(2.2)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)

if os.getenv("INTEGRATION_BREAK_STOP"):

    def stopped(*args):
        print("integration heartbeat stopped", flush=True)
        sys.exit(0)

    # BREAK is CTRL_BREAK_EVENT (SIGBREAK) on Windows and SIGTERM on POSIX.
    signal.signal(getattr(signal, "SIGBREAK", signal.SIGTERM), stopped)
    if os.name == "nt":
        import subprocess

        # The worker survives BREAK and still owns the service's output pipe.
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                """
import os, pathlib, signal, time
signal.signal(signal.SIGBREAK, signal.SIG_IGN)
pathlib.Path("break-worker").write_text(str(os.getpid()))
time.sleep(20)
""",
            ]
        )

print("integration heartbeat ready", flush=True)
while True:
    time.sleep(0.1)
