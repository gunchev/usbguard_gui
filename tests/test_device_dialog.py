"""Tests for the device action dialog."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest
from fakes import _FakeClient, _FakeScreensaver, _FakeSettings
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QLabel, QMessageBox, QProxyStyle, QPushButton, QStyle

from usbguard_gui.device import Device, DeviceTarget, Persistence
from usbguard_gui.device_dialog import DeviceActionDialog, QuarantineDialog
from usbguard_gui.ui_strings import DAEMON_NOT_CONNECTED_WARNING

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _dialog(*args, settings=None, **kwargs) -> DeviceActionDialog:
    """Build a dialog with a default fake settings store unless a test passes its own."""
    return DeviceActionDialog(*args, settings=settings if settings is not None else _FakeSettings(), **kwargs)


def _warning_box(dialog: DeviceActionDialog) -> QMessageBox | None:
    """The warning box the dialog is showing, if any."""
    return dialog.findChild(QMessageBox)


@pytest.fixture(params=[0, 1, 2, 3], ids=["Windows", "macOS", "KDE", "GNOME"])
def desktop_style(request, qapp):
    """Qt's four orders for the buttons of a dialog."""
    class Style(QProxyStyle):
        def styleHint(self, hint, option=None, widget=None, returnData=None) -> int:
            if hint is QStyle.StyleHint.SH_DialogButtonLayout:
                return request.param
            return super().styleHint(hint, option, widget, returnData)

    before = qapp.style().objectName()
    qapp.setStyle(Style())
    yield
    qapp.setStyle(before)


def _buttons_from_left(dialog: QDialog) -> list[str]:
    dialog.show()
    return [button.text() for button in sorted(dialog.findChildren(QPushButton), key=lambda button: button.x())]


_RULE = (
    'block id 1234:abcd serial "" name "Test Device" '
    'hash "abc123" parent-hash "" via-port "1-1" '
    "with-interface 03:00:00 with-connect-type hotplug"
)


class TestManualAllowsAreNotLockGated:
    """A deliberate click is proof a person is present, so a HID allow works
    even when the screen cannot be locked.  The lock guards only the automatic
    HID flow, which lives in the engine (see docs/USAGE.md -> HID Devices)."""

    @pytest.fixture()
    def dialog_with_screensaver(self, qapp, qtbot):
        screensaver = _FakeScreensaver(connected=False)
        dialog = _dialog(_make_device(), _FakeClient(), screensaver=screensaver,
                         settings=_FakeSettings())
        qtbot.addWidget(dialog)
        return dialog, screensaver

    def test_every_button_is_enabled_without_a_locker(self, dialog_with_screensaver) -> None:
        dialog, _ = dialog_with_screensaver

        for btn in (dialog._btn_allow_always, dialog._btn_allow_once, dialog._btn_block_once,
                    dialog._btn_block_always, dialog._btn_close):
            assert btn.isEnabled()

    @pytest.mark.parametrize("handler", ["_on_allow_always", "_on_allow_once"])
    def test_allow_handlers_apply_without_a_locker(self, dialog_with_screensaver, handler: str) -> None:
        dialog, _ = dialog_with_screensaver

        getattr(dialog, handler)()

        assert _warning_box(dialog) is None
        assert dialog.result_target is DeviceTarget.ALLOW
        dialog.close()

    @pytest.mark.parametrize("handler", ["_on_block_once", "_on_block_always"])
    def test_block_handlers_apply_without_a_locker(self, dialog_with_screensaver, handler: str) -> None:
        dialog, _ = dialog_with_screensaver

        getattr(dialog, handler)()

        assert _warning_box(dialog) is None
        assert dialog.result_target is DeviceTarget.BLOCK
        dialog.close()

    def test_lock_state_changes_do_not_touch_the_buttons(self, dialog_with_screensaver) -> None:
        dialog, screensaver = dialog_with_screensaver

        screensaver._connected = True
        screensaver.connection_changed.emit(True)
        screensaver._connected = False
        screensaver.connection_changed.emit(False)

        assert dialog._btn_allow_once.isEnabled()
        assert dialog._btn_allow_always.isEnabled()


