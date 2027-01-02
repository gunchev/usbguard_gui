"""Main application: system tray icon, event routing, and lifecycle."""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from pathlib import Path

from PyQt6.QtCore import QLockFile, QStandardPaths, QTimer
from PyQt6.QtGui import QAction, QIcon
from PyQt6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

import usbguard_gui
from usbguard_gui.dbus_client import USBGuardClient
from usbguard_gui.decision import NOTIFY_WARNING, DecisionEngine, QuarantineEntry, QuarantineKey, dialog_identity
from usbguard_gui.device import GNOME_RULE_LABEL, Device, DeviceTarget, Persistence, PresenceEvent, catch_all_rule, \
    enum_name
from usbguard_gui.device_dialog import DEFAULT_TIMEOUT, DeviceActionDialog, QuarantineDialog
from usbguard_gui.device_list import DeviceListWindow
from usbguard_gui.screensaver import ScreensaverMonitor
from usbguard_gui.settings import Settings, SettingsProtocol
from usbguard_gui.ui_strings import BROADER_RULE_NOTICE_TITLE, CATCH_ALL_GNOME_WARNING, CATCH_ALL_NOTICE_TITLE, \
    CATCH_ALL_WARNINGS, DECISION_NOT_APPLIED_NOTICE_TITLE, DEVICE_BRING_UP_NOTICE_TITLE, DEVICE_INSERTED_NOTICE_TITLE, \
    MESSAGE_BOX_TITLE, PERMANENT_RULE_NOT_SAVED_NOTICE_TITLE, TEMP_DECISION_NOT_APPLIED_NOTICE_TITLE, \
    TEMP_DECISION_PARTLY_CHANGED_NOTICE_TITLE

log = logging.getLogger(__name__)

# SVGs in the source tree for dev-mode runs (make run).
_DEV_ICONS = Path(__file__).parent.parent.parent / "rpm"


def _app_icon(name: str) -> QIcon:
    """Return one of the application's icons.

    Installed: picked up from the hicolor theme (put there by the RPM).
    Dev (make run): loaded directly from rpm/ in the source tree.
    Fallback: generic drive-removable-media theme icon.
    """
    icon = QIcon.fromTheme(name)
    if not icon.isNull():
        return icon
    dev_svg = _DEV_ICONS / f"{name}.svg"
    if dev_svg.exists():
        return QIcon(str(dev_svg))
    return QIcon.fromTheme("drive-removable-media")


# Base seconds between reconnection attempts (will be exponentially increased)
RECONNECT_BASE_INTERVAL = 5
# Maximum seconds between reconnection attempts
RECONNECT_MAX_INTERVAL = 60
# Milliseconds between the HID warning notification and the actual screen lock.
# The device stays blocked by USBGuard's default policy during this window (it is
# only allowed once the lock is confirmed, in DecisionEngine.on_lock_confirmed),
# so this delay does not reopen the keystroke-injection window — it just gives
# the tray notification time to appear before the screen blanks.
HID_LOCK_NOTIFY_DELAY_MS = 5000

# How long to stay quiet about a device identity that has already been prompted
# for, after dismissal or Block. Allow clears it: if a temporary authorization
# expires on disconnect, the next blocked insertion needs a fresh prompt.
# A flapping device is never silently allowed during the cooldown; it stays
# wherever USBGuard's policy put it. Override with USBGUARD_GUI_PROMPT_COOLDOWN.
PROMPT_COOLDOWN_SEC = int(os.environ.get("USBGUARD_GUI_PROMPT_COOLDOWN", "30"))

# How long to wait for the system tray.  At login the app can start before the
# panel that provides it: on Xfce that was the rule rather than the exception.
TRAY_WAIT_SEC = 60


def _wait_for_tray() -> bool:
    """Whether there is a system tray, now or within TRAY_WAIT_SEC."""
    deadline = time.monotonic() + TRAY_WAIT_SEC
    while not QSystemTrayIcon.isSystemTrayAvailable():
        if time.monotonic() >= deadline:
            return False
        # Nothing is shown yet, so there are no events to handle meanwhile.
        time.sleep(0.5)
    return True


