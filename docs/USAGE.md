# Using USBGuard GUI

## How It Works

### Startup

On launch, the application connects to the USBGuard daemon via D-Bus and monitors the desktop screensaver state via
session D-Bus. The app runs as a system tray icon with tooltip showing connection status.

Click the tray icon to open the device list showing all connected USB devices. Click again to close.

**A gray tray icon with a red cross means that USBGuard never asks about new devices.** Its rules
then contain an `allow` or a `reject` that matches every device, such as a bare `allow` or `allow
id *:*`. It decides for every device that no earlier rule matches: the device is allowed at once,
or removed at once and never listed. The protection against malicious keyboards described below
is off too. The tooltip says which of the two it is, and a notification says it once after each
start of the app. To be asked again, find the rule with `usbguard list-rules` and remove it with
`sudo usbguard remove-rule NUMBER`. On GNOME the rule comes back at every login: see *GNOME* in
[INSTALL.md](INSTALL.md#gnome). The icon changes back when you open the device list or plug in a
device. A `block` without conditions is fine: the app then asks.

### Device Detection Flow

1. USBGuard daemon blocks an unknown USB device.
2. App receives a `device_presence_changed` signal from D-Bus.
3. Handling depends on the situation:
  - **Device is already allowed** by an existing rule — no UI, nothing to do.
  - **Device has at least one HID interface** — see *HID Devices* below.
  - **Screen is locked** (non-HID device) — the device is deferred (see *Screensaver Integration* below).
  - **Anything else** — a popup dialog appears with these buttons:
    - **Allow Always** — allow the device and create a persistent rule.
    - **Allow Once** — allow the device until it is disconnected, and **remove**
      any permanent rule it currently has.
    - **Block Once** — keep the device blocked, and remove any permanent rule it
      currently has.
    - **Block Always** — keep the device blocked and persist that as a rule.
    - **Close** — dismiss without deciding. Nothing is applied, same as **Escape**.

  `Close` is the default button, so **Enter** dismisses rather than allowing.
  Letting the dialog time out (30 s) does the same: no action is applied at all
  and USBGuard's current live state is left alone.

**Every action states whether it is durable.** The invariant is that a device's
permanent rule always reflects your last *durable* decision — or there is none.
`Always` writes the rule; `Once` **deletes** it rather than merely declining to
write, so an old rule cannot survive the click and silently re-assert at the next
reboot. **Reject is not offered.** A persisted `reject` rule removes the device on
sight, so it never appears in the device list and there is no way back from the app
until a rule editor exists; the code refuses to write one.

Legacy duplicate rules for the same device and topology are consolidated by
*Always*, so an older duplicate Allow cannot shadow a new Block. Rules for other
topologies and broader class policy are left intact.

Durable choices are processed in order, including each rule read, removal,
replacement and rollback. A later choice therefore sees the earlier choice's
completed policy, rather than racing it with an outdated snapshot.

**A durable decision that fails is reported.** *Always* writes the rule to
`/etc/usbguard/rules.conf` as a separate step from making the device live. If that
write is denied or fails, the device stays in the state you asked for **only until
it is unplugged**, and the tray raises a *"Permanent rule not saved"* warning saying
so. The mirror case exists too: if *Once* cannot remove the standing rule, nothing
was applied at all and the tray raises *"Temporary decision not applied"*. If *Always*
cannot change the device itself, for example because the password was not entered, the tray
raises *"Decision not applied"*. A device
whose policy had grown several rules can fail halfway — some removed, some not — and
that is reported separately as *"Temporary decision not applied — policy partly
changed"*, because there the stored policy really did move and is worth checking by
hand. If the clear succeeds but the live *Allow Once* or *Block Once* fails, the tray
reports *"Temporary decision not applied — permanent rules removed"* and names the
rules already deleted. The stored policy has changed, but the requested live state
was not applied. When no rule was removed, the warning is simply *"Temporary decision
not applied"*. If you see any of these, the decision needs to be made again (or the polkit
rule fixed) — otherwise the state is not what you clicked.

