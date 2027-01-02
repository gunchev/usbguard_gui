# Architecture: QThread + asyncio D-Bus Integration

usbguard_gui uses **dbus-fast** (pure-Python asyncio) for all D-Bus communication,
integrated with PyQt6 via dedicated QThreads that each own an asyncio event loop.
This avoids any GLib / PyGObject dependency.

## Why dbus-fast + QThread

dbus-fast is pure-Python asyncio, so a pure-Qt application gets D-Bus without any
GLib / PyGObject dependency, and the asyncio model stays isolated from the Qt event
loop — each D-Bus subsystem runs in its own thread with its own loop.

## Dependencies

```toml
dependencies = [
    "PyQt6>=6.5",
    "dbus-fast>=4.0",
]
```

## Module Overview

| Module             | Class(es)                                   | Role                                       |
|--------------------|---------------------------------------------|--------------------------------------------|
| `dbus_common.py`   | `AsyncWorkerThread`, `stop_worker_thread()`, `recycle_worker_thread()` | Shared QThread + asyncio worker base, introspection loading |
| `dbus_client.py`   | `_DBusThread`, `USBGuardClient`             | USBGuard system-bus D-Bus client           |
| `screensaver.py`   | `_ScreensaverThread`, `ScreensaverMonitor`  | Desktop screen-locker + logind session-bus monitor |
| `device.py`        | `Device`, `DeviceTarget`, `parse_device_rule` | Device model and rule-string parsing    |
| `decision.py`      | `DecisionEngine`                           | Lock-first decision flow: HID pending set, unlock cycles, queued decisions, effect signals |
| `ui_strings.py`    | notice titles, warnings                     | Single home for user-visible strings       |
| `app.py`           | `USBGuardTrayApp`                           | Qt event loop, tray, dialogs, signal wiring |
| `device_dialog.py` | `DeviceActionDialog`                        | Per-device Allow/Block × Always/Once prompt |
| `device_list.py`   | `DeviceListWindow` (+ table models)         | Device list window                         |
| `settings.py`      | `SettingsProtocol`, `Settings`              | Settings seam (Protocol) + QSettings-backed singleton |
| `gate.py`          | `block_reason()`, `lock_gate_open()` | Single action-gate authority: only a disconnected daemon refuses a click; the lock guards the automatic HID flow |

## Architecture

Each subsystem follows the same two-layer pattern.  Both worker threads
subclass `AsyncWorkerThread` (`dbus_common.py`), which owns the event loop,
`_schedule()` and `stop()`.

```
Qt main thread                          Worker QThread
──────────────────────────────          ──────────────────────────────────────
USBGuardClient (QObject)                _DBusThread (AsyncWorkerThread)
 ├─ Public API methods                   ├─ asyncio event loop (run_until_complete)
 ├─ Forwards calls via _schedule()       ├─ dbus-fast MessageBus (system bus)
 └─ Re-emits signals to GUI             ├─ ProxyInterface for Devices + Policy
                                         ├─ Subscribes to D-Bus signals
                                         └─ Watches org.usbguard1 via NameOwnerChanged
ScreensaverMonitor (QObject)
 ├─ Public API methods
 ├─ Forwards calls via _schedule()      _ScreensaverThread (AsyncWorkerThread)
 └─ Re-emits signals to GUI             ├─ asyncio event loop (run_until_complete)
                                         ├─ dbus-fast MessageBus (session bus)
                                         ├─ ProxyInterface for the first answering
                                            locker in the registry (freedesktop,
                                            GNOME, Cinnamon, MATE, Xfce)
                                         ├─ Subscribes to ActiveChanged signal
                                         ├─ Watches the chosen locker's bus name
                                            via NameOwnerChanged
                                         ├─ MessageBus (system bus) for logind
                                         └─ Polls logind ListInhibitors for
                                            idle-block inhibitors
```

The `NameOwnerChanged` watches give proactive service-loss detection: a
daemon or screen-locker crash/restart flips the connection state immediately
instead of on the next call that happens to fail.