def _backoff(attempts: int) -> int:
    """Seconds to wait before the next try: doubling, up to RECONNECT_MAX_INTERVAL."""
    return min(RECONNECT_BASE_INTERVAL * (2 ** attempts), RECONNECT_MAX_INTERVAL)


class USBGuardTrayApp:
    """System tray application for USBGuard."""

    def __init__(self, app: QApplication, lock_file: QLockFile | None = None,
                 settings: SettingsProtocol | None = None) -> None:
        self._app = app
        # Single-instance QLockFile, if any: held here (rather than left as
        # a local in main(), kept alive only by app.exec() blocking in the
        # same stack frame) so _quit() can explicitly release it instead of
        # relying on process exit.
        self._instance_lock = lock_file
        self._client = USBGuardClient()
        self._screensaver = ScreensaverMonitor()
        # Settings are injected so tests never touch the real per-user config
        # file; production (main()) passes nothing and gets the QSettings
        # singleton.  See SettingsProtocol for why this seam exists.
        self._settings: SettingsProtocol = settings if settings is not None else Settings()
        # Every piece of state a decision is made from lives in the engine
        # (DecisionEngine); the app talks to it only through its public
        # methods and accessors -- there are no state shims on the app.
        self._engine = DecisionEngine(self._client, self._screensaver, self._settings)
        self._device_list_window: DeviceListWindow | None = None
        self._open_dialogs: dict[int, DeviceActionDialog] = {}
        self._open_dialog_identities: dict[str, int] = {}
        self._quarantine_dialogs: dict[QuarantineKey, QuarantineDialog] = {}

        # Reconnect timer with exponential backoff. Single-shot: each failed
        # attempt (connection_changed(False)) reschedules it with a doubled
        # interval, capped at RECONNECT_MAX_INTERVAL.
        self._reconnect_timer = QTimer()
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.setInterval(RECONNECT_BASE_INTERVAL * 1000)
        self._reconnect_timer.timeout.connect(self._try_connect)
        self._reconnect_attempts = 0

        # Asks again when looking up the devices after a daemon restart failed,
        # with the same backoff as the reconnection.
        self._relocate_timer = QTimer()
        self._relocate_timer.setSingleShot(True)
        self._relocate_timer.timeout.connect(self._engine.relocate_devices)
        self._relocate_attempts = 0

        # Deferred screen lock for HID inserts. Single-shot and cancellable so
        # that unplugging the triggering device before it fires aborts the lock
        # (see _on_device_presence_changed REMOVE handling).
        self._hid_lock_timer = QTimer()
        self._hid_lock_timer.setSingleShot(True)
        self._hid_lock_timer.timeout.connect(self._engine.lock_for_pending_hid)

        self._setup_tray()
        self._connect_signals()
        self._connect_client_signals()

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(_app_icon("usbguard_gui"), self._app)
        self._connection_status = "connecting..."
        self._catch_all_warning = ""
        self._catch_all_announced = False
        self._update_tooltip()

        menu = QMenu()
        self._action_show = QAction("Show Devices")
        self._action_show.triggered.connect(self._show_device_list)
        menu.addAction(self._action_show)

        menu.addSeparator()

        self._action_disable_hid = QAction("Disable special HID device treatment")
        self._action_disable_hid.setCheckable(True)
        self._action_disable_hid.setChecked(self._settings.disable_hid_treatment())
        self._action_disable_hid.toggled.connect(self._on_disable_hid_toggled)
        menu.addAction(self._action_disable_hid)

        menu.addSeparator()

        self._action_about = QAction("About")
        self._action_about.triggered.connect(self._show_about)
        menu.addAction(self._action_about)

        menu.addSeparator()

        self._action_quit = QAction("Quit")
        self._action_quit.triggered.connect(self._quit)
        menu.addAction(self._action_quit)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    def _update_tooltip(self) -> None:
        self._tray.setToolTip("\n".join(filter(None, (f"USBGuard GUI — {self._connection_status}",
                                                      self._catch_all_warning))))

    def _on_list_rules_result(self, rules: list[tuple[int, str]] | None) -> None:
        """Show whether one rule already decides for every unknown device.

        The app would otherwise look as if it protected the computer, while
        nothing ever asks it.
        """
        if rules is None:
            return  # a failed read says nothing about the rules
        rule = catch_all_rule(rule for _, rule in rules) or ""
        warning = CATCH_ALL_WARNINGS.get(rule.partition(" ")[0], "")
        if warning and GNOME_RULE_LABEL in rule:
            warning = CATCH_ALL_GNOME_WARNING
        if warning == self._catch_all_warning:
            return
        self._catch_all_warning = warning
        self._tray.setIcon(_app_icon("usbguard_gui_unprotected" if warning else "usbguard_gui"))
        self._update_tooltip()
        if warning and not self._catch_all_announced:
            self._catch_all_announced = True
            log.warning("%s", warning)
            self._tray.showMessage(CATCH_ALL_NOTICE_TITLE, warning, QSystemTrayIcon.MessageIcon.Warning, 10000)

    def _on_disable_hid_toggled(self, checked: bool) -> None:
        self._settings.set_disable_hid_treatment(checked)
        self._engine.on_hid_treatment_changed(not checked)

    def _show_about(self) -> None:
        QMessageBox.about(
            None,
            "About USBGuard GUI",
            f"<b>USBGuard GUI</b> v{usbguard_gui.__version__}<br>"
            "KDE/Qt system tray GUI for USBGuard.<br><br>"
            f"Author: {usbguard_gui.__author__}<br>"
            f"License: {usbguard_gui.__license__}",
        )

    def _connect_signals(self) -> None:
        self._client.device_presence_changed.connect(self._on_device_presence_changed)
        self._client.device_policy_changed.connect(self._on_device_policy_changed)
        self._client.connection_changed.connect(self._on_connection_changed)
        self._screensaver.active_changed.connect(self._engine.on_screensaver_unlocked)
        self._screensaver.active_changed.connect(self._engine.on_screensaver_locked)
        self._screensaver.active_changed.connect(self._on_screen_active_changed)
        self._screensaver.connection_changed.connect(self._engine.on_lock_availability_changed)
        self._screensaver.lock_confirmed.connect(self._engine.on_lock_confirmed)
        self._engine.show_dialog.connect(self._show_device_dialog)
        self._engine.quarantine_opened.connect(self._on_quarantine_opened)
        self._engine.quarantine_updated.connect(self._on_quarantine_updated)
        self._engine.quarantine_closed.connect(self._on_quarantine_closed)
        self._engine.notify.connect(self._on_engine_notify)
        self._engine.dialog_retarget.connect(self._retarget_device_dialog)
        self._engine.devices_relocated.connect(self._on_devices_relocated)
        self._engine.schedule_lock.connect(self._schedule_hid_lock)

    def _connect_client_signals(self) -> None:
        self._client.list_devices_result.connect(self._engine.on_list_devices_result)
        self._client.list_devices_correlated.connect(self._engine.on_correlated_devices)
        self._client.list_rules_result.connect(self._engine.on_list_rules_result)
        self._client.list_rules_result.connect(self._on_list_rules_result)
        self._client.permanent_write_failed.connect(self._on_permanent_write_failed)
        self._client.permanent_clear_failed.connect(self._on_permanent_clear_failed)
        self._client.temporary_apply_failed.connect(self._on_temporary_apply_failed)
        self._client.device_bring_up_failed.connect(self._on_device_bring_up_failed)
        self._client.apply_failed.connect(self._engine.on_apply_failed)
        self._client.apply_failed.connect(self._on_apply_failed)
        self._client.permanent_rule_remains.connect(self._on_permanent_rule_remains)

    def _on_permanent_rule_remains(self, device_id: int, action: str, rule: str) -> None:
        # The device's own rule was cleared, but a broader rule still covers it
        # and we will not delete hand-written admin policy on a tray click.
        # Say so -- otherwise "Allow Once" reads as if it took effect while the
        # device is in fact permanently allowed.
        self._tray.showMessage(
            BROADER_RULE_NOTICE_TITLE,
            f"A broader permanent rule still covers device {device_id} and was not removed:\n"
            f"{rule}\n"
            f"The device stays permanently {action}. Edit /etc/usbguard/rules.conf to revoke "
            f"that rule deliberately.",
            QSystemTrayIcon.MessageIcon.Warning,
            15000,
        )

    def _on_permanent_clear_failed(self, device_id: int, action: str, reason: str, partial: bool) -> None:
        # The clear comes before the live change, so a refused removal means the
        # "Once" decision never happened at all and the device keeps its standing
        # rule -- which the user believes they just cleared.
        #
        # `partial` is the case where the device owned several permanent rules
        # and the clear died partway: the decision still did not take effect, but
        # rules.conf *was* rewritten, and calling that "could not be removed"
        # sends the user looking for a file that no longer matches.
        if partial:
            self._tray.showMessage(
                TEMP_DECISION_PARTLY_CHANGED_NOTICE_TITLE,
                f"Device {device_id}'s permanent rules were only partly removed, so the temporary "
                f"{action} did not take effect and the stored policy is no longer what it was.\n"
                f"{reason}\nCheck /etc/usbguard/rules.conf before deciding again.",
                QSystemTrayIcon.MessageIcon.Warning,
                15000,
            )
            return
        self._tray.showMessage(
            TEMP_DECISION_NOT_APPLIED_NOTICE_TITLE,
            f"The existing permanent rule for device {device_id} could not be removed, so the "
            f"temporary {action} did not take effect.\n{reason}",
            QSystemTrayIcon.MessageIcon.Warning,
            10000,
        )

    def _on_temporary_apply_failed(self, device_id: int, action: str, reason: str, policy_changed: bool) -> None:
        title = TEMP_DECISION_NOT_APPLIED_NOTICE_TITLE
        detail = ""
        if policy_changed:
            title += " — permanent rules removed"
            detail = ("\nPermanent rules were removed before the live action failed. "
                      "The stored policy has changed; check /etc/usbguard/rules.conf before deciding again.")
        self._tray.showMessage(
            title,
            f"The temporary {action} for device {device_id} did not take effect.\n{reason}{detail}",
            QSystemTrayIcon.MessageIcon.Warning,
            15000,
        )

    def _on_device_bring_up_failed(self, device_id: int, action: str, reason: str) -> None:
        # The device itself would not come up on a path no other notice covers
        # -- an Always decision, or the lock-first flow's automatic allow.  The
        # user just typed their password for a keyboard that stays dead; a log
        # line nobody tails is not an answer.
        self._tray.showMessage(
            DEVICE_BRING_UP_NOTICE_TITLE,
            f"The {action} for device {device_id} did not take effect.\n{reason}",
            QSystemTrayIcon.MessageIcon.Warning,
            15000,
        )

    def _on_apply_failed(self, device_id: int, action: str, reason: str, _refused: bool) -> None:
        self._tray.showMessage(
            DECISION_NOT_APPLIED_NOTICE_TITLE,
            f"The {action} for device {device_id} failed.\n{reason}",
            QSystemTrayIcon.MessageIcon.Warning,
            15000,
        )

    def _on_permanent_write_failed(self, device_id: int, action: str, reason: str) -> None:
        # The device is in the requested state right now, but only until it is
        # unplugged.  Without this the user reads "Allow (Permanent)" as done
        # and finds out otherwise at the next boot -- the failure is otherwise
        # a log line in a tray app nobody tails.
        self._tray.showMessage(
            PERMANENT_RULE_NOT_SAVED_NOTICE_TITLE,
            f"The permanent {action} for device {device_id} could not be written; it applies only "
            f"until the device is unplugged.\n{reason}",
            QSystemTrayIcon.MessageIcon.Warning,
            10000,
        )

    def start(self) -> None:
        """Initialize D-Bus connections and start the application.

        connect() only starts the worker thread and always returns True;
        the actual connection result arrives asynchronously via
        connection_changed, which schedules reconnection with backoff.
        """
        self._screensaver.connect()
        self._client.connect()

    def _try_connect(self) -> None:
        # connect() recycles any previous worker thread; success/failure
        # arrives asynchronously via connection_changed, which reschedules
        # the next attempt with exponential backoff.
        self._client.connect()

    def _on_connection_changed(self, connected: bool) -> None:
        # Also when it comes up: events can still arrive while the connection
        # counts as lost, and their numbers can be from before a restart.
        self._relocate_timer.stop()
        self._relocate_attempts = 0
        self._engine.forget_device_numbers()
        self._unnumber_device_dialogs()
        if connected:
            self._connection_status = "connected"
            self._update_tooltip()
            self._reconnect_timer.stop()
            self._reconnect_attempts = 0  # Reset on successful connection
            self._client.list_rules()
            if self._open_dialogs or self._engine.needs_relocation:
                self._engine.relocate_devices()
            self._engine.retry_pending_unlock_cycles()
            return

        self._connection_status = "disconnected (retrying...)"
        self._update_tooltip()
        if self._reconnect_timer.isActive():
            return
        backoff = _backoff(self._reconnect_attempts)
        self._reconnect_attempts += 1
        self._reconnect_timer.setInterval(backoff * 1000)
        log.debug("Connection attempt failed, retrying in %d seconds", backoff)
        self._reconnect_timer.start()

    def _on_device_presence_changed(self, device_id: int, event: int, target: int, device_rule: str,
                                    attributes: dict[str, str]) -> None:
        try:
            log.debug(
                "DevicePresenceChanged: id=%d event=%d(%s) target=%d(%s) rule=%r attributes=%r",
                device_id,
                event,
                enum_name(PresenceEvent, event),
                target,
                enum_name(DeviceTarget, target),
                device_rule,
                attributes,
            )

            if event == PresenceEvent.REMOVE:
                # Keep the dialog open.  A flapping device vanishes moments
                # after appearing, and closing the dialog on every REMOVE left
                # the user with no way to decide at all -- it vanished in under
                # three seconds and the cooldown then suppressed the next one.
                # The decision is worth keeping on screen: if the device is back
                # when the user clicks it applies immediately, and if not it is
                # queued for the next appearance.
                dialog = self._open_dialogs.get(device_id)
                if dialog:
                    log.info("Device %d dropped -- keeping its dialog open; a choice made now "
                             "applies when it returns", device_id)
                    dialog.set_device_present(False)
                # Drop the device from any pending set — it is gone, so it must
                # neither be auto-allowed on lock nor prompted for on unlock.
                removed = Device.from_dbus(device_id, device_rule)
                self._cancel_pending_device(removed)
                self._engine.on_device_removed(removed)
                return

            # Only react to new insertions — PRESENT fires for devices already
            # connected at daemon start, and UPDATE reports policy changes;
            # neither should spawn a dialog.
            if event != PresenceEvent.INSERT:
                log.debug("DevicePresenceChanged: id=%d skipped (not INSERT)", device_id)
                return

            # Parse here so a malformed rule still fails inside this handler's
            # own log-and-continue guard; everything after is the engine's
            # decision flow, whose effects (dialog retarget, tray notices, the
            # deferred-lock schedule, the prompt) arrive as signals.
            device = Device.from_dbus(device_id, device_rule)
            self._engine.on_device_inserted(device, target)
        except Exception as e:
            log.exception("Error in _on_device_presence_changed for device %d: %s", device_id, e)

    def _on_device_policy_changed(self, device_id: int, target_old: int, target_new: int, device_rule: str,
                                  rule_id: int, attributes: dict[str, str]) -> None:
        try:
            log.debug(
                "DevicePolicyChanged: id=%d %s->%s",
                device_id,
                enum_name(DeviceTarget, target_old, fallback=str(target_old)),
                enum_name(DeviceTarget, target_new, fallback=str(target_new)),
            )
            if target_new == int(DeviceTarget.ALLOW):
                d = Device.from_dbus(device_id, device_rule)
                # Device was allowed by a permanent rule after the initial block —
                # dismiss any dialog that opened on the INSERT event.
                dialog = self._open_dialogs.pop(device_id, None)
                if dialog:
                    log.debug("DevicePolicyChanged: id=%d closing dialog (device now allowed)", device_id)
                    dialog.close()
                # The wrapper clears the engine's pending sets and stops the
                # deferred lock; the engine drops the cooldown and checks its
                # rules.  The two touch disjoint state, so running the
                # cancellation first loses nothing.
                self._cancel_pending_device(d)
                self._engine.on_device_allowed(d, rule_id)
        except Exception as e:
            log.exception("Error in _on_device_policy_changed for device %d: %s", device_id, e)

    def _schedule_hid_lock(self) -> None:
        """Start the deferred HID lock delay on the engine's request.

        Never restart an already-running lock timer: a second HID insert
        would push the first device's lock back by another full delay.
        The engine's pending HID set already covers every waiting
        device, so the earliest scheduled lock serves them all.
        """
        if not self._hid_lock_timer.isActive():
            self._hid_lock_timer.start(HID_LOCK_NOTIFY_DELAY_MS)

    def _cancel_pending_device(self, device: Device) -> None:
        """Invalidate deferred work for one incarnation and stop the deferred
        lock once nothing awaits it (the QTimer lives app-side)."""
        self._engine.cancel_pending_device(device)
        if not self._engine.has_pending_hid and self._hid_lock_timer.isActive():
            log.info("Device %d no longer awaits HID handling -- cancelling scheduled lock", device.number)
            self._hid_lock_timer.stop()

    def _on_engine_notify(self, title: str, body: str, icon: str, timeout: int) -> None:
        """Show an engine-originated tray notification, mapping its semantic
        icon name onto the tray's MessageIcon enum."""
        if icon == NOTIFY_WARNING:
            message_icon = QSystemTrayIcon.MessageIcon.Warning
        else:
            message_icon = QSystemTrayIcon.MessageIcon.Information
        self._tray.showMessage(title, body, message_icon, timeout)

    def _retarget_device_dialog(self, device: Device) -> bool:
        """Synchronize an existing dialog with the current device instance."""
        identity = dialog_identity(device)
        open_number = self._open_dialog_identities.get(identity)
        if open_number is None:
            return False
        dialog = self._open_dialogs.get(open_number)
        if dialog is None:
            return False
        self._open_dialogs.pop(open_number, None)
        dialog.set_device(device)
        self._open_dialogs[device.number] = dialog
        self._open_dialog_identities[identity] = device.number
        log.info("Device %s re-appeared as id %d -- the open dialog now targets it", identity, device.number)
        return True

    def _unnumber_device_dialogs(self) -> None:
        """Take the device numbers of a daemon that went away from the open prompts.

        They restart with the daemon, so an old one can name another device.  The
        placeholder below zero matches no event; the identity still finds the
        prompt.
        """
        dialogs = list(self._open_dialogs.values())
        self._open_dialogs.clear()
        for placeholder, dialog in enumerate(dialogs, start=-len(dialogs)):
            dialog.await_lookup(placeholder)
            self._open_dialogs[placeholder] = dialog
            self._open_dialog_identities[dialog_identity(dialog.device)] = placeholder

    def _on_devices_relocated(self, devices: list[Device] | None) -> None:
        """Give the open prompts the device numbers of a daemon that came back."""
        if devices is None:
            self._relocate_timer.start(_backoff(self._relocate_attempts) * 1000)
            self._relocate_attempts += 1
            return
        self._relocate_timer.stop()
        self._relocate_attempts = 0
        by_identity = {dialog_identity(d): d for d in devices}
        for number, dialog in list(self._open_dialogs.items()):
            device = by_identity.get(dialog_identity(dialog.device))
            if number >= 0:
                continue  # numbered by an event since then
            if device is None:
                # Off the bus: its return finds the prompt by identity.
                dialog.set_device_present(False)
            elif device.is_allowed():
                # No policy event will say so: it was allowed before the daemon was back.
                dialog.close()
                self._engine.on_device_allowed(device, 0)
            else:
                self._retarget_device_dialog(device)

    def _show_device_dialog(self, device: Device, timeout: int = DEFAULT_TIMEOUT) -> None:
        # Don't open duplicate dialogs -- and don't re-notify either.  Keyed on
        # the device's identity rather than its daemon number: a device that
        # re-enumerates gets a fresh number every time, so the number-keyed
        # check let a flapping Smart IR Blaster stack notification after
        # notification with a dialog behind each one.
        identity = dialog_identity(device)

        # A decision made while this device was off the bus lands here the moment
        # it comes back, before any dedup or cooldown: the user already chose, so
        # there is nothing left to prompt for.  The INSERT handler drains the
        # queue too, for the returns that never reach a dialog at all.
        if self._engine.apply_pending_decision(device):
            return

        if self._retarget_device_dialog(device):
            return

        # Dismissal and Block keep the cooldown; Allow clears it so a subsequent
        # blocked insertion can prompt again. Never silently replay an Allow.
        now = time.monotonic()
        last = self._engine.last_prompted(identity)
        if last is not None and now - last < PROMPT_COOLDOWN_SEC:
            log.info("Device %s re-appeared as id %d %.1fs after the last prompt (cooldown %ds) -- "
                     "staying quiet; it remains blocked by policy",
                     identity, device.number, now - last, PROMPT_COOLDOWN_SEC)
            return
        self._engine.mark_prompted(identity, now)
        log.info("Prompting for device %d (identity %s)", device.number, identity)

        # Tray notification
        self._tray.showMessage(
            DEVICE_INSERTED_NOTICE_TITLE,
            f"{device.name or '(unknown)'}\n{device.class_description_string()}",
            QSystemTrayIcon.MessageIcon.Information,
            5000,
        )

        self._open_device_dialog(device, timeout=timeout)

    def _on_quarantine_opened(self, entry: QuarantineEntry) -> None:
        """Open the persistent warning for a HID device revoked at unlock."""
        if entry.key in self._quarantine_dialogs:
            self._on_quarantine_updated(entry)
            return
        dialog = QuarantineDialog(name=entry.name, device_id=entry.device_id,
                                  port=entry.port, present=entry.present,
                                  compromised=entry.compromised)
        dialog.keep_once.connect(lambda key=entry.key: self._engine.keep_quarantined(key))
        dialog.keep_always.connect(lambda key=entry.key: self._engine.keep_quarantined(key, always=True))
        dialog.block_always.connect(lambda key=entry.key: self._engine.block_quarantined(key))
        self._quarantine_dialogs[entry.key] = dialog
        dialog.show()

    def _on_quarantine_updated(self, entry: QuarantineEntry) -> None:
        dialog = self._quarantine_dialogs.get(entry.key)
        if dialog is None:
            return
        if entry.located:
            dialog.set_present(entry.present, entry.port)
        else:
            dialog.set_daemon_away()

    def _on_quarantine_closed(self, key: QuarantineKey) -> None:
        dialog = self._quarantine_dialogs.pop(key, None)
        if dialog is not None:
            dialog.allow_close()

    def _on_screen_active_changed(self, active: bool) -> None:
        """Keep quarantine warnings on the unlocked side of the lock.

        The warning belongs to the session: while the screen is locked it is
        hidden (the entry survives) and shown again on unlock.
        """
        for dialog in self._quarantine_dialogs.values():
            dialog.setVisible(not active)
        # A dialog left open across the lock must not keep a live Allow: an
        # armed HID device could otherwise click it with nobody present.
        for dialog in self._open_dialogs.values():
            dialog.set_allow_enabled(not active)

    def _open_device_dialog(self, device: Device, *, timeout: int = DEFAULT_TIMEOUT) -> None:
        """Create, register and show one action dialog."""
        identity = dialog_identity(device)
        dialog = DeviceActionDialog(device, client=self._client, screensaver=self._screensaver,
                                    settings=self._settings, timeout=timeout)
        # Creation is not a lock transition, so the app slot that disables
        # Allow while locked never fires for a prompt opened behind it.
        dialog.set_allow_enabled(not self._screensaver.active)
        self._open_dialogs[device.number] = dialog
        self._open_dialog_identities[identity] = device.number

        def on_finished(result: int, ident: str = identity) -> None:
            target = dialog.result_target
            persistence = dialog.persistence
            # Resolved at click time, not at dialog-creation time: the device may
            # have re-enumerated several times while the dialog sat there.
            current = dialog.device
            self._open_dialogs.pop(current.number, None)
            if self._open_dialog_identities.get(ident) == current.number:
                self._open_dialog_identities.pop(ident, None)
            if target is not None:
                self._apply_user_decision(current, target, persistence, dialog.device_present)

        dialog.finished.connect(on_finished)
        dialog.show()

    def _apply_user_decision(self, device: Device, target: DeviceTarget, persistence: Persistence,
                             device_present: bool = True) -> None:
        """Dispatch a fresh choice from either UI surface, superseding pending work."""
        identity = dialog_identity(device)
        open_number = self._open_dialog_identities.get(identity)
        dialog = self._open_dialogs.get(open_number) if open_number is not None else None
        if dialog is not None:
            # A device-list row/menu can be older than the retained dialog, unless
            # the dialog still waits for its number after a daemon restart.
            if dialog.device.number >= 0:
                device, device_present = dialog.device, dialog.device_present
            dialog.close()
        # Clear the pending sets and stop the deferred lock first; the engine
        # then drops the queued choice and dispatches to the daemon.
        self._cancel_pending_device(device)
        self._engine.apply_user_decision(device, target, persistence, device_present)

    def _show_device_list(self) -> None:
        if self._device_list_window is None:
            self._device_list_window = DeviceListWindow(self._client, screensaver=self._screensaver,
                                                        decision_handler=self._apply_user_decision,
                                                        app_settings=self._settings)
        self._device_list_window.show()
        self._device_list_window.raise_()
        self._device_list_window.activateWindow()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self._device_list_window is not None and self._device_list_window.isVisible():
                self._device_list_window.hide()
            else:
                self._show_device_list()

    def _quit(self) -> None:
        self._reconnect_timer.stop()
        self._relocate_timer.stop()
        if self._device_list_window:
            self._device_list_window.close()
        for dialog in list(self._open_dialogs.values()):
            dialog.close()
        self._tray.hide()
        self._client.stop()
        self._screensaver.stop()
        if self._instance_lock is not None:
            self._instance_lock.unlock()
        self._app.quit()


