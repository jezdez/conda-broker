"""Implementation of ``conda broker events``."""

from __future__ import annotations

from ...paths import ServicePaths
from ...state import StateStore
from .common import BrokerConsole


def execute_events(args, *, console=None) -> int:
    state = StateStore(ServicePaths.resolve(args.runtime_dir, args.log_dir))
    output = BrokerConsole(console)
    if not args.follow:
        payload = {"events": state.read_events(limit=args.lines)}
        output.emit(args, payload)
        return 0

    for event in state.follow_events(limit=args.lines):
        if args.json:
            output.json_line(event)
        else:
            output.event(event)
    return 0
