"""User-facing strings shared by the tray, the dialog and the device list.

The refusal warnings were duplicated byte-for-byte between the two views; the
tray titles lived inline in ``app.py``.  One definition each here, with the
tests asserting on the literal text so a wording change stays a conscious,
visible one.
"""

from __future__ import annotations

# Title for QMessageBox boxes raised around the app.
MESSAGE_BOX_TITLE = "USBGuard GUI"

# Refusal bodies — identical wherever an action is turned away.
DAEMON_NOT_CONNECTED_WARNING = (
    "The USBGuard daemon is not connected.\nThe action was not applied — "
    "try again once the connection is restored."
)
DEVICE_LOOKUP_WARNING = (
    "USBGuard restarted and has not reported this device yet.\nThe action was not applied — "
    "try again in a moment."
)
DEVICE_LIST_STALE_WARNING = (
    "USBGuard restarted, so this list was out of date.\nThe action was not applied — "
    "try again with the refreshed list."
)

# Tray notification titles (the first argument of showMessage).
LOCK_UNAVAILABLE_NOTICE_TITLE = "Screen locking unavailable"
LOCK_AVAILABLE_NOTICE_TITLE = "Screen locking available"
BROADER_RULE_NOTICE_TITLE = "Temporary decision incomplete"
TEMP_DECISION_PARTLY_CHANGED_NOTICE_TITLE = "Temporary decision not applied — policy partly changed"
TEMP_DECISION_NOT_APPLIED_NOTICE_TITLE = "Temporary decision not applied"
DECISION_NOT_APPLIED_NOTICE_TITLE = "Decision not applied"
PERMANENT_RULE_NOT_SAVED_NOTICE_TITLE = "Permanent rule not saved"
HID_ATTACHED_NOTICE_TITLE = "New keyboard/HID attached"
DEVICE_INSERTED_NOTICE_TITLE = "New USB device inserted"
HID_REVOKE_FAILED_NOTICE_TITLE = "HID device could not be disabled"
HID_KEEP_FAILED_NOTICE_TITLE = "HID device could not be enabled"

# Shown while a rule that matches every device decides for each device that no other rule
# matches, by the target of that rule.  A bare `block` is missing on purpose: it
# is what USBGuard does anyway, and the app then asks.
CATCH_ALL_NOTICE_TITLE = "USBGuard does not ask about new devices"
CATCH_ALL_WARNINGS = {
    "allow": "Every unknown USB device is allowed, because of an \"allow\" rule that matches every device.",
    "reject": "Every unknown USB device is removed at once, because of a \"reject\" rule that matches every device.",
}
# A web address, because the packages do not contain the docs directory.
CATCH_ALL_GNOME_WARNING = ("Every unknown USB device is allowed, because of a rule that GNOME adds at login. "
                           "How to turn it off: https://github.com/gunchev/usbguard_gui/blob/master/docs/INSTALL.md#gnome")

# Appended when an ALLOW failed at the kernel's device bring-up (the sysfs write
# of `authorized=1` came back with an errno) and the app switched the device back
# off.  The kernel sets `authorized=1` *before* the configuration step that
# failed, so left alone the next ALLOW short-circuits on the flag and reports
# success without retrying the step that broke.  A BLOCK writes `authorized=0`
# unconditionally (USBGuard's sysfsApplyTarget never skips it), which clears the
# flag, so after the rollback another Allow genuinely retries.  Verified live on
# 2026-10-09 with the Smart IR Blaster on a faulty xHCI port: without the
# rollback the second Allow "succeeded" with no kernel activity; with it, every
# Allow (Once and Always) produced a fresh `can't set config #1, error -71` and
# an honest failure, and an Always stored no rule.
DEVICE_BRING_UP_ROLLED_BACK = (
    "\nThis is the device refusing to come up, not a USBGuard decision. It was switched "
    "back off rather than left half-enabled, so allowing it again really does retry. "
    "If it keeps failing, unplug it and plug it back in, or try a different port."
)

# Appended instead when that rollback failed too.  Two things the user must not
# be left to guess: this is not a USBGuard refusal, and clicking Allow again
# cannot help while the kernel still holds the flag -- verified live on a Smart IR
# Blaster that failed with EPROTO on every real attempt and returned "succeeded"
# 0.01s later having done nothing.
DEVICE_BRING_UP_WARNING = (
    "\nThis is the device refusing to come up, not a USBGuard decision. Unplug it "
    "and plug it back in, or try a different port."
    "\nDo not click Allow again: the kernel already marked the device authorized, so "
    "the next attempt reports success without retrying the step that failed."
)

# What became of the permanent half of an `Always` whose live half failed at
# bring-up.  The daemon's own upsert (`applyDevicePolicy(permanent=True)`) stores
# the rule *before* it writes sysfs, so that rule stands; the app's own path
# applies live first and writes the rule only after, so nothing was stored.
DEVICE_BRING_UP_RULE_SAVED = (
    "\nThe permanent rule was saved anyway: it applies the next time the device is plugged in."
)
DEVICE_BRING_UP_RULE_NOT_SAVED = (
    "\nNo permanent rule was saved."
)

# Tray title for a bring-up failure on a path with no other failure notice
# (`Always`, or the lock-first flow's automatic allow).
DEVICE_BRING_UP_NOTICE_TITLE = "Device did not come up"

# Title for the notice raised when a queued `Allow` is handed back to the
# lock-first flow.  Named so the tests can select the message by identity rather
# than by matching prose: the wording is user-facing and will be reworded, and
# the tests that police *what it is allowed to claim* should not have to move
# every time somebody improves a sentence.  What it must never claim is a lock
# screen -- see `TestTheHandbackWarningPromisesNothingItCannotKeep`.
HANDBACK_NOTICE_TITLE = "Held Allow cleared no permanent rule"
