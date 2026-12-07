---
title: "HID unlock quarantine: block first, exempt only a verified only-keyboard, warn otherwise"
author: Doncho
date: 2026-12-07
branch: hid-quarantine
id: l-b937f183
scope: repo
status: active
src: agent
touches:
  - AGENTS.md
  - DONE.md
  - TODO.md
  - docs/HID-QUARANTINE.md
  - docs/REVIEW-2026-11-15.md
  - docs/USAGE.md
---

## Decided

- `DecisionEngine.on_screensaver_unlocked` revokes every automatic HID allow made behind the lock before any prompt can be answered. The password proves a person returned, not which device typed it.
- Arm behind the lock only when the device might be the machine's only keyboard: the union of the lock-time input baseline and the current inventory from `read_input_inventory` must show no other live keyboard. Enumeration failure arms anyway (anti-lockout) but marks the cycle unverified.
- Exempt (re-allow) only when the cycle is verified, the unlock inventory was read, a baseline exists, the armed device owns the only live keyboard, no baseline keyboard vanished, and no touchscreen is present. Everything else gets the persistent `QuarantineDialog` warning.
- The warning is persistent: no timeout, no Escape, no default Allow. Keep Once is ALLOW/UNCHANGED, Keep Always writes a permanent allow from the stored rule, Block Always goes through the durable path even when the device is absent. A replug while unlocked re-allows with a port-change notice; a replug while locked is not confirmation.
- Manual HID allows are never lock-gated. The lock guards the automatic flow and held allows only.

## Tried and ruled out

- Notice-only at unlock: a live injector can dismiss or type over it.
- Review prompt while the device stays allowed: a HID device can emulate the mouse that answers it, so the prompt must come after the block.
- Keeping the lock gate on manual HID allows: the click itself is the evidence of presence, and the gate only blocked legitimate actions when the locker was down.

## Watch out

- The exemption infers the password was typed through the armed device. That inference is only valid when unlocking required a password, so any change to a locker's grace-period or blank-only semantics must revisit it.
- Quarantine state is in-memory: an app restart during a lock cycle loses it.
- The block lands one D-Bus round trip after unlock, so a pre-programmed keystroke burst in that window is an accepted residual.
- Quarantine identity in `quarantine_key` is port-agnostic (id, serial, hash); `dialog_identity` stays port-strict. Do not merge the two.
