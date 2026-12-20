"""Broker service declared by the integration-test provider."""

from __future__ import annotations

import os
import sys

from conda_broker.hookspec import hookimpl
from conda_broker.models import CondaService, HealthCheck, ProcessSpec


@hookimpl
def conda_broker_services():
    if os.getenv("INTEGRATION_PRINT_DIAGNOSTIC"):
        print("provider loaded")
    yield CondaService(
        name="integration-heartbeat",
        summary="Integration-test heartbeat",
        source="integration-provider",
        process=ProcessSpec(
            argv=(sys.executable, "-m", "integration_provider.service"),
            env={"PYTHONUNBUFFERED": "1"},
            grace_period_s=4 if os.getenv("INTEGRATION_SLOW_STOP") else 1,
            stop_signal="BREAK" if os.getenv("INTEGRATION_BREAK_STOP") else "TERM",
        ),
        health_check=HealthCheck(interval_s=0.05, start_period_s=0),
    )
