"""Popup dialog for responding to a new USB device insertion."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

from usbguard_gui.device import Device, DeviceTarget, Persistence
from usbguard_gui.gate import BlockReason, block_reason
from usbguard_gui.ui_strings import DAEMON_NOT_CONNECTED_WARNING, DEVICE_LOOKUP_WARNING, MESSAGE_BOX_TITLE

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QWidget

    from usbguard_gui.dbus_client import USBGuardClient
    from usbguard_gui.screensaver import ScreensaverMonitor
    from usbguard_gui.settings import SettingsProtocol

# Auto-close timeout in seconds (blocks device if no user response)
DEFAULT_TIMEOUT = 30


def _plain_label(text: str) -> QLabel:
    """A label for device-supplied text, which QLabel would otherwise render as HTML."""
    label = QLabel(text or "(unknown)")
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _button_row(*buttons: QPushButton) -> QHBoxLayout:
    """The buttons in the given order.

    Not a QDialogButtonBox: it sorts them by the rules of each desktop, which mixed
    Allow and Block on GNOME and Xfce, and it makes its first accept button the
    default when the dialog is shown.
    """
    row = QHBoxLayout()
    row.addStretch()
    for button in buttons:
        row.addWidget(button)
    return row


class DeviceActionDialog(QDialog):
    """Dialog shown when a new blocked USB device is inserted.

    The user can Allow or Block, Always or Once, or dismiss without deciding.
    'Close' is the default button: pressing Enter dismisses the dialog safely.
    If no action is taken within the timeout, no policy change is applied.
    """

    def __init__(self, device: Device, client: USBGuardClient, parent: QWidget | None = None,
                 timeout: int = DEFAULT_TIMEOUT, screensaver: ScreensaverMonitor | None = None,
                 *, settings: SettingsProtocol) -> None:
        super().__init__(parent)
        self.device = device
        self._client = client
        self._settings = settings
        self._result_target: DeviceTarget | None = None
        self._persistence: Persistence = Persistence.UNCHANGED
        self._remaining = timeout
        self._cleanup_done = False
        self._device_present = True
        self._awaiting_lookup = False

        self.setWindowTitle("New USB Device")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(400)

        self._build_ui()
        self._start_timeout()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        # Title
        title = QLabel("<big><b>New USB Device Inserted</b></big>")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        # Device info form
        self._device_form = QFormLayout()
        self._update_device_details()
        layout.addLayout(self._device_form)

        # Timeout label
        self._timeout_label = QLabel()
        self._timeout_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._update_timeout_label()
        layout.addWidget(self._timeout_label)

        # Action buttons
        self._btn_allow_always = QPushButton("Allow Always")
        self._btn_allow_always.clicked.connect(self._on_allow_always)

        self._btn_allow_once = QPushButton("Allow Once")
        self._btn_allow_once.clicked.connect(self._on_allow_once)

        self._btn_block_once = QPushButton("Block Once")
        self._btn_block_once.clicked.connect(self._on_block_once)

        self._btn_block_always = QPushButton("Block Always")
        self._btn_block_always.clicked.connect(self._on_block_always)

        self._btn_close = QPushButton("Close")
        self._btn_close.clicked.connect(self._on_close)

        layout.addLayout(_button_row(self._btn_allow_always, self._btn_allow_once, self._btn_close,
                                     self._btn_block_once, self._btn_block_always))

        # Make 'Close' the default button so Enter dismisses the dialog without
        # deciding, instead of triggering an allow action.
        self._btn_close.setDefault(True)

        self.finished.connect(self._on_finished_cleanup)

    def _update_device_details(self) -> None:
        while self._device_form.rowCount():
            self._device_form.removeRow(0)
        self._device_form.addRow("Name:", _plain_label(self.device.name))
        self._device_form.addRow("USB ID:", _plain_label(self.device.id))
        self._device_form.addRow("Type:", _plain_label(self.device.class_description_string()))
        if self.device.serial:
            self._device_form.addRow("Serial:", _plain_label(self.device.serial))
        self._device_form.addRow("Port:", _plain_label(self.device.via_port))
        self._device_form.addRow("Connection:", _plain_label(self.device.with_connect_type))

    def set_device(self, device: Device) -> None:
        """Retarget the dialog and its displayed details to a present instance."""
        self.device = device
        self._update_device_details()
        self.set_device_present(True)

    def set_device_present(self, present: bool) -> None:
        """Reflect whether the device is on the bus right now.

        The buttons deliberately stay live.  A flapping device is worth deciding
        about even in the gap between one incarnation and the next: the choice is
        recorded and applied the moment it reappears, rather than being lost
        because the user was a second too slow.
        """
        if self._device_present == present and not self._awaiting_lookup:
            return
        self._device_present = present
        self._awaiting_lookup = False
        self._update_timeout_label()

    def await_lookup(self, placeholder: int) -> None:
        """Refuse choices until the daemon has named the device again.

        Its numbers restart with it, so the one shown here is replaced by a
        placeholder.  Whether the device is still on the bus is unknown, and
        `Allow Always` needs to know: for an absent device it only writes the
        rule, which does nothing for one that is connected.
        """
        self.device = replace(self.device, number=placeholder)
        self._device_present = False
        self._awaiting_lookup = True
        self._update_timeout_label()

    @property
    def device_present(self) -> bool:
        return self._device_present

    def set_allow_enabled(self, enabled: bool) -> None:
        """Temporarily disable the Allow buttons (e.g. while the screen is locked).

        Block and Close stay live: denying a device is always safe, and the
        dialog must never become unclosable.
        """
        self._btn_allow_always.setEnabled(enabled)
        self._btn_allow_once.setEnabled(enabled)

    def _on_finished_cleanup(self) -> None:
        """Release the dialog exactly once.

        ``finished`` can arrive more than once: closing the dialog and then
        rejecting it -- or a button click racing a programmatic close from the
        device-removed handler -- emits it again.  The guard keeps the
        teardown one-shot.
        """
        if self._cleanup_done:
            return
        self._cleanup_done = True
        self.deleteLater()

    def _start_timeout(self) -> None:
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        self._remaining -= 1
        self._update_timeout_label()
        if self._remaining <= 0:
            self._timer.stop()
            self.close()

    def _update_timeout_label(self) -> None:
        """Render the one status line, for whichever state the device is in.

        The countdown and the away-notice share a label, and `_tick` runs once a
        second, so the notice has to be rendered *here* rather than written over
        the top of it -- otherwise it survived less than a second and the user
        was told "device stays blocked" while their choice was in fact still
        live and waiting for the device to come back.
        """
        if not self._client.connected:
            self._timeout_label.setText("USBGuard is not running - you can choose when it is back "
                                        f"(auto-close in {self._remaining}s)")
            return
        if self._awaiting_lookup:
            self._timeout_label.setText("Waiting for USBGuard to report this device "
                                        f"(auto-close in {self._remaining}s)")
            return
        if not self._device_present:
            # The notice is held, but the clock is not hidden with it: the user
            # can still click while the device is away, so they need to see how
            # long they have before the dialog closes on them.
            self._timeout_label.setText("Device disconnected - your choice applies when it returns "
                                        f"(auto-close in {self._remaining}s)")
            return
        self._timeout_label.setText(f"Auto-close in {self._remaining}s (no action is applied)")

    def _action_blocked(self, target: DeviceTarget) -> bool:
        """Warn and return True if the action cannot be applied.

        The dialog stays open so the user can retry once the connection is
        back — silently accepting the click would make them believe the
        action was applied.  Only a daemon that is disconnected, or that has not
        named the device since, refuses a click: a manual allow is never
        lock-gated.
        """
        warning = None
        if block_reason(self._client.connected) is BlockReason.DAEMON_DISCONNECTED:
            warning = DAEMON_NOT_CONNECTED_WARNING
        elif self._awaiting_lookup:
            warning = DEVICE_LOOKUP_WARNING
        if warning is not None:
            # open(), not QMessageBox.warning(): that runs a nested event loop, in
            # which the countdown can delete this dialog while the box it owns is
            # still executing -- a double free that takes the tray app down.
            box = QMessageBox(QMessageBox.Icon.Warning, MESSAGE_BOX_TITLE, warning,
                              QMessageBox.StandardButton.Ok, self)
            box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            box.open()
            return True
        return False

    def _choose(self, target: DeviceTarget, persistence: Persistence) -> None:
        """Record the decision and close, unless the action cannot be applied."""
        if self._action_blocked(target):
            return
        self._result_target = target
        self._persistence = persistence
        self.accept()

    def _on_allow_always(self) -> None:
        self._choose(DeviceTarget.ALLOW, Persistence.ALWAYS)

    def _on_allow_once(self) -> None:
        self._choose(DeviceTarget.ALLOW, Persistence.ONCE)

    def _on_block_once(self) -> None:
        self._choose(DeviceTarget.BLOCK, Persistence.ONCE)

    def _on_block_always(self) -> None:
        self._choose(DeviceTarget.BLOCK, Persistence.ALWAYS)

    def _on_close(self) -> None:
        """Dismiss without deciding -- no target recorded, nothing applied.

        Deliberately **not** gated on `_action_blocked()`: there is no action
        here that could fail, and gating it meant a dropped connection left the
        user unable to close the dialog at all.  The device stays where
        USBGuard's implicit policy put it -- blocked -- and nothing durable is
        touched by a dismiss nobody chose.
        """
        self._result_target = None
        self._persistence = Persistence.UNCHANGED
        self.reject()

    @property
    def result_target(self) -> DeviceTarget | None:
        """The target chosen by the user, or None if dialog timed out / was closed."""
        return self._result_target

    @property
    def persistence(self) -> Persistence:
        """What the chosen action does to the device's permanent rule."""
        return self._persistence


