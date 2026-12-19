"""Implementation of ``conda broker stop``."""

from __future__ import annotations

from .common import BrokerConsole


def execute_stop(args, *, console=None) -> int:
    broker = args.broker
    if args.services and broker.running():
        payload = broker.stop_services(tuple(args.services)).to_dict()
    elif args.services:
        payload = broker.status().select(args.services).to_dict()
    elif broker.running():
        payload = {"broker": {"running": False, **broker.stop(timeout_s=args.timeout)}}
    else:
        payload = {"broker": {"running": False, "stopping": False}}
    BrokerConsole(console).emit(args, payload)
    return 0
