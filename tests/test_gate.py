"""Tests for the action-gate authority."""

from __future__ import annotations

from types import SimpleNamespace

from usbguard_gui.gate import BlockReason, block_reason, lock_gate_open


class TestLockGateOpen:
    """`lock_gate_open` answers the lock question for every form the state takes."""

    def test_no_monitor_counts_as_open(self) -> None:
        assert lock_gate_open(None) is True

    def test_a_connected_monitor_is_open(self) -> None:
        assert lock_gate_open(SimpleNamespace(connected=True)) is True

    def test_a_disconnected_monitor_is_closed(self) -> None:
        assert lock_gate_open(SimpleNamespace(connected=False)) is False

    def test_the_engines_cached_bool_passes_through(self) -> None:
        assert lock_gate_open(True) is True
        assert lock_gate_open(False) is False


class TestBlockReason:
    """A manual click is refused only by a disconnected daemon."""

    def test_connected_clears_every_action(self) -> None:
        assert block_reason(True) is None

    def test_disconnected_refuses(self) -> None:
        assert block_reason(False) is BlockReason.DAEMON_DISCONNECTED

    def test_the_lock_half_no_longer_exists(self) -> None:
        import usbguard_gui.gate as gate

        assert set(BlockReason) == {BlockReason.DAEMON_DISCONNECTED}
        assert not hasattr(gate, "hid_allow_gated"), "a manual HID allow is never lock-gated"