class QuarantineDialog(QDialog):
    """Persistent warning for a HID device that was revoked at unlock.

    The device is already blocked when this opens, so the buttons cannot be
    answered by the device they are about.  There is no timeout, no Escape and
    no default Allow: only an explicit click resolves it.
    """

    keep_once = pyqtSignal()
    keep_always = pyqtSignal()
    block_always = pyqtSignal()

    def __init__(self, *, name: str, device_id: str, port: str, present: bool,
                 compromised: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._allow_close = False
        self.setWindowTitle("HID device disabled after unlock")
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        title = QLabel("<big><b>HID Device Was Active While You Were Away</b></big>")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)

        explanation = QLabel(
            "It was activated so you could unlock the screen and has been disabled again. "
            "Keep it only if you recognise it."
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        form = QFormLayout()
        self._port_label = _plain_label(port)
        form.addRow("Name:", _plain_label(name))
        form.addRow("USB ID:", _plain_label(device_id))
        form.addRow("Port:", self._port_label)
        layout.addLayout(form)

        if compromised:
            # A baseline keyboard vanished or the cycle could not be verified:
            # the password may have gone to this device, not the owner's.
            warning = QLabel(
                "Your password may have been typed into this device. Treat it as compromised: "
                "change any password you entered while it was attached."
            )
            warning.setWordWrap(True)
            layout.addWidget(warning)

        self._status = QLabel()
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        self._btn_keep_once = QPushButton("Keep Once")
        self._btn_keep_always = QPushButton("Keep Always")
        self._btn_block_always = QPushButton("Block Always")
        buttons = (self._btn_keep_once, self._btn_keep_always, self._btn_block_always)
        for button in buttons:
            button.setAutoDefault(False)
        layout.addLayout(_button_row(*buttons))
        # Otherwise the first button has the focus, and a Space that was meant for
        # another window keeps the device.  Tab still reaches the buttons.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFocus()

        self._btn_keep_once.clicked.connect(lambda: self.keep_once.emit())
        self._btn_keep_always.clicked.connect(lambda: self.keep_always.emit())
        self._btn_block_always.clicked.connect(lambda: self.block_always.emit())

        self.set_present(present, port)

    def set_present(self, present: bool, port: str | None = None) -> None:
        """Update the device state; Keep is only possible while it is present."""
        if port is not None:
            self._port_label.setText(port or "(unknown)")
        self._btn_keep_once.setEnabled(present)
        self._btn_keep_always.setEnabled(present)
        self._status.setText(
            "" if present else
            "The device is unplugged. Plug it back in to choose Keep, or block it permanently. "
            "If it is your only input, plugging it back in keeps it."
        )

    def set_daemon_away(self) -> None:
        """Hold Keep until the daemon reports the device again.

        Keep acts on the daemon's number for the device, which is unknown until
        then.  Block Always writes a rule that names the device, so it stays.
        """
        self._btn_keep_once.setEnabled(False)
        self._btn_keep_always.setEnabled(False)
        self._status.setText(
            "USBGuard stopped or restarted. You can choose Keep when it reports this device again. "
            "If it does not, unplug the device and plug it back in."
        )

    def allow_close(self) -> None:
        """Close from the app once the quarantine entry was resolved."""
        self._allow_close = True
        self.close()

    def reject(self) -> None:
        """Escape and the window manager's close do nothing: the warning is persistent."""
        if self._allow_close:
            super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._allow_close:
            super().closeEvent(event)
        else:
            event.ignore()
