# Roadmap


## Post-1.0

- [ ] **Disconnect tier** — `[Disconnect Once]` / `[Disconnect Always]`: rename today's Reject to
      match what the kernel call actually is (`DeviceManagerBase::sysfsRemoveDevice` → `remove=1`).
      **Hard-coupled to the persistent-rules editor below.** A permanent `reject` rule fires on
      every match, so the device is removed on sight and never appears in the device list — there
      is nothing to click to undo it. Shipping `Disconnect Always` without the editor creates
      unrecoverable ghost devices. `Disconnect Once` is safe alone (live-only, no persistent trace)
      but ships with its sibling so the pair stays symmetric.
      Escalate the confirmation when `with_connect_type == "hardwired"`: *"This device cannot be
      reconnected without a reboot."* That sentence is the reason the word changed — it reads as
      nonsense next to "Reject".
- [ ] **Persistent-rules editor** (read + delete). **Promote.** `remove_rule()`
      is implemented on the client and has **no UI caller**, so there is no way to revoke a
      permanent allow, no way to inspect a permanent block, and no way to reach a hand-written
      rule from inside the app. Scope it read + delete: rule id, target, predicate, and **whether
      it currently matches a present device**; searchable by vid:pid / serial / name.
      Read-only + delete deliberately avoids the ordering footgun — `RuleSet::getFirstMatchingRule`
      returns the *first* match in `_rules` order, so any editor that lets users add or reorder
      without exposing position will silently produce shadowed rules that never fire.
- [ ] **Layout choice: 6 buttons vs 3 buttons + checkbox.** Two equivalent expressions of the same
      2×2 (authorization × durability):
      `[Allow Always] [Allow Once] [Block Once] [Block Always] [Disconnect Once] [Disconnect Always]`
      — or — `[Allow] [Block] [Disconnect]` + `[ ] Make this permanent`.
      The checkbox form matches the orthogonal model exactly, keeps every button to one word, and
      can *display* current state ("Currently permanently allowed — unchecking removes the rule"),
      which makes the persistent layer visible at the moment of decision. Ship behind a setting so
      users pick. Note the tray context menu may have to stay button-only (no room for a checkbox).
- [ ] **Configurable rule identity** — let the user choose which predicates a permanent rule
      carries: `hash`, `parent_hash`, `via_port`, `with_interface`, `with_connect_type`
      (`RULE_IDENTITY_ATTRS` is a fixed tuple today). This is a **specificity ↔ portability** knob:
      dropping `via_port` lets a rule follow a device across dock/KVM topology; dropping `serial`
      widens it to a whole model line.
      **Caveat: those same attrs are the dedup key.** Widening a rule widens what `rule_identity()`
      treats as "the one permanent rule for this device", so a broad rule can silently own several
      devices' decisions. Enforce a minimum — a rule naming no device returns `None` from
      `rule_identity()` and is unmanageable by design, which is exactly what protects hand-written
      `all-of { ... }` policy from tray clicks.
