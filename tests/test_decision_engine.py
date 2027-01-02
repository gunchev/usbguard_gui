"""Tests for the decision engine — the HID lock-first flow, unlock cycles,
pending decisions and the lock gate."""

from __future__ import annotations

import os
import re
from unittest.mock import MagicMock, patch

import pytest
from conftest import IR_RULE, KEYBOARD_RULE
from fakes import _FakeScreensaver, _FakeSettings

from usbguard_gui.app import USBGuardTrayApp
from usbguard_gui.decision import CONFIRM_PROMPT_TIMEOUT, MAX_PENDING_DECISIONS, QuarantineEntry, dialog_identity, \
    is_permanent_rule_id, quarantine_key
from usbguard_gui.device import Device, DeviceTarget, Persistence, PresenceEvent
from usbguard_gui.device_dialog import DeviceActionDialog
from usbguard_gui.input_inventory import InputNode
from usbguard_gui.ui_strings import HANDBACK_NOTICE_TITLE, HID_ATTACHED_NOTICE_TITLE, HID_REVOKE_FAILED_NOTICE_TITLE

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Phrasings that would promise the user a live authorization this code path does
# not control.  Whether the lock screen ever arrives is decided after
# `apply_pending_decision` returns, so the notice may describe the policy and
# must not forecast the event.  Test-only: the app never shows these, the
# handback tests forbid them.
_LIVE_AUTHORIZE_PROMISES = (
    "will be authorized",
    "will authorize",
    "will be allowed",
    "goes through the lock",
    "is authorized behind the lock screen for you",
)

# ---------------------------------------------------------------------------
# Helpers for HID tests
# ---------------------------------------------------------------------------


def _make_hid_device(number: int = 1) -> Device:
    rule_str = (
        'block id 1234:abcd serial "" name "Test Keyboard" '
        'hash "abc123" parent-hash "" via-port "1-1" '
        "with-interface 03:00:00 with-connect-type hotplug"
    )
    return Device.from_dbus(number, rule_str)


def _wait_for_lock(app: USBGuardTrayApp, *numbers: int) -> dict[int, str]:
    """Queue one keyboard per number, each on its own port; return their identities."""
    devices = {n: Device.from_dbus(n, _make_hid_device().raw_rule.replace("1-1", f"1-{n}")) for n in numbers}
    app._engine._hid_pending_devices = set(devices)
    app._engine._hid_pending_info = devices
    return {n: dialog_identity(device) for n, device in devices.items()}


# ---------------------------------------------------------------------------
# HID lock-on-removal tests
# ---------------------------------------------------------------------------


class TestHIDLockOnDeviceRemoval:
    """Screen must not lock when the triggering HID device was unplugged before the lock completes."""

    def test_allows_when_screen_locked_and_device_present(self, tray_app, fake_client, fake_screensaver) -> None:
        device = _make_hid_device(1)
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True  # Screen is now locked
        fake_client.list_devices_result.emit([device])
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    def test_no_allow_when_device_removed_before_lock(self, tray_app, fake_client, fake_screensaver) -> None:
        """If the device is unplugged before the screen locks, do not apply policy."""
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True  # Screen locked but device gone
        fake_client.list_devices_result.emit([])
        assert fake_client.apply_policy_calls == []

    def test_pending_devices_cleared_after_lock(self, tray_app, fake_client, fake_screensaver) -> None:
        """_hid_pending_devices must be cleared after the screen locks."""
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True
        fake_client.list_devices_result.emit([])
        assert tray_app._engine._hid_pending_devices == set()

    def test_no_allow_when_different_device_present(self, tray_app, fake_client, fake_screensaver) -> None:
        """Pending device 1 was removed; an unrelated device 2 is in the list — no policy applied."""
        other_device = _make_hid_device(2)
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True  # Screen locked but pending device gone
        fake_client.list_devices_result.emit([other_device])
        assert fake_client.apply_policy_calls == []


class TestHIDRemovalCancelsScheduledLock:
    """Unplugging a HID device during the notification delay must abort the
    deferred screen lock and drop the device from the pending set, so it is
    neither locked for nor auto-allowed afterwards."""

    _RULE = (
        'block id 1234:abcd serial "" name "Test Keyboard" '
        'hash "abc123" parent-hash "" via-port "1-1" '
        'with-interface 03:00:00 with-connect-type hotplug'
    )

    def test_remove_before_lock_cancels_lock(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})
        assert tray_app._engine._hid_pending_devices == {1}
        assert tray_app._hid_lock_timer.isActive()

        fake_client.device_presence_changed.emit(1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), self._RULE, {})
        assert tray_app._engine._hid_pending_devices == set()
        # A stopped single-shot timer can never fire — the lock is aborted.
        assert not tray_app._hid_lock_timer.isActive()
        assert fake_screensaver.lock_calls == 0

    def test_remove_one_of_several_keeps_lock(self, tray_app, fake_client, fake_screensaver) -> None:
        """With two HID devices pending, removing one keeps the lock scheduled."""
        other = (
            'block id 5678:ef01 serial "" name "Other Keyboard" '
            'hash "def456" parent-hash "" via-port "2-1" '
            'with-interface 03:00:00 with-connect-type hotplug'
        )
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})
        fake_client.device_presence_changed.emit(2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), other, {})
        assert tray_app._engine._hid_pending_devices == {1, 2}

        fake_client.device_presence_changed.emit(1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), self._RULE, {})
        assert tray_app._engine._hid_pending_devices == {2}
        assert tray_app._hid_lock_timer.isActive()
        tray_app._hid_lock_timer.stop()  # don't leak a 5 s timer into later tests

    def test_removed_device_not_allowed_on_later_lock(self, tray_app, fake_client, fake_screensaver) -> None:
        """A removed device must not be auto-allowed if the screen locks later."""
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), self._RULE, {})

        tray_app._engine.on_screensaver_locked(True)
        assert fake_client.apply_policy_calls == []


# ---------------------------------------------------------------------------
# HID allow on screen lock
# ---------------------------------------------------------------------------


class TestHIDAllowOnScreenLock:
    """Pending HID devices must be allowed when the screen locks so the user
    can unlock with the newly-attached keyboard."""

    def test_allows_pending_hid_devices_on_lock(self, tray_app, fake_client, fake_screensaver) -> None:
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True
        tray_app._engine.on_screensaver_locked(True)
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert tray_app._engine._hid_pending_devices == set()

    def test_arms_only_one_pending_device(self, tray_app, fake_client, fake_screensaver) -> None:
        """At most one unverified keyboard may be live behind a lock (§6.9)."""
        identities = _wait_for_lock(tray_app, 1, 2, 3)
        fake_screensaver._active = True
        tray_app._engine.on_screensaver_locked(True)

        assert len(fake_client.apply_policy_calls) == 1
        assert fake_client.apply_policy_calls[0][1] == DeviceTarget.ALLOW
        del identities[fake_client.apply_policy_calls[0][0]]
        assert tray_app._engine._screensaver_pending_devices == set(identities.values())

    def test_no_pending_no_action(self, tray_app, fake_client) -> None:
        tray_app._engine._hid_pending_devices = set()
        tray_app._engine.on_screensaver_locked(True)
        assert fake_client.apply_policy_calls == []

    def test_does_not_fire_on_unlock(self, tray_app, fake_client) -> None:
        _wait_for_lock(tray_app, 1)
        tray_app._engine.on_screensaver_locked(False)
        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == {1}  # preserved for next lock

    def test_arms_one_of_several_pending_ids(self, tray_app, fake_client, fake_screensaver) -> None:
        identities = _wait_for_lock(tray_app, 1, 2)
        fake_screensaver._active = True
        tray_app._engine.on_screensaver_locked(True)
        assert len(fake_client.apply_policy_calls) == 1
        call = fake_client.apply_policy_calls[0]
        assert call[1] is DeviceTarget.ALLOW
        assert call[2] is Persistence.UNCHANGED
        del identities[call[0]]
        assert tray_app._engine._screensaver_pending_devices == set(identities.values())


# ---------------------------------------------------------------------------
# An active screen is not yet a lock
# ---------------------------------------------------------------------------


class TestAllowOnlyBehindAConfirmedLock:
    """"Active" can mean a screen that any key brings back.

    KDE has a grace period after an idle lock, GNOME can show its lock screen
    without locking, and the other lockers can blank first and lock later.  A
    keyboard that is allowed then opens the session with its first key press.
    """

    @staticmethod
    def _queue_before_the_lock(app, client, screensaver) -> None:
        _wait_for_lock(app, 1)
        screensaver._active = True
        screensaver.active_changed.emit(True)

    @staticmethod
    def _insert_behind_the_lock(app, client, screensaver) -> None:
        screensaver._active = True
        screensaver.active_changed.emit(True)
        client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                            _make_hid_device(1).raw_rule, {})

    @staticmethod
    def _find_in_a_snapshot(app, client, screensaver) -> None:
        _wait_for_lock(app, 1)
        screensaver._active = True
        client.list_devices_result.emit([_make_hid_device(1)])

    WAYS = pytest.mark.parametrize("way", [_queue_before_the_lock, _insert_behind_the_lock, _find_in_a_snapshot],
                                   ids=["waiting", "inserted", "snapshot"])

    @WAYS
    def test_nothing_is_allowed_before_the_answer(self, way, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver.confirms = None
        way(tray_app, fake_client, fake_screensaver)
        assert fake_client.apply_policy_calls == []

        fake_screensaver.lock_confirmed.emit(True)
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert list(tray_app._engine._locked_allows) == [dialog_identity(_make_hid_device(1))]

    @WAYS
    def test_a_screen_that_is_not_locked_defers_to_the_unlock(self, way, tray_app, fake_client,
                                                              fake_screensaver) -> None:
        fake_screensaver.confirms = False
        way(tray_app, fake_client, fake_screensaver)

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == set()
        assert tray_app._engine._screensaver_pending_devices == {dialog_identity(_make_hid_device(1))}

    @WAYS
    def test_an_unlock_before_the_answer_prompts(self, way, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver.confirms = None
        way(tray_app, fake_client, fake_screensaver)

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)
        assert set(tray_app._open_dialogs) == {1}

        fake_screensaver.lock_confirmed.emit(True)
        assert fake_client.apply_policy_calls == []

    def test_a_keyboard_that_appeared_meanwhile_counts(self, tray_app, fake_client, fake_screensaver,
                                                       mocker) -> None:
        """The answer can take seconds, so the inventory is read after it."""
        inventory = mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[])
        fake_screensaver.confirms = None
        self._insert_behind_the_lock(tray_app, fake_client, fake_screensaver)

        inventory.return_value = [TestArmingAndExemption._input("9-9")]
        fake_screensaver.lock_confirmed.emit(True)

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._screensaver_pending_devices == {dialog_identity(_make_hid_device(1))}

    def test_a_device_unplugged_before_the_answer_is_not_allowed(self, tray_app, fake_client,
                                                                 fake_screensaver) -> None:
        fake_screensaver.confirms = None
        self._insert_behind_the_lock(tray_app, fake_client, fake_screensaver)
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK),
                                                 _make_hid_device(1).raw_rule, {})

        fake_screensaver.lock_confirmed.emit(True)

        assert fake_client.apply_policy_calls == []

    def test_a_number_without_a_device_is_not_allowed(self, tray_app, fake_client, fake_screensaver) -> None:
        """Without the device the unlock could not find what to revoke."""
        fake_screensaver._active = True
        tray_app._engine._hid_pending_devices = {7}

        fake_screensaver.lock_confirmed.emit(True)

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._locked_allows == {}
        assert tray_app._engine._hid_pending_devices == set()

    def test_a_late_answer_does_not_allow_on_an_unlocked_screen(self, tray_app, fake_client,
                                                                fake_screensaver) -> None:
        """The answer belongs to a lock that has ended; the keyboard waits for the next one."""
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = False

        fake_screensaver.lock_confirmed.emit(True)

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == {1}

    def test_an_allow_is_revoked_whatever_the_known_rules_say(self, tray_app, fake_client,
                                                              fake_screensaver) -> None:
        """The rule may be gone by now: nothing reports one that is removed with
        `usbguard remove-rule`."""
        rule = _make_hid_device(1).raw_rule
        fake_client.list_rules_result.emit([(5, rule.replace("block", "allow", 1))])

        self._insert_behind_the_lock(tray_app, fake_client, fake_screensaver)

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert list(tray_app._engine._locked_allows) == [dialog_identity(_make_hid_device(1))]

    def test_one_confirmation_allows_one_keyboard(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver.confirms = None
        _wait_for_lock(tray_app, 1, 2)
        fake_screensaver._active = True

        fake_screensaver.lock_confirmed.emit(True)

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert len(tray_app._engine._screensaver_pending_devices) == 1

    def test_a_late_answer_arms_one_keyboard_only(self, tray_app, fake_client, fake_screensaver) -> None:
        """Two keyboards ask for two confirmations."""
        fake_screensaver.confirms = None
        self._insert_behind_the_lock(tray_app, fake_client, fake_screensaver)
        fake_client.device_presence_changed.emit(2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                                 _make_hid_device(2).raw_rule.replace("1-1", "1-2"), {})

        fake_screensaver.lock_confirmed.emit(True)
        fake_screensaver.lock_confirmed.emit(True)

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]


class TestAllowRefusedBehindTheLock:
    """The strict polkit policy lets only the wheel group act without a password."""

    @staticmethod
    def _allow_behind_the_lock(app, client, screensaver) -> str:
        screensaver._active = True
        screensaver.active_changed.emit(True)
        client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                            _make_hid_device(1).raw_rule, {})
        assert client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        client.apply_policy_calls.clear()
        return dialog_identity(_make_hid_device(1))

    def test_the_keyboard_is_prompted_for_at_unlock(self, tray_app, fake_client, fake_screensaver) -> None:
        """There is nothing to revoke, and no warning about a device that was never active."""
        self._allow_behind_the_lock(tray_app, fake_client, fake_screensaver)

        fake_client.apply_failed.emit(1, "allow", "Not authorized.", True)
        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], [_make_hid_device(1)])

        assert fake_client.apply_policy_calls == []
        assert set(tray_app._open_dialogs) == {1}
        assert tray_app._quarantine_dialogs == {}

    @pytest.mark.parametrize(("number", "action", "refused"), [
        (1, "allow", False), (2, "allow", True), (1, "block", True),
    ], ids=["unclear error", "another device", "refused block"])
    def test_what_may_be_active_is_still_revoked(self, tray_app, fake_client, fake_screensaver, number, action,
                                                 refused) -> None:
        identity = self._allow_behind_the_lock(tray_app, fake_client, fake_screensaver)

        fake_client.apply_failed.emit(number, action, "No reply.", refused)

        assert list(tray_app._engine._locked_allows) == [identity]

    def test_a_refusal_after_the_unlock_leaves_the_running_review_alone(self, tray_app, fake_client,
                                                                        fake_screensaver) -> None:
        identity = self._allow_behind_the_lock(tray_app, fake_client, fake_screensaver)
        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

        fake_client.apply_failed.emit(1, "allow", "Not authorized.", True)

        assert list(tray_app._engine._locked_allows) == [identity]


# ---------------------------------------------------------------------------
# HID auto-allow from list_devices_result requires a locked screen
# ---------------------------------------------------------------------------


class TestHIDAllowRequiresLockedScreen:
    """A pending HID device may only be auto-allowed from a list_devices
    result while the screen is actually locked — that is the moment a
    newly-attached keyboard is safe to activate (unlocking requires a
    password).  While the screen is still unlocked the device must stay
    pending for the deferred lock (on_screensaver_locked).

    Regression: a list_devices_result arriving during the 5 s lock delay
    window (e.g. the unlock deferred-summary check) used to allow the
    keyboard while the screen was unlocked and then skip the lock entirely
    because the pending set was empty — handing an attacker's keyboard
    keystrokes on an unlocked session.
    """

    _RULE_NON_HID = (
        'block id 04f2:b2ea serial "" name "Test Camera" '
        'hash "cam123" parent-hash "" via-port "1-2" '
        "with-interface 0e:01:00 with-connect-type hotplug"
    )

    def test_does_not_allow_pending_hid_while_screen_unlocked(self, tray_app, fake_client, fake_screensaver) -> None:
        """Screen unlocked + list_devices_result: pending HID stays pending and blocked."""
        device = _make_hid_device(1)
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = False  # screen is unlocked

        fake_client.list_devices_result.emit([device])

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == {1}  # still pending for the lock

    def test_arms_only_one_device_from_a_snapshot(self, tray_app, fake_client, fake_screensaver) -> None:
        """The safety net obeys the same one-armed-device bound as the lock path."""
        _wait_for_lock(tray_app, 1, 2)
        fake_screensaver._active = True

        fake_client.list_devices_result.emit([_make_hid_device(1), _make_hid_device(2)])

        assert len(fake_client.apply_policy_calls) == 1
        assert len(tray_app._engine._screensaver_pending_devices) == 1

    def test_failed_snapshot_leaves_the_pending_hid_set_alone(self, tray_app, fake_client, fake_screensaver) -> None:
        """`None` is a failed query, not an empty bus: the safety net must not
        touch the pending set — the devices may still be there."""
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True  # locked: a real snapshot would have allowed

        fake_client.list_devices_result.emit(None)

        assert tray_app._engine._hid_pending_devices == {1}
        assert fake_client.apply_policy_calls == []

    def test_race_hid_inserted_during_unlock_check(self, tray_app, fake_client, fake_screensaver) -> None:
        """End-to-end repro of the unlock-window race:

        1. screen locked, non-HID device A inserted  -> deferred
        2. screen unlocks                            -> deferred-summary check starts (list_devices in flight)
        3. attacker's keyboard B inserted while that result is in flight
        4. the in-flight result arrives (screen still unlocked)

        B must stay blocked+pending; A gets its deferred prompt.  B is only
        allowed once the deferred lock actually happens.
        """
        # 1. Screen locked, non-HID device A inserted -> deferred.
        fake_screensaver._active = True
        fake_client.device_presence_changed.emit(
            10, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE_NON_HID, {}
        )
        camera = dialog_identity(Device.from_dbus(10, self._RULE_NON_HID))
        assert tray_app._engine._screensaver_pending_devices == {camera}

        # 2. Screen unlocks -> unlock cycle registered, its fetch in flight.
        fake_screensaver._active = False
        tray_app._engine.on_screensaver_unlocked(False)
        assert tray_app._engine._pending_unlock_cycles == {0: {camera}}

        # 3. Attacker's keyboard B inserted while the result is in flight.
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
            'block id 1234:abcd serial "" name "Test Keyboard" '
            'hash "abc123" parent-hash "" via-port "1-1" '
            "with-interface 03:00:00 with-connect-type hotplug",
            {},
        )
        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()  # don't let the 5 s lock timer fire in-test

        # 4. In-flight result arrives; the screen is still unlocked.
        device_a = Device.from_dbus(10, self._RULE_NON_HID)
        device_b = _make_hid_device(1)
        fake_client.list_devices_correlated.emit(0, [device_a, device_b])

        # B must stay blocked and pending — the pre-fix code allowed it here.
        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == {1}
        # A still gets its deferred prompt.
        assert 10 in tray_app._open_dialogs

        # 5. The deferred lock happens -> B is allowed (the safe path).
        fake_screensaver._active = True
        tray_app._engine.on_screensaver_locked(True)
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

        for dialog in list(tray_app._open_dialogs.values()):
            dialog.close()