class TestCloseIsDefaultButton:
    """The 'Close' button is the default: Enter dismisses the dialog safely
    (sends REJECT so USBGuard forgets the device) instead of triggering an
    allow action.  This eliminates the need to swallow key events."""

    def test_close_button_text(self, qapp, qtbot) -> None:
        dialog = _dialog(_make_device(), _FakeClient())
        qtbot.addWidget(dialog)
        assert dialog._btn_close.text() == "Close"

    def test_the_buttons_keep_their_order(self, desktop_style, qapp, qtbot) -> None:
        """GNOME and Xfce put Block Always next to Allow Once."""
        dialog = _dialog(_make_device(), _FakeClient())
        qtbot.addWidget(dialog)

        assert _buttons_from_left(dialog) == ["Allow Always", "Allow Once", "Close", "Block Once", "Block Always"]

    def test_close_button_is_default(self, qapp, qtbot) -> None:
        dialog = _dialog(_make_device(), _FakeClient())
        qtbot.addWidget(dialog)
        dialog.show()
        qapp.processEvents()
        assert dialog._btn_close.isDefault()

    def test_enter_triggers_close(self, qapp, qtbot) -> None:
        """Pressing Enter triggers the default 'Close' button: records REJECT
        and closes the dialog."""
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        client = _FakeClient()
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)
        dialog.show()
        qapp.processEvents()

        QTest.keyClick(dialog, Qt.Key.Key_Return)
        qapp.processEvents()

        assert dialog.result_target is None
        assert dialog.persistence is Persistence.UNCHANGED
        assert not dialog.isVisible()

    def test_enter_key_enter_triggers_close(self, qapp, qtbot) -> None:
        """Key_Enter (numpad Enter) also triggers Close."""
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        client = _FakeClient()
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)
        dialog.show()
        qapp.processEvents()

        QTest.keyClick(dialog, Qt.Key.Key_Enter)
        qapp.processEvents()

        assert dialog.result_target is None
        assert dialog.persistence is Persistence.UNCHANGED
        assert not dialog.isVisible()

    def test_escape_closes_without_target(self, qapp, qtbot) -> None:
        """Esc keeps its cancel semantics: close the dialog, record nothing."""
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        client = _FakeClient()
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)
        dialog.show()
        qapp.processEvents()

        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        qapp.processEvents()

        assert dialog.result_target is None
        assert client.apply_policy_calls == []
        assert not dialog.isVisible()

    def test_enter_does_not_trigger_allow(self, qapp, qtbot) -> None:
        """Enter must never trigger an allow action — the default is Close."""
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        client = _FakeClient()
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)
        dialog.show()
        qapp.processEvents()

        QTest.keyClick(dialog, Qt.Key.Key_Return)
        qapp.processEvents()

        # The target must be REJECT (Close), never ALLOW.
        assert dialog.result_target is not DeviceTarget.ALLOW


class TestQuarantineDialog:
    """The post-unlock warning is persistent and offers no default Allow."""

    def _dialog(self, qtbot, *, present: bool = True) -> QuarantineDialog:
        dialog = QuarantineDialog(name="<b>Evil</b> Keyboard", device_id="1234:abcd",
                                  port="1-1", present=present)
        qtbot.addWidget(dialog)
        return dialog

    def test_device_strings_are_plain_text(self, qapp, qtbot) -> None:
        dialog = self._dialog(qtbot)

        labels = dialog.findChildren(QLabel)

        assert any(label.text() == "<b>Evil</b> Keyboard" for label in labels)
        assert all(label.textFormat() is not Qt.TextFormat.RichText for label in labels)

    def test_an_absent_device_cannot_be_kept(self, qapp, qtbot) -> None:
        dialog = self._dialog(qtbot, present=False)

        assert not dialog._btn_keep_once.isEnabled()
        assert not dialog._btn_keep_always.isEnabled()
        assert dialog._btn_block_always.isEnabled()
        assert "unplugged" in dialog._status.text()

    def test_escape_and_the_close_button_do_not_dismiss_it(self, qapp, qtbot) -> None:
        dialog = self._dialog(qtbot)
        dialog.show()

        dialog.reject()
        assert dialog.isVisible()

        dialog.close()
        assert dialog.isVisible()

        dialog.allow_close()
        assert not dialog.isVisible()

    def test_no_button_is_a_default(self, qapp, qtbot) -> None:
        dialog = self._dialog(qtbot)

        for button in (dialog._btn_keep_once, dialog._btn_keep_always, dialog._btn_block_always):
            assert not button.isDefault()
            assert not button.autoDefault()

    @pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space])
    def test_a_stray_key_decides_nothing(self, qapp, qtbot, key) -> None:
        """Qt picks a default button, and the one with the focus, only when the dialog is shown."""
        dialog = self._dialog(qtbot)
        decisions: list[str] = []
        dialog.keep_once.connect(lambda: decisions.append("keep once"))
        dialog.keep_always.connect(lambda: decisions.append("keep always"))
        dialog.block_always.connect(lambda: decisions.append("block always"))
        dialog.show()

        qtbot.keyClick(dialog.focusWidget() or dialog, key)

        assert decisions == []

    def test_the_buttons_keep_their_order(self, desktop_style, qapp, qtbot) -> None:
        assert _buttons_from_left(self._dialog(qtbot)) == ["Keep Once", "Keep Always", "Block Always"]

    def test_a_compromised_device_warns_about_the_password(self, qapp, qtbot) -> None:
        dialog = QuarantineDialog(name="Kbd", device_id="1:2", port="1-1", present=True,
                                  compromised=True)
        qtbot.addWidget(dialog)

        texts = [label.text() for label in dialog.findChildren(QLabel)]

        assert any("Treat it as compromised" in text for text in texts)

    def test_a_normal_device_does_not_claim_the_password_was_typed(self, qapp, qtbot) -> None:
        dialog = self._dialog(qtbot)

        texts = [label.text().lower() for label in dialog.findChildren(QLabel)]

        assert not any("compromised" in text for text in texts)