### Screen-locker registry

`_SCREENSAVER_SERVICES` is a fixed, ordered tuple of `_ScreensaverService`
entries: bus name, object path, interface, introspection XML, whether
`Lock()` takes the away-message argument, whether the desktop sets logind's
`LockedHint` for a real lock, and the xfconf switch that turns locking off on
Xfce.  It covers the freedesktop service,
GNOME Shell, Cinnamon, older MATE and xfce4-screensaver.  The freedesktop entry
comes first, so desktops that provide it keep using it even when another
desktop's locker happens to be installed.

A candidate is not trusted just because it owns a well-known name.  Each one is
probed with a real `GetActive` call bounded by `_PROBE_TIMEOUT` (2 s): proxy
services such as `gsd-screensaver-proxy` and `csd-screensaver-proxy` own
`org.freedesktop.ScreenSaver` but answer `NotSupported`, so the probe skips
them and reaches the native locker.  The first service that answers keeps its
`ActiveChanged` subscription — failed candidates never get one — and its bus
name is the one watched through `NameOwnerChanged`.  `Lock()` is bounded by
`_CALL_TIMEOUT` (5 s) because dbus-fast has no per-call timeout: a service that
stops answering must not wedge the worker.  After a failed call the worker asks
for `GetActive` again every `_CONNECT_RETRY_INTERVAL` (5 s) until the locker
answers.  Cinnamon is the one known locker
whose `Lock()` takes an argument (the away message), recorded on its registry
entry so the call site never has to know desktop names.

## Thread Communication

Commands flow Qt → worker via `loop.call_soon_threadsafe`:

```python
def _schedule(self, coro: Coroutine[Any, Any, Any]) -> None:
    if self._loop and self._running:
        self._loop.call_soon_threadsafe(asyncio.ensure_future, coro)
```

Results flow worker → Qt as Qt signals, connected in the public facade's
`__init__`.  No shared mutable state crosses the thread boundary.

Shutdown goes through `stop_worker_thread()` (`dbus_common.py`): bounded
`wait(THREAD_STOP_TIMEOUT_MS)` with a `QThread.terminate()` fallback, so a
worker stuck in `MessageBus.connect()` cannot hang `_quit()`.

Replacing a worker (the reconnect path) uses `recycle_worker_thread()`
instead, because `connect()` runs on the Qt main thread on every backoff
retry and must not freeze the tray for the full timeout.  It waits only
`RECYCLE_GRACE_MS` (250 ms) — enough for a healthy worker to leave its
0.1 s keep-alive loop, which is what guarantees the old bus connection and
its signal subscriptions are gone before the replacement starts, so no
device event is ever delivered twice.  A worker still running after the
grace period is wedged inside `MessageBus.connect()`, i.e. holding no live
bus connection and therefore no ability to emit events, so finishing it off
is deferred to a single-shot timer rather than blocked on.  Both facades
recycle — `USBGuardClient.connect()` and `ScreensaverMonitor.connect()` alike: an
un-retired screensaver thread keeps its own `ActiveChanged` subscription and would
deliver every lock/unlock twice.

## Introspection XML

dbus-fast requires interface introspection XML to generate proxy objects.
The XMLs are bundled as package data and pre-loaded at import time (via
`dbus_common.get_introspection()`) so the asyncio event loop never blocks
on file I/O:

```
src/usbguard_gui/introspection/
├── org.usbguard.Devices1.xml
├── org.usbguard.Policy1.xml
├── org.freedesktop.ScreenSaver.xml
├── org.gnome.ScreenSaver.xml      (GNOME Shell)
├── org.cinnamon.ScreenSaver.xml   (Cinnamon; Lock takes the away message)
├── org.mate.ScreenSaver.xml       (older MATE)
├── org.xfce.ScreenSaver.xml       (xfce4-screensaver)
└── org.freedesktop.DBus.xml   (NameOwnerChanged watches)
```

## USBGuardClient Signals

