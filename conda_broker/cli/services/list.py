"""Implementation of ``conda broker list``."""

from __future__ import annotations

from .common import BrokerConsole


def execute_list(args, *, console=None) -> int:
    payload = args.broker.list_services()
    BrokerConsole(console).emit(args, payload)
    return 0