**A device that refuses to come up is the device's failure, not yours.** The kernel
sets `authorized=1` *before* it tries to configure the device, so hardware that
fails that step — a bad cable, a noisy port, a device whose `SET_CONFIGURATION`
returns `EPROTO` — leaves the kernel holding the device as authorized while
nothing is configured and nothing works. The daemon hands back the raw syscall
expression (`SysFSDevice: (rc = write(fd, ...)) != value.size(): Protocol error`);
the tray replaces it with what failed and what to do about it. Left in that
half-state, the next Allow would report success without retrying anything — the
kernel short-circuits on the flag it already set — so the app immediately switches
the device back off (a live Block, which clears the flag). After that, allowing it
again really does retry; if it keeps failing, unplug it and plug it back in, or try
a different port. Only if that rollback fails too does the notice say **do not click
Allow again**, because then the flag is still set.
The notice appears whichever way the Allow was made — *Once*, *Always*, or the
lock-first flow's automatic allow behind the lock screen — and for *Always* it says
what became of the permanent rule: the app's own topology-specific write never ran
(it comes after the live change), while the daemon's fallback upsert stores the rule
before it touches the device, so that rule stands.

**A device that disconnects while you are deciding keeps its dialog.** Hardware that
re-enumerates on its own — IR blasters, modems, anything that resets when it is
configured — can vanish before you finish reading the prompt. The dialog stays open
and says so, and your click still counts: *Always* writes the rule immediately (a
permanent rule needs no live device, and it governs the next appearance), while
*Once* is held and applied the moment the device comes back in the same USB topology,
using its current device ID and rule. Parent hash and port are part of the identity:
identical hubs can share a device hash, so moving to another port requires a new
decision rather than inheriting another device's dialog or held choice. An existing
dialog updates on every return, including when the device returns already allowed.
If USBGuard restarts while a dialog is open, the dialog takes no choice until USBGuard has
reported its devices again, and closes without a decision if the device is already allowed.
The device list refreshes itself after a restart and refuses actions until it has.
The one exception is the HID contract below: a held *Allow* for a device with a
HID interface hands the live authorization back to the lock-first flow rather
than bypassing it. That held *Once* does not carry its other half there — no permanent
rule is cleared, because
dropping one on the strength of a click made while the device was away is the same
stale-click problem the lock exists to refuse. The tray raises *"Held Allow cleared
no permanent rule"* so the difference is visible, and you can decide again with
the device connected. This also applies while locking is inhibited or unavailable:
the held Allow never becomes an automatic unlocked authorization. The normal prompt
requires a fresh click when locking is inhibited; while locking is unavailable the
prompt's Allow works as anywhere else — a deliberate click is the proof — and only the
automatic allow-behind-the-lock flow is off. A held Block, or
a held Allow on a non-HID device, applies as soon as the device is back.

**A blocked return after Allow prompts again immediately.** In the normal dialog
flow, *Allow Once* expires when the device disconnects, including a hardware reset.
If it returns blocked, you get a new dialog; the previous Allow is not automatically repeated. Further
resets update that open dialog rather than stacking new ones. After Close, timeout,
or Block, repeated appearances stay quiet for the prompt cooldown (30 s by default).

### HID Devices

Any device that exposes at least one HID interface — a pure keyboard/mouse **or** a composite
device such as HID + Mass Storage — is handled specially to defend against "BadUSB"-style
keystroke-injection attacks. The full design — use cases, corner cases and the threat model —
is in `docs/HID-QUARANTINE.md`; this is the behaviour you see.

**You are at the machine** (another working input exists — an internal keyboard or touchpad
counts; the app reads the kernel's own device list to know, including devices USBGuard
itself cannot see):

1. A confirm prompt appears for the new device with a short countdown (16 s).
2. **Allow** (Once or Always) applies it — the click is the proof a person is present, so
   the screen is never locked for this. **Block** and **Close** work as in any prompt.
3. If the countdown runs out, nothing is applied: the device stays blocked (fail-closed),
   and the prompt cooldown applies before it can ask again.

**The new device might be your only input** (nothing else can click the prompt):

1. A tray warning appears: *"New keyboard/HID attached"*.
2. After a short delay (5 seconds) the screen is locked, and **only once the lock is
   confirmed** is the device temporarily allowed — never the other way round. If the device
   was unplugged before the delay expired, the lock is skipped.
3. You type your password with the newly-attached device to unlock — which is also the
   proof that a person used it: at unlock the app checks whether that device was the
   machine's only working keyboard, and if it was, it stays allowed. No warning, nothing
   to click.

**A device attached while the screen is locked:**