| Signal                    | Parameters                              | Emitted by                   |
|---------------------------|-----------------------------------------|------------------------------|
| `connection_changed`      | `bool`                                  | connect / disconnect / `org.usbguard1` NameOwnerChanged |
| `device_presence_changed` | `int, int, int, str, dict`              | D-Bus DevicePresenceChanged  |
| `device_policy_changed`   | `int, int, int, str, int, dict`         | D-Bus DevicePolicyChanged    |
| `list_devices_result`     | `list[Device] | None`                    | result of `list_devices()`; `None` = transient failure |
| `list_devices_correlated` | `int, list[Device] | None`              | result of `fetch_devices(request_id)`; `None` = transient failure |
| `list_rules_result`       | `list[tuple[int, str]]`                 | result of `list_rules()`     |
| `remove_rule_result`      | `bool`                                  | result of `remove_rule()`    |
| `permanent_write_failed`  | `int, str, str` (device_id, action, reason) | a permanent rule that did **not** reach `rules.conf` |
| `permanent_clear_failed`  | `int, str, str, bool` (device_id, action, reason, partial) | a failed `Once` clear, with whether any rules were removed |
| `temporary_apply_failed`  | `int, str, str, bool` (device_id, action, reason, policy_changed) | a failed live `Once` action after the clear succeeded |
| `device_bring_up_failed`  | `int, str, str` (device_id, action, explanation) | the device itself would not come up on a path `temporary_apply_failed` does not cover (`Always`, the lock-flow allow) |
| `apply_failed`            | `int, str, str, bool` (device_id, action, reason, refused) | any other failed live change (`Always`, the lock-flow allow); `refused`: polkit said no, so nothing happened |
| `permanent_rule_remains`  | `int, str, str` (device_id, action, rule) | a broader rule a `Once` choice deliberately leaves intact |

`list_devices()` and `fetch_devices()` hit the same D-Bus call; they differ in
delivery.  `list_devices()` answers on the shared, untagged `list_devices_result`
— fine for a consumer that always wants "the latest snapshot" (the device-list
window).  `fetch_devices(request_id)` answers on `list_devices_correlated` with
the caller's id, which is what the screensaver-unlock path needs: each deferred
cycle resolves only against the snapshot it asked for, so another consumer's
refresh can never consume it and answers may arrive in any order.  Both always
terminate — a fast-fail or a `DBusError` emits `None` (with the request id on
the correlated path), a failed query rather than an empty-bus answer.  Consumers
keep their previous state instead of blanking, and an unlock cycle answered with
`None` is put back and retried on reconnect; an empty list is the daemon's real
answer and resolves the cycle.

Correlation identifies the request but does not make its snapshot current.
Removal, explicit decisions and Allow policy changes remove that incarnation's
ID from every outstanding unlock cycle; empty cycles are retired. Late replies
for retired cycles are ignored, including `None` failure replies, while other
devices in a partially invalidated cycle still get their prompts.

`apply_device_policy()` has no **success** signal — callers follow up with `list_rules()` to
confirm the new policy state. It does have **failure** signals, and that is deliberate rather
than an omission.

A permanent decision is two steps: make the device live, then append the durable rule. The
second step can be denied or fail on its own, leaving the device in the requested state only
until it is unplugged while the user believes they granted permanence. That gap is invisible
in a log file in a tray app nobody tails, so `_do_apply_policy` emits
`permanent_write_failed(device_id, action, reason)` and
`USBGuardTrayApp._on_permanent_write_failed` turns it into a tray warning. Consumers must
treat a permanent request as unconfirmed until either `list_rules()` shows the rule or this
signal fires.

An `Always` replacement removes every exact device/topology-identity duplicate
before appending one new rule. Removing just the first leaves another old rule
above the replacement, defeating first-match-wins. If a removal or append fails,
all rules already removed are restored best-effort and the write failure is
reported; sibling topologies and broader policy are never owned by this rewrite.

