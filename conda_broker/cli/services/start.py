"""Implementation of ``conda broker start``."""

from __future__ import annotations

from ...exceptions import ServiceValidationError
from .common import BrokerConsole


def execute_start(args, *, console=None) -> int:
    broker = args.broker
    timeout = args.timeout or (30.0 if args.wait else 5.0)
    if args.wait and not args.services:
        raise ServiceValidationError("Choose the services to wait for")
    if args.services:
        payload = broker.start_services(
            tuple(args.services),
            timeout_s=timeout,
        ).to_dict()
        if args.wait:
            # The services start together, so later waits are usually short.
            payload["services"] = [
                row
                for name in args.services
                for row in broker.wait(name, timeout_s=timeout).to_dict()["services"]
            ]
    else:
        broker_state = broker.start(timeout_s=timeout)
        payload = broker.status().to_dict()
        payload["broker"] = broker_state.to_dict()
    BrokerConsole(console).emit(args, payload)
    if args.wait and not all(row.get("ready") for row in payload["services"]):
        return 1
    return 0