# ---------------------------------------------------------------------------
# Overlapping screensaver-unlock summary cycles
# ---------------------------------------------------------------------------


class TestOverlappingUnlockCycles:
    """The screensaver-unlock pending-id state must not be a single
    overwritable slot.

    Repro:
    1. Screen locked, device A inserted while away -> deferred.
    2. Screen unlocks -> list_devices() fired for A (R1 in flight).
    3. Before R1 returns, the screen locks again and device B is inserted
       while locked -> deferred.
    4. Screen unlocks again -> list_devices() fired for B (R2 in flight).
    5. R1 arrives (FIFO) -> must resolve against A, not whatever the latest
       pending set happens to be.
    6. R2 arrives -> must resolve against B, and must not have been dropped
       by R1 already consuming (and clearing) a shared single slot.
    """

    _RULE_A = (
        'block id 04f2:b2ea serial "" name "Device A" '
        'hash "aaa111" parent-hash "" via-port "1-2" '
        "with-interface 0e:01:00 with-connect-type hotplug"
    )
    _RULE_B = (
        'block id 04f2:b2eb serial "" name "Device B" '
        'hash "bbb222" parent-hash "" via-port "1-3" '
        "with-interface 0e:01:00 with-connect-type hotplug"
    )

    def test_two_overlapping_unlock_cycles_both_get_prompted(self, tray_app, fake_client, fake_screensaver) -> None:
        device_a = Device.from_dbus(10, self._RULE_A)
        device_b = Device.from_dbus(20, self._RULE_B)

        # 1. Screen locked, device A inserted while away -> deferred.
        tray_app._engine._screensaver_pending_devices = {dialog_identity(device_a)}

        # 2. Screen unlocks -> cycle 0 registered, its fetch in flight.
        tray_app._engine.on_screensaver_unlocked(False)
        assert fake_client.fetch_devices_calls == [0]

        # 3. Screen locks again; device B inserted while locked -> deferred.
        #    Cycle 0's fetch is still "in flight" (its result has not arrived).
        tray_app._engine._screensaver_pending_devices = {dialog_identity(device_b)}

        # 4. Screen unlocks again -> cycle 1 registered and fetched, before
        #    cycle 0 resolved.
        tray_app._engine.on_screensaver_unlocked(False)
        assert fake_client.fetch_devices_calls == [0, 1]

        # 5. Cycle 0's answer arrives first, carrying the snapshot taken for
        #    that request — must surface A's prompt.
        fake_client.list_devices_correlated.emit(0, [device_a])
        assert 10 in tray_app._open_dialogs, "A's deferred prompt must not be dropped"

        # 6. Cycle 1's answer arrives — must surface B's prompt too.
        fake_client.list_devices_correlated.emit(1, [device_a, device_b])
        assert 20 in tray_app._open_dialogs, "B's deferred prompt must not be dropped"

        for dialog in list(tray_app._open_dialogs.values()):
            dialog.close()

    def test_failed_result_does_not_consume_the_cycle(self, tray_app, fake_client, fake_screensaver) -> None:
        """An empty snapshot — the fetch fast-failed while the daemon was
        disconnected, or hit a DBusError — must not consume the registered
        cycle: it stays put so it can be retried."""
        device_a = Device.from_dbus(10, self._RULE_A)

        tray_app._engine._screensaver_pending_devices = {dialog_identity(device_a)}
        tray_app._engine.on_screensaver_unlocked(False)
        assert fake_client.fetch_devices_calls == [0]

        # The in-flight fetch fails (e.g. daemon briefly disconnected):
        # an empty snapshot arrives for cycle 0.
        fake_client.list_devices_correlated.emit(0, None)
        assert 10 not in tray_app._open_dialogs
        assert tray_app._engine._pending_unlock_cycles == {0: {dialog_identity(device_a)}}, (
            "a failed result must not consume the registered cycle"
        )

        # The retry's answer surfaces A's prompt after all:
        fake_client.list_devices_correlated.emit(0, [device_a])
        assert 10 in tray_app._open_dialogs
        assert tray_app._engine._pending_unlock_cycles == {}

        for dialog in list(tray_app._open_dialogs.values()):
            dialog.close()

    def test_stale_ids_dropped_when_device_gone(self, tray_app, fake_client, fake_screensaver) -> None:
        """If the deferred device is gone by the time the snapshot arrives
        (unplugged during the failed window), the stale entry is resolved and
        dropped without prompting."""
        tray_app._engine._screensaver_pending_devices = {dialog_identity(Device.from_dbus(10, self._RULE_A))}
        tray_app._engine.on_screensaver_unlocked(False)

        fake_client.list_devices_correlated.emit(0, None)
        # Next real snapshot does not contain A (it was unplugged):
        fake_client.list_devices_correlated.emit(0, [Device.from_dbus(30, self._RULE_B)])

        assert 10 not in tray_app._open_dialogs
        assert tray_app._engine._pending_unlock_cycles == {}


# ---------------------------------------------------------------------------
# HID handling when screen lock is inhibited
# ---------------------------------------------------------------------------


class TestHIDWhenLockInhibited:
    """When a logind idle/block inhibitor is active, HID devices must not get
    auto-allow+lock treatment — doing so would hand an attached-keyboard
    attacker typed input with no password prompt to gate it. Instead the
    device must go through the same prompt path as the 'Disable special HID
    device treatment' setting."""

    def test_hid_insert_triggers_prompt_when_inhibited(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        fake_screensaver._inhibited = True

        fake_client.device_presence_changed.emit(
            1, 1, int(DeviceTarget.BLOCK),
            'block id 1234:abcd serial "" name "Test Keyboard" '
            'hash "abc123" parent-hash "" via-port "1-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        assert set(tray_app._open_dialogs) == {1}
        assert fake_client.apply_policy_calls == []
        assert fake_screensaver.lock_calls == 0
        assert tray_app._engine._hid_pending_devices == set()

    def test_hid_insert_auto_allows_when_not_inhibited(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        """Regression guard: the inhibit check must not break the default HID path."""
        fake_screensaver._inhibited = False

        fake_client.device_presence_changed.emit(
            1, 1, int(DeviceTarget.BLOCK),
            'block id 1234:abcd serial "" name "Test Keyboard" '
            'hash "abc123" parent-hash "" via-port "1-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        # No rule allows the device → lock is scheduled (after a
        # short delay so the warning notification can be read) but device stays
        # blocked until the lock completes.
        assert 1 in tray_app._engine._hid_pending_devices
        assert fake_client.apply_policy_calls == []
        qtbot.waitUntil(lambda: fake_screensaver.lock_calls == 1, timeout=8000)

    def test_hid_insert_behind_the_lock_ignores_the_inhibitor(self, tray_app, fake_client, fake_screensaver) -> None:
        """The screen is locked already, so there is no wish against locking left to
        respect, and the password gate is in place.  Without the allow, a package
        update would lock out an owner who returns through a KVM switch."""
        fake_screensaver._inhibited = True
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                                 _make_hid_device().raw_rule, {})

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert dialog_identity(_make_hid_device()) in tray_app._engine._locked_allows, "the unlock must revoke it"


# ---------------------------------------------------------------------------
# HID permanently allowed devices
# ---------------------------------------------------------------------------


class TestHIDPermanentlyAllowed:
    """Permanently allowed HID devices must NOT trigger screen lock.

    USBGuard reports the INSERT as blocked before it applies its rules.  The
    app reads the same rules, so it can tell that the allow is on its way.
    """

    ALLOW_RULE = _make_hid_device().raw_rule.replace("block", "allow", 1)

    def test_allowed_hid_skipped_when_target_allow(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        """When target=ALLOW, the device is skipped entirely (existing behaviour)."""
        fake_client.device_presence_changed.emit(
            1, 1, int(DeviceTarget.ALLOW),
            'block id 1234:abcd serial "" name "Test Keyboard" '
            'hash "abc123" parent-hash "" via-port "1-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        assert tray_app._engine._hid_pending_devices == set()
        assert fake_screensaver.lock_calls == 0

    def test_allowed_hid_skipped_when_a_rule_allows_it(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        """A HID device that a permanent rule allows must not trigger the
        screen lock, even though target=BLOCK."""
        fake_client.list_rules_result.emit([(1, self.ALLOW_RULE)])

        fake_client.device_presence_changed.emit(
            1, 1, int(DeviceTarget.BLOCK),
            'block id 1234:abcd serial "" name "Test Keyboard" '
            'hash "abc123" parent-hash "" via-port "1-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        assert tray_app._engine._hid_pending_devices == set()
        assert fake_screensaver.lock_calls == 0
        assert fake_client.apply_policy_calls == []

    def test_a_rule_for_another_device_does_not_stop_the_lock(self, tray_app, fake_client, fake_screensaver,
                                                              qtbot) -> None:
        fake_client.list_rules_result.emit([(1, self.ALLOW_RULE.replace("abc123", "other_hash"))])

        fake_client.device_presence_changed.emit(
            1, 1, int(DeviceTarget.BLOCK),
            'block id 1234:abcd serial "" name "Test Keyboard" '
            'hash "abc123" parent-hash "" via-port "1-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        assert 1 in tray_app._engine._hid_pending_devices
        qtbot.waitUntil(lambda: fake_screensaver.lock_calls == 1, timeout=8000)

    def test_allowed_hid_empty_hash_not_matched(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        """A device with an empty hash (malformed rule) must not pass for the
        one that a rule allows."""
        fake_client.list_rules_result.emit([(1, self.ALLOW_RULE)])

        fake_client.device_presence_changed.emit(
            1, 1, int(DeviceTarget.BLOCK),
            'block id 1234:abcd serial "" name "No Hash" '
            'hash "" parent-hash "" via-port "1-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        assert 1 in tray_app._engine._hid_pending_devices
        qtbot.waitUntil(lambda: fake_screensaver.lock_calls == 1, timeout=8000)

    def test_blocked_hid_device_still_triggers_lock(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        """Regression guard: a blocked HID device (no allow rule) triggers the
        screen lock immediately."""
        fake_client.device_presence_changed.emit(
            2, 1, int(DeviceTarget.BLOCK),
            'block id 5678:ef01 serial "" name "Unknown Keyboard" '
            'hash "def456" parent-hash "" via-port "2-1" '
            'with-interface 03:00:00 with-connect-type hotplug',
            {},
        )

        assert 2 in tray_app._engine._hid_pending_devices
        qtbot.waitUntil(lambda: fake_screensaver.lock_calls == 1, timeout=8000)

    @pytest.mark.parametrize(("rules", "rule_id", "asks"), [
        ([], 5, True),
        ([(5, ALLOW_RULE)], 5, False),
        ([], 0, False),
        ([], -1, False),
    ], ids=["unknown-rule", "known-rule", "no-rule", "temporary-rule"])
    def test_an_allow_by_an_unknown_rule_asks_for_the_rules(self, tray_app, fake_client, rules, rule_id: int,
                                                            asks: bool) -> None:
        """The next insertion is skipped only if the rules are up to date.
        -1 is UINT32_MAX (a temporary rule) through the signed signal."""
        fake_client.list_rules_result.emit(rules)
        before = fake_client.list_rules_calls

        fake_client.device_policy_changed.emit(1, int(DeviceTarget.BLOCK), int(DeviceTarget.ALLOW),
                                               self.ALLOW_RULE, rule_id, {})

        assert fake_client.list_rules_calls - before == asks

    def _insert_what_an_old_rule_allows(self, fake_client) -> None:
        fake_client.list_rules_result.emit([(1, self.ALLOW_RULE)])
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                                 _make_hid_device().raw_rule, {})

    def test_a_keyboard_that_an_old_rule_allowed_is_handled_after_all(self, tray_app, fake_client, mocker) -> None:
        """The rule was removed on the command line.  The only keyboard must not
        stay blocked without a word until it is plugged in once more."""
        show = mocker.patch.object(tray_app._tray, "showMessage")
        self._insert_what_an_old_rule_allows(fake_client)
        assert tray_app._engine._hid_pending_devices == set()

        fake_client.list_rules_result.emit([])

        assert tray_app._engine._hid_pending_devices == {1}
        assert [call.args[0] for call in show.call_args_list] == [HID_ATTACHED_NOTICE_TITLE]
        fake_client.list_rules_result.emit([])
        assert show.call_count == 1

    def test_a_failed_answer_about_the_rules_is_not_the_answer(self, tray_app, fake_client) -> None:
        self._insert_what_an_old_rule_allows(fake_client)

        fake_client.list_rules_result.emit(None)
        assert tray_app._engine._hid_pending_devices == set()

        fake_client.list_rules_result.emit([])
        assert tray_app._engine._hid_pending_devices == {1}

    @pytest.mark.parametrize("event", ["still allowed", "allowed by the daemon", "unplugged", "daemon restarted"])
    def test_a_keyboard_that_is_settled_is_not_handled_again(self, tray_app, fake_client, event) -> None:
        self._insert_what_an_old_rule_allows(fake_client)
        if event == "still allowed":
            fake_client.list_rules_result.emit([(1, self.ALLOW_RULE)])
        elif event == "allowed by the daemon":
            fake_client.device_policy_changed.emit(1, int(DeviceTarget.BLOCK), int(DeviceTarget.ALLOW),
                                                   self.ALLOW_RULE, 1, {})
        elif event == "unplugged":
            fake_client.device_presence_changed.emit(1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK),
                                                     _make_hid_device().raw_rule, {})
        else:
            fake_client.connection_changed.emit(False)

        fake_client.list_rules_result.emit([])

        assert tray_app._engine._hid_pending_devices == set()

    def test_an_insertion_asks_for_the_rules(self, tray_app, fake_client) -> None:
        """No signal tells of a rule that was added or removed on the command line."""
        before = fake_client.list_rules_calls

        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.ALLOW),
                                                 self.ALLOW_RULE, {})

        assert fake_client.list_rules_calls == before + 1


# ---------------------------------------------------------------------------
# Lock availability: all allow/deny functionality must be disabled when the
# screen cannot be locked — allowing a keyboard without the lock-first
# guarantee is exactly the attack this app exists to prevent.
# ---------------------------------------------------------------------------


class TestArmingAndExemption:
    """Slice 4: arm only a possible only-keyboard, exempt only a proven one."""

    @staticmethod
    def _input(port: str | None, *, keyboard: bool = True,
               touchscreen: bool = False) -> InputNode:
        return InputNode(
            node=f"input-{port or 'internal'}-{int(keyboard)}{int(touchscreen)}",
            name="Kbd" if keyboard else "Touchscreen",
            bus=0x0003,
            usb_port=port,
            is_keyboard=keyboard,
            is_pointer=False,
            is_touchscreen=touchscreen,
        )

    def _arm_while_locked(self, tray_app, fake_client, fake_screensaver, mocker, *,
                          baseline: list[InputNode] | None = None,
                          arming: list[InputNode] | None = None,
                          unlock: list[InputNode] | None = None,
                          arming_fails: bool = False) -> Device:
        reads: list[list[InputNode] | None] = [baseline or [], arming or [], unlock or []]
        if arming_fails:
            reads[1] = None
        mocker.patch("usbguard_gui.decision.read_input_inventory", side_effect=reads)
        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)  # takes the baseline

        device = _make_hid_device(1)
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        assert (1, DeviceTarget.ALLOW, Persistence.UNCHANGED) in fake_client.apply_policy_calls

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)  # reads the unlock inventory
        return device

    def _resolve(self, tray_app, fake_client, device: Device) -> list:
        seen: list = []
        tray_app._engine.quarantine_opened.connect(seen.append)
        cycle_id = fake_client.fetch_devices_calls[-1]
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        return seen

    def test_another_live_input_gets_the_short_confirm_prompt(self, tray_app, fake_client,
                                                              fake_screensaver, mocker) -> None:
        fake_screensaver._active = False
        mocker.patch("usbguard_gui.decision.read_input_inventory",
                     return_value=[self._input("9-9")])

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )

        assert 1 in tray_app._open_dialogs
        assert tray_app._open_dialogs[1]._remaining == CONFIRM_PROMPT_TIMEOUT
        assert tray_app._engine._hid_pending_devices == set()
        assert not tray_app._hid_lock_timer.isActive()
        tray_app._open_dialogs[1].close()

    def test_no_other_input_keeps_the_lock_flow(self, tray_app, fake_client, fake_screensaver, mocker) -> None:
        fake_screensaver._active = False
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[])

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )

        assert tray_app._engine._hid_pending_devices == {1}
        assert tray_app._hid_lock_timer.isActive()
        tray_app._hid_lock_timer.stop()

    def test_a_locked_insert_with_another_keyboard_is_deferred_not_allowed(
            self, tray_app, fake_client, fake_screensaver, mocker) -> None:
        fake_screensaver._active = True
        mocker.patch("usbguard_gui.decision.read_input_inventory",
                     return_value=[self._input("9-9")])

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )

        assert fake_client.apply_policy_calls == []
        assert dialog_identity(_make_hid_device()) in tray_app._engine._screensaver_pending_devices

    def test_a_locked_insert_with_no_other_keyboard_arms(self, tray_app, fake_client,
                                                         fake_screensaver, mocker) -> None:
        fake_screensaver._active = True
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[])

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert dialog_identity(_make_hid_device(1)) in tray_app._engine._locked_allows

    def test_a_second_locked_insert_is_deferred(self, tray_app, fake_client,
                                                fake_screensaver, mocker) -> None:
        fake_screensaver._active = True
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[])

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )
        fake_client.device_presence_changed.emit(
            2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(2).raw_rule, {}
        )

        assert [c for c in fake_client.apply_policy_calls if c[1] is DeviceTarget.ALLOW] == [
            (1, DeviceTarget.ALLOW, Persistence.UNCHANGED)
        ]
        assert dialog_identity(_make_hid_device()) in tray_app._engine._screensaver_pending_devices

    def test_the_only_keyboard_is_exempt_and_re_allowed(self, tray_app, fake_client,
                                                        fake_screensaver, mocker) -> None:
        device = self._arm_while_locked(
            tray_app, fake_client, fake_screensaver, mocker,
            baseline=[], arming=[], unlock=[self._input("1-1")],
        )

        assert self._resolve(tray_app, fake_client, device) == []
        assert fake_client.apply_policy_calls[-1] == (1, DeviceTarget.ALLOW, Persistence.UNCHANGED), \
            "the exemption restores the allow that the quarantine blocked"

    def test_a_vanished_baseline_keyboard_denies_the_exemption(self, tray_app) -> None:
        from usbguard_gui.decision import _LockedAllow, _UnlockReview

        record = _LockedAllow(1, "identity", "1-1", False)
        review = _UnlockReview(
            {"identity": record},
            inventory=[self._input("1-1")],
            baseline=[self._input("9-9")],
        )

        assert tray_app._engine._may_exempt(record, review) is False

    def test_a_touchscreen_denies_the_exemption(self, tray_app, fake_client,
                                                fake_screensaver, mocker) -> None:
        device = self._arm_while_locked(
            tray_app, fake_client, fake_screensaver, mocker,
            baseline=[], arming=[], unlock=[self._input("1-1"), self._input(None, keyboard=False, touchscreen=True)],
        )

        entries = self._resolve(tray_app, fake_client, device)
        assert [e.number for e in entries] == [1]
        assert entries[0].compromised is False, "another keyboard is not evidence the password leaked"

    def test_an_unverified_arming_cycle_denies_the_exemption(self, tray_app, fake_client,
                                                             fake_screensaver, mocker) -> None:
        device = self._arm_while_locked(
            tray_app, fake_client, fake_screensaver, mocker,
            baseline=[], unlock=[self._input("1-1")], arming_fails=True,
        )

        entries = self._resolve(tray_app, fake_client, device)
        assert [e.number for e in entries] == [1]
        assert entries[0].compromised is True, "an unverified cycle must warn about the password"

    def test_exemption_resolves_an_older_quarantine_entry(self, tray_app, fake_client,
                                                          fake_screensaver, mocker) -> None:
        device = self._arm_while_locked(
            tray_app, fake_client, fake_screensaver, mocker,
            baseline=[], arming=[], unlock=[self._input("1-1")],
        )
        engine = tray_app._engine
        key = quarantine_key(device)
        engine._quarantined[key] = QuarantineEntry(
            key=key, number=1, name="Old", device_id="1234:abcd", port="1-1",
            parent_hash="", raw_rule=device.raw_rule,
        )
        closed: list = []
        engine.quarantine_closed.connect(closed.append)

        assert self._resolve(tray_app, fake_client, device) == []

        assert key not in engine._quarantined
        assert closed == [key]

    def test_disabling_treatment_prompts_a_pending_hid(self, tray_app, fake_client,
                                                       fake_screensaver) -> None:
        fake_screensaver._active = False
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )
        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()

        tray_app._on_disable_hid_toggled(True)

        assert tray_app._engine._hid_pending_devices == set()
        assert 1 in tray_app._open_dialogs, "the pending device is prompted, not allowed behind a lock"
        tray_app._open_dialogs[1].close()

    def test_availability_loss_before_lock_defers_pending_hid(self, tray_app, fake_client,
                                                              fake_screensaver) -> None:
        fake_screensaver._active = False
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), _make_hid_device(1).raw_rule, {}
        )
        tray_app._hid_lock_timer.stop()
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)

        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        assert fake_client.apply_policy_calls == []
        assert dialog_identity(_make_hid_device()) in tray_app._engine._screensaver_pending_devices

    def test_the_quarantine_map_is_capped(self, tray_app, mocker) -> None:
        mocker.patch("usbguard_gui.decision.MAX_QUARANTINED", 2)
        engine = tray_app._engine
        closed: list = []
        engine.quarantine_closed.connect(closed.append)

        for number in (1, 2, 3):
            rule = _make_hid_device(number).raw_rule.replace('hash "abc123"', f'hash "h{number}"')
            engine._quarantine(Device.from_dbus(number, rule))

        assert len(engine._quarantined) == 2
        assert closed == [quarantine_key(Device.from_dbus(
            1, _make_hid_device(1).raw_rule.replace('hash "abc123"', 'hash "h1"')))]

        for key in list(engine._quarantined):
            engine._resolve_quarantine(key)