A worker-local `asyncio.Lock` serializes `Always`, `Once`, persist-only and
explicit rule-removal transactions, including live changes and rollback. Internal
rewrite helpers do not reacquire it. Read-only requests remain asynchronous.
Automatic `UNCHANGED` live authorizations do not acquire the policy lock: a
lock-screen keyboard must not wait behind a durable-write polkit prompt, and
those authorizations never mutate the permanent ruleset.

Calls that follow a click carry D-Bus's `ALLOW_INTERACTIVE_AUTHORIZATION` flag.  Without it
USBGuard has polkit refuse at once instead of asking for a password.  `UNCHANGED` calls are the
app's own and do not carry it: behind the lock nobody could answer.  *Keep Once* is the one click
that uses `UNCHANGED`.  It needs no flag, because its warning exists only after polkit let an allow
of the same user through without a password.

`Once` clears device-specific permanent rules before changing the live target. A
failed clear emits `permanent_clear_failed`; its flag distinguishes a total failure
from a partial deletion. If the clear succeeds but the live action fails,
`temporary_apply_failed` reports the live failure and whether the stored policy
changed, including the removed rules in the reason. These outcomes must not be
presented as a successful temporary decision. Permission and ordinary per-call
failures keep the connection alive; only a transport failure triggers reconnection.

Dialogs, cooldowns and held choices are keyed by device ID, serial, hash, parent
hash and port, not the daemon's per-insertion number. A same-topology re-enumeration
updates a retained dialog before any insertion early return. A different topology
needs its own decision even if the device hash is identical. A held choice always
uses the returning instance's raw rule, not a snapshot from the previous insertion.
Held HID Allows with special treatment enabled are handed back to the lock-first
flow or a fresh prompt even when locking is inhibited or unavailable. A fresh
choice also cancels pending automatic handling for that instance, so a delayed
HID allow cannot override an explicit Block.

The device-list window receives the tray's decision handler as a callback. Both
UI surfaces use it to supersede held choices, cancel automatic handling and
dismiss an older popup before dispatching the new choice. Standalone windows
without a handler retain the client-only API used by their isolated tests.

## ScreensaverMonitor Signals

| Signal              | Parameters | Emitted by                                        |
|---------------------|------------|---------------------------------------------------|
| `connection_changed`| `bool`     | screen-locker service reachability (connect / loss / re-appearance via NameOwnerChanged) |
| `active_changed`    | `bool`     | the chosen locker's ActiveChanged D-Bus signal, or its answer to `GetActive`; a lock always follows `connection_changed(True)`, an unlock can come before it |
| `lock_confirmed`    | `bool`     | the answer to `confirm_lock()`: does the unlock need a password |
| `inhibit_changed`   | `bool`     | logind ListInhibitors poll (idle-block mode)      |

While `connection_changed` is `False` (screen locking unavailable), the
automatic HID flow does not run: a HID device gets an ordinary prompt instead
of an allow behind the lock.  A click is never lock-gated, so every action in
the prompt and the device list keeps working.  With special HID treatment
disabled there is no automatic flow either, and availability changes are
log-only.  See `gate.py` for the rule and `docs/USAGE.md` → *HID Devices* for
the user-facing contract.

Screen-locker owner changes invalidate the cached lock state without emitting a
synthetic unlock event. Availability is restored only after `GetActive` succeeds
for the current owner. Owner generations reject replies from departed services,
and newer `ActiveChanged` signals outrank an in-flight query's snapshot.

## DecisionEngine Signals

`DecisionEngine` (`decision.py`) owns the lock-first decision flow and talks
to the GUI only through signals — it never touches QtWidgets:

