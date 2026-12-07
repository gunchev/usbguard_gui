"""Single authority for whether a policy action may proceed, and if not, why.

The views keep the presentation — the QMessageBox text, the log lines — and
ask here for the decision, so the dialog and the device list answer alike.

A manual action is never lock-gated: a deliberate click in the app's own UI is
proof that a person is present (see `docs/USAGE.md` → *HID Devices*).  The
screen lock guards the *automatic* HID flow in `decision.py`, which is why the
only refusal left here is a disconnected daemon.
"""

from __future__ import annotations

from enum import Enum, auto
from typing import Protocol


class BlockReason(Enum):
    """Why an action may not proceed; the caller turns this into a message."""

    DAEMON_DISCONNECTED = auto()


class LockState(Protocol):
    """What the lock gate reads from a screensaver monitor."""

    @property
    def connected(self) -> bool: ...


def lock_gate_open(state: LockState | bool | None) -> bool:
    """Whether screen locking can guard an automatic action.

    Accepts the three forms the state is carried in: a monitor object (the
    views), the engine's cached bool (`DecisionEngine._lock_available`), or
    None — a caller built without a monitor (unit tests, headless use) has no
    gate to refuse it, so it counts as open.
    """
    if isinstance(state, bool):
        return state
    return state is None or state.connected


def block_reason(daemon_connected: bool) -> BlockReason | None:
    """Why a click may not proceed; None means it may."""
    if not daemon_connected:
        return BlockReason.DAEMON_DISCONNECTED
    return None