class TestRuleMatchSuppression:
    """A permanent deny rule above a HID device kills the automatic flow.

    Rules are first-match-wins, so a matching block must not be overridden by
    the anti-lockout allow.  The device still prompts (or is deferred at
    unlock) -- it is never silently allowed.
    """

    def _ruleset(self, tray_app, rules: list[tuple[int, str]]) -> None:
        tray_app._engine.on_list_rules_result(rules)

    def _insert(self, fake_client, rule: str) -> None:
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), rule, {})

    def test_a_matching_block_rule_suppresses_the_flow(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver._active = False
        rule = _make_hid_device(1).raw_rule
        self._ruleset(tray_app, [(1, rule)])

        self._insert(fake_client, rule)

        assert tray_app._engine._hid_pending_devices == set()
        assert not tray_app._hid_lock_timer.isActive()
        assert 1 in tray_app._open_dialogs, "the device prompts instead of being auto-allowed"
        assert fake_client.apply_policy_calls == []
        tray_app._open_dialogs[1].close()

    def test_a_non_matching_block_rule_does_not_suppress(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver._active = False
        rule = _make_hid_device(1).raw_rule
        other = rule.replace("1234:abcd", "9999:0000")
        self._ruleset(tray_app, [(1, other)])

        self._insert(fake_client, rule)

        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()

    def test_no_ruleset_yet_does_not_suppress(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver._active = False

        self._insert(fake_client, _make_hid_device(1).raw_rule)

        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()

    def test_a_failed_read_keeps_the_ruleset(self, tray_app) -> None:
        deny = _make_hid_device(1).raw_rule
        allow = deny.replace("block ", "allow ", 1)
        self._ruleset(tray_app, [(1, deny), (2, allow)])
        assert tray_app._engine._ruleset == [(1, deny), (2, allow)]

        tray_app._engine.on_list_rules_result(None)

        assert tray_app._engine._ruleset == [(1, deny), (2, allow)], "a failed read is not an empty ruleset"

    # --- a permanent allow: the daemon acts by itself, so the flow stays out --

    ALLOW = _make_hid_device(1).raw_rule.replace("block ", "allow ", 1)
    ELSEWHERE = ALLOW.replace('via-port "1-1"', 'via-port "1-2"')

    def test_a_known_keyboard_on_another_port_takes_the_flow(self, tray_app, fake_client) -> None:
        """Its rule names the old port, so the daemon blocks it: skipping it left it dead."""
        self._ruleset(tray_app, [(1, self.ELSEWHERE)])

        self._insert(fake_client, _make_hid_device(1).raw_rule)

        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()

    def test_a_known_keyboard_on_another_port_is_revoked_at_unlock(self, tray_app, fake_client,
                                                                   fake_screensaver) -> None:
        """A device can copy the identity of an allowed one, but not its port."""
        self._ruleset(tray_app, [(1, self.ELSEWHERE)])
        fake_screensaver._active = True
        self._insert(fake_client, _make_hid_device(1).raw_rule)
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

        assert fake_client.apply_policy_calls[1:] == [(1, DeviceTarget.BLOCK, Persistence.UNCHANGED)]
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(1, self.ALLOW)])
        assert fake_client.apply_policy_calls[2:] == [(1, DeviceTarget.BLOCK, Persistence.UNCHANGED)], (
            "still live: the revoke is retried, not excused by the rule for the other port")

    def test_an_allow_behind_an_unreadable_rule_is_not_known(self, tray_app, fake_client) -> None:
        """The daemon may stop at the rule that this app cannot read."""
        self._ruleset(tray_app, [(1, "block if localtime(00:00-12:00)"), (2, self.ALLOW)])

        self._insert(fake_client, _make_hid_device(1).raw_rule)

        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()

    def test_an_allow_for_the_whole_model_skips_the_flow(self, tray_app, fake_client) -> None:
        self._ruleset(tray_app, [(1, "allow id 1234:abcd")])

        self._insert(fake_client, _make_hid_device(1).raw_rule)

        assert tray_app._engine._hid_pending_devices == set()

    def test_an_empty_answer_really_clears_the_ruleset(self, tray_app) -> None:
        self._ruleset(tray_app, [(1, _make_hid_device(1).raw_rule)])

        self._ruleset(tray_app, [])

        assert tray_app._engine._ruleset == []

    def test_a_runtime_permanent_block_suppresses_without_a_rules_refresh(self, tray_app, fake_client,
                                                                          fake_screensaver) -> None:
        """The ruleset snapshot lags a durable write; the session denial must not."""
        fake_screensaver._active = False
        device = _make_hid_device(1)

        tray_app._engine.apply_user_decision(device, DeviceTarget.BLOCK, Persistence.ALWAYS)

        assert tray_app._engine._hid_flow_suppressed_by_rule(device) is True
        fake_screensaver._active = True
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        assert not any(call[1] is DeviceTarget.ALLOW for call in fake_client.apply_policy_calls)
        assert dialog_identity(_make_hid_device()) in tray_app._engine._screensaver_pending_devices

    def test_a_permanent_allow_lifts_the_session_denial(self, tray_app) -> None:
        device = _make_hid_device(1)
        tray_app._engine.apply_user_decision(device, DeviceTarget.BLOCK, Persistence.ALWAYS)

        tray_app._engine.apply_user_decision(device, DeviceTarget.ALLOW, Persistence.ALWAYS)

        assert tray_app._engine._hid_flow_suppressed_by_rule(device) is False


class TestInputBaseline:
    """Slice 3: the engine snapshots kernel inputs when the screen locks."""

    def test_lock_snapshots_the_input_baseline_before_any_allow(self, tray_app, fake_screensaver, mocker) -> None:
        baseline = [InputNode("input0", "AT keyboard", 0x11, None, True, False, False)]
        read = mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=baseline)

        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        read.assert_called_once_with()
        assert tray_app._engine._input_baseline == baseline

    def test_a_failed_baseline_enumeration_is_kept_as_none(self, tray_app, fake_screensaver, mocker) -> None:
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=None)

        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        assert tray_app._engine._input_baseline is None

    def test_a_lock_that_is_reported_again_keeps_its_baseline(self, tray_app, fake_screensaver, mocker) -> None:
        """A locker that recovers reports the same lock once more.  A keyboard that
        was pulled out since then must stay known, or the new one passes for the
        only keyboard that could type the password."""
        keyboard = InputNode("input0", "AT keyboard", 0x11, None, True, False, False)
        read = mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[keyboard])
        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        read.return_value = []
        fake_screensaver.active_changed.emit(True)
        assert tray_app._engine._input_baseline == [keyboard]

        fake_screensaver.active_changed.emit(False)
        fake_screensaver.active_changed.emit(True)
        assert tray_app._engine._input_baseline == []

    def test_a_failed_baseline_is_not_read_again(self, tray_app, fake_screensaver, mocker) -> None:
        """A later inventory says nothing about the moment of the lock."""
        read = mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=None)
        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        read.return_value = []
        fake_screensaver.active_changed.emit(True)

        assert tray_app._engine._input_baseline is None


class TestPermanentRuleId:
    """The daemon's unsigned sentinels arrive through a signed 32-bit signal."""

    @pytest.mark.parametrize(("rule_id", "expected"), [
        (5, True),
        (-2147483648, True),  # 0x80000000: a real unsigned id above the sign bit
        (0, False),
        (-1, False),   # UINT32_MAX: a temporary rule
        (-2, False),   # UINT32_MAX - 1: the implicit rule
    ])
    def test_the_daemon_sentinels_are_not_permanent(self, rule_id: int, expected: bool) -> None:
        assert is_permanent_rule_id(rule_id) is expected


class TestLockAvailability:
    """The app must track whether screen locking is available and, when it
    is not: (a) not schedule the HID lock flow (the 'Locking screen…' notice
    would be a lie and the pending devices could never be auto-allowed), and
    (b) tell the user that only the automatic handling is off, while manual
    Allow, Block and Reject keep working from the prompt."""

    _HID_RULE = (
        'block id 1234:abcd serial "" name "Test Keyboard" '
        'hash "abc123" parent-hash "" via-port "1-1" '
        "with-interface 03:00:00 with-connect-type hotplug"
    )

    def test_tracks_lock_availability(self, tray_app, fake_screensaver) -> None:
        assert tray_app._engine._lock_available is True

        fake_screensaver.connection_changed.emit(False)
        assert tray_app._engine._lock_available is False

        fake_screensaver.connection_changed.emit(True)
        assert tray_app._engine._lock_available is True

    def test_first_unavailable_report_notifies(self, tray_app, fake_screensaver, mocker) -> None:
        """When lock availability is confirmed down (first report), the user
        must be told — HID allows are being withdrawn under their feet."""
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)

        assert notify.called

    def test_unavailable_notice_names_the_narrowed_scope(self, tray_app, fake_screensaver, mocker) -> None:
        """The notice must promise exactly what still works: a vague 'actions
        disabled' would tell the user to stop allowing or denying devices they
        can still act on."""
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)

        title, body = notify.call_args.args[0], notify.call_args.args[1]
        assert title == "Screen locking unavailable"
        assert "Allow, Block and Reject still work" in body
        assert "HID" in body

    def test_lock_notices_are_log_only_when_hid_treatment_disabled(self, tray_app, fake_screensaver, mocker) -> None:
        """Treatment off ⇒ nothing is gated ⇒ a tray notice would describe a
        gate that is not armed; the change is log-only."""
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        log_info = mocker.patch("usbguard_gui.decision.log.info")
        tray_app._settings.set_disable_hid_treatment(True)
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)

        assert not notify.called
        assert log_info.called
        assert tray_app._engine._lock_available is False

    def test_reenabling_treatment_during_an_outage_announces_it(self, tray_app, fake_screensaver, mocker) -> None:
        """The outage began while the treatment was off, so it was log-only.
        Turning the treatment back on re-arms the automatic flow and must say
        why HID devices stopped being handled automatically."""
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        tray_app._on_disable_hid_toggled(True)
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)
        assert not notify.called

        tray_app._on_disable_hid_toggled(False)

        notify.assert_called_once()
        assert notify.call_args.args[0] == "Screen locking unavailable"

    def test_reenabling_treatment_with_the_lock_up_is_silent(self, tray_app, fake_screensaver, mocker) -> None:
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver.connection_changed.emit(True)
        tray_app._on_disable_hid_toggled(True)

        tray_app._on_disable_hid_toggled(False)

        assert not notify.called

    def test_disabling_treatment_during_an_outage_is_silent(self, tray_app, fake_screensaver, mocker) -> None:
        fake_screensaver.connection_changed.emit(False)
        notify = mocker.patch.object(tray_app._tray, "showMessage")

        tray_app._on_disable_hid_toggled(True)

        assert not notify.called

    def test_reenabling_before_any_lock_report_waits_for_the_report(self, tray_app, mocker) -> None:
        """Unconfirmed state: the first report carries the notice, not the toggle."""
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        tray_app._engine._lock_available = False
        tray_app._on_disable_hid_toggled(True)

        tray_app._on_disable_hid_toggled(False)

        assert not notify.called

    def test_repeated_same_state_does_not_notify(self, tray_app, fake_screensaver, mocker) -> None:
        notify = mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver.connection_changed.emit(False)
        fake_screensaver.connection_changed.emit(False)

        assert notify.call_count == 1

    def test_hid_insert_prompts_when_lock_unavailable(self, tray_app, fake_client, fake_screensaver) -> None:
        """No automatic lock flow: the HID device goes through the normal prompt
        path instead of the deferred lock."""
        fake_screensaver.connection_changed.emit(False)

        fake_client.device_presence_changed.emit(1, 1, int(DeviceTarget.BLOCK), self._HID_RULE, {})

        assert set(tray_app._open_dialogs) == {1}
        assert fake_client.apply_policy_calls == []
        assert fake_screensaver.lock_calls == 0
        assert tray_app._engine._hid_pending_devices == set()

    def test_hid_lock_timer_skipped_when_lock_unavailable(self, tray_app, fake_client, fake_screensaver) -> None:
        """If availability drops while a deferred lock is in flight, the lock
        must not be claimed — the pending devices stay blocked."""
        _wait_for_lock(tray_app, 1)
        fake_screensaver.connection_changed.emit(False)

        tray_app._engine.lock_for_pending_hid()

        assert fake_screensaver.lock_calls == 0
        assert tray_app._engine._hid_pending_devices == {1}

    def test_hid_pending_flow_still_works_when_available(self, tray_app, fake_client, fake_screensaver, qtbot) -> None:
        """Regression guard: with lock available the pending+lock flow is
        unchanged."""
        fake_client.device_presence_changed.emit(1, 1, int(DeviceTarget.BLOCK), self._HID_RULE, {})

        assert 1 in tray_app._engine._hid_pending_devices
        qtbot.waitUntil(lambda: fake_screensaver.lock_calls == 1, timeout=8000)


class TestWaitingKeyboardAfterAFailedLock:
    """A keyboard that waits for a lock must not be forgotten when the lock fails.

    Some lockers report their state but never lock: GNOME with the
    `disable-lock-screen` setting leaves every `Lock()` unanswered.
    """

    def _insert(self, fake_client) -> None:
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                                 KEYBOARD_RULE, {})

    def _insert_and_lock(self, tray_app, fake_client) -> None:
        self._insert(fake_client)
        tray_app._hid_lock_timer.stop()
        tray_app._engine.lock_for_pending_hid()

    def test_a_screen_that_did_not_lock_prompts(self, tray_app, fake_client, fake_screensaver) -> None:
        self._insert_and_lock(tray_app, fake_client)
        fake_screensaver.connection_changed.emit(False)
        assert tray_app._open_dialogs == {}

        fake_screensaver.connection_changed.emit(True)
        fake_screensaver.active_changed.emit(False)

        assert set(tray_app._open_dialogs) == {1}
        assert tray_app._engine._hid_pending_devices == set()
        assert fake_client.apply_policy_calls == []

    def test_a_screen_that_locked_late_allows_it_behind_the_lock(self, tray_app, fake_client,
                                                                 fake_screensaver) -> None:
        self._insert_and_lock(tray_app, fake_client)
        fake_screensaver.connection_changed.emit(False)

        fake_screensaver.connection_changed.emit(True)
        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert tray_app._open_dialogs == {}

    def test_a_locker_restart_before_the_lock_leaves_the_flow_alone(self, tray_app, fake_client,
                                                                    fake_screensaver) -> None:
        self._insert_and_lock(tray_app, fake_client)
        fake_screensaver.active_changed.emit(False)
        tray_app._open_dialogs[1].close()
        self._insert(fake_client)

        fake_screensaver.active_changed.emit(False)

        assert tray_app._engine._hid_pending_devices == {1}
        assert tray_app._hid_lock_timer.isActive()
        tray_app._hid_lock_timer.stop()  # don't leak a 5 s timer into later tests


class TestHIDLockTimerNotExtendedByLaterInserts:
    """The deferred lock is one shared single-shot timer.  A second HID insert
    must not restart it, or every additional keyboard would push the first
    device's lock back by another full HID_LOCK_NOTIFY_DELAY_MS."""

    _RULE_A = (
        'block id 1234:abcd serial "" name "Keyboard A" '
        'hash "aaa111" parent-hash "" via-port "1-1" '
        'with-interface 03:00:00 with-connect-type hotplug'
    )
    _RULE_B = (
        'block id 5678:ef01 serial "" name "Keyboard B" '
        'hash "bbb222" parent-hash "" via-port "2-1" '
        'with-interface 03:00:00 with-connect-type hotplug'
    )

    def _insert(self, fake_client, number: int, rule: str) -> None:
        fake_client.device_presence_changed.emit(number, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), rule, {})

    def test_second_insert_does_not_push_the_lock_back(self, tray_app, fake_client) -> None:
        self._insert(fake_client, 1, self._RULE_A)
        first_remaining = tray_app._hid_lock_timer.remainingTime()
        assert first_remaining > 0

        self._insert(fake_client, 2, self._RULE_B)

        assert tray_app._engine._hid_pending_devices == {1, 2}
        assert tray_app._hid_lock_timer.remainingTime() <= first_remaining, (
            "a later HID insert must not extend the first device's lock delay"
        )
        tray_app._hid_lock_timer.stop()  # don't leak a 5 s timer into later tests

    def test_the_earliest_scheduled_lock_arms_one_and_defers_the_rest(self, tray_app, fake_client,
                                                                      fake_screensaver) -> None:
        self._insert(fake_client, 1, self._RULE_A)
        self._insert(fake_client, 2, self._RULE_B)
        tray_app._hid_lock_timer.stop()

        tray_app._engine.lock_for_pending_hid()
        assert fake_screensaver.lock_calls == 1

        fake_screensaver._active = True
        tray_app._engine.on_screensaver_locked(True)
        allows = [c for c in fake_client.apply_policy_calls if c[1] is DeviceTarget.ALLOW]
        assert len(allows) == 1, "only one device may be armed behind a lock"
        assert len(tray_app._engine._screensaver_pending_devices) == 1