| Signal            | Parameters                       | Emitted by                                      | Wired to (app side)          |
|-------------------|----------------------------------|--------------------------------------------------|------------------------------|
| `show_dialog`     | `Device`                         | a device needs a fresh prompt                    | `_show_device_dialog`        |
| `quarantine_opened` | `QuarantineEntry`              | a HID allow from the lock was revoked at unlock and needs the warning | `_on_quarantine_opened` |
| `quarantine_updated` | `QuarantineEntry`             | the device of an open warning left, returned or has to be looked up | `_on_quarantine_updated` |
| `quarantine_closed` | `QuarantineKey`                | the warning is resolved                          | `_on_quarantine_closed`      |
| `dialog_retarget` | `Device`                         | a returning instance supersedes an open dialog   | `_retarget_device_dialog`    |
| `devices_relocated` | `list[Device] \| None`        | the daemon came back and numbered its devices anew; `None`: the lookup failed | `_on_devices_relocated` (owns the retry `QTimer`) |
| `notify`          | `str, str, str, int` (title, body, semantic icon, timeout) | lock-availability, handback and revoke-failure notices | `_on_engine_notify` (maps the icon to `QSystemTrayIcon.MessageIcon`) |
| `schedule_lock`   | —                                | a HID device entered the pending set — start the deferred delay (never restarted) | `_schedule_hid_lock` (owns the single-shot `QTimer`) |

The app-side handlers own presentation (tray notices, dialog lifecycle, the
`QTimer`); the engine owns every piece of decision state behind
`tray_app._engine` — there are deliberately no property shims on
`USBGuardTrayApp`.  The app reaches the engine only through its public
methods: the `on_*` slots wired to the client and the screensaver monitor,
the decision entry points (`on_device_inserted`, `on_device_allowed`,
`on_device_removed`, `apply_pending_decision`, `apply_user_decision`,
`cancel_pending_device`, `lock_for_pending_hid`,
`retry_pending_unlock_cycles`, `forget_device_numbers`, `relocate_devices`,
`on_hid_treatment_changed`, `on_apply_failed`) and four accessors (`has_pending_hid`,
`needs_relocation`, `last_prompted`, `mark_prompted`).  The
underscore state is the engine's own.

## Error Handling

`_is_permission_error` inspects `DBusError.type` for polkit authorization
errors and logs them with a specific hint about installing a polkit rule,
rather than treating them as connection failures.

`_is_connection_error` narrows which failures flip the connection state:
only errors that indicate a broken transport/session (`ServiceUnknown`,
`NameHasNoOwner`, `NoReply`, `Disconnected`, `Timeout`, `IOError`,
`NoServer`, `NoNetwork`) mark the daemon as lost and trigger a full
reconnect (worker-thread teardown + rebuild).  Ordinary per-call failures
(e.g. applying a policy to a device that was unplugged a moment earlier) are
logged and swallowed without touching connection state.

## Testability seams

Two dependencies are injected rather than constructed in place, so the suite
never touches the developer's real per-user state:

- **Settings** — `USBGuardTrayApp(..., settings=SettingsProtocol)`. The
  protocol (`settings.py`) is the contract; tests pass an in-memory fake.
  Without the seam, a GUI preference toggled once in the running app
  (`disable_hid_treatment=true` in `~/.config/usbguard_gui/general.conf`)
  would silently change what the suite asserts — it can skip the entire HID
  pending/lock flow. Production passes nothing and gets the `Settings`
  singleton. Adding a setting means extending **both** the protocol and the
  fake.
- **Window-geometry store** — `DeviceListWindow(..., settings=QSettings)`, so
  each test brings a `tmp_path`-backed store instead of overwriting
  `device_list.conf` with offscreen geometry.

## Tooling

| Tool      | Purpose                        | Command                    |
|-----------|--------------------------------|----------------------------|
| isort     | Import sorting                 | `make lint` / `make format`|
| ruff      | Lint (E/F/W/UP/B/SIM/RUF)     | `make lint`                |
| autopep8  | Code formatting                | `make lint` / `make format`|
| pyright   | Static type checking           | `make typecheck`           |
| pytest    | Tests (`tests/`, headless via `QT_QPA_PLATFORM=offscreen`) | `make test`     |

**Import order is owned by isort, not ruff.** Ruff's `I` rules are deliberately
*not* enabled in `[tool.ruff.lint]` (see `pyproject.toml`), so `ruff check
--fix` will not sort imports — `make format` runs isort for that. AGENTS.md
carries the same rule.