- If it might be your only keyboard (the same kernel input check), it is temporarily
  allowed as soon as the lock is confirmed, so you can use it to unlock — and at unlock it
  stays allowed as above, because it carried the password.
  This needs the right to act without a password (`docs/INSTALL.md` → *Choose a polkit policy*).
  Without it the keyboard stays blocked and you are prompted for it at unlock.
- If another keyboard exists — yours, the laptop's internal one, a Bluetooth one — it is
  **not** allowed behind the lock. It stays blocked, and you are prompted for it at unlock
  together with everything else that connected during your absence.

**In every other case, a device that was allowed behind the lock is quarantined at
unlock**: it is blocked first, before any prompt or notice can be answered, and a
persistent window — no timeout, no Escape, no default Allow — lists it with three choices:
**Keep Once** (allowed until unplugged), **Keep Always** (a permanent rule — dock and KVM
users want this; it ends the warnings for good) and **Block Always** (a permanent block
rule). If USBGuard stops or restarts while the window is open, **Keep** waits until USBGuard
is back and reports the device again. The window closes by itself if a rule or the device
list allows the device, or if you choose **Block Always** in the device list.

**If the blocked device is your only input**, unplug it and plug it back in: the replug —
same port or another — re-allows it, and the window says so. With another keyboard, mouse,
touchpad or touchscreen connected, a replug does not re-allow it: it stays blocked and the
window waits for your click, because a malicious device can fake a replug by disconnecting
itself. If that other input does not work, unplug it first. If the app cannot read the
list of connected inputs, it re-allows the device, because refusing could lock you out. A
device that a permanent rule blocks stays blocked either way, provided the app could read
the rules. A device returning on a
different port is called out in a notice, because an identical unit on another port is
indistinguishable from the original.

**This defence assumes that the unlock needs a password.** A blank screen is not always a
locked one: KDE Plasma accepts any key for some seconds after an idle lock, and other
desktops can blank the screen first and lock it later, or not at all. So before the app
allows a keyboard, it asks for a real lock. If you plug in a keyboard while the screen is
blank or in such a grace period, **the screen locks and you need the password**. If the
desktop does not confirm the lock, the device stays blocked and you are prompted at unlock.

KDE Plasma can be set up to never ask for a password (`RequirePassword=false` in
`kscreenlockerrc`), or to ignore requests for a lock (`action/lock_screen=false` in
`kdeglobals`), which leaves the seconds after an idle lock open. The app cannot see either.
In these cases disable the special HID treatment as described below.

