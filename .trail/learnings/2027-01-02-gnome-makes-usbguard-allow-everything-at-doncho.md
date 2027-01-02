---
title: "GNOME makes USBGuard allow everything at each login, so the app warns and the owner turns that service off"
author: Doncho
date: 2027-01-02
branch: fix/desktop-tests
cost: { minutes: 1, tokens: 3690 }
id: l-01c7c1ca
scope: repo
status: active
src: agent
touches:
  - docs/INSTALL.md
  - docs/VM-TESTS.md
---

## Decided
- The app only warns about GNOME's rule, because nothing the app can remove stays away: GNOME's own USB
  protection service adds the rule again at each login. The owner turns that service off.
- Desktop behaviour is tested in virtual machines with real desktops, because five bugs were invisible to
  the stand-ins in the suite.

In the code: `catch_all_rule()` in `device.py`, *GNOME* in `docs/INSTALL.md`, `docs/VM-TESTS.md`.

## Tried and ruled out
- Removing the rule once: it fails because GNOME adds it again at the next login.
- Turning off GNOME's setting `usb-protection`: it fails because GNOME adds the rule even then.

## Watch out
- The rule allows devices behind the lock too, so the lock-first flow protects nothing while it exists.
- In a virtual machine, QEMU sends keys to the newest keyboard, and a clock that is corrected during a
  test puts the log lines of the host and the machine in the wrong order.