def main() -> None:
    """Entry point for the usbguard_gui application."""
    log_level = os.environ.get("USBGUARD_GUI_LOG", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    # Allow Ctrl+C to work
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    # SIGUSR1: re-exec ourselves — sent by the RPM %posttrans scriptlet after an update
    # so the running instance picks up the new code without user intervention.
    def _restart() -> None:
        log.info("Received SIGUSR1 — restarting to apply package update")
        os.execv(sys.argv[0], sys.argv)

    signal.signal(signal.SIGUSR1, lambda *_: QTimer.singleShot(0, _restart))

    app = QApplication(sys.argv)
    app.setApplicationName("usbguard_gui")
    app.setWindowIcon(_app_icon("usbguard_gui"))
    app.setQuitOnLastWindowClosed(False)

    runtime_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.RuntimeLocation)
    if not runtime_dir:
        runtime_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.TempLocation)
    lock_file = QLockFile(f"{runtime_dir}/usbguard_gui.lock")
    if not lock_file.tryLock():
        QMessageBox.warning(None, MESSAGE_BOX_TITLE, "Another instance is already running.")
        sys.exit(0)

    if not _wait_for_tray():
        QMessageBox.critical(None, MESSAGE_BOX_TITLE, "System tray is not available.")
        sys.exit(1)

    tray_app = USBGuardTrayApp(app, lock_file=lock_file)
    tray_app.start()

    sys.exit(app.exec())
