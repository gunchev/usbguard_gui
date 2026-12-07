# Review 2026-12-07 — usbguard_gui

**Date:** 2026-12-07
**Reviewed:** `core_refactor` at `53e3e34` (`v0.12.0-6-g53e3e34`, based on `master` at `98ff5f8`)
**Reviewer:** SubQ Savant 1.4 Free
**Gate:** `make check` green at review time — **678 passed**, lint and pyright clean.
**Prior review:** `docs/REVIEW-2026-11-15.md`. This one re-examines the HID unlock hand-off it
left open (its finding 2) and carries forward the rest where the code has not changed.

No source code was changed by this review. The reproductions below are scratch scripts driving
the real modules with the suite's fakes; none of them is in the repository, so every fix still
needs its own regression test.

---

## Scope

`decision.py`, `gate.py`, `app.py`, `screensaver.py`, `device.py`, `device_dialog.py` and the
tests that pin the HID lock-first flow. The remaining source files were checked against the
2026-11-15 review rather than re-read line by line: the only source changes since then are the
two rule-tokenizer commits in `device.py` (`6b3c14e`, `53e3e34`), so findings in untouched files
stand as written.

The governing assumptions from 2026-11-15 still apply:

- **A1. A deliberate click is enough.** A manual Allow on a HID device needs no screen lock;
  the lock-first rule governs automatic and held allows only.
- **A2. The planted-device attack is in scope.** An attacker who plugs a keystroke injector
  into an unattended machine and waits for the owner to unlock is someone the app defends
  against. This is what makes the finding below High rather than a note.

---

## Summary

The requested scenario is real and reproduced on `53e3e34`: **a HID device that the app
auto-allows so the owner can unlock is never reconsidered after the unlock.** It stays
authorized until it is unplugged, with no notice, no prompt and no record. The owner's password
proves a person returned; it does not prove which device typed it, and nothing revokes the
device the password was typed on (or the one planted next to it).

| # | Finding | Severity | State |
|---|---|---|---|
| 1 | HID auto-allowed behind the lock survives unlock, untracked | **High** | reproduced |
| 2 | A pending HID is still auto-allowed on lock after an inhibitor appears or treatment is disabled | Medium | reproduced |
| 3 | The locked auto-allow outranks an explicit permanent `block` rule | Medium | by reading |
| 4 | "Screensaver active" is treated as "password required" | **High**, unverified | carried forward |
| 5 | The tray app can abort when a prompt times out under its own warning box | Medium | carried forward |
| 6 | The permanent-allow cache is keyed on the device hash alone | Medium | carried forward |
| 7 | A HID keyboard plugged in while locked is not allowed if an inhibitor is held | Medium | carried forward |
| 8 | Device-supplied strings are rendered as rich text in the prompt | Medium | carried forward |
| 9 | One failed `Lock()` leaves locking marked unavailable for the session | Medium | carried forward |
| 10 | Remaining Low findings from 2026-11-15 (refresh race, failed rules read, rule-id wrap, SIGUSR1 restart, log-only failures, rule restore position, prompt cap, packaging, docs) | Low | carried forward |

Finding 1 is the release blocker this review was asked about. Findings 2 and 3 are in the same
state machine and should be fixed in the same change, not separately.

---

## The reported scenario

> The user leaves, someone inserts a bad USB device, the user returns, types their password,
> and the sneaky device is allowed.

Walk it through the current code:

1. The owner locks the screen (or walks away and the locker engages). `ScreensaverMonitor`
   reports `active=True`.
2. The attacker plugs in a HID device — a keyboard, a composite keyboard+storage stick, or a
   device whose descriptor claims a HID interface.
