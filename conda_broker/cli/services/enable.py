"""Implementation of ``conda broker enable``."""

from __future__ import annotations

from .common import BrokerConsole


def execute_enable(args, *, console=None) -> int:
    broker = args.broker
    payload = broker.set_enabled(tuple(args.services), True)
    if args.start:
        payload = {**payload, **broker.start_services(tuple(args.services)).to_dict()}
    BrokerConsole(console).emit(args, payload)
    return 0
