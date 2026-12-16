"""Implementation of ``conda broker status``."""

from __future__ import annotations

from .common import BrokerConsole


def execute_status(args, *, console=None) -> int:
    payload = args.broker.status(args.service).to_dict()
    BrokerConsole(console).emit(args, payload)
    return 0