class TestUnlockQueueCap:
    """Queued unlock cycles are only consumed by a non-empty snapshot, so a
    daemon that stays down across many lock/unlock cycles must not grow the
    queue without bound."""

    def test_oldest_cycle_is_dropped_once_the_cap_is_reached(self, tray_app, monkeypatch) -> None:
        monkeypatch.setattr("usbguard_gui.decision.MAX_PENDING_UNLOCK_CYCLES", 3)

        for i in range(1, 7):
            tray_app._engine._screensaver_pending_devices = {f"device {i}"}
            tray_app._engine.on_screensaver_unlocked(False)

        assert len(tray_app._engine._pending_unlock_cycles) == 3
        assert tray_app._engine._pending_unlock_cycles == {3: {"device 4"}, 4: {"device 5"}, 5: {"device 6"}}

    def test_nothing_dropped_below_the_cap(self, tray_app, monkeypatch) -> None:
        monkeypatch.setattr("usbguard_gui.decision.MAX_PENDING_UNLOCK_CYCLES", 10)

        for i in range(1, 4):
            tray_app._engine._screensaver_pending_devices = {f"device {i}"}
            tray_app._engine.on_screensaver_unlocked(False)

        assert tray_app._engine._pending_unlock_cycles == {0: {"device 1"}, 1: {"device 2"}, 2: {"device 3"}}


class TestUnlockQueueRaceReproductions:
    """AUDIT follow-ups #2 and #3 — regression guards for the correlated fetch.

    Both were verified red against the old FIFO unlock queue, which attributed
    the k-th queued id-set to the k-th ``list_devices_result`` arriving while it
    was non-empty.  That held only if every result on that signal belonged to an
    unlock cycle and answers arrived in call order; the device-list window issues
    its own ``list_devices()`` on the same signal, and D-Bus gives no ordering
    guarantee, so prompts were silently dropped.

    Fixed by giving each unlock cycle its own ``fetch_devices(request_id)`` and
    resolving answers from ``list_devices_correlated(request_id, devices)``.
    """

    _RULE_A = (
        'block id 04f2:b2ea serial "" name "Device A" hash "aaa111" '
        'parent-hash "" via-port "1-2" with-interface 0e:01:00 with-connect-type hotplug'
    )
    _RULE_B = (
        'block id 04f2:b2eb serial "" name "Device B" hash "bbb222" '
        'parent-hash "" via-port "1-3" with-interface 0e:01:00 with-connect-type hotplug'
    )

    def _queue_two_cycles(self, tray_app) -> None:
        """Cycle 1 defers device 10 and unlocks; then cycle 2 defers device 20
        and unlocks, before cycle 1's result has arrived."""
        tray_app._engine._screensaver_pending_devices = {dialog_identity(Device.from_dbus(10, self._RULE_A))}
        tray_app._engine.on_screensaver_unlocked(False)
        tray_app._engine._screensaver_pending_devices = {dialog_identity(Device.from_dbus(20, self._RULE_B))}
        tray_app._engine.on_screensaver_unlocked(False)

    def test_foreign_refresh_must_not_consume_a_queued_cycle(self, tray_app, fake_client) -> None:
        """AUDIT follow-up #2: a foreign device-list refresh must not be taken
        as the answer to a queued unlock cycle."""
        a = Device.from_dbus(10, self._RULE_A)
        b = Device.from_dbus(20, self._RULE_B)
        self._queue_two_cycles(tray_app)

        # Cycle 0's own answer arrives and resolves A.
        fake_client.list_devices_correlated.emit(0, [a])
        assert 10 in tray_app._open_dialogs

        # A foreign refresh, snapshotted before B was ever plugged in, lands
        # between the two cycle answers.  It arrives on the uncorrelated signal
        # the device-list window uses, so it cannot touch the unlock cycles.
        fake_client.list_devices_result.emit([a])

        # Cycle 1's answer arrives, and it does contain B.
        fake_client.list_devices_correlated.emit(1, [a, b])
        assert 20 in tray_app._open_dialogs, "B's prompt must survive a foreign snapshot"

    def test_out_of_order_results_must_not_cross_cycles(self, tray_app, fake_client) -> None:
        """AUDIT follow-up #3: answers may arrive in any order and still resolve
        their own cycle."""
        a = Device.from_dbus(10, self._RULE_A)
        b = Device.from_dbus(20, self._RULE_B)
        self._queue_two_cycles(tray_app)

        # Cycle 1's answer arrives first.  Matching is by request id, so cycle 0
        # is never matched against a snapshot that only holds B, or vice versa.
        fake_client.list_devices_correlated.emit(1, [b])
        fake_client.list_devices_correlated.emit(0, [a])

        assert 10 in tray_app._open_dialogs, "A (cycle 0) must be prompted"
        assert 20 in tray_app._open_dialogs, "B (cycle 1) must be prompted"

    def test_unknown_request_id_is_ignored(self, tray_app, fake_client) -> None:
        """A correlated answer for a request nobody registered must be dropped,
        not guessed at."""
        a = Device.from_dbus(10, self._RULE_A)

        fake_client.list_devices_correlated.emit(99, [a])

        assert tray_app._open_dialogs == {}
        assert tray_app._engine._pending_unlock_cycles == {}

    def test_outstanding_cycles_are_retried_on_reconnect(self, tray_app, fake_client) -> None:
        """A cycle whose fetch failed while the daemon was down is re-fetched when
        the connection returns, so the prompt is not lost with the outage."""
        device_a = Device.from_dbus(10, self._RULE_A)

        tray_app._engine._screensaver_pending_devices = {dialog_identity(device_a)}
        tray_app._engine.on_screensaver_unlocked(False)
        fake_client.list_devices_correlated.emit(0, None)  # daemon was down
        assert tray_app._engine._pending_unlock_cycles == {0: {dialog_identity(device_a)}}

        fake_client.connection_changed.emit(True)
        assert fake_client.fetch_devices_calls == [0, 0], "the outstanding cycle must be re-fetched"

        fake_client.list_devices_correlated.emit(0, [device_a])
        assert 10 in tray_app._open_dialogs

        for dialog in list(tray_app._open_dialogs.values()):
            dialog.close()

    def test_reconnect_with_no_outstanding_cycles_fetches_nothing(self, tray_app, fake_client) -> None:
        fake_client.connection_changed.emit(True)
        assert fake_client.fetch_devices_calls == []


class TestUnlockSnapshotFreshness:
    """New presence and user decisions invalidate older unlock-fetch snapshots."""

    IR = dialog_identity(Device.from_dbus(1, IR_RULE))

    def test_removed_incarnation_cannot_retarget_the_newer_live_dialog(self, tray_app, fake_client,
                                                                       fake_screensaver, mocker):
        show = mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver._active = True
        tray_app._on_device_presence_changed(1, PresenceEvent.INSERT, DeviceTarget.BLOCK, IR_RULE, {})
        fake_screensaver._active = False
        tray_app._engine.on_screensaver_unlocked(False)
        cycle_id = fake_client.fetch_devices_calls[-1]
        tray_app._on_device_presence_changed(1, PresenceEvent.REMOVE, DeviceTarget.BLOCK, IR_RULE, {})
        current_rule = IR_RULE.replace('name "', 'name "Current ')
        tray_app._on_device_presence_changed(2, PresenceEvent.INSERT, DeviceTarget.BLOCK, current_rule, {})
        dialog = tray_app._open_dialogs[2]
        notices = show.call_count

        tray_app._engine.on_correlated_devices(cycle_id, [Device.from_dbus(1, IR_RULE)])

        assert dialog.device.number == 2
        assert dialog.device.raw_rule == current_rule
        assert dialog.device_present
        assert set(tray_app._open_dialogs) == {2}
        assert show.call_count == notices
        dialog._on_block_once()
        assert fake_client.apply_policy_calls == [(2, DeviceTarget.BLOCK, Persistence.ONCE)]

    def test_removal_preserves_other_devices_in_each_outstanding_cycle(self, tray_app):
        other_rule = IR_RULE.replace('hash "irhash1"', 'hash "other"')
        other = dialog_identity(Device.from_dbus(3, other_rule))
        first = tray_app._engine._register_unlock_cycle({self.IR, other})
        second = tray_app._engine._register_unlock_cycle({self.IR, "a third device"})

        tray_app._on_device_presence_changed(1, PresenceEvent.REMOVE, DeviceTarget.BLOCK, IR_RULE, {})

        assert tray_app._engine._pending_unlock_cycles == {first: {other}, second: {"a third device"}}
        tray_app._engine.on_correlated_devices(first, [Device.from_dbus(1, IR_RULE), Device.from_dbus(3, other_rule)])
        assert set(tray_app._open_dialogs) == {3}
        assert tray_app._engine._pending_unlock_cycles == {second: {"a third device"}}

    def test_genuinely_empty_snapshot_resolves_the_cycle(self, tray_app, fake_client):
        """An empty list is the daemon's real answer (nothing on the bus), not a
        failure: the cycle is resolved and not retried on reconnect."""
        cycle_id = tray_app._engine._register_unlock_cycle({self.IR})

        tray_app._engine.on_correlated_devices(cycle_id, [])
        tray_app._engine.retry_pending_unlock_cycles()

        assert tray_app._engine._pending_unlock_cycles == {}
        assert fake_client.fetch_devices_calls == []

    def test_empty_late_reply_cannot_resurrect_a_cancelled_cycle(self, tray_app, fake_client):
        cycle_id = tray_app._engine._register_unlock_cycle({self.IR})
        tray_app._on_device_presence_changed(1, PresenceEvent.REMOVE, DeviceTarget.BLOCK, IR_RULE, {})

        tray_app._engine.on_correlated_devices(cycle_id, None)
        tray_app._engine.retry_pending_unlock_cycles()

        assert tray_app._engine._pending_unlock_cycles == {}
        assert fake_client.fetch_devices_calls == []

    def test_an_allowed_policy_change_prevents_an_old_blocked_snapshot_from_prompting(self, tray_app,
                                                                                      fake_client):
        cycle_id = tray_app._engine._register_unlock_cycle({self.IR})
        allowed = IR_RULE.replace("block ", "allow ", 1)
        fake_client.device_policy_changed.emit(1, DeviceTarget.BLOCK, DeviceTarget.ALLOW, allowed, 7, {})

        tray_app._engine.on_correlated_devices(cycle_id, [Device.from_dbus(1, IR_RULE)])

        assert tray_app._open_dialogs == {}
        assert tray_app._engine._pending_unlock_cycles == {}

    @pytest.mark.parametrize("target", [DeviceTarget.ALLOW, DeviceTarget.BLOCK])
    def test_a_fresh_decision_prevents_an_older_snapshot_from_reopening_the_prompt(self, tray_app,
                                                                                   fake_client, target):
        cycle_id = tray_app._engine._register_unlock_cycle({self.IR})

        tray_app._apply_user_decision(Device.from_dbus(1, IR_RULE), target, Persistence.ONCE)
        tray_app._engine.on_correlated_devices(cycle_id, [Device.from_dbus(1, IR_RULE)])

        assert fake_client.apply_policy_calls == [(1, target, Persistence.ONCE)]
        assert tray_app._open_dialogs == {}
        assert tray_app._engine._pending_unlock_cycles == {}


