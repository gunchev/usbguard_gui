# Installing USBGuard GUI

## Requirements

- Python 3.11+
- USBGuard daemon running with D-Bus interface enabled
- A desktop environment with system tray support (KDE Plasma, GNOME, etc.)

## Installation

### Choose a polkit policy

The app applies USBGuard policy over D-Bus, and polkit gates those calls. Two rules come with
the app; install one of them, or none:

| Policy | Fedora package | File in `rpm/` | Who needs no password |
|---|---|---|---|
| Open (default) | `usbguard_gui-policy-open` | `70-usbguard_gui-open.rules` | every user with a local active session |
| Strict | `usbguard_gui-policy-strict` | `70-usbguard_gui-strict.rules` | the same, but only members of the `wheel` group |
| None | neither package | neither file | nobody: every change asks for an administrator's password |

A user who needs no password can:

- allow, block or reject any device (`org.usbguard.Devices1.applyDevicePolicy`);
- read and rewrite the whole permanent ruleset (`org.usbguard.Policy1.listRules`, `appendRule`,
  `removeRule`);
- list the devices (`org.usbguard.Devices1.listDevices`).

**Use the open policy on a machine with a single user.** Each decision is one click. On a shared
machine it lets any local user authorize any USB device and edit the permanent policy, which
defeats the point of gating USB access at all.

**Use the strict policy on a shared machine.** Everybody outside the `wheel` group is asked for
an administrator's password, once for each step: changing the device, removing its old rule and
adding the new one. USBGuard answers no other request while such a window is open, so further
decisions take effect after it.

**Without the right to act without a password, no keyboard is allowed behind the lock.** Nobody
could enter the password there. These users cannot unlock the screen with a keyboard that they
have just plugged in; they are prompted for it after the unlock. If they need this, add them to
the `wheel` group.

**A tighter rule next to the open one has no effect.** Polkit asks the next rule when one gives no
answer, so the open rule still allows everybody, wherever the other file is. Up to version 0.13.1
this page said that a tightened copy in `/etc/polkit-1/rules.d/` overrides the packaged rule.
That was wrong: if you relied on it, switch to the strict policy.

**Remove `/etc/polkit-1/rules.d/70-usbguard_gui.rules` if you have it.** Older versions told you to
copy it there. It is the open policy, and the strict one has no effect next to it. Packages up to
version 0.13.1 install the same rule under `/usr/share/polkit-1/rules.d/`. An upgrade removes that
one, and a downgrade brings it back.

### GNOME

**Turn off GNOME's own USB protection, or the app never asks.** At every login GNOME tells
USBGuard to allow all devices. The open policy lets it, and the strict one does for members of
`wheel`. That holds behind the lock screen too.
The app shows its gray icon while this rule exists. GNOME's `usb-protection` setting does not
help: the rule is added even when it is off.

Turn the service off for all users, and have USBGuard forget the rule. Keep the order: the service
refuses to stop before the first two commands.

```bash
sudo systemctl --global mask org.gnome.SettingsDaemon.UsbProtection.service
systemctl --user daemon-reload
systemctl --user stop org.gnome.SettingsDaemon.UsbProtection.service
sudo systemctl restart usbguard
```

Check it after the next login. This command must print nothing:

```bash
sudo usbguard list-rules | grep GNOME_SETTINGS_DAEMON_RULE
```

`sudo systemctl --global unmask org.gnome.SettingsDaemon.UsbProtection.service` undoes it.

GNOME shows no tray icons by itself. Install and enable the AppIndicator extension
(`gnome-shell-extension-appindicator` on Fedora); without it the app does not start.

### Fedora

On Fedora installing the RPM package will start the app on session start in KDE.
On first install the RPM generates an initial USBGuard policy if `/etc/usbguard/rules.conf` is missing or empty.

```bash
# Enable the COPR repository
dnf copr enable dgunchev/usbguard_gui

# USB Guard GUI, it pulls USBGuard itself, the service and dbus.
sudo dnf -y install usbguard_gui

# Generate initial policy to allow currently attached USB devices.
# This is needed only if the RPM package failed to generate one.
sudo usbguard generate-policy | sudo tee /etc/usbguard/rules.conf

# Start both the main and dbus services. The "usbguard-dbus.service" is enabled by the RPM %post-install scriptlet.
sudo systemctl enable --now usbguard.service usbguard-dbus.service
```

This installs the open policy, and so does an upgrade from 0.13.1 or older. For the strict one:

```bash
sudo dnf swap usbguard_gui-policy-open usbguard_gui-policy-strict
```

For no policy at all, remove the policy package. If your `dnf` does not install weak
dependencies, no policy is installed until you choose one.

At this point either run `usbguard_gui` or logout and login to get it (KDE only).
Should work in other desktops with system tray support too.
Contributions are welcome.

### Fedora Auto-Update

On new GitHub release tag, Fedora COPR rebuilds the package and the desktop will notify you about the update.
Uppon RPM update the USBGuard GUI application will detect the package update and relaunch itself with the new version —
the tray icon will briefly disappear and reappear with the updated code.

### Generic

Install USBGuard, configure it and start the main and dbus services.
Install the app itself.

```bash
uv tool install .
```

Install **one** of the two polkit rules, see *Choose a polkit policy* above. If your
administrators are in another group than `wheel` (Debian and Ubuntu use `sudo`), change the
group name in the strict rule.

```bash
sudo cp rpm/70-usbguard_gui-strict.rules /etc/polkit-1/rules.d/
```

You may also want to install the `dist/usbguard_gui*.desktop' files and the icon.

Start the GUI.

```bash
usbguard_gui
```