3. `DecisionEngine.on_device_inserted()` sees `screensaver.active` and takes the "HID inserted
   while locked" branch (`decision.py:495-502`): it calls `apply_device_policy(ALLOW,
   Persistence.UNCHANGED)` immediately. That is deliberate: the newly attached keyboard is how
   the owner is supposed to unlock.
4. The owner returns and unlocks. The locker emits `ActiveChanged(False)`;
   `app.py:168-170` forwards it to `on_screensaver_unlocked()` and `on_screensaver_locked()`.
   The latter returns at once for `active=False`. The former only collects
   `_screensaver_pending_devices` (`decision.py:242-250`) — the set of **non-HID** devices
   deferred during the lock. The auto-allowed HID devices are not in it, and they were already
   removed from `_hid_pending_devices` when they were allowed.
5. Nothing else runs. The allow was `Persistence.UNCHANGED`, so it is a live authorization that
   lasts until the device is unplugged. The injector is now live on the unlocked session.

The same happens on the other two automatic allow paths:

- `on_screensaver_locked()` (`decision.py:252-261`) allows every HID device queued by the
  5-second warning path.
- `on_list_devices_result()` (`decision.py:196-217`) allows queued HID devices from any device
  snapshot taken while the screen is locked (the "safety net").

### Reproduction

Scratch script using `tests/fakes.py`, three separate scenarios, on `53e3e34`:

```
A  keyboard inserted while screen already locked
   allow after insert:  [(1, ALLOW, UNCHANGED)]
   allow after unlock:  [(1, ALLOW, UNCHANGED)]   # nothing added, nothing revoked
   still tracked:       set()                     # no record survives
   dialogs at unlock:   []                        # nothing shown

B  keyboard inserted while unlocked -> queued -> screen locks -> allowed
   allow after lock:    [(1, ALLOW, UNCHANGED)]
   allow after unlock:  [(1, ALLOW, UNCHANGED)]

C  queued keyboard allowed from a list_devices snapshot while locked
   allow from snapshot: [(1, ALLOW, UNCHANGED)]
   allow after unlock:  [(1, ALLOW, UNCHANGED)]
```

No call to `BLOCK` or `REJECT` is made at any point, and `_hid_pending_devices` is empty, so
there is nothing left for the unlock handler to act on.

### Why the existing safeguards miss it

- The unlock summary filters the snapshot with `not d.is_allowed()` (`decision.py:177`). An
  auto-allowed device is allowed by definition, so even if it were in a cycle it would be
  filtered out.
- `_cancel_pending_device()` (`decision.py:219-226`) is called on every `ALLOW` policy change
  (`app.py:349-373`), so the pending sets are deliberately cleared exactly when the device
  becomes allowed. Any future tracking must live outside those sets.
- `_permanent_allow_hashes` is an allow cache; there is no record of what was allowed
  *temporarily*, nor of what was allowed *during this lock*.
- Once the device is `ALLOW`, later insertions short-circuit at `decision.py:463-465`, so the
  engine never looks at it again even on the next lock cycle.

### What the documentation promises

`README.md` → *HID Devices* says the flow prevents an unattended machine from being hijacked and
that "you must enter your password with the newly-attached device to unlock it". The second half
is not enforceable: the app cannot tell which keyboard typed the password. The first half holds
only up to the next unlock. `README.md` → *Screensaver Integration* says devices connected
during absence are listed at unlock, but that list only ever contains non-HID devices.

---

## Finding 1. HID auto-allowed behind the lock survives unlock

**Severity:** High (security boundary defeated, attacker needs physical access only).
**State:** reproduced.

A temporary allow issued while the screen is locked is indistinguishable from a permanent one
after the unlock: it is not tracked, not revoked, not shown, and not reconsidered. For a
composite HID+storage device the whole device is authorized, not just the keyboard interface
(USBGuard authorizes per device), so the storage half is live too.

The maintainer's recorded decision on 2026-11-15 was that a notice at unlock is **not enough**.
The options below therefore start at the weakest one that was not already rejected and end at
removing the auto-allow feature.

---

## Five options

All five need the same first step: **remember which devices were auto-allowed during the lock,
with enough identity to survive re-enumeration.** A bare set of daemon device numbers is not
enough — a number is reused after unplug, and the record must outlive the `ALLOW` policy change
that clears the current pending sets.

Suggested record (in `DecisionEngine`):

```python
@dataclass(frozen=True)
class LockedAllow:
    number: int             # daemon id at allow time
    identity: str           # dialog_identity(device)
    rule: str               # raw rule, for an identity check before revoking
    allowed_at: float       # monotonic, for the review text