class TestLockedHidAllowsAreRevokedAtUnlock:
    """A HID device allowed behind the lock is revoked before it is reviewed.

    The password that ends the lock proves a person returned, not which device
    typed it.  Every automatic allow path must therefore leave a record that
    the unlock turns into a BLOCK, and only a device confirmed blocked may be
    put in front of the owner as a quarantine warning.
    """

    def _insert_while_locked(self, fake_client, fake_screensaver, number: int = 1) -> Device:
        device = _make_hid_device(number)
        fake_screensaver._active = True
        fake_client.device_presence_changed.emit(
            number, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        return device

    def _unlock(self, fake_client, fake_screensaver) -> int:
        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)
        assert fake_client.fetch_devices_calls, "unlock must fetch a snapshot to confirm the revoke"
        return fake_client.fetch_devices_calls[-1]

    @staticmethod
    def _collect_quarantines(tray_app) -> list:
        seen: list = []
        tray_app._engine.quarantine_opened.connect(seen.append)
        return seen

    def test_insert_while_locked_is_revoked_then_quarantined(self, tray_app, fake_client,
                                                             fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        identity = dialog_identity(device)
        assert identity in tray_app._engine._locked_allows
        seen = self._collect_quarantines(tray_app)

        cycle_id = self._unlock(fake_client, fake_screensaver)

        assert fake_client.apply_policy_calls == [
            (1, DeviceTarget.ALLOW, Persistence.UNCHANGED),
            (1, DeviceTarget.BLOCK, Persistence.UNCHANGED),
        ], "the allow must be revoked at unlock, before any warning"
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        assert [entry.number for entry in seen] == [1]
        assert identity not in tray_app._engine._locked_allows

    def test_pending_hid_allowed_on_lock_is_revoked_at_unlock(self, tray_app, fake_client,
                                                              fake_screensaver) -> None:
        fake_screensaver._active = False
        device = _make_hid_device(1)
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        assert tray_app._engine._hid_pending_devices == {1}
        tray_app._hid_lock_timer.stop()

        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)
        assert dialog_identity(device) in tray_app._engine._locked_allows

        seen = self._collect_quarantines(tray_app)
        cycle_id = self._unlock(fake_client, fake_screensaver)

        assert (1, DeviceTarget.BLOCK, Persistence.UNCHANGED) in fake_client.apply_policy_calls
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        assert [entry.number for entry in seen] == [1]

    def test_safety_net_allow_is_revoked_at_unlock(self, tray_app, fake_client, fake_screensaver) -> None:
        device = _make_hid_device(1)
        _wait_for_lock(tray_app, 1)
        fake_screensaver._active = True
        fake_client.list_devices_result.emit([device])
        assert dialog_identity(device) in tray_app._engine._locked_allows

        seen = self._collect_quarantines(tray_app)
        cycle_id = self._unlock(fake_client, fake_screensaver)

        assert (1, DeviceTarget.BLOCK, Persistence.UNCHANGED) in fake_client.apply_policy_calls
        fake_client.list_devices_correlated.emit(cycle_id, [device])
        assert [entry.number for entry in seen] == [1]

    def test_a_permanent_allow_is_not_revoked(self, tray_app, fake_client, fake_screensaver) -> None:
        """The daemon names the rule behind its own allow."""
        device = self._insert_while_locked(fake_client, fake_screensaver)
        fake_client.device_policy_changed.emit(1, int(DeviceTarget.BLOCK), int(DeviceTarget.ALLOW),
                                               device.raw_rule.replace("block", "allow", 1), 1, {})
        assert tray_app._engine._locked_allows == {}

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

        assert fake_client.fetch_devices_calls == []
        assert all(call[1] is not DeviceTarget.BLOCK for call in fake_client.apply_policy_calls)

    def test_removed_device_is_forgotten_without_a_revoke(self, tray_app, fake_client, fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        assert tray_app._engine._locked_allows == {}

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

        assert fake_client.fetch_devices_calls == []
        assert all(call[1] is not DeviceTarget.BLOCK for call in fake_client.apply_policy_calls)

    def test_a_still_allowed_device_is_retried_and_not_offered(self, tray_app, fake_client, fake_screensaver,
                                                               mocker) -> None:
        show = mocker.patch.object(tray_app._tray, "showMessage")
        device = self._insert_while_locked(fake_client, fake_screensaver)
        seen = self._collect_quarantines(tray_app)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        allowed = Device.from_dbus(1, device.raw_rule.replace("block ", "allow ", 1))

        fake_client.list_devices_correlated.emit(cycle_id, [allowed])

        assert seen == [], "a device that is still live must never be offered as Keep/Block"
        assert dialog_identity(device) in tray_app._engine._locked_allows
        blocks = [c for c in fake_client.apply_policy_calls if c[1] is DeviceTarget.BLOCK]
        assert len(blocks) == 2, "the block is retried on the current id"
        assert any(c.args[0] == HID_REVOKE_FAILED_NOTICE_TITLE for c in show.call_args_list)

    def test_a_different_device_on_the_same_id_is_not_quarantined(self, tray_app, fake_client,
                                                                  fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        seen = self._collect_quarantines(tray_app)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        impostor = Device.from_dbus(1, device.raw_rule.replace('hash "abc123"', 'hash "impostor"'))

        fake_client.list_devices_correlated.emit(cycle_id, [impostor])

        assert seen == []
        assert tray_app._engine._locked_allows == {}

    def test_a_removed_device_is_not_quarantined_by_its_old_cycle(self, tray_app, fake_client,
                                                                  fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        seen = self._collect_quarantines(tray_app)
        cycle_id = self._unlock(fake_client, fake_screensaver)

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])

        assert seen == [], "a record that was dropped must not be resurrected by a late snapshot"

    def test_a_disconnected_daemon_keeps_the_record_for_a_reconnect_retry(self, tray_app, fake_client,
                                                                          fake_screensaver, mocker) -> None:
        show = mocker.patch.object(tray_app._tray, "showMessage")
        device = self._insert_while_locked(fake_client, fake_screensaver)
        identity = dialog_identity(device)
        seen = self._collect_quarantines(tray_app)
        fake_client._connected = False

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

        assert identity in tray_app._engine._locked_allows
        assert all(call[1] is not DeviceTarget.BLOCK for call in fake_client.apply_policy_calls)
        assert any(c.args[0] == HID_REVOKE_FAILED_NOTICE_TITLE for c in show.call_args_list)

        fake_client._connected = True
        fake_client.connection_changed.emit(True)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(1, device.raw_rule)])

        assert (1, DeviceTarget.BLOCK, Persistence.UNCHANGED) in fake_client.apply_policy_calls
        cycle_id = fake_client.fetch_devices_calls[-1]
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        assert [entry.number for entry in seen] == [1]

    @pytest.mark.parametrize(("act", "expected"), [
        ("keep_once", (1, DeviceTarget.ALLOW, Persistence.UNCHANGED)),
        ("keep_always", (1, DeviceTarget.ALLOW, Persistence.ALWAYS)),
    ])
    def test_the_warning_dispatches_the_owner_keep(self, tray_app, fake_client, fake_screensaver,
                                                   act: str, expected: tuple) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)
        dialog = tray_app._quarantine_dialogs[key]

        getattr(dialog, act).emit()

        assert fake_client.apply_policy_calls[-1] == expected
        assert key not in tray_app._engine._quarantined
        assert key not in tray_app._quarantine_dialogs

    def test_block_always_writes_a_permanent_rule(self, tray_app, fake_client, fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)
        dialog = tray_app._quarantine_dialogs[key]

        dialog.block_always.emit()

        assert fake_client.persist_rule_calls == [(1, DeviceTarget.BLOCK, device.raw_rule)]
        assert key not in tray_app._engine._quarantined
        assert key in tray_app._engine._denied_identities

    def test_escape_does_not_close_the_warning(self, tray_app, fake_client, fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)
        dialog = tray_app._quarantine_dialogs[key]
        calls = len(fake_client.apply_policy_calls)

        dialog.reject()

        assert key in tray_app._engine._quarantined
        assert len(fake_client.apply_policy_calls) == calls

    def test_the_warning_is_hidden_while_locked_and_restored_after(self, tray_app, fake_client,
                                                                   fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        assert dialog.isVisible()

        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)
        assert not dialog.isVisible(), "a warning must not sit over a lock screen"

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)
        assert dialog.isVisible()

    def test_remove_marks_the_warning_absent_and_blocks_keep(self, tray_app, fake_client,
                                                             fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)
        dialog = tray_app._quarantine_dialogs[key]

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )

        assert key in tray_app._engine._quarantined
        assert not dialog._btn_keep_once.isEnabled()
        assert dialog._btn_block_always.isEnabled()

    @pytest.mark.parametrize("button", ["_btn_keep_once", "_btn_keep_always", "_btn_block_always"])
    def test_a_click_while_the_daemon_is_away_keeps_the_warning_and_says_so(
            self, tray_app, fake_client, fake_screensaver, mocker, button: str) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)
        dialog = tray_app._quarantine_dialogs[key]
        calls = len(fake_client.apply_policy_calls)
        show = mocker.patch.object(tray_app._tray, "showMessage")
        fake_client._connected = False

        getattr(dialog, button).click()

        assert show.call_count == 1
        assert key in tray_app._engine._quarantined
        assert tray_app._quarantine_dialogs[key] is dialog
        assert len(fake_client.apply_policy_calls) == calls

        # The same click works once the daemon is back and has named the device.
        for up in (False, True):
            fake_client._connected = up
            fake_client.connection_changed.emit(up)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(1, device.raw_rule)])
        getattr(dialog, button).click()

        assert key not in tray_app._engine._quarantined

    def test_replug_while_unlocked_re_allows_and_closes_the_warning(self, tray_app, fake_client,
                                                                    fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        calls = len(fake_client.apply_policy_calls)
        moved = device.raw_rule.replace('via-port "1-1"', 'via-port "1-2"')

        fake_client.device_presence_changed.emit(
            2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), moved, {}
        )

        assert fake_client.apply_policy_calls[calls] == (2, DeviceTarget.ALLOW, Persistence.UNCHANGED)
        assert key not in tray_app._engine._quarantined
        assert key not in tray_app._quarantine_dialogs

    def _quarantine_then_unplug(self, tray_app, fake_client, fake_screensaver) -> Device:
        """Leave a quarantined device off the bus, its warning still open."""
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        assert quarantine_key(device) in tray_app._quarantine_dialogs
        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )
        return device

    @pytest.mark.parametrize("other", [
        pytest.param(InputNode("input3", "AT keyboard", 0x11, None, True, False, False), id="keyboard"),
        pytest.param(InputNode("input4", "USB mouse", 0x03, "2-1", False, True, False), id="mouse"),
        pytest.param(InputNode("input5", "Panel", 0x18, None, False, False, True), id="touchscreen"),
    ])
    def test_replug_with_another_input_needs_a_click(self, tray_app, fake_client, fake_screensaver, mocker,
                                                     other: InputNode) -> None:
        """A device can fake a replug by disconnecting itself, so it is no answer
        while something else can click Keep."""
        device = self._quarantine_then_unplug(tray_app, fake_client, fake_screensaver)
        key = quarantine_key(device)
        dialog = tray_app._quarantine_dialogs[key]
        calls = len(fake_client.apply_policy_calls)
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[other])
        show = mocker.patch.object(tray_app._tray, "showMessage")
        moved = device.raw_rule.replace('via-port "1-1"', 'via-port "1-2"')

        fake_client.device_presence_changed.emit(
            2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), moved, {}
        )

        assert len(fake_client.apply_policy_calls) == calls, "the replug must not allow the device"
        assert tray_app._quarantine_dialogs[key] is dialog
        assert tray_app._open_dialogs == {}, "the warning is the prompt; a second one must not open"
        assert dialog._btn_keep_once.isEnabled()
        assert dialog._port_label.text() == "1-2"
        assert show.call_count == 1, "a changed port is still called out"

        # The click lands on the returned instance, and a permanent rule names its port.
        dialog._btn_keep_always.click()

        assert fake_client.apply_policy_calls[calls:] == [(2, DeviceTarget.ALLOW, Persistence.ALWAYS)]
        assert fake_client.apply_policy_rules[-1] == moved
        assert key not in tray_app._quarantine_dialogs

    @pytest.mark.parametrize("inventory", [
        pytest.param(None, id="inventory-unreadable"),
        pytest.param([InputNode("input9", "Itself", 0x03, "1-1", True, False, False)], id="only-its-own-port"),
    ])
    def test_replug_is_the_recovery_without_another_input(self, tray_app, fake_client, fake_screensaver, mocker,
                                                          inventory: list[InputNode] | None) -> None:
        """With nothing to click Keep with, refusing the replug would lock the owner out."""
        device = self._quarantine_then_unplug(tray_app, fake_client, fake_screensaver)
        calls = len(fake_client.apply_policy_calls)
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=inventory)

        fake_client.device_presence_changed.emit(
            2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )

        assert fake_client.apply_policy_calls[calls:] == [(2, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_a_replug_the_policy_already_allows_closes_the_warning(self, tray_app, fake_client, fake_screensaver,
                                                                   mocker) -> None:
        """A warning that the device is disabled would be wrong for an allowed one."""
        device = self._quarantine_then_unplug(tray_app, fake_client, fake_screensaver)
        mocker.patch("usbguard_gui.decision.read_input_inventory",
                     return_value=[InputNode("input3", "AT keyboard", 0x11, None, True, False, False)])

        fake_client.device_presence_changed.emit(
            2, int(PresenceEvent.INSERT), int(DeviceTarget.ALLOW), device.raw_rule.replace("block ", "allow ", 1), {}
        )

        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_replug_while_locked_is_not_confirmation(self, tray_app, fake_client, fake_screensaver) -> None:
        device = self._insert_while_locked(fake_client, fake_screensaver)
        cycle_id = self._unlock(fake_client, fake_screensaver)
        fake_client.list_devices_correlated.emit(cycle_id, [Device.from_dbus(1, device.raw_rule)])
        key = quarantine_key(device)

        fake_screensaver._active = True
        fake_client.device_presence_changed.emit(
            2, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), device.raw_rule, {}
        )

        assert key in tray_app._engine._quarantined

    def test_a_normal_prompt_stays_open_but_loses_allow_on_lock(self, tray_app, fake_client,
                                                                fake_screensaver) -> None:
        fake_screensaver._active = False
        fake_client.device_presence_changed.emit(
            10, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), IR_RULE, {}
        )
        assert 10 in tray_app._open_dialogs
        dialog = tray_app._open_dialogs[10]

        fake_screensaver._active = True
        fake_screensaver.active_changed.emit(True)

        assert 10 in tray_app._open_dialogs
        assert not dialog._btn_allow_once.isEnabled()
        assert not dialog._btn_allow_always.isEnabled()
        assert dialog._btn_block_once.isEnabled()

        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

        assert dialog._btn_allow_once.isEnabled()
        dialog.close()

    def test_a_prompt_created_while_locked_has_allow_disabled(self, tray_app, fake_client,
                                                              fake_screensaver, mocker) -> None:
        mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver._active = True

        tray_app._show_device_dialog(Device.from_dbus(10, IR_RULE))

        dialog = tray_app._open_dialogs[10]
        assert not dialog._btn_allow_once.isEnabled()
        assert not dialog._btn_allow_always.isEnabled()
        assert dialog._btn_block_once.isEnabled()
        dialog.close()


class TestQuarantineWarningMatchesTheDevice:
    """An open warning must describe, and act on, the device it was opened for.

    It can outlive the device's presence, its daemon number and the daemon
    itself, so each of those changes has to reach it.
    """

    KEYBOARD = InputNode("input3", "AT keyboard", 0x11, None, True, False, False)
    TWIN_RULE = _make_hid_device().raw_rule.replace('via-port "1-1"', 'via-port "1-2"')

    @pytest.fixture()
    def device(self, tray_app, fake_client, fake_screensaver) -> Device:
        """A device (number 1, port 1-1) with an open warning, screen unlocked."""
        device = _make_hid_device(1)
        fake_screensaver._active = True
        self._event(fake_client, 1, PresenceEvent.INSERT, device.raw_rule)
        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(1, device.raw_rule)])
        assert quarantine_key(device) in tray_app._quarantine_dialogs
        fake_client.apply_policy_calls.clear()
        return device

    @staticmethod
    def _event(fake_client, number: int, event: PresenceEvent, rule: str) -> None:
        fake_client.device_presence_changed.emit(number, int(event), int(DeviceTarget.BLOCK), rule, {})

    @staticmethod
    def _allowed(fake_client, number: int, rule: str, rule_id: int = 42) -> None:
        fake_client.device_policy_changed.emit(number, int(DeviceTarget.BLOCK), int(DeviceTarget.ALLOW),
                                               rule.replace("block", "allow", 1), rule_id, {})

    @staticmethod
    def _daemon(fake_client, *, up: bool) -> None:
        fake_client._connected = up
        fake_client.connection_changed.emit(up)

    def _other_input(self, mocker) -> None:
        mocker.patch("usbguard_gui.decision.read_input_inventory", return_value=[self.KEYBOARD])

    # --- a recorded block -------------------------------------------------

    def test_a_block_rule_outranks_the_replug_recovery(self, tray_app, fake_client, device) -> None:
        fake_client.list_rules_result.emit([(5, device.raw_rule)])
        self._event(fake_client, 1, PresenceEvent.REMOVE, device.raw_rule)

        self._event(fake_client, 2, PresenceEvent.INSERT, device.raw_rule)

        assert fake_client.apply_policy_calls == []
        assert tray_app._quarantine_dialogs[quarantine_key(device)]._btn_keep_once.isEnabled()

    def test_block_always_elsewhere_answers_the_warning(self, tray_app, fake_client, device) -> None:
        tray_app._apply_user_decision(device, DeviceTarget.BLOCK, Persistence.ALWAYS)
        assert quarantine_key(device) not in tray_app._quarantine_dialogs
        fake_client.apply_policy_calls.clear()

        self._event(fake_client, 1, PresenceEvent.REMOVE, device.raw_rule)
        self._event(fake_client, 2, PresenceEvent.INSERT, device.raw_rule)

        assert fake_client.apply_policy_calls == []
        assert not tray_app._hid_lock_timer.isActive()
        assert 2 in tray_app._open_dialogs, "it prompts like any other blocked device"
        tray_app._open_dialogs[2].close()

    def test_block_once_elsewhere_leaves_the_warning(self, tray_app, fake_client, device) -> None:
        tray_app._apply_user_decision(device, DeviceTarget.BLOCK, Persistence.ONCE)

        assert quarantine_key(device) in tray_app._quarantine_dialogs

    # --- allowed by something other than the warning ----------------------

    @pytest.mark.parametrize("rule_id", [42, 0], ids=["permanent", "temporary"])
    def test_an_allow_elsewhere_closes_the_warning(self, tray_app, fake_client, device, rule_id: int) -> None:
        self._allowed(fake_client, 1, device.raw_rule, rule_id)

        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_a_rule_that_allows_the_returning_device_closes_the_warning(self, tray_app, fake_client, device,
                                                                        mocker) -> None:
        """USBGuard reports the insertion as blocked and applies the rule after it."""
        self._other_input(mocker)
        self._event(fake_client, 1, PresenceEvent.REMOVE, device.raw_rule)
        self._event(fake_client, 2, PresenceEvent.INSERT, device.raw_rule)
        assert quarantine_key(device) in tray_app._quarantine_dialogs

        self._allowed(fake_client, 2, device.raw_rule)

        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_the_allow_behind_the_lock_is_no_answer(self, tray_app, fake_client, fake_screensaver, device) -> None:
        self._event(fake_client, 1, PresenceEvent.REMOVE, device.raw_rule)
        fake_screensaver._active = True
        self._event(fake_client, 2, PresenceEvent.INSERT, device.raw_rule)
        assert fake_client.apply_policy_calls == [(2, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

        self._allowed(fake_client, 2, device.raw_rule, 0)

        assert quarantine_key(device) in tray_app._quarantine_dialogs

    # --- an identical unit ------------------------------------------------

    def test_an_identical_unit_is_not_a_replug(self, tray_app, fake_client, device, mocker) -> None:
        self._other_input(mocker)
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]

        self._event(fake_client, 2, PresenceEvent.INSERT, self.TWIN_RULE)

        assert 2 in tray_app._open_dialogs, "the second unit gets a prompt of its own"
        assert dialog._port_label.text() == "1-1"
        self._allowed(fake_client, 2, self.TWIN_RULE, 0)
        self._event(fake_client, 2, PresenceEvent.REMOVE, self.TWIN_RULE)
        assert quarantine_key(device) in tray_app._quarantine_dialogs
        assert dialog._btn_keep_once.isEnabled(), "the warned unit is still plugged in"

        dialog._btn_keep_once.click()

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    def test_an_identical_unit_is_not_allowed_without_other_input(self, tray_app, fake_client, device) -> None:
        self._event(fake_client, 2, PresenceEvent.INSERT, self.TWIN_RULE)

        assert fake_client.apply_policy_calls == []
        assert tray_app._hid_lock_timer.isActive(), "it takes the lock-first flow like any new device"
        tray_app._hid_lock_timer.stop()

    # --- the daemon goes away ---------------------------------------------

    def test_a_replug_without_the_daemon_keeps_the_warning(self, tray_app, fake_client, device) -> None:
        self._event(fake_client, 1, PresenceEvent.REMOVE, device.raw_rule)
        self._daemon(fake_client, up=False)

        self._event(fake_client, 2, PresenceEvent.INSERT, device.raw_rule)

        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        assert not dialog._btn_keep_once.isEnabled(), "that number came from the daemon that is gone"

    def test_keep_uses_the_number_the_returned_daemon_gives(self, tray_app, fake_client, device) -> None:
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        self._daemon(fake_client, up=False)
        assert not dialog._btn_keep_once.isEnabled()
        assert not dialog._btn_keep_always.isEnabled()
        assert "USBGuard" in dialog._status.text()

        self._daemon(fake_client, up=True)
        assert not dialog._btn_keep_once.isEnabled(), "the old number may be another device now"
        fake_client.list_devices_correlated.emit(
            fake_client.fetch_devices_calls[-1],
            [Device.from_dbus(1, IR_RULE), Device.from_dbus(9, device.raw_rule)],
        )
        dialog._btn_keep_once.click()

        assert fake_client.apply_policy_calls == [(9, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_after_a_restart_the_device_on_its_own_port_is_preferred(self, tray_app, fake_client, device) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(
            fake_client.fetch_devices_calls[-1],
            [Device.from_dbus(3, self.TWIN_RULE), Device.from_dbus(4, device.raw_rule)],
        )

        assert tray_app._engine._quarantined[quarantine_key(device)].number == 4

    def test_after_a_restart_another_port_is_called_out(self, tray_app, fake_client, device, mocker) -> None:
        show = mocker.patch.object(tray_app._tray, "showMessage")
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(3, self.TWIN_RULE)])

        assert tray_app._quarantine_dialogs[quarantine_key(device)]._port_label.text() == "1-2"
        assert [c.args[0] for c in show.call_args_list] == ["HID device returned on another port"]

    def test_after_a_restart_an_unplugged_device_reads_as_unplugged(self, tray_app, fake_client, device) -> None:
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], [])

        assert not dialog._btn_keep_once.isEnabled()
        assert "unplugged" in dialog._status.text()

    def test_after_a_restart_an_allowed_device_closes_the_warning(self, tray_app, fake_client, device) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(
            fake_client.fetch_devices_calls[-1],
            [Device.from_dbus(3, device.raw_rule.replace("block", "allow", 1))],
        )

        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_a_failed_lookup_still_leaves_ways_out(self, tray_app, fake_client, device) -> None:
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], None)
        assert not dialog._btn_keep_once.isEnabled()

        # A replug names the device again; no other input is live, so it is allowed.
        self._event(fake_client, 7, PresenceEvent.INSERT, device.raw_rule)

        assert fake_client.apply_policy_calls == [(7, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert quarantine_key(device) not in tray_app._quarantine_dialogs

    def test_block_always_works_without_a_number(self, tray_app, fake_client, device) -> None:
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        dialog._btn_block_always.click()

        assert [call[1:] for call in fake_client.persist_rule_calls] == [(DeviceTarget.BLOCK, device.raw_rule)]
        assert fake_client.apply_policy_calls == []

    def test_a_flapping_connection_keeps_the_warning_of_a_rearmed_device(self, tray_app, fake_client,
                                                                         fake_screensaver, device) -> None:
        self._event(fake_client, 1, PresenceEvent.REMOVE, device.raw_rule)
        fake_screensaver._active = True
        self._event(fake_client, 2, PresenceEvent.INSERT, device.raw_rule)
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(
            fake_client.fetch_devices_calls[-1],
            [Device.from_dbus(2, device.raw_rule.replace("block", "allow", 1))],
        )

        assert quarantine_key(device) in tray_app._quarantine_dialogs, "the unlock reviews it, not the reconnect"

    def test_an_identical_unit_before_the_lookup_is_not_a_replug(self, tray_app, fake_client, device) -> None:
        """The warned unit is still plugged in; only its number is unknown."""
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        self._event(fake_client, 1, PresenceEvent.INSERT, self.TWIN_RULE)
        self._allowed(fake_client, 1, self.TWIN_RULE, 0)
        self._event(fake_client, 1, PresenceEvent.REMOVE, self.TWIN_RULE)

        assert fake_client.apply_policy_calls == []
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(9, device.raw_rule)])
        tray_app._quarantine_dialogs[quarantine_key(device)]._btn_keep_once.click()
        assert fake_client.apply_policy_calls == [(9, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    def test_a_failed_lookup_is_repeated(self, tray_app, fake_client, device) -> None:
        timer = tray_app._relocate_timer
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        for interval in (5000, 10000, 20000, 40000, 60000, 60000):
            asked = len(fake_client.fetch_devices_calls)
            fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], None)
            assert timer.isActive()
            assert timer.interval() == interval
            timer.stop()
            timer.timeout.emit()
            assert len(fake_client.fetch_devices_calls) == asked + 1

        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(3, device.raw_rule)])

        assert tray_app._quarantine_dialogs[quarantine_key(device)]._btn_keep_once.isEnabled()
        assert not timer.isActive()

    def test_another_outage_stops_the_repeated_lookup(self, tray_app, fake_client, device) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], None)

        self._daemon(fake_client, up=False)

        assert not tray_app._relocate_timer.isActive()

    def test_an_older_snapshot_does_not_undo_a_replug(self, tray_app, fake_client, device, mocker) -> None:
        self._other_input(mocker)
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        self._event(fake_client, 7, PresenceEvent.INSERT, device.raw_rule)

        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], [])

        assert tray_app._quarantine_dialogs[quarantine_key(device)]._btn_keep_once.isEnabled()

    def test_an_older_snapshot_does_not_undo_a_removal(self, tray_app, fake_client, device) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        self._event(fake_client, 7, PresenceEvent.REMOVE, device.raw_rule)

        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(7, device.raw_rule)])

        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        assert not dialog._btn_keep_once.isEnabled()
        assert "unplugged" in dialog._status.text()

    def test_finding_a_device_again_is_not_a_replug(self, tray_app, fake_client, device) -> None:
        """An identical unit waits for the lock when the daemon restarts, and the
        warned unit is gone afterwards.  Nothing was replugged, so nothing is allowed."""
        self._event(fake_client, 2, PresenceEvent.INSERT, self.TWIN_RULE)
        tray_app._hid_lock_timer.stop()
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1],
                                                 [Device.from_dbus(5, self.TWIN_RULE)])

        assert fake_client.apply_policy_calls == []
        assert tray_app._quarantine_dialogs[quarantine_key(device)]._port_label.text() == "1-2"

    def test_an_answer_from_before_the_outage_is_ignored(self, tray_app, fake_client, device) -> None:
        dialog = tray_app._quarantine_dialogs[quarantine_key(device)]
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        old = fake_client.fetch_devices_calls[-1]
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        fake_client.list_devices_correlated.emit(old, [Device.from_dbus(3, device.raw_rule)])

        assert not dialog._btn_keep_once.isEnabled()


