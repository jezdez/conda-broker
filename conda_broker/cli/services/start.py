"""Implementation of ``conda broker start``."""

from __future__ import annotations

from ...exceptions import ServiceValidationError
from ...models import ServiceNames
from .common import BrokerConsole


def execute_start(args, *, console=None) -> int:
    broker = args.broker
    timeout = args.timeout or (30.0 if args.wait else 5.0)
    if args.wait and not args.services:
        raise ServiceValidationError("Choose the services to wait for")
    success = True
    if args.services:
        names = ServiceNames(args.services)
        payload = broker.start_services(names, timeout_s=timeout).to_dict()
        if args.wait:
            for name in names:
                snapshot = broker.wait(name, timeout_s=timeout)
            # An earlier service may have exited while we waited on the others.
            if len(names) > 1:
                snapshot = broker.status().select(names)
            payload["services"] = snapshot.to_dict()["services"]
            success = bool(snapshot.services) and all(
                row.ready for row in snapshot.services
            )
    else:
        broker_state = broker.start(timeout_s=timeout)
        payload = broker.status().to_dict()
        payload["broker"] = broker_state.to_dict()
    BrokerConsole(console).emit(args, payload)
    return 0 if success else 1