- [ ] **Root-hub (`1d6b`) collapse — detect the stale PCI-addressed rules and offer to fix.**
      The kernel's own root hubs carry the Linux Foundation VID `1d6b`, and a permanent rule
      recorded from one is **PCI-addressed twice over**: `serial` *is* the host controller's PCI
      address (`0000:06:00.3`) and `parent-hash` hashes the parent PCI device. Any renumbering —
      kernel update, BIOS, module order, USB4/Thunderbolt state — moves both, the rule stops
      matching, and the controller falls to the implicit floor (`ImplicitPolicyTarget=block`),
      which the device list reports as `Temporary`. Observed on `dg-lp2`: nine root hubs, seven
      `Temporary`; the eight `1d6b` rules in `rules.conf` were recorded at `05:00.x`/`06:00.x`
      while the controllers now sit at `06:00.x`/`07:00.x`, so that whole block matched nothing —
      two devices failed on `parent-hash` alone with `serial` and `hash` both still correct. Only
      the two controllers re-recorded after the shift held.
      The fix is two VID-level rules above the stale ones:

      ```
      allow id 1d6b:0002 with-interface 09:00:00
      allow id 1d6b:0003 with-interface 09:00:00
      ```

      Safe **only** because `1d6b` is the kernel's root-hub VID and no unpluggable peripheral can
      present it. That is why the app must hard-code the VID instead of generalising to "drop the
      serial from a rule" — the same widening against a real vendor VID is the indefensible rule
      this project exists to prevent.
      **Detect, don't wait for the user to notice:** root hubs present as `with_interface 09:00:00`
      with no matching permanent rule, and/or permanent `1d6b` rules matching no present device.
      Offer one action — *collapse to VID-level rules* — that inserts the two lines above the
      stale ones (first-match-wins) and deletes what they replaced; the leftovers are dead weight
      otherwise, and the manual path belongs to the persistent-rules editor above.
      Reuse `rule_matches_device()` / `rule_identity()` / `rule_is_broader_than_device()`, and keep
      the `None` verdict load-bearing: a rule above the match that cannot be read must **suppress**
      the offer, not trigger it.
      Two constraints:
      **Never route this through the per-device `Always` path.** A `1d6b` rule *names* a device, so
      `RULE_IDENTITY_ATTRS` makes it the single permanent rule for **every** root hub — one click
      on one controller would own all nine. That is the `Configurable rule identity` caveat above,
      arriving on real hardware: write it as an explicit admin-level rule with its own identity,
      or refuse per-device `Always` on root hubs and point the click at the collapse action.
      **Root hubs are never HID** (`09:00:00`, hub class), so the collapse touches none of the HID
      lock-first contract — but it must not be able to shadow a HID rule placed above it, which is
      the ordering check the insert needs anyway (`Policy::appendRule` rejects `parent_id = 0`, so
      landing a rule at position #1 is its own special case).
- [ ] **TUI front end over the same core (proof, not a product).** A
      [textual](https://textual.textualize.io/) app sharing `decision.py`, `gate.py`, `device.py`
      and `dbus_client.py` with the tray GUI. **The point is to demonstrate the core/UI split is
      real** — the security contract must be provable from one implementation, not two that drift.
      What is Qt-free today and reusable as-is: `device.py`, `gate.py`, `ui_strings.py`, and the
      pure functions inside `decision.py`. What is not, and is the actual work:
      `DecisionEngine` is a `QObject` that publishes via `pyqtSignal`, `AsyncWorkerThread` is a
      `QThread`, and `ScreensaverMonitor` is a `QObject` — so the threading model has to be
      abstracted (asyncio + a plain callback/signal seam) before a non-Qt host can drive it. Keep the
      tray GUI as the shipped product; the TUI is a second consumer, not a rewrite.
      **Constraints:** the HID lock-first flow (`docs/USAGE.md` → *HID Devices*) must be
      identical in both hosts — same `gate.py` calls, same ordering — and the shared test suite has to
      run against both, or the "proof" only proves the copy. Terminal-only hosts also lose the
      polkit-agent path and any notification surface, so scope it to the device list + action dialog.
- [ ] Broader DE testing beyond the 1.0 targets: LXDE, others, real hardware, and the
      confirmed lock on Cinnamon, MATE and light-locker.
- [ ] Warn when an action would leave no local input device. **Warn, never forbid** — the app
      cannot see BMC/IPMI/serial console/SSH, so any hard prohibition is wrong for a real share
      of deployments (a network-only server with all local input permanently denied is a
      legitimate, arguably stronger posture). Escalate the confirmation on what the app *can*
      see: target is HID; `with_connect_type == "hardwired"` (cannot be unplugged); no other
      allowed HID would remain. Always name the recovery path. `Device.with_connect_type` is
      already parsed and displayed but read by no decision.
      Carried forward in `docs/REVIEW-2026-11-15.md`; the original analysis is findings 2, 3 and
      12 of `REVIEW-2026-09-28.md`, now in git history.

### HID quarantine review follow-ups (Low)

- [ ] **L10: serialize the revoke with its confirmation fetch.** `apply_device_policy` and
      `fetch_devices` are independent scheduled tasks; if the snapshot precedes the block the
      review is stuck in retry with no UI. Chain the fetch after the apply.
- [x] **L11: never allow without a record.** `on_screensaver_locked()` allowed with no
      `_locked_allows` record when `_hid_pending_info` lacked the id (unreachable, but
      exercised by state injection). The write-only `_live_devices` map was removed 2026-12-08.
      **Fixed 2027-01-02** with finding 3: a device without its details is not allowed.
- [x] **L12: gate the device list while the screen is locked.** Its Allow actions stayed live behind a
      lock. The window is normally covered by the locker, but it is the same Allow surface M5 closed
      for dialogs. **Fixed 2027-01-02:** the menu disables Allow while the screen is locked, and a
      menu that is open when it locks closes.
- [x] **Devices deferred to the unlock prompt were lost when USBGuard restarted behind the lock.** They
      were kept by device number only, and the numbers restart with the daemon. The device stayed
      blocked, but the unlock did not prompt for it, or prompted for another blocked device that now
      had the number. **Fixed 2027-01-02:** they are kept by identity, without a number, so a restart
      needs no lookup for them.


### Review follow-ups (Low)

Open findings of `docs/REVIEW-2026-11-15.md`; the details and the suggested fixes are there.

- [ ] **Finding 8, notices:** device names go into tray notification bodies unescaped. Check
      whether each desktop renders markup there, then escape. The prompt itself is fixed.
- [x] **Finding 9:** two overlapping refreshes can leave the device list empty. **Fixed 2027-01-02:**
      a rules answer counts only once the current refresh has its devices.
- [ ] **Finding 12:** the restart after a package update waits for the next event, and fails in
      the first 30 seconds of uptime.
- [ ] **Finding 13:** some failures reach only the log, such as a decision that is made while the
      daemon is away. A refused or failed live change is shown since 2027-01-02.
- [ ] **Finding 14:** a rolled-back permanent rule is restored at the end of the ruleset, where a
      broader rule may shadow it.
- [ ] **Finding 15:** a device that changes its serial on every connect gets a new prompt each
      time, without a cap.
- [ ] **Finding 16:** RPM scriptlets change admin-owned state (`rpm/usbguard_gui.spec.in`): removal
      disables `usbguard-dbus.service`, and a missing `rules.conf` is created with the scriptlet's
      umask.
- [ ] **Finding 17:** texts still offer Reject, which the UI no longer has (`pyproject.toml`,
      `AGENTS.md`, `rpm/usbguard_gui.spec.in`, `docs/DESIGN.md`, and a tray notice in `decision.py`).

### Older problems found by the reviews of 2027-01-02

- [ ] **A device that is plugged in while USBGuard is stopped is never prompted for.** It stays
      blocked until it is plugged in again: after a reconnect the app looks only for devices that it
      already knew (`_on_connection_changed()` in `app.py`).
- [ ] **Calls to USBGuard have no time limit.** A daemon that hangs without leaving the bus holds
      back every later permanent decision, without a notice. A limit has to leave time for the
      password prompt.
- [ ] **A crash between removing and adding a permanent rule loses it** (`_persist_device_rule()`).
      Adding the new rule first would close the gap.
- [ ] `disable_hid_treatment=no` or `off` in the settings file reads as yes and turns the keyboard
      handling off. Only the tray menu writes the file, and it writes `true` or `false`.
- [ ] The package writes the output of `usbguard generate-policy` straight into `rules.conf`. If that
      fails halfway, the partial file stays. Fix it together with finding 16.
- [ ] "Another instance is already running" is also shown when the lock file cannot be written.
- [ ] `USBGUARD_GUI_LOG` and the place where the log goes are not documented.
- [ ] The prompt times and the blocked identities are kept until the app ends, without a cap
      (`_last_prompted_at` and `_denied_identities` in `decision.py`).


## 1.0

- [x] **Release blocker: check that an active screen saver means a password is required**
      (`docs/REVIEW-2026-11-15.md` finding 3). The HID flow allowed a keyboard when the screen saver
      reported active. That was wrong in KDE Plasma's grace period, and by their source the other
      lockers can also be active without a lock.
      **Fixed 2027-01-02:** the app asks for a real lock and allows a keyboard only when the locker
      confirms it. Checked with KDE Plasma's real locker, which ended its grace period. GNOME, LXQt
      and XFCE are in the test item below, Cinnamon, MATE and light-locker under Post-1.0.
- [x] **Decide when a quarantined device may be re-allowed by a replug.** A quarantined HID device
      that reconnects while the screen is unlocked was allowed without a click, and its warning
      closed (`_handle_quarantine_replug()` in `decision.py`). A malicious device can reconnect by
      itself, and it worked even when the warning said the password may have been typed into it.
      `docs/HID-QUARANTINE.md` accepted this as the recovery for a machine with no other input, but
      the code did it with another keyboard and mouse connected too.
      Decided 2027-01-02: re-allow only when `_has_other_live_input()` finds nothing else; otherwise
      the device stays blocked, the warning stays open and the owner clicks Keep.
- [x] **Allow a keyboard plugged in behind the lock even if an inhibitor is held** (finding 6).
      During a package update, for example, it stayed blocked until the unlock it was needed for.
      Decided and **fixed 2027-01-02:** an inhibitor counts only while the screen is unlocked. Behind
      the lock there is nothing left to lock, and the password gate is in place.
- [x] **Recover after one failed `Lock()`** (finding 18). A single error or a lock slower than 5
      seconds turned the automatic HID flow off until the screen locker or the app restarted.
      **Fixed 2027-01-02:** the app asks `GetActive` again every 5 seconds. A keyboard that waited for
      the lock is allowed behind it if it came late, and gets the ordinary prompt if it did not come.
- [x] **Prompt after a `Lock()` that did nothing** (left from finding 18). KDE reports success even
      when its `lock_screen` action is forbidden, so the keyboard stayed blocked without a prompt.
      **Fixed 2027-01-02:** the app asks `GetActive` 5 seconds after such a lock, and prompts if the
      screen is not locked. Checked with KDE Plasma's real locker.
- [x] **Notice a different locker that appears later** (left from finding 18). The locker was chosen
      once at startup. **Fixed 2027-01-02:** when it has been off the bus for 5 seconds, the app looks
      for another one that is already running. While it is on the bus it stays in use.
- [x] **Ask the rules, not a list of hashes, whether a keyboard is permanently allowed**
      (`docs/REVIEW-2026-11-15.md` finding 5). The list ignored the port and the rule order. A
      permanently allowed keyboard moved to another port got no reaction at all, and behind the lock
      it was allowed without a record, so the unlock neither blocked it again nor warned.
      **Fixed 2027-01-02:** the first matching rule decides, and an unreadable rule above it counts as
      "not known". A device that arrives before the first rules answer is still unknown: it starts the
      automatic flow, which the daemon's own allow cancels.
- [x] Polkit policy subpackages: `usbguard_gui-policy-open` (recommended default, all local console sessions) +
      `usbguard_gui-policy-strict` (wheel-only), mutual Conflicts, docs/INSTALL.md trade-off section, both rules kept in `rpm/`
      for non-RPM installs. No-policy mode = admin password per action (fail-closed, documented).
      **Done 2027-01-02.** An upgrade gets the open policy, so nothing changes for existing users.
- [x] Catch-all policy detection: bare `allow`/`reject` rule in the ruleset → persistent tray-tooltip warning +
      one notification per session + "dead" tray icon variant (second SVG in RPM/theme + dev-mode fallback).
      **Done 2027-01-02.** Only the first rule without conditions counts, so an `allow` behind a bare `block`
      is no reason to warn.
- [x] Test on LXQT (and XFCE if that machine is reachable), and the confirmed lock (finding 3) on
      GNOME too: plug in a keyboard while the screen is blank but not locked, and while it waits for
      a delayed lock. The screen must ask for the password before the keyboard works.
      **Done 2027-01-02** in virtual machines with Fedora 45 (GNOME 51, Xfce 4.20, LXQt 2.5);
      `docs/VM-TESTS.md` repeats it. GNOME and Xfce lock first. LXQt has no locker that the app can use,
      so there it only prompts. Found and fixed: GNOME's own rule allowed every device, Xfce started the app
      before its panel was ready, a blank Xfce screen with locking turned off counted as locked, and Enter or
      Space kept a keyboard that was disabled after the unlock. Real hardware was not tested.
- [ ] Release v1.0 (`release.py`).
