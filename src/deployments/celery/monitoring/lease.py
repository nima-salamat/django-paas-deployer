"""Context-local monitor lease-loss signal shared by the scheduler and reconcilers."""
from __future__ import annotations

import threading
from contextvars import ContextVar

_monitor_lease_loss: ContextVar[threading.Event | None] = ContextVar(
    "monitor_lease_loss", default=None
)


def _monitor_lease_lost() -> bool:
    event = _monitor_lease_loss.get()
    return bool(event and event.is_set())


__all__ = ["_monitor_lease_loss", "_monitor_lease_lost"]
