---
title: "After USBGuard restarts, find each device again by what it is, never by its old number"
author: Doncho
date: 2027-01-02
branch: fix/quarantine-follow-ups
cost: { minutes: 61, tokens: 699287 }
id: l-0df3c63d
scope: repo
status: active
src: agent
touches:
  - TODO.md
  - docs/HID-QUARANTINE.md
  - docs/USAGE.md
  - src/usbguard_gui/decision.py
  - src/usbguard_gui/device_dialog.py
  - tests/test_decision_engine.py
  - docs/REVIEW-2026-11-15.md
  - tests/test_device_dialog.py
  - src/usbguard_gui/ui_strings.py
  - src/usbguard_gui/input_inventory.py
---

## Decided

- USBGuard numbers devices with a counter in memory that restarts with the daemon, so a kept number can name another device. When the connection is lost, and again when it comes up, every kept number is dropped. A fresh device list then finds each device by its identity. A failed lookup is repeated after 5 seconds, doubling up to 60.
- Numbers are also dropped when the connection comes up, because a failed call can report an outage while the old daemon still sends insertions.
- A device that is found again was not replugged. It never takes the path that allows a replugged device when no other input is connected.
- Block Always stays enabled while USBGuard is away: it writes a rule that names the device and needs no number.
- A USBGuard restart behind the lock blocks the only keyboard. The way back in is to replug it. The app adds no further automatic allow, since that would widen what may be allowed without a click.

## Tried and ruled out

- One flag for "numbers are unknown": an insertion after the restart carries a good number while the others are still unknown, so each record needs its own state.
- Closing a prompt whose device is missing after the restart: a prompt for an unplugged device has always stayed open and waited for it.
- Telling two identical devices apart by number: the number may be from before the restart. The port is what differs while both are plugged in.

## Watch out

- USBGuard reports an insertion before it applies its rules, with the state the kernel has. A device that a rule allows arrives as blocked, and the policy change follows. Read in the USBGuard 1.1.4 source.
- Devices that wait for the unlock prompt are still kept by number only. TODO.md has the entry.
- All of this was tested with fakes, not with a real USBGuard restart.

In the code:
- `forget_device_numbers`, `relocate_devices` and `_relocate` in src/usbguard_gui/decision.py; `_unnumber_device_dialogs` and `_on_devices_relocated` in src/usbguard_gui/app.py.
- The design text: docs/HID-QUARANTINE.md, corner case 16.
