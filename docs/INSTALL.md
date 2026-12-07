# Installing USBGuard GUI

## Requirements

- Python 3.10+
- USBGuard daemon running with D-Bus interface enabled
- A desktop environment with system tray support (KDE Plasma, GNOME, etc.)

## Installation

### Read this before installing the polkit rule

The app applies USBGuard policy over D-Bus, and polkit gates those calls. The shipped
`rpm/70-usbguard_gui.rules` — installed by the RPM to `/usr/share/polkit-1/rules.d/`, or
copied by hand to `/etc/polkit-1/rules.d/` on a manual install — grants **without a password**:

- `org.usbguard.Devices1.applyDevicePolicy` — allow / block / reject any device
- `org.usbguard.Policy1.listRules`, `appendRule`, `removeRule`, `getRule` — read and rewrite
  the entire permanent ruleset
- `org.usbguard.Devices1.listDevices`

The match condition is `subject.active == true && subject.local == true` — that is **every
logged-in local user, not only administrators**. On a single-user laptop that is the intended
convenience: one click per device, no polkit prompt. On a shared or multi-user machine it means
any local user can authorize any USB device and edit the permanent policy, which defeats the
point of gating USB access at all.

- **Single-user machine:** the rule as shipped is fine.
- **Multi-user machine:** tighten it before installing — the file's own header shows the edit
  (`subject.active == true` → `subject.isInGroup("wheel")`).
- **No rule at all:** polkit falls back to USBGuard's default and every action prompts for an
  admin password. The app still works, it just prompts.

Splitting this into a permissive and a strict policy subpackage is tracked for 1.0 in `TODO.md`.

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
systemctl enable --now usbguard.service usbguard-dbus.service
```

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

Add the polkit rule — read *Read this before installing the polkit rule* above first; the
definition grants passwordless USB control to every active local user.

```bash
sudo cp rpm/70-usbguard_gui.rules /etc/polkit-1/rules.d/
```

(`/etc/polkit-1/rules.d/` is the admin-authored location and takes precedence over the
packaged `/usr/share/polkit-1/rules.d/`, so a tightened copy there overrides the RPM's rule.)

You may also want to install the `dist/usbguard_gui*.desktop' files and the icon.

Start the GUI.

```bash
usbguard_gui
```
