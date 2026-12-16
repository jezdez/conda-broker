"""Implementation of ``conda broker disable``."""

from __future__ import annotations

from .common import BrokerConsole


def execute_disable(args, *, console=None) -> int:
    broker = args.broker
    payload = broker.set_enabled(tuple(args.services), False)
    if args.stop and broker.running():
        payload = {**payload, **broker.stop_services(tuple(args.services)).to_dict()}
    BrokerConsole(console).emit(args, payload)
    return 0
