"""Implementation of ``conda broker doctor``."""

from __future__ import annotations

import os

from .common import BrokerConsole


def execute_doctor(args, *, console=None) -> int:
    paths = args.broker.paths
    paths.ensure()
    catalog = args.broker.list_services()
    checks = {
        "runtime_dir": str(paths.runtime_dir),
        "runtime_dir_writable": os.access(paths.runtime_dir, os.W_OK),
        "log_dir": str(paths.log_dir),
        "log_dir_writable": os.access(paths.log_dir, os.W_OK),
        "broker_running": args.broker.running(),
        "services_discovered": len(catalog["services"]),
        "provider_errors": catalog["provider_errors"],
    }
    payload = {"doctor": checks}
    BrokerConsole(console).emit(args, payload)
    return 0 if checks["runtime_dir_writable"] and checks["log_dir_writable"] else 1