class TestAutomaticFlowSurvivesADaemonRestart:
    """USBGuard's device numbers restart with the daemon, so neither an automatic
    allow nor its revoke may go to a number from before the gap."""

    DEVICE = _make_hid_device(1)
    ALLOWED_RULE = DEVICE.raw_rule.replace("block", "allow", 1)
    #: Another device, which holds the old number after the restart.
    OTHER = Device.from_dbus(1, IR_RULE.replace("block", "allow", 1))

    @staticmethod
    def _insert(fake_client, number: int) -> None:
        fake_client.device_presence_changed.emit(number, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                                 _make_hid_device().raw_rule, {})

    @staticmethod
    def _daemon(fake_client, *, up: bool) -> None:
        fake_client._connected = up
        fake_client.connection_changed.emit(up)

    @staticmethod
    def _screen(fake_screensaver, *, locked: bool) -> None:
        fake_screensaver._active = locked
        fake_screensaver.active_changed.emit(locked)

    @staticmethod
    def _answer(fake_client, *devices: Device) -> None:
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], list(devices))

    @pytest.fixture()
    def armed(self, tray_app, fake_client, fake_screensaver) -> None:
        """Device 1 is allowed behind the lock."""
        self._screen(fake_screensaver, locked=True)
        self._insert(fake_client, 1)
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        fake_client.apply_policy_calls.clear()

    @pytest.mark.usefixtures("armed")
    def test_a_delayed_revoke_blocks_the_new_number(self, tray_app, fake_client, fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._screen(fake_screensaver, locked=False)
        self._daemon(fake_client, up=True)
        assert fake_client.apply_policy_calls == [], "number 1 may be the owner's keyboard now"

        self._answer(fake_client, self.OTHER, Device.from_dbus(8, self.ALLOWED_RULE))

        assert fake_client.apply_policy_calls == [(8, DeviceTarget.BLOCK, Persistence.UNCHANGED)]
        self._answer(fake_client, self.OTHER, Device.from_dbus(8, self.DEVICE.raw_rule))
        assert tray_app._engine._quarantined[quarantine_key(self.DEVICE)].number == 8

    @pytest.mark.usefixtures("armed")
    def test_the_unlock_asks_again_after_a_failed_lookup(self, fake_client, fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], None)
        asked = len(fake_client.fetch_devices_calls)

        self._screen(fake_screensaver, locked=False)

        assert len(fake_client.fetch_devices_calls) == asked + 1
        assert fake_client.apply_policy_calls == []
        self._answer(fake_client, self.OTHER, Device.from_dbus(8, self.ALLOWED_RULE))
        assert fake_client.apply_policy_calls == [(8, DeviceTarget.BLOCK, Persistence.UNCHANGED)]

    @pytest.mark.usefixtures("armed")
    def test_a_replug_behind_the_lock_still_lets_the_owner_in(self, fake_client) -> None:
        """The restarted daemon blocks the only keyboard, so the owner replugs it."""
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        self._answer(fake_client, Device.from_dbus(8, self.DEVICE.raw_rule))
        fake_client.device_presence_changed.emit(8, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK),
                                                 self.DEVICE.raw_rule, {})

        self._insert(fake_client, 9)

        assert fake_client.apply_policy_calls == [(9, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    @pytest.mark.usefixtures("armed")
    def test_a_replug_behind_the_lock_need_not_wait_for_the_lookup(self, fake_client) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        fake_client.device_presence_changed.emit(8, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK),
                                                 self.DEVICE.raw_rule, {})

        self._insert(fake_client, 9)

        assert fake_client.apply_policy_calls == [(9, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        self._answer(fake_client, Device.from_dbus(9, self.DEVICE.raw_rule))
        assert len(fake_client.apply_policy_calls) == 1

    def test_a_keyboard_inserted_during_the_outage_is_looked_up_too(self, tray_app, fake_client,
                                                                    fake_screensaver) -> None:
        """A failed call can report the outage while the old daemon still sends events."""
        self._daemon(fake_client, up=False)
        self._insert(fake_client, 1)
        tray_app._hid_lock_timer.stop()
        self._screen(fake_screensaver, locked=True)
        self._daemon(fake_client, up=True)
        fake_client.apply_policy_calls.clear()

        self._screen(fake_screensaver, locked=False)

        assert fake_client.apply_policy_calls == [], "number 1 may be the owner's keyboard now"
        self._answer(fake_client, self.OTHER, Device.from_dbus(8, self.ALLOWED_RULE))
        assert fake_client.apply_policy_calls == [(8, DeviceTarget.BLOCK, Persistence.UNCHANGED)]

    def test_a_keyboard_waiting_for_the_lock_is_allowed_by_its_new_number(self, tray_app, fake_client,
                                                                          fake_screensaver) -> None:
        self._insert(fake_client, 1)
        assert tray_app._engine.has_pending_hid
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        tray_app._hid_lock_timer.stop()
        assert not tray_app._engine.has_pending_hid

        self._answer(fake_client, self.OTHER, Device.from_dbus(8, self.DEVICE.raw_rule))
        assert tray_app._hid_lock_timer.isActive()
        tray_app._hid_lock_timer.stop()
        assert fake_client.apply_policy_calls == [], "nothing is allowed before the lock"
        self._screen(fake_screensaver, locked=True)

        assert fake_client.apply_policy_calls == [(8, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    def test_a_lock_before_the_lookup_allows_nothing(self, fake_client, fake_screensaver, tray_app) -> None:
        self._insert(fake_client, 1)
        tray_app._hid_lock_timer.stop()
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)

        self._screen(fake_screensaver, locked=True)

        assert fake_client.apply_policy_calls == []
        self._answer(fake_client, self.OTHER, Device.from_dbus(8, self.DEVICE.raw_rule))
        assert fake_client.apply_policy_calls == [(8, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    @pytest.mark.usefixtures("armed")
    def test_a_failed_lookup_after_the_unlock_does_not_leave_the_device_live(self, tray_app, fake_client,
                                                                             fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._screen(fake_screensaver, locked=False)
        self._daemon(fake_client, up=True)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], None)

        tray_app._relocate_timer.timeout.emit()
        self._answer(fake_client, Device.from_dbus(8, self.ALLOWED_RULE))

        assert fake_client.apply_policy_calls == [(8, DeviceTarget.BLOCK, Persistence.UNCHANGED)]

    def test_a_keyboard_the_safety_net_allowed_is_not_handled_twice(self, tray_app, fake_client,
                                                                    fake_screensaver) -> None:
        self._insert(fake_client, 1)
        tray_app._hid_lock_timer.stop()
        fake_screensaver._active = True
        fake_client.list_devices_result.emit([self.DEVICE])
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

        self._daemon(fake_client, up=False)

        assert tray_app._engine._interrupted_hid == set()

    def test_a_late_daemon_start_does_not_delay_a_later_revoke(self, fake_client, fake_screensaver,
                                                               tray_app) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        self._screen(fake_screensaver, locked=True)
        self._insert(fake_client, 1)

        self._screen(fake_screensaver, locked=False)

        assert fake_client.apply_policy_calls[-1] == (1, DeviceTarget.BLOCK, Persistence.UNCHANGED)


class TestAutomaticAllowsNeverClearPersistence:
    """Slice 5 -- the three non-user allow paths must never delete a standing rule.

    These fire with nobody clicking: the list-devices HID safety net, the
    anti-lockout branch, and the pending-unlock allow.  If any of them carried
    `Once` semantics it would erase an administrator's permanent `block` from
    a path with no user in the loop -- privilege escalation dressed up as a
    temporary allow.  They are `UNCHANGED`, and that is a security property,
    not a convenient default.
    """

    _RULE = ('block id 1234:abcd serial "" name "Keyboard" hash "aaa111" '
             'parent-hash "" via-port "1-1" with-interface 03:00:00 '
             'with-connect-type hotplug')

    def test_anti_lockout_branch_allows_without_clearing(self, tray_app, fake_client,
                                                         fake_screensaver) -> None:
        """HID inserted while the screen is already locked: allow, persistence untouched."""
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert fake_client.remove_rule_calls == []

    def test_pending_unlock_allow_does_not_clear(self, tray_app, fake_client, fake_screensaver) -> None:
        _wait_for_lock(tray_app, 1)

        fake_screensaver._active = True
        tray_app._engine.on_screensaver_locked(True)

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert fake_client.remove_rule_calls == []

    def test_list_devices_hid_safety_net_does_not_clear(self, tray_app, fake_client,
                                                        fake_screensaver) -> None:
        fake_screensaver._active = True
        _wait_for_lock(tray_app, 1)

        tray_app._engine.on_list_devices_result([Device.from_dbus(1, self._RULE)])

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert fake_client.remove_rule_calls == []


class TestAntiLockoutBranch:
    """The locked-screen allow must stand alone — REVIEW-2026-09-28 finding #1.

    A HID device inserted while the screen is already locked is allowed at
    once so it can type the password; that allow is the invariant this app
    exists to enforce.  What this class pins is everything the branch must
    NOT do around it: no dialog, no deferred state, no lock timer, no notice
    a locked user cannot read — and, crucially, that the known rules are not
    asked first, so a keyboard that they allow is still let through while
    locked.
    """

    _RULE = ('block id 1234:abcd serial "" name "Keyboard" hash "aaa111" '
             'parent-hash "" via-port "1-1" with-interface 03:00:00 '
             'with-connect-type hotplug')

    def test_the_allow_fires_alone(self, tray_app, fake_client, fake_screensaver, mocker) -> None:
        show = mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]
        assert tray_app._open_dialogs == {}
        assert tray_app._engine._hid_pending_devices == set()
        assert tray_app._engine._screensaver_pending_devices == set()
        assert not tray_app._hid_lock_timer.isActive()
        assert not show.called

    def test_the_allow_precedes_the_permanent_rule_skip(self, tray_app, fake_client,
                                                        fake_screensaver) -> None:
        """Ordering pin: the permanent-rule skip must not eat the locked-screen allow.

        The rule check sits after the anti-lockout branch in
        _on_device_presence_changed.  A refactor that moved it first would
        let a whitelisted keyboard be skipped while the screen is locked,
        leaving it unable to type the password that unlocks the session.
        """
        fake_client.list_rules_result.emit([(1, self._RULE.replace("block", "allow", 1))])
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})

        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.UNCHANGED)]

    def test_disabled_treatment_defers_while_locked_instead_of_allowing(
            self, qapp, fake_client, fake_screensaver) -> None:
        """Settings off: a locked screen defers the insert — it never auto-allows."""
        with (
            patch("usbguard_gui.app.USBGuardClient", return_value=fake_client),
            patch("usbguard_gui.app.ScreensaverMonitor", return_value=fake_screensaver),
        ):
            app = USBGuardTrayApp(qapp, settings=_FakeSettings(disable_hid_treatment=True))
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(
            1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self._RULE, {})

        assert fake_client.apply_policy_calls == []
        assert app._engine._screensaver_pending_devices == {dialog_identity(Device.from_dbus(1, self._RULE))}
        assert app._engine._hid_pending_devices == set()
        assert app._open_dialogs == {}
        app._quit()


class TestDecisionsSurviveAFlappingDevice:
    """A device dropping off the bus must not take the user's options with it.

    Observed: the dialog for a Smart IR Blaster closed in under three seconds
    -- REMOVE closed it, and the cooldown then suppressed the next one -- so
    there was nothing left to click at all.  The dialog now stays open, and a
    choice made while the device is away is held and applied on its next
    appearance.
    """

    _IR = (
        'block id 045c:0131 serial "IR1" name "Smart IR Blaster" hash "irhash1" '
        'parent-hash "" via-port "1-2" with-interface ff:00:00 with-connect-type "hotplug"'
    )

    def _open(self, tray_app, mocker, number: int = 292):
        mocker.patch.object(tray_app._tray, "showMessage")
        tray_app._show_device_dialog(Device.from_dbus(number, self._IR))
        return tray_app._open_dialogs[number]

    def _remove(self, tray_app, number: int = 292) -> None:
        tray_app._on_device_presence_changed(number, int(PresenceEvent.REMOVE),
                                             int(DeviceTarget.BLOCK), self._IR, {})

    @property
    def _ident(self) -> str:
        return dialog_identity(Device.from_dbus(292, self._IR))

    def test_removal_keeps_the_dialog_open_but_marks_the_device_gone(self, tray_app, mocker) -> None:
        dialog = self._open(tray_app, mocker)
        assert dialog.device_present is True

        self._remove(tray_app)

        assert tray_app._open_dialogs.get(292) is dialog, "the dialog must survive the REMOVE"
        assert dialog.device_present is False

    def test_always_while_absent_writes_the_rule_immediately(self, tray_app, fake_client, mocker) -> None:
        """A permanent rule is inert data -- appendRule needs no device.  There
        is nothing to defer, and nothing to authorize either."""
        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)

        dialog._choose(DeviceTarget.BLOCK, Persistence.ALWAYS)

        assert fake_client.persist_rule_calls[-1] == (292, DeviceTarget.BLOCK, self._IR)
        assert fake_client.apply_policy_calls == [], "no live device to authorize"
        assert tray_app._engine._pending_decisions == {}, "nothing queued -- it already landed"

    def test_once_while_absent_is_queued_not_applied(self, tray_app, fake_client, mocker) -> None:
        """`Once` is a live state that expires, so it genuinely needs the device."""
        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)

        dialog._choose(DeviceTarget.BLOCK, Persistence.ONCE)

        assert fake_client.apply_policy_calls == []
        assert fake_client.persist_rule_calls == []
        assert self._ident in tray_app._engine._pending_decisions

    def test_the_queued_decision_applies_on_the_next_appearance(self, tray_app, fake_client, mocker) -> None:
        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)
        dialog._choose(DeviceTarget.ALLOW, Persistence.ONCE)

        tray_app._show_device_dialog(Device.from_dbus(301, self._IR))

        assert fake_client.apply_policy_calls[-1] == (301, DeviceTarget.ALLOW, Persistence.ONCE)
        assert tray_app._engine._pending_decisions == {}

    def test_a_queued_decision_does_not_open_a_fresh_prompt(self, tray_app, mocker) -> None:
        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)
        dialog._choose(DeviceTarget.BLOCK, Persistence.ONCE)
        before = tray_app._tray.showMessage.call_count

        tray_app._show_device_dialog(Device.from_dbus(302, self._IR))

        assert tray_app._tray.showMessage.call_count == before, "the user already decided"
        assert len(tray_app._open_dialogs) == 0, "the answered dialog closed; no new one opens"

    def test_a_held_allow_once_does_not_suppress_the_following_blocked_return(self, tray_app, fake_client,
                                                                              mocker) -> None:
        mocker.patch("usbguard_gui.app.time.monotonic", return_value=100.0)
        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)
        dialog._choose(DeviceTarget.ALLOW, Persistence.ONCE)
        tray_app._on_device_presence_changed(301, PresenceEvent.INSERT, DeviceTarget.BLOCK, self._IR, {})
        assert tray_app._open_dialogs == {}, "this return consumes the held choice"

        self._remove(tray_app, 301)
        tray_app._on_device_presence_changed(302, PresenceEvent.INSERT, DeviceTarget.BLOCK, self._IR, {})

        assert 302 in tray_app._open_dialogs, "the held Once was consumed and expired on disconnect"
        assert fake_client.apply_policy_calls == [(301, DeviceTarget.ALLOW, Persistence.ONCE)]

    def test_a_choice_made_while_present_applies_immediately(self, tray_app, fake_client, mocker) -> None:
        dialog = self._open(tray_app, mocker)

        dialog._choose(DeviceTarget.BLOCK, Persistence.ONCE)

        assert fake_client.apply_policy_calls[-1] == (292, DeviceTarget.BLOCK, Persistence.ONCE)
        assert tray_app._engine._pending_decisions == {}

    def test_the_pending_cap_drops_the_oldest_and_says_so(self, tray_app, mocker) -> None:
        for i in range(MAX_PENDING_DECISIONS):
            tray_app._engine._pending_decisions[f"hash:filler{i}"] = (DeviceTarget.BLOCK, Persistence.ONCE)
        dropped = mocker.patch("usbguard_gui.decision.log.warning")

        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)
        dialog._choose(DeviceTarget.BLOCK, Persistence.ONCE)

        assert len(tray_app._engine._pending_decisions) == MAX_PENDING_DECISIONS
        assert self._ident in tray_app._engine._pending_decisions
        assert dropped.called
        # Which one goes matters.  `dict.popitem()` is LIFO, so the cap used to
        # evict the *newest* queued decision and pin the 32 oldest forever --
        # keeping the stalest decisions and discarding the one the user made a
        # moment ago, which is the opposite of what the log line says.
        assert "hash:filler0" not in tray_app._engine._pending_decisions, "the oldest queued decision goes first"
        assert f"hash:filler{MAX_PENDING_DECISIONS - 1}" in tray_app._engine._pending_decisions, \
            "the newest queued decisions stay"
        assert dropped.call_args.args[-1] == "hash:filler0", "the log must name the entry it actually dropped"

    def test_a_retargeted_dialog_knows_the_device_is_back(self, tray_app, fake_client, mocker) -> None:
        """Retargeting must restore presence.

        Without it the dialog keeps the "away" flag set by the previous REMOVE,
        so a click made just after a re-appearance takes the no-live-device
        path and the live half of the decision is silently skipped.
        """
        dialog = self._open(tray_app, mocker)
        self._remove(tray_app)
        assert dialog.device_present is False

        tray_app._show_device_dialog(Device.from_dbus(301, self._IR))

        assert dialog.device_present is True, "the device we just re-targeted is on the bus"
        dialog._choose(DeviceTarget.ALLOW, Persistence.ONCE)
        assert fake_client.apply_policy_calls[-1] == (301, DeviceTarget.ALLOW, Persistence.ONCE)
        assert tray_app._engine._pending_decisions == {}, "nothing to queue, it applied live"


