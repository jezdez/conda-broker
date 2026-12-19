"""Implementation of ``conda broker status``."""

from __future__ import annotations

from .common import BrokerConsole


def execute_status(args, *, console=None) -> int:
    snapshot = args.broker.status()
    if args.services:
        snapshot = snapshot.select(args.services)
    BrokerConsole(console).emit(args, snapshot.to_dict())
    return 0