```

A permanent allow is never recorded: it is supposed to survive.

---

### Option A. Notice at unlock only

At unlock, list every HID device auto-allowed during the lock in a tray notification. No policy
change.

- **Closes:** nothing. It is an audit trail.
- **Pros:** smallest change; no new UI; no anti-lockout regression.
- **Cons:** an injector that is already live can dismiss the notice, click it, or type over it;
  the owner may be gone again by the time it is read.
- **Status:** already considered and not chosen on 2026-11-15. Keep it only as the fallback if
  every stronger option is rejected.

### Option B. Unlock review while the device stays allowed

Show a Keep / Block dialog per auto-allowed HID device at unlock, but leave the device
authorized while the prompt is open.

- **Closes:** nothing by itself; it asks the owner.
- **Pros:** visible, one dialog, reuses `DeviceActionDialog`; the owner can Keep a legitimate
  keyboard in one click.
- **Cons:** the device is still live while the question is asked. A HID device can present a
  keyboard *and* a mouse, so "mouse-only buttons" is not a defense; it can answer or dismiss its
  own prompt. Any Allow button in that dialog is an attack surface.
- **Verdict:** a UX improvement over A, not a security fix.

### Option C. Revoke first, then review (recommended)

At unlock, **before** showing anything, apply `BLOCK / Persistence.UNCHANGED` to every tracked
device that is still present and still matches its recorded identity. Then show one review
dialog (or per-device dialogs) where the owner can Keep (`ALLOW / ONCE`), Block, or Block Always.
Close / timeout keeps it blocked.

- **Closes:** the post-unlock window, apart from the D-Bus round trip between the unlock event
  and the block call. The attacker device cannot answer the prompt because it is no longer
  authorized when the prompt appears.
- **Pros:** fail-closed; no permanent rule is touched; the owner can recover a legitimate
  keyboard with one click; works for composite devices; the review can be mouse-operable
  because the only mouse left is a trusted one.
- **Cons:** if the revoked device was the owner's *only* keyboard, they need a mouse (or must
  re-lock and replug). Needs a notification when the block itself fails (daemon down), and a
  retry on reconnect. Needs identity checks so a reused device number cannot block an innocent
  device.
- **Implementation notes:**
  - Revoke by recorded number immediately, but only after comparing the raw rule against a
    fresh snapshot when one is available. If the number now belongs to a different device,
    skip it and log.
  - If `apply_device_policy(BLOCK)` cannot be delivered, do **not** open an Allow-capable
    dialog. Notify "device could not be revoked" and keep the record for retry.
  - Register the unlock cycle even when `_screensaver_pending_devices` is empty; today
    `on_screensaver_unlocked()` returns early (`decision.py:245-246`).
  - Keep the record across lock cycles until the device is gone or the owner decides: after
    one lock the device is `ALLOW`, so the next cycle never re-tracks it.
- **Verdict:** the recommended default. This is the 2026-11-15 review's third option, with the
  ordering made explicit: revoke, then ask.

### Option D. Revoke at unlock, no prompt

Same revocation as C, but no dialog: the device stays blocked and a tray notice tells the owner
to open the device list if they want it back.

- **Closes:** the same window as C.
- **Pros:** no prompt that can be mis-clicked; simplest UI; nothing pops over the just-unlocked
  session.
- **Cons:** poor discoverability; a user with no mouse is stuck; the device list is the only
  recovery path. Suitable as a "strict" setting, not as the default for a desktop tray app.
- **Verdict:** good optional strict mode, shipped behind a setting.

### Option E. Do not auto-allow newly attached HID while locked

Remove the anti-lockout auto-allow: while locked, only HID devices that were already authorized
before the lock (or are covered by a permanent allow) may unlock. A newly attached keyboard is
deferred until unlock, like any other device.

- **Closes:** the whole class, with no post-unlock race at all.
- **Pros:** strongest invariant; no tracking, no review UI, no revoke call.
- **Cons:** breaks the feature the lock-first flow exists for: a user whose keyboard died, or a
  KVM/dock that enumerates after the lock, cannot get back in. `README.md` would need to drop
  the anti-lockout promise, and the "locked out" recovery story gets worse.
- **Variant worth considering:** allow exactly one HID device only when no other HID input is
  authorized, and still revoke it at unlock (C). That keeps the emergency path without leaving
  an unattended allow in place.
- **Verdict:** the honest choice only if the maintainer decides the anti-lockout feature is not
  worth the residual risk. Not recommended for 1.0 given A2.

### Comparison

| Option | Closes the attack? | Anti-lockout kept? | New UI | Effort | Verdict |
|---|---|---|---|---|---|
| A notice | No | Yes | Notice | S | ruled out in 2026-11-15 |
| B review, live | No | Yes | Dialog | M | not a fix |
| **C revoke then review** | **Yes, minus one D-Bus round trip** | **Yes** | Dialog | **M-L** | **recommended** |
| D revoke, no prompt | Yes | Yes | Notice | S-M | strict setting |
| E never auto-allow | Yes, completely | **No** | None | S | only with a feature decision |

### Recommendation

Ship **C** as the default. Add **D** as an opt-in "strict" setting if the maintainer wants it.
Do not ship B as the fix. Keep E on the table only as a deliberate decision to retire the
anti-lockout behaviour; if it is chosen, the README and the tray strings must say so plainly.

A useful strengthening of C that is cheap once the tracking exists: if the revocation leaves
**no authorized HID input at all**, re-lock the screen instead of leaving an unusable session,
and let the owner unlock with a device that is now trusted or attach a mouse. That is a policy
decision, listed under *Decision points*.

---

## Other findings

### 2. A pending HID is still auto-allowed on lock after a condition change

**Severity:** Medium. **State:** reproduced.

The insertion path decides once, in `_hid_lock_flow_applies()` (`decision.py:314-326`), that the
flow may run. Five seconds later `on_screensaver_locked()` (`decision.py:252-261`) allows every
pending device without re-checking any of those conditions. Reproduced with the fakes:

```
inhibitor acquired during the 5 s delay:      auto-allow = [(1, ALLOW, UNCHANGED)]
treatment disabled during the 5 s delay:      auto-allow = [(1, ALLOW, UNCHANGED)]
```

Both contradict the README (*When Screen Locking Is Not Possible*: the flow is skipped while an
inhibitor is held or treatment is off). The device is also then covered by finding 1.
The `list_devices_result` safety net (`decision.py:211`) has the same gap: it checks only
`screensaver.active`.

**Fix:** make `on_screensaver_locked()` and the safety net re-ask the same predicate
(`_hid_lock_flow_applies` for a stored `Device`, or an equivalent condition check) before
allowing; drop or re-queue the device when it no longer applies.

### 3. The locked auto-allow outranks an explicit permanent `block` rule

**Severity:** Medium (policy question). **State:** by reading.

The engine knows permanent *allows* (`_permanent_allow_hashes`) but never permanent *blocks*.
A device with an administrator-written `block` rule is still auto-allowed when inserted behind
the lock (`decision.py:495-502`), and stays allowed after unlock (finding 1). USBGuard's rule
survives in `rules.conf` and applies on the next insertion, but the live authorization has been
overridden.

**Decision needed:** should an explicit permanent block outrank the unlock convenience? This
review says yes: a block is an administrator's deliberate deny, and the owner can unlock with
another device. Fixing this needs the ruleset kept in rule order plus `rule_matches_device()` —
the same infrastructure the permanent-allow cache fix needs (my finding 6, prior #5).

### Carried forward from 2026-11-15

The following are unchanged on `53e3e34` and still need the work described in
`docs/REVIEW-2026-11-15.md`:

- **Prior #3, screensaver active ≠ password required** (High, unverified) — KDE's unlock grace
  period and lock-less/blank-only screensavers can report active while a keypress returns to
  the session. This directly widens finding 1: a device plugged in then is allowed at once.
- **Prior #4, dialog timeout under a modal warning** (Medium) — the countdown can destroy the
  dialog while its own `QMessageBox.warning` runs; reproduced as `double free or corruption`.
- **Prior #5, permanent-allow cache keyed on hash only** (Medium) — a known keyboard on another
  port gets no reaction; also the startup race.
- **Prior #6, HID inserted while locked and inhibited is deferred** (Medium) — the anti-lockout
  branch requires `not inhibited`, even though the screen is already locked.
- **Prior #8, rich-text device strings** (Medium) — a device name can add rows to the security
  prompt.
- **Prior #18, one failed `Lock()` disables locking for the session** (Medium).
- **Prior #9–#17** (Low) as listed in the prior review.

---

## Fix plan

Ordered so the security fix lands with tests and does not depend on the larger refactors. Each
milestone is independently shippable.

### Milestone 0 — pin the bug (red tests)

Add to `tests/test_decision_engine.py`:

- `TestUnlockRevokesLockedHidAllows`
  - insert while locked → allow; unlock → block; no review Allow before the block.
  - queue while unlocked → lock → allow; unlock → block.
  - allow from `list_devices_result` while locked; unlock → block.
  - device unplugged before unlock → no block for its number, record dropped.
  - device number reused by a different identity → innocent device is not blocked.
  - permanently allowed HID → not tracked, not blocked.
  - `BLOCK` call fails (client disconnected) → record kept, retry on reconnect, no Allow dialog.
  - non-HID deferred device still gets its prompt (regression guard for
    `on_correlated_devices`).
- `tests/test_app.py`
  - review dialog is shown only after the block was issued;
  - Keep applies `ALLOW / ONCE`, Block applies `BLOCK / ONCE`, Close applies nothing;
  - dialog is not opened when the device is gone.

Run these against the current tree first: every "block at unlock" case must fail, proving the
test drives the bug and not the fix.

### Milestone 1 — tracking state

- In `DecisionEngine`, add `_locked_allows: dict[str, LockedAllow]` (identity keyed) and a
  single helper that performs an automatic allow and records it. Route **all three** allow
  sites through it (`decision.py:216-217`, `260-261`, `501`) so a future fourth site cannot
  silently skip the bookkeeping.
- Keep the record out of `_hid_pending_devices`: `_cancel_pending_device()` clears those on
  the `ALLOW` policy change. Remove a record on `REMOVE` (identity compared) and on a
  permanent `ALLOW` policy change.
- Exclude devices that match a permanent allow (once the ordered ruleset exists) and, if
  finding 3 is accepted, permanent blocks.
- Store identity, not just the number. `dialog_identity(device)` already survives
  re-enumeration on the same port.

### Milestone 2 — revoke at unlock

- Change `on_screensaver_unlocked(active)` to handle the tracked set even when
  `_screensaver_pending_devices` is empty. Register one correlated cycle carrying both the
  deferred ids to prompt and the locked allows to revoke.
- Issue `BLOCK / UNCHANGED` immediately for each tracked device, then resolve the snapshot:
  - present and identity matches → confirmed revoked, offer review;
  - gone → drop;
  - different identity → skip, log, do not touch.
- On delivery failure, keep the record and retry from `retry_pending_unlock_cycles()`; never
  offer Allow while the device may still be live.
- Do not let the `ALLOW` → `BLOCK` policy change re-enter the HID flow and re-allow the device:
  the record is the authority until the owner decides.

### Milestone 3 — review UI

- One combined dialog (preferred) or a single `DeviceActionDialog` per revoked device:
  Keep = `ALLOW / ONCE`, Block = `BLOCK / ONCE`, Block Always = `BLOCK / ALWAYS`,
  Close/timeout = no change (stays blocked).
- Default button is Close, and Keep must not be reachable with Enter/Space alone; after a
  successful revoke, trusted mouse input is a reasonable confirmation channel.
- Wire a new engine signal in `app.py` next to `show_dialog`, and keep the dialog out of the
  way when the screen re-locks.
- If the maintainer chooses Option D, replace this with a tray notice and no dialog.

### Milestone 4 — documentation

- `README.md` → *HID Devices*: the temporary allow lasts only while the screen is locked; it is
  revoked at unlock and reviewed. Drop the claim that the password is necessarily typed on the
  new device.
- `README.md` → *Screensaver Integration*: the unlock list covers both deferred devices and
  revoked HID auto-allows.
- `AGENTS.md` invariant and `device_dialog.py::_allow_enabled` docstring: restate as *no
  automatic and no held allow of a HID device outside the lock* (prior #7).
- `docs/DESIGN.md`: the new signal and state owner.
- `TODO.md` / `DONE.md` at release time.

### Milestone 5 — validation

- `make check` after every milestone (lint, pyright, full suite).
- Manual matrix before 1.0: KDE Plasma, GNOME, XFCE, LXQt, with a laptop keyboard and an
  external keyboard; lock, attach HID, unlock, confirm revoke + review; unplug during the
  review; daemon stopped during the revoke.
- Verify the locker's `GetActive` semantics on each desktop (prior #3) because it
  decides whether a device is auto-allowed at all.
- `trail build` after the structural change, and `trail check` before committing.

### Suggested sequencing of the other findings

1. My finding 4 (prior #3) next: it widens finding 1 and is a release blocker.
2. My findings 5 (prior #4) and 8 (prior #8): cheap, user-visible, in the same unlock dialogs.
3. My finding 6 (prior #5) plus finding 3: one ordered-ruleset change serves both.
4. My findings 7 (prior #6) and 9 (prior #18): availability, not confidentiality.
5. The Low items opportunistically, and the KVM field check before 1.0.

---

## Decision points for the maintainer

1. **C, D or E?** Recommendation: C by default, D behind a strict setting, E only if the
   anti-lockout feature is deliberately retired.
2. **Only keyboard was revoked.** Re-lock and wait for a trusted device (fail-safe), keep it
   allowed with a warning (weak), or rely on a mouse (pragmatic)? Recommendation: re-lock only
   when no HID input at all remains, and say why in the notice.
3. **Permanent block vs unlock convenience.** Should an explicit `block` rule outrank the
   locked auto-allow? Recommendation: yes.
4. **Condition changes during the 5-second delay** (finding 2): cancel the pending allow, or
   allow and revoke at unlock? Recommendation: cancel.
5. **Setting or fixed behaviour?** A `strict` setting (Option D) costs one `SettingsProtocol`
   method and one `_FakeSettings` field; fixed behaviour keeps the UI simpler.

---

## What is solid

- The correlated unlock cycles: request ids, failed-fetch retry, stale snapshot rejection and
  bounded state are well tested. The fix can reuse this machinery instead of inventing new
  correlation.
- Fail-closed defaults: Close, Escape and timeout apply nothing; a failed lock leaves devices
  blocked; a held Allow never authorizes a HID device.
- The rule parser now reads tokens, so `has_hid_interface()` can no longer be forged through a
  device name (2026-11-15 finding 1, fixed).
- The durable-write path (remove-then-append, rollback, partial-clear reporting) and the
  honest failure notices.
- The engine/UI split: the new tracking and revocation belong in `DecisionEngine`, with the
  review dialog as one more signal, not in `app.py` state.