class TestAQueuedDecisionDrainsOnEveryReturnPath:
    """A decision the user already made must not depend on how the device comes back.

    ``_show_device_dialog`` is the only place a queued decision was ever
    applied, and the INSERT handler returns before reaching it whenever the
    device needs no prompt -- it came back already allowed, or it is a HID
    device heading for the lock-first flow.  So the one case the queue exists
    for (a device that flaps) lost the decision precisely when the device's own
    policy disagreed with the user's choice.  The HID path is the sharp end: a
    queued `Block` became an auto-allow on the next unlock.
    """

    _IR = (
        'block id 045c:0131 serial "IR1" name "Smart IR Blaster" hash "irhash1" '
        'parent-hash "" via-port "1-2" with-interface ff:00:00 with-connect-type "hotplug"'
    )
    _KEYBOARD = (
        'block id 046d:c52b serial "KB1" name "Keyboard" hash "kbhash1" '
        'parent-hash "" via-port "1-3" with-interface 03:01:01 with-connect-type "hotplug"'
    )

    def _queue(self, tray_app, mocker, rule: str, target: DeviceTarget = DeviceTarget.BLOCK) -> None:
        """Leave a decision in the queue the way the user does: decide while away."""
        mocker.patch.object(tray_app._tray, "showMessage")
        tray_app._show_device_dialog(Device.from_dbus(292, rule))
        dialog = tray_app._open_dialogs[292]
        tray_app._on_device_presence_changed(292, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), rule, {})
        dialog._choose(target, Persistence.ONCE)
        assert tray_app._engine._pending_decisions, "precondition: the decision is queued"

    def _insert(self, tray_app, rule: str, target: DeviceTarget, number: int = 301) -> None:
        tray_app._on_device_presence_changed(number, int(PresenceEvent.INSERT), int(target), rule, {})

    def test_a_device_that_returns_allowed_still_gets_the_queued_decision(self, tray_app, fake_client, mocker):
        """The INSERT handler skips allowed devices -- but not a decided one.

        A wildcard `allow id ...` underneath the device brings it back with
        target=ALLOW, and the queued `Block Once` was dropped without a word.
        """
        self._queue(tray_app, mocker, self._IR)

        self._insert(tray_app, self._IR, DeviceTarget.ALLOW)

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._pending_decisions == {}, "the queue must not hold a decision it already applied"

    def test_a_queued_decision_wins_over_the_hid_lock_flow(self, tray_app, fake_client, mocker):
        """The queued choice is the user's; the lock-first flow is the default for undecided devices.

        Without this the keyboard lands in _hid_pending_devices and is
        auto-allowed on the next unlock -- the exact opposite of the `Block`
        the user clicked while it was off the bus.
        """
        self._queue(tray_app, mocker, self._KEYBOARD)

        self._insert(tray_app, self._KEYBOARD, DeviceTarget.BLOCK)

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._hid_pending_devices == set(), "a decided device never enters the lock-first flow"
        assert not tray_app._hid_lock_timer.isActive(), "nothing to lock for"
        assert tray_app._engine._pending_decisions == {}

    def test_a_queued_decision_applies_even_while_the_screen_is_locked(self, tray_app, fake_client,
                                                                       fake_screensaver, mocker):
        """Deferral is for devices nobody has decided about yet."""
        self._queue(tray_app, mocker, self._IR)
        fake_screensaver._active = True

        self._insert(tray_app, self._IR, DeviceTarget.BLOCK)

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._screensaver_pending_devices == set(), "already decided -- nothing to prompt on unlock"

    def test_an_undecided_device_is_untouched_by_the_drain(self, tray_app, fake_client, mocker):
        """The drain must not swallow the normal paths it now runs ahead of."""
        mocker.patch.object(tray_app._tray, "showMessage")

        self._insert(tray_app, self._KEYBOARD, DeviceTarget.BLOCK)

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == {301}, "no queued decision, so the HID flow still owns it"


class TestAQueuedAllowStillObeysTheLockContract:
    """A queued decision must not become a way around the lock-first flow.

    Draining the queue ahead of everything is right for `Block` -- it is
    strictly safer than the default.  For `Allow` on a device with a HID
    interface it is not: the whole point of the lock-first flow is that a
    keyboard is only ever authorized behind a password prompt, and a decision
    the user made minutes ago while the device was off the bus is no substitute
    for that.  So the live authorize goes back to the lock flow.  The `Once`
    clear that goes with it is not performed either -- see
    `TestAHandbackQueuedAllowSaysWhatWasLost` for why, and for the warning
    that keeps the loss from being silent.
    """

    _KEYBOARD = (
        'block id 046d:c52b serial "KB1" name "Keyboard" hash "kbhash1" '
        'parent-hash "" via-port "1-3" with-interface 03:01:01 with-connect-type "hotplug"'
    )
    _IR = (
        'block id 045c:0131 serial "IR1" name "Smart IR Blaster" hash "irhash1" '
        'parent-hash "" via-port "1-2" with-interface ff:00:00 with-connect-type "hotplug"'
    )

    def _queue(self, tray_app, mocker, rule: str, target: DeviceTarget, persistence: Persistence) -> None:
        mocker.patch.object(tray_app._tray, "showMessage")
        tray_app._show_device_dialog(Device.from_dbus(292, rule))
        dialog = tray_app._open_dialogs[292]
        tray_app._on_device_presence_changed(292, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), rule, {})
        dialog._choose(target, persistence)

    def _insert(self, tray_app, rule: str) -> None:
        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), rule, {})

    def test_a_queued_allow_on_a_hid_device_goes_through_the_lock(self, tray_app, fake_client, mocker):
        self._queue(tray_app, mocker, self._KEYBOARD, DeviceTarget.ALLOW, Persistence.ONCE)

        self._insert(tray_app, self._KEYBOARD)

        assert fake_client.apply_policy_calls == [], "no live allow without the lock gate"
        assert tray_app._engine._hid_pending_devices == {301}, "the lock-first flow owns the authorize"
        assert tray_app._hid_lock_timer.isActive()

    def test_an_always_never_reaches_the_queue_at_all(self, tray_app, fake_client, mocker):
        """So the lock gate costs the user nothing durable.

        A permanent rule needs no live device, so `Always` chosen while the
        device is away is written at click time rather than queued -- which is
        why handing a queued `Allow` back to the lock flow can only ever defer
        a `Once`, never discard an `Always`.
        """
        self._queue(tray_app, mocker, self._KEYBOARD, DeviceTarget.ALLOW, Persistence.ALWAYS)

        assert tray_app._engine._pending_decisions == {}, "written, not queued"
        assert fake_client.persist_rule_calls == [(292, DeviceTarget.ALLOW, self._KEYBOARD)]
        assert fake_client.apply_policy_calls == [], "no live device to authorize"

    def test_a_once_queue_writes_no_rule(self, tray_app, fake_client, mocker):
        self._queue(tray_app, mocker, self._KEYBOARD, DeviceTarget.ALLOW, Persistence.ONCE)

        self._insert(tray_app, self._KEYBOARD)

        assert fake_client.persist_rule_calls == []

    def test_a_queued_block_on_a_hid_device_applies_at_once(self, tray_app, fake_client, mocker):
        """Block is strictly safer than the flow it replaces, so it needs no gate."""
        self._queue(tray_app, mocker, self._KEYBOARD, DeviceTarget.BLOCK, Persistence.ONCE)

        self._insert(tray_app, self._KEYBOARD)

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._hid_pending_devices == set()

    def test_a_queued_allow_on_a_non_hid_device_applies_at_once(self, tray_app, fake_client, mocker):
        """The contract is about HID; nothing else is gated."""
        self._queue(tray_app, mocker, self._IR, DeviceTarget.ALLOW, Persistence.ONCE)

        self._insert(tray_app, self._IR)

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.ALLOW, Persistence.ONCE)]

    def test_a_queued_allow_applies_at_once_when_hid_treatment_is_off(self, tray_app, fake_client,
                                                                      fake_settings, mocker):
        """There is no lock-first flow to defer to once the user has disabled it."""
        self._queue(tray_app, mocker, self._KEYBOARD, DeviceTarget.ALLOW, Persistence.ONCE)
        fake_settings.set_disable_hid_treatment(True)

        self._insert(tray_app, self._KEYBOARD)

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.ALLOW, Persistence.ONCE)]
        assert tray_app._engine._hid_pending_devices == set()


class TestQueuedDecisionSafetyAndIdentity:
    """Held HID allows are handed back, held Block/Reject drain freely, and
    no held choice can migrate to a sibling hub."""

    @pytest.mark.parametrize("lock_state", ["unavailable", "inhibited"])
    @pytest.mark.parametrize("interfaces", ["03:01:01", "{ 03:01:01 08:06:50 }"])
    def test_held_hid_allow_requires_a_fresh_choice_when_lock_cannot_run(self, tray_app, fake_client,
                                                                         fake_screensaver, queued_decision,
                                                                         lock_state, interfaces):
        rule = KEYBOARD_RULE.replace("with-interface 03:01:01", f"with-interface {interfaces}")
        show = queued_decision(DeviceTarget.ALLOW, rule=rule)
        if lock_state == "unavailable":
            fake_screensaver._connected = False
            fake_screensaver.connection_changed.emit(False)
        else:
            fake_screensaver._inhibited = True

        tray_app._on_device_presence_changed(301, PresenceEvent.INSERT, DeviceTarget.BLOCK, rule, {})

        assert not fake_screensaver.active
        assert fake_client.apply_policy_calls == []
        assert fake_client.persist_rule_calls == []
        assert tray_app._engine._pending_decisions == {}
        assert any(c.args[0] == HANDBACK_NOTICE_TITLE for c in show.call_args_list)
        assert tray_app._open_dialogs[301].device_present
        assert tray_app._engine._hid_pending_devices == set()
        assert not tray_app._hid_lock_timer.isActive()
        if lock_state == "inhibited":
            # A fresh click with the device in hand is the normal inhibited flow.
            tray_app._open_dialogs[301]._on_allow_once()
            assert fake_client.apply_policy_calls == [(301, DeviceTarget.ALLOW, Persistence.ONCE)]

    def test_same_hash_hubs_keep_separate_dialogs_and_click_targets(self, tray_app, fake_client):
        first = IR_RULE
        sibling = first.replace('via-port "1-2"', 'via-port "1-2.1"')
        tray_app._on_device_presence_changed(1, PresenceEvent.INSERT, DeviceTarget.BLOCK, first, {})
        first_dialog = tray_app._open_dialogs[1]
        tray_app._on_device_presence_changed(2, PresenceEvent.INSERT, DeviceTarget.BLOCK, sibling, {})

        assert set(tray_app._open_dialogs) == {1, 2}
        assert tray_app._open_dialogs[1] is first_dialog
        first_dialog._on_allow_once()
        assert fake_client.apply_policy_calls == [(1, DeviceTarget.ALLOW, Persistence.ONCE)]
        assert fake_client.apply_policy_rules == [first]
        assert 2 in tray_app._open_dialogs

    @pytest.mark.parametrize("attribute", ["via-port", "parent-hash"])
    def test_sibling_cannot_consume_a_queued_choice_or_its_cooldown(self, tray_app, fake_client,
                                                                    queued_decision, attribute):
        queued_decision(DeviceTarget.BLOCK, rule=IR_RULE)
        original = Device.from_dbus(292, IR_RULE)
        old_value = original.via_port if attribute == "via-port" else original.parent_hash
        sibling = IR_RULE.replace(f'{attribute} "{old_value}"', f'{attribute} "different"')

        tray_app._on_device_presence_changed(301, PresenceEvent.INSERT, DeviceTarget.BLOCK, sibling, {})

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._pending_decisions
        assert 301 in tray_app._open_dialogs, "A sibling needs its own prompt, even during the cooldown"
        tray_app._on_device_presence_changed(302, PresenceEvent.INSERT, DeviceTarget.BLOCK, IR_RULE, {})
        assert fake_client.apply_policy_calls == [(302, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._pending_decisions == {}

    def test_queued_once_forwards_the_returning_instances_rule(self, tray_app, fake_client, queued_decision):
        queued_decision(DeviceTarget.BLOCK, rule=IR_RULE)
        updated = IR_RULE.replace('with-connect-type "hotplug"', 'with-connect-type "unknown"')

        tray_app._on_device_presence_changed(301, PresenceEvent.INSERT, DeviceTarget.ALLOW, updated, {})

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert fake_client.apply_policy_rules == [updated]
        assert tray_app._engine._pending_decisions == {}

    def test_queued_block_drains_while_lock_unavailable(self, tray_app, fake_client, fake_screensaver,
                                                        queued_decision):
        """Block needs no lock: a held choice applies the moment the device is
        back — even with the locker down — and consumes the insertion, so no
        fresh prompt is needed."""
        queued_decision(DeviceTarget.BLOCK, rule=IR_RULE)
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)

        tray_app._on_device_presence_changed(301, PresenceEvent.INSERT, DeviceTarget.BLOCK, IR_RULE, {})

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._pending_decisions == {}
        assert tray_app._open_dialogs == {}


def _handback_notice(show) -> tuple[str, str]:
    """The handback notice the tray was shown, selected by identity not prose."""
    for call in show.call_args_list:
        if call.args[0] == HANDBACK_NOTICE_TITLE:
            return call.args[0], call.args[1]
    raise AssertionError(f"no handback notice was raised; got {[c.args[0] for c in show.call_args_list]}")


def _says_clear_did_not_happen(body: str) -> bool:
    """Does the wording report that no permanent rule was cleared?

    Keyed on the claim, not on one sentence.  The wording is user-facing and
    gets improved; an assertion pinned to a literal turns every rewording into
    a test failure that has nothing to do with whether the claim is being made.
    """
    return bool(_NEGATED_CLEAR.search(body.lower()))


def _asserts_a_rule_the_app_never_read(body: str) -> bool:
    """Does the wording state as fact that the device *has* a standing rule?

    `apply_pending_decision` never reads the ruleset -- the app tracks
    permanent *allow* hashes only -- so it cannot say one is there.  "cleared
    no permanent rule" and "any rule it has" are both fine; a definite
    possessive is not, because it asserts existence the code never checked.
    """
    return bool(_EXISTENCE_ASSERTION.search(body.lower()))


# Any way of saying the clear did not happen.  Apostrophes are matched both
# ways because user-facing strings drift between ASCII and typographic.
_NEGATED_CLEAR = re.compile(r"cleared no|n[o'\u2019]t cleared|n[o'\u2019]t clear|no permanent rule")

# A definite, unhedged reference to a standing permanent rule.
_EXISTENCE_ASSERTION = re.compile(r"\b(?:its|the|this)\s+standing permanent rule\b")


class TestAHandbackQueuedAllowSaysWhatWasLost:
    """F3 -- handing a queued `Allow` back to the lock flow drops the `Once`
    clear, and that has to be said out loud.

    The handback is right for the *live* half: a click made minutes ago while
    the device was off the bus does not prove anybody is at the machine, so
    the authorize waits for the lock.  But `Once` is two halves, and the
    durable one -- "clear the standing permanent rule" -- is not performed by
    the lock-first flow, which authorizes with `UNCHANGED`.  Before this the
    decision was popped and dropped with one log line, so a user who clicked
    *Allow Once* on a permanently blocked keyboard kept the permanent rule
    and was never told.

    The clear is deliberately *not* performed outside the lock: dropping a
    standing `block` widens what the *next* insertion does, and acting on a
    stale click is exactly what the lock contract refuses to do.  So the fix
    is honesty rather than action -- the user is told the standing rule
    survived, and can decide again with the device in hand.
    """

    def test_a_handback_warns_that_the_standing_rule_was_kept(self, tray_app, fake_client, queued_decision):
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        assert tray_app._engine._hid_pending_devices == {301}, "the lock-first flow owns the authorize"
        titles = [c.args[0] for c in show.call_args_list]
        assert any(t == HANDBACK_NOTICE_TITLE for t in titles), \
            f"the user must be told the clear did not happen; got {titles}"

    def test_the_handback_warning_says_the_clear_was_not_made(self, tray_app, fake_client, queued_decision):
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        _title, body = _handback_notice(show)
        assert _says_clear_did_not_happen(body), \
            f"the durable half of the click is what did not happen: {body!r}"
        assert "did not take effect" not in body, \
            "the live half DOES still take effect behind the lock -- do not claim otherwise"

    def test_the_notice_title_claims_no_lock_screen(self, tray_app, fake_client, queued_decision):
        """The title is the one part with no room to hedge, so it must not claim.

        Whether a lock screen ever arrives is decided after
        `apply_pending_decision` returns -- a device that comes back already
        allowed never enters the lock flow at all.  A title naming the lock is
        therefore a forecast, and forecasts are what this notice got wrong.
        """
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        title, _body = _handback_notice(show)
        assert "lock" not in title.lower(), f"the title forecasts a lock screen: {title!r}"

    def test_the_notice_bodies_never_promise_a_live_authorize(self, tray_app, fake_client, queued_decision):
        """Checked against the whole promise list, not one string that was once wrong."""
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        _title, body = _handback_notice(show)
        promised = [p for p in _LIVE_AUTHORIZE_PROMISES if p in body.lower()]
        assert not promised, f"the notice forecasts the live half: {promised} in {body!r}"

    def test_the_handback_warning_names_the_device(self, tray_app, fake_client, queued_decision):
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        body = next(c.args[1] for c in show.call_args_list if c.args[0] == HANDBACK_NOTICE_TITLE)
        assert "301" in body, "the user needs to know which device still carries the rule"

    def test_a_queued_allow_that_applied_live_raises_no_handback_warning(self, tray_app, fake_client, queued_decision):
        """Nothing was handed back on a non-HID device, so nothing was lost."""
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, IR_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             IR_RULE, {})

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.ALLOW, Persistence.ONCE)]
        assert not any(c.args[0] == HANDBACK_NOTICE_TITLE for c in show.call_args_list)

    def test_a_queued_block_raises_no_handback_warning(self, tray_app, fake_client, queued_decision):
        """A queued Block applies whole -- no handback, no lost half."""
        show = queued_decision(DeviceTarget.BLOCK, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert not any(c.args[0] == HANDBACK_NOTICE_TITLE for c in show.call_args_list)

    def test_the_handback_still_leaves_no_queued_decision_behind(self, tray_app, fake_client, queued_decision):
        """The warning is not a re-queue: the entry must not linger and fire twice."""
        queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        assert tray_app._engine._pending_decisions == {}


class TestWaitingDevicesSurviveADaemonRestart:
    """A device inserted behind the lock is prompted for at unlock, also when
    USBGuard restarted in between and numbered the devices anew."""

    WAITING = Device.from_dbus(1, IR_RULE)
    #: Another blocked device, which holds the old number after the restart.
    OTHER = Device.from_dbus(1, KEYBOARD_RULE)

    @pytest.fixture(autouse=True)
    def waiting(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_screensaver._active = True
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), IR_RULE, {})
        assert tray_app._open_dialogs == {}

    @staticmethod
    def _daemon(fake_client, *, up: bool) -> None:
        fake_client._connected = up
        fake_client.connection_changed.emit(up)

    @staticmethod
    def _unlock(fake_screensaver) -> None:
        fake_screensaver._active = False
        fake_screensaver.active_changed.emit(False)

    @staticmethod
    def _answer(fake_client, *devices: Device) -> None:
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], list(devices))

    def test_a_restart_behind_the_lock(self, tray_app, fake_client, fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        self._unlock(fake_screensaver)

        self._answer(fake_client, self.OTHER, Device.from_dbus(8, IR_RULE))

        assert set(tray_app._open_dialogs) == {8}

    def test_an_unlock_while_the_daemon_is_away(self, tray_app, fake_client, fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._unlock(fake_screensaver)
        fake_client.list_devices_correlated.emit(fake_client.fetch_devices_calls[-1], None)
        self._daemon(fake_client, up=True)

        self._answer(fake_client, self.OTHER, Device.from_dbus(8, IR_RULE))

        assert set(tray_app._open_dialogs) == {8}

    def test_a_device_unplugged_during_the_restart_is_dropped(self, tray_app, fake_client, fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        self._unlock(fake_screensaver)

        self._answer(fake_client, self.OTHER)

        assert tray_app._open_dialogs == {}

    def test_another_device_with_the_old_number_does_not_cancel_it(self, tray_app, fake_client,
                                                                   fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        fake_client.device_presence_changed.emit(1, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK),
                                                 KEYBOARD_RULE, {})
        self._unlock(fake_screensaver)

        self._answer(fake_client, Device.from_dbus(8, IR_RULE))

        assert set(tray_app._open_dialogs) == {8}

    def test_unplugging_it_under_its_new_number_cancels_it(self, tray_app, fake_client, fake_screensaver) -> None:
        self._daemon(fake_client, up=False)
        self._daemon(fake_client, up=True)
        fake_client.device_presence_changed.emit(8, int(PresenceEvent.REMOVE), int(DeviceTarget.BLOCK), IR_RULE, {})

        self._unlock(fake_screensaver)

        assert fake_client.fetch_devices_calls == [], "nothing is left to ask about"


class TestLockerRestartInvalidatesLockState:
    """A replacement locker cannot authorize HID using the departed owner's state."""

    def test_unlocked_replacement_does_not_auto_allow_before_its_state_arrives(self, tray_app, fake_client):
        import asyncio
        from unittest.mock import AsyncMock

        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME, ScreensaverMonitor, _ScreensaverThread

        monitor = ScreensaverMonitor()
        tray_app._screensaver = monitor
        monitor.connection_changed.connect(tray_app._engine.on_lock_availability_changed)
        monitor.active_changed.connect(tray_app._engine.on_screensaver_locked)
        worker = _ScreensaverThread()
        worker.connected.connect(monitor._on_connected)
        worker.active_changed.connect(monitor._on_active_changed)

        async def scenario():
            worker._loop = asyncio.get_running_loop()
            worker._proxy = MagicMock(call_get_active=AsyncMock(return_value=False))
            worker._on_active_changed(True)
            worker._on_name_owner_changed(SCREENSAVER_BUS_NAME, ":old", "")
            worker._on_name_owner_changed(SCREENSAVER_BUS_NAME, "", ":new")
            tray_app._on_device_presence_changed(1, PresenceEvent.INSERT, DeviceTarget.BLOCK, KEYBOARD_RULE, {})
            assert not monitor.connected
            assert not monitor.active
            for _ in range(3):
                await asyncio.sleep(0)

        asyncio.run(scenario())
        assert monitor.connected
        assert not monitor.active
        assert fake_client.apply_policy_calls == []


class TestTheHandbackWarningPromisesNothingItCannotKeep:
    """F6 -- the warning fires *before* the already-allowed early return.

    `apply_pending_decision` runs ahead of every other reaction to an
    insertion; that ordering is the whole point of it.  But one of the
    reactions it runs ahead of is "the device came back already allowed, do
    nothing", and a HID device reaches that when a permanent allow rule put it
    there.  The lock-first flow then never runs, so a notice telling the user
    their Allow "will be authorized only behind the lock screen" described
    something that was not going to happen -- harmless to the device, which is
    allowed either way, but the user is being told about a password prompt
    they will never see.

    The notice itself still belongs on this path: its load-bearing half is that
    no permanent rule was cleared, and that is true however the insertion is
    handled.  Whether a rule *exists* is not something this method knows -- the
    app tracks permanent *allow* hashes only, and a device returning already
    allowed may be governed by a broader wildcard rule (which a `Once` never
    removes) or by the daemon's default policy with no device-specific rule at
    all.  So the notice states only what holds either way, and says nothing
    about the live half, which it does not get to decide.
    """

    def test_the_notice_still_fires_when_the_device_returns_allowed(self, tray_app, fake_client, queued_decision):
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.ALLOW),
                                             KEYBOARD_RULE, {})

        assert any(c.args[0] == HANDBACK_NOTICE_TITLE for c in show.call_args_list), \
            "the kept permanent rule is real however the insertion is handled"

    def test_the_notice_does_not_promise_an_authorize_that_never_happens(self, tray_app, fake_client, queued_decision):
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.ALLOW),
                                             KEYBOARD_RULE, {})

        assert tray_app._engine._hid_pending_devices == set(), "an already-allowed device never enters the lock flow"
        title, body = _handback_notice(show)
        promised = [p for p in _LIVE_AUTHORIZE_PROMISES if p in body.lower()]
        assert not promised, \
            f"no lock screen is coming on this path; do not promise one: {promised} in {body!r}"
        assert "lock" not in title.lower(), f"nor in the title: {title!r}"

    def test_the_notice_does_not_assert_a_permanent_rule_the_app_never_looked_for(self, tray_app,
                                                                                  fake_client,
                                                                                  queued_decision):
        """The app tracks permanent *allow* hashes only -- it cannot know.

        A keyboard prompted during a lock inhibitor (a dnf transaction, "prevent
        screen lock"), flapped, clicked `Allow Once` and returned once the
        inhibitor lifted has usually no standing rule at all, and the clear
        would have been a no-op.  Stating flatly that "its standing permanent
        rule was not cleared" sends that user looking through rules.conf for a
        rule that was never there.
        """
        show = queued_decision(DeviceTarget.ALLOW, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK),
                                             KEYBOARD_RULE, {})

        _title, body = _handback_notice(show)
        assert _says_clear_did_not_happen(body), \
            f"the durable half of the click is still what did not happen: {body!r}"
        assert not _asserts_a_rule_the_app_never_read(body), \
            f"the app never read the ruleset -- it must not assert the rule exists: {body!r}"

    def test_a_queued_block_on_an_allowed_return_still_applies(self, tray_app, fake_client, queued_decision):
        """The handback is the ALLOW-only exception; a Block is not softened.

        A device coming back already allowed is precisely when a queued `Block`
        matters most, and it runs before the already-allowed return that would
        otherwise leave the keyboard live.
        """
        show = queued_decision(DeviceTarget.BLOCK, Persistence.ONCE, KEYBOARD_RULE)

        tray_app._on_device_presence_changed(301, int(PresenceEvent.INSERT), int(DeviceTarget.ALLOW),
                                             KEYBOARD_RULE, {})

        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert not any(c.args[0] == HANDBACK_NOTICE_TITLE for c in show.call_args_list)