def _make_device() -> Device:
    return Device.from_dbus(1, _RULE)


class TestDeviceStringsArePlainText:
    """A device chooses its own strings, so markup in them must stay visible text."""

    FORGED = "<b>Trusted</b><br>Type: Mass Storage"

    def test_a_device_cannot_format_the_prompt(self, qapp, qtbot) -> None:
        device = replace(_make_device(), name=self.FORGED, id=self.FORGED, serial=self.FORGED,
                         via_port=self.FORGED, with_connect_type=self.FORGED)
        dialog = _dialog(device, _FakeClient())
        qtbot.addWidget(dialog)

        shown = [label for label in dialog.findChildren(QLabel) if label.text() == self.FORGED]

        assert len(shown) == 5
        assert {label.textFormat() for label in shown} == {Qt.TextFormat.PlainText}

    def test_retargeting_keeps_the_strings_plain(self, qapp, qtbot) -> None:
        dialog = _dialog(_make_device(), _FakeClient())
        qtbot.addWidget(dialog)

        dialog.set_device(replace(_make_device(), name=self.FORGED))

        shown = [label for label in dialog.findChildren(QLabel) if label.text() == self.FORGED]
        assert [label.textFormat() for label in shown] == [Qt.TextFormat.PlainText]


class TestDialogConnectionWarning:
    """When the USBGuard daemon is not connected, action buttons must show a
    warning instead of silently accepting the click — the user must not
    believe their choice was applied.  The dialog stays open so the user
    can retry once the daemon is back."""

    @pytest.mark.parametrize("handler", ["_on_allow_always", "_on_allow_once", "_on_block_once", "_on_block_always"])
    def test_all_actions_warn_when_disconnected(self, qapp, qtbot, mocker, handler: str) -> None:
        client = _FakeClient(connected=False)
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)
        nested = mocker.patch.object(QMessageBox, "warning")

        getattr(dialog, handler)()

        box = _warning_box(dialog)
        assert box is not None, f"{handler} did not warn while disconnected"
        assert box.text() == DAEMON_NOT_CONNECTED_WARNING
        # QMessageBox.warning() runs its own event loop; see the lifetime test below.
        assert not nested.called
        # No choice was recorded, so the app will not apply anything.
        assert dialog.result_target is None
        assert client.apply_policy_calls == []
        dialog.close()

    def test_the_countdown_may_end_while_the_warning_is_open(self, qapp, qtbot, mocker) -> None:
        """The timeout deletes the dialog, and the warning it owns must go with it.

        With a nested event loop the box was still executing at that point and
        the process died with a double free.
        """
        mocker.patch.object(QMessageBox, "warning")
        dialog = _dialog(_make_device(), _FakeClient(connected=False), timeout=1)
        dialog.show()
        dialog._on_block_once()
        box = _warning_box(dialog)
        assert box is not None

        with qtbot.waitSignals([dialog.destroyed, box.destroyed]):
            dialog._tick()

    @pytest.mark.parametrize(
        ("handler", "target", "persistence"),
        [
            ("_on_allow_always", DeviceTarget.ALLOW, Persistence.ALWAYS),
            ("_on_allow_once", DeviceTarget.ALLOW, Persistence.ONCE),
            ("_on_block_once", DeviceTarget.BLOCK, Persistence.ONCE),
            ("_on_block_always", DeviceTarget.BLOCK, Persistence.ALWAYS),
        ],
    )
    def test_all_actions_record_choice_when_connected(self, qapp, qtbot, handler: str, target: DeviceTarget,
                                                      persistence: Persistence) -> None:
        client = _FakeClient(connected=True)
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)

        getattr(dialog, handler)()

        assert _warning_box(dialog) is None
        assert dialog.result_target is target
        assert dialog.persistence is persistence

    def test_button_labels_are_the_action_set(self, qapp, qtbot) -> None:
        """The labels are the contract the user reads; keep them exact."""
        dialog = _dialog(_make_device(), _FakeClient(connected=True))
        qtbot.addWidget(dialog)

        assert [b.text() for b in (dialog._btn_allow_always, dialog._btn_allow_once,
                                   dialog._btn_block_once, dialog._btn_block_always)] == [
            "Allow Always", "Allow Once", "Block Once", "Block Always",
        ]


