"""Service supervision for long-running conda-adjacent processes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._version import __version__

if TYPE_CHECKING:
    from .api import (
        Broker,
        BrokerContext,
        BrokerState,
        Service,
        ServiceCheck,
        ServiceContext,
        StatusSnapshot,
    )

__all__ = [
    "Broker",
    "BrokerContext",
    "BrokerState",
    "Service",
    "ServiceCheck",
    "ServiceContext",
    "StatusSnapshot",
    "__version__",
]


def __getattr__(name: str):
    """Load the Python API only when a caller requests it."""
    if name not in __all__:
        raise AttributeError(name)
    from . import api

    value = getattr(api, name)
    globals()[name] = value
    return value