class TestPermanentWriteFailure:
    """It is the only thing that tells the user a "permanent" choice lasted until unplug."""

    def test_a_permanent_write_failure_announces_itself(self, tray_app, fake_client, mocker) -> None:
        show = mocker.patch.object(tray_app._tray, "showMessage")

        fake_client.permanent_write_failed.emit(54, "allow", "Not authorized")

        assert len(show.call_args_list) == 1
        title, body, _icon, _ms = show.call_args.args
        assert title == "Permanent rule not saved"
        assert "54" in body and "allow" in body, f"the notice must name device and action: {body!r}"
        assert "Not authorized" in body, "the daemon's reason is the only diagnosis the user gets"
        assert "only until the device is unplugged" in body, \
            "without this the user reads a failed permanent rule as done"


class TestInsertionEntryGuards:
    """The skips in front of the flow: only a fresh INSERT starts a reaction.

    PRESENT fires for devices already connected at daemon start and UPDATE
    on policy changes; treating either as an insertion would spawn dialogs
    for every device at boot.  The empty-set guard on the HID lock timer
    covers the mirror image: every pending device was unplugged during the
    notification delay, and claiming a lock then would show a lie.
    """

    @pytest.mark.parametrize("event", [PresenceEvent.PRESENT, PresenceEvent.UPDATE])
    def test_non_insert_events_open_nothing_and_apply_nothing(self, tray_app, fake_client, event) -> None:
        fake_client.device_presence_changed.emit(1, int(event), int(DeviceTarget.BLOCK), KEYBOARD_RULE, {})

        assert tray_app._open_dialogs == {}
        assert tray_app._engine._hid_pending_devices == set()
        assert tray_app._engine._screensaver_pending_devices == set()
        assert fake_client.apply_policy_calls == []

    def test_the_lock_timer_with_no_pending_devices_claims_no_lock(self, tray_app, fake_screensaver) -> None:
        tray_app._engine._hid_pending_devices.clear()

        tray_app._engine.lock_for_pending_hid()

        assert fake_screensaver.lock_calls == 0

    def test_a_stale_identity_entry_cannot_retarget_a_dialog_that_is_gone(self, tray_app) -> None:
        """Identity remembers a dialog the map no longer holds — return False, keep both maps intact."""
        device = Device.from_dbus(7, IR_RULE)
        tray_app._open_dialog_identities[dialog_identity(device)] = 99

        assert tray_app._retarget_device_dialog(device) is False
        assert tray_app._open_dialogs == {}


class TestApplyPendingDecisionReturnContract:
    """The drain's return value decides whether an insertion is consumed.

    `apply_pending_decision` runs before every other reaction at two call
    sites (the INSERT handler and the prompt path): True means the user
    already decided and nothing else may react; False means fall through to
    the default flow.  The outcomes are reachable end-to-end through an
    INSERT, but the method itself is what the engine extraction moves
    wholesale — these pin it directly so a reordered branch fails here
    before the flows that wrap it go green.
    """

    def test_nothing_queued_falls_through(self, tray_app) -> None:
        assert tray_app._engine.apply_pending_decision(Device.from_dbus(1, IR_RULE)) is False

    def test_a_queued_block_is_consumed(self, tray_app, fake_client) -> None:
        device = Device.from_dbus(301, IR_RULE)
        tray_app._engine._pending_decisions[dialog_identity(device)] = (DeviceTarget.BLOCK,
                                                                        Persistence.ONCE)

        assert tray_app._engine.apply_pending_decision(device) is True
        assert fake_client.apply_policy_calls == [(301, DeviceTarget.BLOCK, Persistence.ONCE)]
        assert tray_app._engine._pending_decisions == {}

    def test_a_queued_hid_allow_is_handed_back_not_consumed(self, tray_app, fake_client, mocker) -> None:
        show = mocker.patch.object(tray_app._tray, "showMessage")
        device = Device.from_dbus(301, KEYBOARD_RULE)
        tray_app._engine._pending_decisions[dialog_identity(device)] = (DeviceTarget.ALLOW,
                                                                        Persistence.ONCE)

        assert tray_app._engine.apply_pending_decision(device) is False
        assert fake_client.apply_policy_calls == [], "a stale click may never authorize a HID device"
        assert tray_app._engine._pending_decisions == {}, "the handback is not a re-queue"
        assert any(c.args[0] == HANDBACK_NOTICE_TITLE for c in show.call_args_list)

    @pytest.mark.parametrize("target", [DeviceTarget.BLOCK, DeviceTarget.ALLOW])
    def test_lock_unavailable_still_drains_the_decision(self, tray_app, fake_client, fake_screensaver, mocker,
                                                        target: DeviceTarget) -> None:
        """Only a HID allow is lock-gated; a held choice on a non-HID device
        (or any Block) drains while the locker is down."""
        mocker.patch.object(tray_app._tray, "showMessage")
        fake_screensaver._connected = False
        fake_screensaver.connection_changed.emit(False)
        device = Device.from_dbus(301, IR_RULE)
        identity = dialog_identity(device)
        tray_app._engine._pending_decisions[identity] = (target, Persistence.ONCE)

        assert tray_app._engine.apply_pending_decision(device) is True
        assert tray_app._engine._pending_decisions == {}
        assert fake_client.apply_policy_calls == [(301, target, Persistence.ONCE)]


class TestDecisionEngineStateOwnership:
    """The tray's decision state is storage owned by DecisionEngine.

    Phase 3 put it behind property shims on `USBGuardTrayApp`; Phase 5.4
    deleted those, so the app must not re-grow them.  The app reaches the
    engine only through its public methods and accessors; the tests alone
    reach into its underscore state.
    """

    ENGINE_STATE = (
        "_pending_decisions", "_last_prompted_at", "_hid_pending_devices",
        "_hid_pending_info", "_locked_allows", "_pending_review_cycles",
        "_quarantined", "_denied_identities",
        "_ruleset", "_input_baseline",
        "_screensaver_pending_devices", "_pending_unlock_cycles",
        "_next_unlock_cycle_id",
        "_lock_available", "_lock_state_confirmed",
    )

    def test_the_engine_starts_with_an_empty_decision_state(self, tray_app) -> None:
        engine = tray_app._engine

        assert engine._pending_decisions == {}
        assert engine._last_prompted_at == {}
        assert engine._hid_pending_devices == set()
        assert engine._hid_pending_info == {}
        assert engine._locked_allows == {}
        assert engine._pending_review_cycles == {}
        assert engine._quarantined == {}
        assert engine._denied_identities == set()
        assert engine._ruleset is None
        assert engine._input_baseline is None
        assert engine._screensaver_pending_devices == set()
        assert engine._pending_unlock_cycles == {}
        assert engine._next_unlock_cycle_id == 0
        assert engine._lock_available is True
        assert engine._lock_state_confirmed is False

    def test_the_effect_signals_are_declared(self, tray_app) -> None:
        for name in ("show_dialog", "quarantine_opened", "quarantine_updated", "quarantine_closed",
                     "dialog_retarget", "notify", "schedule_lock"):
            assert hasattr(tray_app._engine, name), f"the engine must expose {name}"

    def test_the_tray_exposes_no_state_shims(self) -> None:
        for name in self.ENGINE_STATE:
            assert not isinstance(getattr(USBGuardTrayApp, name, None), property), (
                f"the app must not re-grow a {name} shim; readers must target tray._engine"
            )

    def test_the_app_never_touches_the_engines_private_members(self) -> None:
        import inspect

        import usbguard_gui.app

        source = inspect.getsource(usbguard_gui.app)

        assert re.findall(r"_engine\._\w+", source) == [], "use the engine's public interface"

    def test_the_accessors_read_and_stamp_the_engine_state(self, tray_app) -> None:
        engine = tray_app._engine
        assert engine.has_pending_hid is False
        assert engine.last_prompted("x") is None

        engine._hid_pending_devices.add(1)
        engine.mark_prompted("x", 12.5)

        assert engine.has_pending_hid is True
        assert engine.last_prompted("x") == 12.5

    def test_a_prompt_stamps_the_engine_cooldown_not_the_app(self, tray_app) -> None:
        device = _make_hid_device(1)

        tray_app._show_device_dialog(device)

        assert dialog_identity(device) in tray_app._engine._last_prompted_at
        assert "_last_prompted_at" not in vars(tray_app)

    def test_the_engine_reads_the_monitors_state_at_construction(
            self, qapp, fake_client, fake_screensaver, fake_settings) -> None:
        fake_screensaver._connected = False

        with (
            patch("usbguard_gui.app.USBGuardClient", return_value=fake_client),
            patch("usbguard_gui.app.ScreensaverMonitor", return_value=fake_screensaver),
        ):
            app = USBGuardTrayApp(qapp, settings=fake_settings)

        assert app._engine._lock_available is False
        app._quit()


class TestForgedInterfaceList:
    """A device's own name must not choose its HID treatment.

    The daemon writes the product string ahead of ``with-interface`` and does
    not escape braces, so a name can carry text that looks like an interface
    list.  Read as syntax, it turned a network adapter into a "keyboard" that
    the locked-screen branch authorised with no click at all, and a keyboard
    into "mass storage" that skipped the lock-first flow for an ordinary
    prompt.  These pin the engine's reaction; the parser's own tests live in
    `test_device.py`.
    """

    NIC_POSING_AS_HID = (
        'block id 0525:a4a2 serial "" name "USB Ethernet with-interface { 03:01:01 }" hash "nichash" '
        'parent-hash "" via-port "1-1" with-interface { 02:06:00 0a:00:00 } with-connect-type "hotplug"'
    )
    KEYBOARD_POSING_AS_STORAGE = (
        'block id 1234:5678 serial "" name "SanDisk Ultra with-interface { 08:06:50 }" hash "kbdhash" '
        'parent-hash "" via-port "1-2" with-interface { 03:01:01 08:06:50 } with-connect-type "hotplug"'
    )
    UNMATCHED_QUOTE = (
        'block id 0525:a4a2 serial "" name "USB Ethernet with-interface { 03:01:01 } junk '
        'with-interface { 02:06:00 0a:00:00 } x'
    )

    def test_an_unmatched_quote_cannot_forge_a_hid_interface(self, tray_app, fake_client,
                                                             fake_screensaver) -> None:
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(
            12, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self.UNMATCHED_QUOTE, {})

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == set()
        assert tray_app._engine._screensaver_pending_devices == {
            dialog_identity(Device.from_dbus(12, self.UNMATCHED_QUOTE))}

    def test_a_non_hid_device_is_not_authorised_behind_the_lock(self, tray_app, fake_client,
                                                                fake_screensaver) -> None:
        fake_screensaver._active = True

        fake_client.device_presence_changed.emit(
            12, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self.NIC_POSING_AS_HID, {})

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._screensaver_pending_devices == {
            dialog_identity(Device.from_dbus(12, self.NIC_POSING_AS_HID))}
        assert tray_app._engine._hid_pending_devices == set()

    def test_a_non_hid_device_does_not_start_the_lock_flow(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_client.device_presence_changed.emit(
            12, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self.NIC_POSING_AS_HID, {})

        assert fake_client.apply_policy_calls == []
        assert tray_app._engine._hid_pending_devices == set()
        assert not tray_app._hid_lock_timer.isActive()
        assert set(tray_app._open_dialogs) == {12}

    def test_a_keyboard_still_takes_the_lock_first_flow(self, tray_app, fake_client, fake_screensaver) -> None:
        fake_client.device_presence_changed.emit(
            9, int(PresenceEvent.INSERT), int(DeviceTarget.BLOCK), self.KEYBOARD_POSING_AS_STORAGE, {})

        assert tray_app._engine._hid_pending_devices == {9}
        assert tray_app._hid_lock_timer.isActive()
        assert tray_app._open_dialogs == {}
        assert fake_client.apply_policy_calls == []

    def test_a_keyboard_is_not_lock_gated_in_the_prompt(self, fake_client, fake_settings) -> None:
        """A manual allow needs no lock; the device is still classified HID."""
        dialog = DeviceActionDialog(Device.from_dbus(9, self.KEYBOARD_POSING_AS_STORAGE), client=fake_client,
                                    screensaver=_FakeScreensaver(connected=False), settings=fake_settings)

        assert dialog.device.has_hid_interface()
        assert dialog._btn_allow_once.isEnabled()
        assert dialog._btn_allow_always.isEnabled()
        assert dialog._btn_block_once.isEnabled()