class TestDismissAppliesNothing:
    """Slice 7 -- Close, Escape and the timeout all mean "not deciding".

    With four explicit Always/Once buttons, a dismiss that silently applies
    something is the anomaly: the label says Close, not Block.  The device
    stays where USBGuard's implicit policy put it -- blocked -- and nothing
    durable is touched by a decision nobody made.  Verified against the
    insert path: a device matching a permanent allow never reaches a dialog
    at all (`app.py:327` returns on target=ALLOW), so a dismiss could not
    have wiped a grant even if it tried.
    """

    def test_close_button_applies_nothing(self, qapp, qtbot) -> None:
        client = _FakeClient(connected=True)
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)

        dialog._on_close()

        assert dialog.result_target is None
        assert client.apply_policy_calls == []

    def test_close_is_never_blocked(self, qapp, qtbot) -> None:
        """Closing has no action that could fail, so it must never warn or stick."""
        client = _FakeClient(connected=False)
        dialog = _dialog(_make_device(), client)
        qtbot.addWidget(dialog)

        dialog._on_close()

        assert _warning_box(dialog) is None
        assert dialog.result_target is None

    def test_timeout_applies_nothing(self, qapp, qtbot) -> None:
        client = _FakeClient(connected=True)
        dialog = _dialog(_make_device(), client, timeout=1)
        qtbot.addWidget(dialog)

        dialog._tick()

        assert dialog.result_target is None
        assert client.apply_policy_calls == []


class TestDialogRetargeting:
    """Device details and presence follow the instance the action will target."""

    def test_retarget_updates_the_visible_details_and_presence(self, qapp, qtbot) -> None:
        dialog = _dialog(Device.from_dbus(1, _RULE), _FakeClient())
        qtbot.addWidget(dialog)
        dialog.set_device_present(False)
        rule = _RULE.replace('name "Test Device"', 'name "Current Device"').replace('serial ""', 'serial "S1"')
        rule = rule.replace("with-connect-type hotplug", "with-connect-type unknown")
        current = Device.from_dbus(2, rule)

        dialog.set_device(current)

        assert dialog.device is current
        assert dialog.device_present
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        assert "Current Device" in labels
        assert "S1" in labels
        assert "unknown" in labels
        assert "Test Device" not in labels
        assert "hotplug" not in labels
        assert "disconnected" not in dialog._timeout_label.text()
        assert "no action is applied" in dialog._timeout_label.text()


