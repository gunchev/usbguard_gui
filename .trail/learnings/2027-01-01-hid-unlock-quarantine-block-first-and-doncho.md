---
title: "HID unlock quarantine: block first, and a replug counts as an answer only when nothing else can click"
author: Doncho
date: 2027-01-01
branch: fix/quarantine-replug-needs-a-click
cost: { minutes: 17, tokens: 212766 }
id: l-25676da7
scope: repo
status: active
replaces: l-b937f183
src: agent
touches:
  - src/usbguard_gui/decision.py
  - src/usbguard_gui/device_dialog.py
  - docs/HID-QUARANTINE.md
  - docs/USAGE.md
  - TODO.md
---

## Decided

- A quarantined keyboard that is replugged while the screen is unlocked is allowed again only when no other keyboard, mouse, touchpad or touchscreen is live. Otherwise it stays blocked and the warning waits for a click. A malicious device can fake a replug by disconnecting itself, so the return proves nothing while the owner has another way to answer. This is the only change from the December decision.
- Unchanged: at unlock, every automatic allow made behind the lock is revoked before any prompt can be answered. The password proves a person returned, not which device typed it.
- Unchanged: a keyboard is allowed behind the lock only when it might be the only one. If the inputs cannot be read it is allowed anyway, to avoid a lockout, and never exempted later.
- Unchanged: it stays allowed after unlock only when it provably typed the password: the only live keyboard, none vanished during the lock, no touchscreen. Everything else gets a warning without timeout, Escape or default Allow.
- Unchanged: a deliberate click is never lock-gated, and a replug behind the lock is never an answer.

## Tried and ruled out

- Accepting every replug while unlocked: it allowed a suspicious device again without a click, even with a warning that it may have captured the password.
- Refusing every replug: with no other input there is nothing to click Keep with, and the owner is locked out.
- Only a notice at unlock: a live injector can dismiss it.
- Asking while the device is still allowed: it can act as the mouse that answers.

## Watch out

- An input that is live but unusable, such as a wireless receiver with a dead keyboard, blocks the replug recovery until it is unplugged.
- The exemption is only valid when unlocking needs a password.
- Quarantine state is in memory: restarting the app during a lock loses it.
- A keystroke burst between the unlock and the block is an accepted risk.

In the code:
- _handle_quarantine_replug and _has_other_live_input in src/usbguard_gui/decision.py.
- quarantine_key ignores the port, dialog_identity does not. Do not merge the two.
