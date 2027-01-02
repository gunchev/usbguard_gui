---
title: "A screen locker that answers can still be unable to lock, so a failed lock ends in a prompt"
author: Doncho
date: 2027-01-02
branch: fix/known-keyboard-and-failed-lock
cost: { minutes: 74, tokens: 1027282 }
id: l-497e2168
scope: repo
status: active
src: agent
touches:
  - TODO.md
  - docs/REVIEW-2026-11-15.md
  - docs/USAGE.md
  - src/usbguard_gui/app.py
  - src/usbguard_gui/decision.py
  - tests/test_decision_engine.py
  - docs/HID-QUARANTINE.md
  - src/usbguard_gui/device_list.py
  - src/usbguard_gui/ui_strings.py
  - tests/test_device_list.py
---

## Decided
- After a failed or slow lock request the app asks the locker for its state every 5 seconds. Any answer makes locking available again.
- If the answer is "not locked", the keyboard that waited for the lock gets the ordinary prompt. If it is "locked", the keyboard is allowed behind the lock.
- The app waits 5 seconds before the first question. A locker that is only slow would answer "not locked" at once, and the keyboard would lose its turn.

In the code: `_probe_at` and `_on_call_failed` in `screensaver.py`, `_hid_lock_due` in `decision.py`.
"Active" only means that the lock screen or a blank screen is showing. KDE's grace period after an idle lock counts as active, and any key ends it. So nothing is allowed on "active": the app asks for the lock, and allows one keyboard when the locker confirms it.

In the code: `confirm_lock()` in `screensaver.py` sends `Lock()` and then `GetActive`; `on_lock_confirmed()` in `decision.py` is the only place that allows a keyboard behind the lock.
- After a locker has reported its state, it gets half a second to refuse the lock request. A refusal means that the lock is not confirmed. No reply is not a failure, because MATE before 1.28.1 never replies. This adds to the earlier decision not to wait for that reply; it does not reverse it.
- Calls that follow a click tell USBGuard that it may ask for an administrator's password. Without that, polkit refuses at once and the user sees no prompt at all. Calls that the app makes by itself do not allow a prompt, because nobody could answer it behind the lock.
- Keep Once does not allow a prompt either. Its warning exists only after polkit let an allow of the same user through without a password, so a prompt cannot be needed.
- A keyboard that a known rule allows is left to USBGuard, but only until the fresh rules arrive: USBGuard sends no signal when a rule is added or removed on the command line.

In the code: `_LOCK_REFUSAL_TIME` in `screensaver.py`, `_MAY_PROMPT` in `dbus_client.py`, `_left_to_a_rule` and `on_apply_failed()` in `decision.py`.

## Tried and ruled out
- Only making locking available again, as the review suggested: GNOME with the `disable-lock-screen` setting reports its state but never answers a lock request, so every new keyboard would wait forever without a prompt.
- Asking such a locker to lock again: it could repeat forever, with a notice each time.
- logind's `LockedHint` as the answer for every desktop: KDE sets it during the grace period too, and Cinnamon, MATE, Xfce and light-locker never set it. It is used for GNOME only, whose `Lock()` succeeds even when a setting prevents the lock.
- Waiting for the reply to `Lock()`: MATE before 1.28.1 never sends one. D-Bus keeps the order of calls, so an answer to `GetActive` is proof enough.
- Sending `Lock()` at once when the screen becomes active: KDE's greeter is killed by it while it starts. KDE restarts it, still locked, but logs a crash and switches to software rendering.
- Forgetting an allow behind the lock after any error: only a refused allow proves that the device was never active. After a timeout, or when a later block is refused, it can be active and has to be revoked at the unlock.
- A short time limit for a decision: the call waits as long as the user types the password.

## Watch out
- KDE reports success for a lock request that its `lock_screen` restriction forbids. Nothing detects that yet (see `TODO.md`).
- Read from the GNOME Shell and KDE sources and tested with stand-ins, not on real desktops.
- KDE with `RequirePassword=false` cannot be detected. With `action/lock_screen=false` in `kdeglobals`, `Lock()` reports success and does nothing.
- The real KDE locker can be tested without touching the desktop session: `kwin_wayland --virtual --no-global-shortcuts --socket NAME` with its own `HOME`, `XDG_*` directories and two private `dbus-daemon` buses, one of them as `DBUS_SYSTEM_BUS_ADDRESS`, because KDE sets `LockedHint` on the system bus. `Timeout=1` and `LockGrace=45` in `kscreenlockerrc` give an idle lock with a grace period after one minute.
- GNOME, LXQt and Xfce were checked by reading their source and with stand-ins only.
- While the password prompt is open, USBGuard 1.1.4 answers no other request. Its signals still arrive.
- The flag was checked on a private bus. A real password prompt, from click to result, was not tried.
- The earlier learning about lockers says that nothing detects a lock request which KDE forbids. That changed: the app asks again after 5 seconds and prompts if the screen is not locked. Only the grace period of an idle lock stays open in that setup.