class TestCleanupIsIdempotent:
    """`finished` can arrive more than once; the second cleanup must not raise.

    A TypeError raised inside a Qt slot aborts the tray process.  Observed as
    the whole app dying with SIGABRT after `close()` followed by `reject()`:
    the second `finished` ran cleanup again and the second `disconnect` hit an
    already-detached signal.
    """

    def test_close_then_reject_survives_the_second_finished(self, qapp) -> None:
        screensaver = _FakeScreensaver()
        dialog = _dialog(_make_device(), _FakeClient(), screensaver=screensaver)
        dialog.show()
        qapp.processEvents()

        dialog.close()
        dialog.reject()
        qapp.processEvents()

        assert dialog._cleanup_done is True

    def test_the_dialog_does_not_listen_to_the_monitor(self, qapp) -> None:
        """Manual allows are not lock-gated, so the dialog needs no lock wiring."""
        screensaver = _FakeScreensaver()
        dialog = _dialog(_make_device(), _FakeClient(), screensaver=screensaver)
        dialog.show()
        qapp.processEvents()
        assert screensaver.receivers(screensaver.connection_changed) == 0

        dialog.close()
        dialog.reject()
        qapp.processEvents()

    def test_cleanup_without_a_screensaver_is_still_safe(self, qapp) -> None:
        dialog = _dialog(_make_device(), _FakeClient())
        dialog.show()
        qapp.processEvents()
        dialog.close()
        dialog.reject()
        qapp.processEvents()
        assert dialog._cleanup_done is True


class TestTheAbsentDeviceNoticeSurvivesTheCountdown:
    """The one label that tells the user a click still counts must not be erased.

    `set_device_present(False)` writes the notice into the same label the
    countdown ticks into, and `_tick` rewrote it a second later with
    "Auto-close in Ns (device stays blocked)" -- which not only loses the
    notice, it says the opposite of what is true: the choice *is* still live,
    and it applies when the device returns.
    """

    @pytest.fixture()
    def dialog(self, qapp, qtbot):
        dialog = _dialog(_make_device(), _FakeClient(), timeout=30)
        qtbot.addWidget(dialog)
        return dialog

    def test_the_notice_survives_a_tick(self, dialog) -> None:
        dialog.set_device_present(False)

        dialog._tick()

        # The notice is what must survive, not one exact string -- the away
        # line keeps its own countdown in it, so the whole text moves each tick.
        text = dialog._timeout_label.text()
        assert "disconnected" in text.lower(), "the countdown must not overwrite the notice"
        assert "returns" in text

    def test_the_countdown_still_runs_while_the_device_is_away(self, dialog) -> None:
        """Only the text is held back -- the dialog still auto-closes."""
        dialog.set_device_present(False)
        remaining = dialog._remaining

        dialog._tick()

        assert dialog._remaining == remaining - 1

    def test_the_countdown_comes_back_when_the_device_does(self, dialog) -> None:
        dialog.set_device_present(False)
        dialog._tick()

        dialog.set_device_present(True)

        assert "Auto-close in" in dialog._timeout_label.text()

    def test_a_present_device_still_shows_the_countdown(self, dialog) -> None:
        dialog._tick()

        assert dialog._timeout_label.text() == "Auto-close in 29s (no action is applied)"


class TestTheAwayNoticeKeepsTheClockVisible:
    """F5 -- holding back the countdown text also hid the clock.

    The away notice replaces the whole status line, so for the entire window
    in which the user can still click there is no indication of how long is
    left -- while the dialog keeps counting down and closes behind them.  The
    notice is worth keeping; suppressing the timer alongside it is not.
    """

    @pytest.fixture()
    def dialog(self, qapp, qtbot):
        dialog = _dialog(_make_device(), _FakeClient(), timeout=30)
        qtbot.addWidget(dialog)
        return dialog

    def test_the_time_left_is_visible_while_the_device_is_away(self, dialog) -> None:
        dialog.set_device_present(False)

        dialog._tick()

        assert f"{dialog._remaining}s" in dialog._timeout_label.text(), \
            f"the clock must stay readable; got {dialog._timeout_label.text()!r}"

    def test_the_clock_still_moves_while_the_device_is_away(self, dialog) -> None:
        dialog.set_device_present(False)
        dialog._tick()
        first = dialog._timeout_label.text()

        dialog._tick()

        assert dialog._timeout_label.text() != first, "a frozen clock is not a countdown"

    def test_the_away_notice_is_still_there_alongside_the_clock(self, dialog) -> None:
        dialog.set_device_present(False)

        dialog._tick()

        text = dialog._timeout_label.text()
        assert "disconnected" in text.lower(), "the away state must not be lost either"
        assert "stays blocked" not in text, "the old wording says the opposite of what is true"
