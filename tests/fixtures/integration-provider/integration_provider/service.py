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

print("integration heartbeat ready", flush=True)
while True:
    time.sleep(0.1)
