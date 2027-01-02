---
title: "A screen locker that answers can still be unable to lock, so a failed lock ends in a prompt"
author: Doncho
date: 2027-01-02
branch: fix/known-keyboard-and-failed-lock
cost: { minutes: 30, tokens: 409969 }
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

## Tried and ruled out
- Only making locking available again, as the review suggested: GNOME with the `disable-lock-screen` setting reports its state but never answers a lock request, so every new keyboard would wait forever without a prompt.
- Asking such a locker to lock again: it could repeat forever, with a notice each time.

## Watch out
- KDE reports success for a lock request that its `lock_screen` restriction forbids. Nothing detects that yet (see `TODO.md`).
- Read from the GNOME Shell and KDE sources and tested with stand-ins, not on real desktops.