On Xfce you can turn locking off (*Enable Lock Screen* in the screen saver's settings). The app sees
that and allows no keyboard by itself. It asks you, but behind a blank screen only after something
else, such as a mouse, wakes the screen. **If the keyboard is your only input, choose *Allow Always*
for it before that happens.** Otherwise it stays blocked when it reconnects behind a blank screen.

**A permanently blocked device never gets the automatic flow** — it is prompted like any
other device, so a Block you recorded is never silently overridden behind a lock.

**A permanent allow covers the port that its rule names.** The same keyboard on another port is
handled like a new one, because a device can copy another one's identity but not its port. The
app's own rules always name the port. A rule without one covers every port.

**What the app cannot stop** (documented, not hidden): a device already allowed before the
lock; a burst of keystrokes in the moment between your unlock and the app's block landing
(persistent access is still removed); a perfect hardware proxy of your own keyboard. The
full list is `docs/HID-QUARANTINE.md` → *Residual risks*.

The entire HID special-treatment flow can be disabled via **Disable special HID device
treatment** in the tray right-click menu (persisted in `~/.config/usbguard_gui/general.conf`).
When disabled, HID devices get the same prompt dialog as any other device: nothing is
allowed automatically and nothing is quarantined at unlock — a newly-attached keyboard
cannot be used to unlock the screen. Manual Allow keeps working either way, with or without
a working screen lock, because a deliberate click is the proof. "Different", not "more
secure": keep the treatment enabled unless you specifically want prompt-driven HID handling.

### When Screen Locking Is Not Possible

The lock-first design assumes the screen *can* be locked. The app knows these lockers and
probes them in order, using the first one that answers a real `GetActive` call:

| Locker | D-Bus service | Notes |
|---|---|---|
| freedesktop (KDE, light-locker, MATE ≥ 1.28.1, …) | `org.freedesktop.ScreenSaver` | Preferred; tried first |
| GNOME Shell | `org.gnome.ScreenSaver` | |
| Cinnamon | `org.cinnamon.ScreenSaver` | `Lock()` takes the away message |
| MATE < 1.28.1 | `org.mate.ScreenSaver` | |
| Xfce (`xfce4-screensaver`) | `org.xfce.ScreenSaver` | |

This is a fixed registry of known lockers, not dynamic discovery: only the services above
can satisfy the lock-first flow. GNOME's and Cinnamon's session proxies
(`gsd-screensaver-proxy`, `csd-screensaver-proxy`) do own `org.freedesktop.ScreenSaver`
but answer `NotSupported`, so the `GetActive` probe skips them and the desktop's native
locker is used instead. If the locker in use stops and does not return within 5 seconds, the
app switches to another one from the table that is already running.

Two situations break the lock assumption and the app refuses the one click that needs the
lock rather than pretending:

- **No screen-lock service** (none of the services above is reachable — a session without a
  locker, or with one that has no such service, like `xscreensaver`). The tray shows *"Screen locking unavailable"* and the **automatic** HID
  flows do not run: nothing is auto-allowed behind a lock and nothing is armed — a
  newly-attached keyboard gets the ordinary prompt and stays blocked until you decide.
  What the lock guards is only that automatic path, which would otherwise allow a keyboard
  behind a password prompt the app cannot guarantee; a manual Allow is **not** refused,
  because a deliberate click is itself the proof a person is at the machine. With special
  HID treatment turned off there is no automatic path to lose either (the lock-outage
  notices become log-only; turning the treatment back on during an outage announces it
  then). Devices stay blocked by USBGuard's own policy until clicked. The tray announces
  the state again when locking becomes available. A locker restart invalidates the old
  lock state, and an earlier locked state cannot automatically authorize a device during
  the restart. After a failed lock request the app asks the locker again every 5 seconds. If
  the screen did lock, only late, the new keyboard works as usual; if it did not, the keyboard
  gets the ordinary prompt. The same check follows a request to lock an unlocked screen that
  succeeded without an effect, for example when KDE Plasma is set to ignore it.
- **A logind idle/block inhibitor is held** (a `dnf`/`rpm` transaction, a *"Prevent screen
  lock"* toggle, `systemd-inhibit --what=idle`, …). The auto-allow-then-lock flow is
  skipped and the HID device falls through to the normal prompt path, where it is **not**
  auto-allowed. This holds only while the screen is unlocked: behind the lock the inhibitor
  has nothing left to prevent, and a keyboard you plug in there works as described above.

  The reason is intent rather than capability. An explicit `ScreenSaver.Lock()` usually *does*
  get through an `idle` inhibitor — that class suppresses the idle *transition*, not a
  deliberate lock request. But whoever holds "Prevent screen lock" has asked for the screen to
  stay up, so the app neither races that wish nor announces a lock it cannot guarantee. It
  declines the flow and lets you decide explicitly instead.

In both cases the failure direction is the safe one: the device stays blocked.

### Screensaver Integration

- When the screen locks: the app tracks all device insertions that occur while locked.
- When the screen unlocks: displays a notification listing all devices that connected during
  absence — HID devices that were auto-allowed behind the lock follow the quarantine flow in
  *HID Devices* above instead.
- Opens an action dialog for each pending device so you can decide what to do.
- A device removal, a newer choice, or an Allow policy change invalidates its
  pending prompt. A delayed device snapshot cannot reopen an obsolete prompt or
  retarget a live dialog to an earlier, disconnected incarnation.

### Device List Window

- Shows all currently connected USB devices with their status.
- **Allow Always** and **Allow Once** are disabled while the screen is locked, as in the
  prompts, and a menu that is open when the screen locks closes. Block keeps working.
- Columns: `#` (device id), `Status`, `Persistence`, `USB ID`, `Name`, `Serial`, `Port`,
  `Interfaces`, `Type`, `Connection`.
- **Status** is the live target — what the device is doing right now.
- **Persistence** is what survives. **Permanent allow** / **Permanent block** when a
  permanent rule matching this device is pinned to it; **Temporary** when none is, so the
  live state ends at unplug; **Unknown** when a rule sitting above the match could not be
  read, which is reported rather than guessed at. Rules resolve in the daemon's own order —
  first match wins.
- **`(wildcard)`** marks a rule that covers the device without pinning it down.
  `allow id 2109:2817` governs every hub of that model; a class rule covers a whole
  interface class; a hash-only rule follows the device to every port. **`Allow Once` and
  `Block Once` cannot clear these.** They are usually hand-written admin policy and a tray
  click has no business erasing it, so the rule is left alone — and the tray raises
  *"Temporary decision incomplete"*, naming the rule so you can go revoke it deliberately
  in `/etc/usbguard/rules.conf`.

  This is why the column distinguishes the two kinds of permanent. Without it, clicking
  **Allow Once** on a device covered by a wildcard allow would look like it worked while
  the device stayed permanently allowed.
- Rows are colour-coded by target and shaded by durability: green (allowed) vs blue
  (allowed only until unplug), dark red (permanently blocked) vs amber (blocked with
  nothing recorded against the device).
- Live updates via D-Bus signals (refreshes on device events).
- Supports the same action set as the popup dialog, from the row context menu.
  A choice from either surface supersedes held choices and cancels pending
  automatic handling for that device, so a delayed HID Allow cannot override Block.
- Column layout and window geometry are remembered between runs.

## If you lock yourself out

You cannot lock yourself out **permanently** with this app — but not because a block wears
off. It never does. USBGuard's default policy is `ImplicitPolicyTarget=block`, so every
device without a matching allow rule is blocked, and that floor is re-established on every
boot whether or not you ever pressed Block.

What this app writes permanently is the **allow list** (`/etc/usbguard/rules.conf`), plus a
permanent `block` if you pick *Block Always*. A bare deny needs no persistent rule — the
floor applies it anyway — but writing one is worth it when you want the decision recorded
against that specific device rather than left implicit. **A blocked device comes back
blocked** either way. Reversing it takes an explicit allow, not a reboot.

That is also why you cannot get stuck: the app has no lever that digs below the default floor,
so it cannot leave the persistent policy worse than a fresh install. Recovery is about getting
another chance to decide — and there are several.

The recovery ladder, cheapest first:

1. **Unplug and replug the device.** It re-enumerates as unknown and the app prompts you
   again, which reopens the decision. (The device is blocked again the moment it lands — the
   fresh prompt is the recovery, not a cleared state.) Covers anything removable: keyboards,
   mice, docks, KVM legs, and Bluetooth (power-cycle the keyboard).
2. **Reboot.** `rules.conf` is re-read from scratch and the device is blocked again — and
   then the locked-screen rule above (*"an HID device plugged in while the screen is locked
   is temporarily allowed when it might be your only keyboard"*) lets you log in with it,
   or the app prompts and you allow it explicitly. The block survives; your way back
   survives with it.
3. **Use the pre-USBGuard window.** `usbguard.service` activates well after the keyboard is
   usable. GRUB, the kernel and the initramfs all have a working keyboard before the daemon
   starts — including the LUKS passphrase prompt, which is precisely the case where a keyboard
   *must* work regardless of USB policy. Interrupt at GRUB (`init=/bin/bash`,
   `systemd.unit=rescue.target`, or your distro's recovery entry) and the daemon never comes
   up at all: rescue and single-user do not pull in `multi-user.target`, so `usbguard.service`
   stays down and you can edit the policy at leisure.
4. **SSH in from another machine.** `usbguard list-devices` plus an edit to
   `/etc/usbguard/rules.conf` (or `usbguard append-rule`) recovers without a reboot, and is
   the only rung that needs no keyboard at the locked machine at all.
5. **Boot other media.** Mount the root filesystem from a live USB and edit `rules.conf`, or
   `systemctl disable usbguard`. The universal fallback; it does not care what the policy did.

The one persistent change the app can make that is *not* an allow is internal to the
permanent-rule rewrite: it removes the device's existing rule before appending the
replacement. If the append fails **and** the rollback fails as well, a previously permanent
allow is lost. That is logged loudly (`could NOT be restored`), it degrades to the pre-allow
state rather than to a block, and rungs 1–2 above recover it.

> **Note for anyone extending the code.** The *API* can write any target permanently —
> `apply_device_policy(..., target=T, persistence=P)`. The action set exposes `allow` and
> `block` only; `reject` is **refused outright with a `ValueError`** (the ghost-device
> guard), because a persisted `reject` removes the device on sight and leaves no way back
> from the app. The lockout reasoning above already accounts for a permanent block: it sits
> at the same level as the implicit floor, so it cannot dig below a fresh install. Adding
> `reject` to the UI requires the persistent-rules editor to land first.

