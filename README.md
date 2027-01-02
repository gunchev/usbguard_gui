# USBGuard GUI

[![Copr build status](https://copr.fedorainfracloud.org/coprs/dgunchev/usbguard_gui/package/usbguard_gui/status_image/last_build.png)](https://copr.fedorainfracloud.org/coprs/dgunchev/usbguard_gui/)
[![Fedora CI](https://github.com/gunchev/usbguard_gui/actions/workflows/fedora.yml/badge.svg)](https://github.com/gunchev/usbguard_gui/actions/workflows/fedora.yml)
[![License: GPL-2.0-or-later](https://img.shields.io/badge/License-GPL--2.0--or--later-blue.svg)](LICENSE)

A KDE/Qt system tray GUI for [USBGuard](https://usbguard.github.io/). It monitors USB device
insertions and lets you Allow or Block devices, permanently or until unplugged, from desktop
notifications and a device management window.

<img src="rpm/usbguard_gui.svg" alt="This is the systray icon." width="32" height="32">

![screenshot](screenshot_20260830_164820.png)

## Highlights

- **Allow or Block**, *Once* or *Always*, from the insertion dialog or the device list.
  *Always* writes a permanent rule; *Once* removes one. *Close*, *Escape* and the timeout apply
  nothing.
- **HID lock-first handling.** A newly attached keyboard is activated behind a locked
  screen only when it might be your only input; anything allowed there is quarantined at
  unlock and must be kept explicitly. This defends against "BadUSB"-style keystroke
  injectors.
- **Screen-lock awareness.** Devices inserted while you are away are deferred and shown when
  you return.
- **Honest notifications** when a permanent rule could not be written or a temporary action
  did not take effect.

## Using it

The app lives in the system tray. Click the icon to open the device list; click again to
close it. When a USB device appears, a dialog offers the actions above, and the same actions
are available from the device-list context menu.

By default **every active local user** controls USB devices without a password, not only
administrators. That is the intended convenience on a single-user machine and the wrong choice
on a shared one: install the strict policy there, see
[docs/INSTALL.md](docs/INSTALL.md#choose-a-polkit-policy).

## Install

### Fedora

```bash
# Enable the COPR repository
dnf copr enable dgunchev/usbguard_gui

# USBGuard GUI; it pulls USBGuard itself, the service and dbus
sudo dnf -y install usbguard_gui

# Generate an initial policy if the RPM did not
sudo usbguard generate-policy | sudo tee /etc/usbguard/rules.conf

# Start both services (the RPM enables usbguard-dbus)
sudo systemctl enable --now usbguard.service usbguard-dbus.service
```

The RPM starts the app on session start in KDE. On first install it also generates an initial
USBGuard policy when `/etc/usbguard/rules.conf` is missing or empty. After installing, either
run `usbguard_gui` or log out and back in. Other desktops with system tray support should work
too.

### Other distributions

```bash
uv tool install .
```

Then install one of the two polkit rules and enable the USBGuard services as described in
[docs/INSTALL.md](docs/INSTALL.md).

## Documentation

| Document | What it covers |
|---|---|
| [docs/USAGE.md](docs/USAGE.md) | Every action and its durability, HID devices, screen locking, the device list, and how to recover if you lock yourself out |
| [docs/HID-QUARANTINE.md](docs/HID-QUARANTINE.md) | HID unlock quarantine design, threat model and residual risks |
| [docs/INSTALL.md](docs/INSTALL.md) | Requirements, the two polkit policies and their trade-off, **what to turn off on GNOME**, Fedora and generic installation, auto-update |
| [docs/DESIGN.md](docs/DESIGN.md) | Architecture: QThread + asyncio D-Bus integration |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Build, test and release commands |
| [docs/VM-TESTS.md](docs/VM-TESTS.md) | Testing on real GNOME, Xfce and LXQt desktops in virtual machines |
| [docs/CREDITS.md](docs/CREDITS.md) | Credits |

## Configuration

Configuration files live in `~/.config/usbguard_gui` (`$XDG_CONFIG_HOME`), as defined by the
XDG specification.

## License

GPL-2.0-or-later
