## 0.13.1 — 2026-12-08

### Changes since v0.13.0

- 1cedc72 Release 0.13.0
- 923b2c0 fix: close the worthwhile HID quarantine Low findings
- 5ff25e1 fix: close the HID quarantine review findings
- cb8ba02 docs: record the HID quarantine as implemented
- 3cf7d62 feat: quarantine revoked HID allows behind a persistent warning
- 4169391 feat: arm only a possible only-keyboard and exempt only a proven one
- e467308 feat: track live inputs and the lock-time baseline
- d54fe7a fix: keep the last-known ruleset and suppress HID auto-allow on a deny rule
- 1aae11b fix: stop lock-gating manual HID allows
- 90902dc docs: design the HID unlock quarantine and restate the HID contract
- 131c610 docs: remove the superseded HID review
- 236afd7 Release 0.12.1
- c4f6322 docs: dedupe and refresh TODO references
- 7b25c80 docs: slim the README and move the detail into docs/
- 03fc50c fix: revoke HID auto-allows at unlock before review
- 2453f2e docs: review the HID unlock hand-off
- b92c1b1 fix: reject stray quotes when tokenising device rules
- 19a4d9e docs: fold the core-refactor plan into DONE and TODO
- a688189 chore: migrate the repo context graph from graft to trail
- 02462ea docs: extend the review to master at v0.12.0
- 52ecff1 fix: read device rules by token so a name cannot forge the interface list
- f0028b6 docs: replace the old audits and reviews with the 2026-11-15 review
- 1ebe92f Trail code integration.

## 0.13.0 — 2026-12-08

### Changes since v0.12.1

- 5404093 fix: close the worthwhile HID quarantine Low findings
- 4fde2c2 fix: close the HID quarantine review findings
- 1868609 docs: record the HID quarantine as implemented
- 3e35ce7 feat: quarantine revoked HID allows behind a persistent warning
- c9ff058 feat: arm only a possible only-keyboard and exempt only a proven one
- dc29bfc feat: track live inputs and the lock-time baseline
- e1ac8f2 fix: keep the last-known ruleset and suppress HID auto-allow on a deny rule
- 1c219e7 fix: stop lock-gating manual HID allows
- 6480f51 docs: design the HID unlock quarantine and restate the HID contract
- f2355c6 docs: remove the superseded HID review

## 0.12.1 — 2026-12-07

### Changes since v0.12.0

- a9bc2f4 docs: dedupe and refresh TODO references
- 4e7256e docs: slim the README and move the detail into docs/
- eae0c7f fix: revoke HID auto-allows at unlock before review
- d37e4e0 docs: review the HID unlock hand-off
- 53e3e34 fix: reject stray quotes when tokenising device rules
- 1374222 docs: fold the core-refactor plan into DONE and TODO
- ff86393 chore: migrate the repo context graph from graft to trail
- 1257af7 docs: extend the review to master at v0.12.0
- 6b3c14e fix: read device rules by token so a name cannot forge the interface list
- 7de7999 docs: replace the old audits and reviews with the 2026-11-15 review

## 0.12.0 — 2026-11-10

### Changes since v0.11.0

- 2131e9a ci: add Python 3.15 to the tox envlist and classifiers
- 4ad6e35 ci: test Fedora 44/45 instead of 43/44
- 60c8743 feat: support Cinnamon, MATE and Xfce screen lockers

## 0.11.0 — 2026-11-10

### Changes since v0.10.0

- 26db1dc fix: fall back to org.gnome.ScreenSaver on GNOME
- 3cc4147 docs: add a textual TUI front end to the 1.0 roadmap

## 0.10.0 — 2026-10-09

### Changes since v0.9.0

- 1a3c41a docs: record the live verification of the failed-Allow rollback
- f52fdbb refactor: give the decision engine a public interface
- aeca9d6 test: keep the forbidden live-authorize phrasings with the tests
- 3c3914e feat: announce a lock outage when HID treatment is turned back on
- 784735a feat: switch a device back off when its Allow fails at bring-up
- ac16df2 fix: answer every device-list request, even on non-D-Bus errors
- 73bfa3a docs: describe the correlated None contract and the bring-up signal
- d0e9b44 fix: report a device bring-up failure on Always and the lock-flow allow
- bf2875f fix: explain a device that will not come up instead of the raw syscall text
- 81bcadf style: fix autopep8 alignment in test_device_dialog
- 50faf98 docs: move completed roadmap items to DONE.md at release
- 27797c8 Git ignore .pi
- 9a3a12d refactor: require settings on the dialog and device list
- 43c869c fix: emit None from list_devices_correlated on failure
- 77530d4 docs: sweep stale shim-era comments and tick the Phase-6 TODO items
- 00bd0c7 docs: cover the engine, gate and narrowed lock rule
- 41f6324 fix: emit None from list_devices_result on transient failure
- 3d218e9 feat: narrow the lock gate to HID allows with special treatment on
- 1ce3b10 refactor: rewire tests onto engine state and drop the property shims
- 1acff6a test: split the decision-engine suite out of test_app
- ad620a2 refactor: refresh the Phase-3 seam comments after the Phase-4 moves
- 0eeec30 refactor: move user decisions and lock-availability tracking into DecisionEngine
- 74f14c7 refactor: move the snapshot safety net and rules cache rebuild into DecisionEngine
- 6cdb913 refactor: move the allowed-device cache seeding into DecisionEngine
- 62a0e7b refactor: move the INSERT decision flow into DecisionEngine
- 5bc09c7 refactor: move the pending-decision replay into DecisionEngine
- bb991df refactor: move the screensaver lock/unlock flow into DecisionEngine
- 75d2eed refactor: move the unlock-cycle correlation into DecisionEngine
- 94ec5aa refactor: move the decision state into DecisionEngine behind app shims
- 557ce91 refactor: read the cached lock state through gate.py
- 40ad20d refactor: decide action gating in gate.py, not in the views
- 8feb726 refactor: share the action-warning strings and tray titles in ui_strings
- 6bfb301 test: share one fake client, screensaver and settings across the suite
- cb33ea8 test: pin the decision-state feeds and the queued-drain contract
- 747afae test: pin the anti-lockout branch to fire alone before the cache skip

## 0.9.0 — 2026-10-02

### Changes since v0.8.0

- baac0f3 fix: re-prompt on a blocked return after Allow
- efea1b6 fix: invalidate stale device snapshots in pending unlock cycles
- 6f03697 fix: serialize durable policy-changing transactions
- c15f649 fix: replace all device-owned duplicate permanent rules
- 91701e0 fix: coordinate device-list and popup decisions with pending actions
- 0bc52d5 fix: invalidate stale lock state across locker restarts
- b9cb89f fix: preserve HID replay safety and topology-specific device decisions
- 9bc3433 fix: make the Always/Once action set survive flaps, absence and the HID lock
- e50f2b6 docs(readme): credit the v0.8.0 release agent
- 567ef8c docs(todo): PR #8 merged as 2e5eea4, shipped in v0.8.0

## 0.8.0 — 2026-09-13

### Changes since v0.7.4

- 0cb3466 docs: add PR #8 permanent-rules review handoff notes
- 485ed90 docs: record PR #8 as a 1.0 gate and close the stale review markers
- 2e5eea4 fix: validate a device-reported rule before persisting it
- f6cec9e fix: say so when a permanent decision only applied temporarily
- 88eaba5 fix: place the permanent rule where an earlier rule cannot shadow it
- 2b51446 fix: update the existing permanent rule instead of appending another
- d219e1a fix: keep permanent allow rules across KVM and dock topology changes
- 7b0154a ci: make autopep8 fail the lint gate, not just print a diff
- b4d3e7c ci: make tox run lint and typecheck, not just pytest
- 2893815 .gitignore, .ignore, .mcp.json, AGENTS.md
- 0e90ed2 docs(ci): explain why the altver install loop fails for the default Python
- 0237314 chore: gitignore .env
- 3a8676c docs: close AUDIT follow-ups #2 and #3, document the correlated fetch
- 955632b fix: correlate unlock-cycle fetches so foreign and out-of-order results cannot drop prompts
- 85840a2 test: reproduce the two open unlock-queue races as strict xfail
- 2ea9af6 docs(todo): record the dialog 'Close' button naming follow-up
- cc14749 docs: sync DESIGN/README with the worker-lifecycle change and the real module list
- eb3d278 chore: cover the module entry point, align tox with the classifiers, scope coverage
- 2367c99 fix: bound the HID lock delay and the screensaver unlock queue
- dc4ea90 fix: recycle replaced D-Bus workers without blocking the Qt UI thread
- f640f98 docs(readme): surface the polkit grant scope before install
- aecdb6d docs(readme): fix the misleading HID and dialog descriptions
- b630468 docs: correct DESIGN.md ruff rules, test count and settings module surface
- ae64007 docs(agents): state that the graft graph is local-only and must be built
- 32a64c9 docs: land the AUDIT rename (AUDIT.md -> AUDIT-2026-06-15.md)
- afe8d57 chore: introduce graft repo context graph tooling
- 028ea49 docs: correct and sharpen AGENTS.md
- a4cad6e refactor: inject settings via SettingsProtocol so tests never touch user config
- 42bfdd4 docs: mark COPR webhook verified (v0.7.4, build 10928231)

## 0.7.4 — 2026-09-01

### Changes since v0.7.3

- d97bade docs: versioned TODO roadmap; move DESIGN/AUDIT/REVIEW into docs/
- 2ff14b5 refactor: annotate D-Bus signal attributes as dict[str, str]
- b0b9210 style: dense function signatures and compact imports; codify in AGENTS.md
- 3acb414 docs: update DESIGN.md for dbus_common, NameOwnerChanged watches, and connection-error narrowing
- 0320f25 fix: re-seed screensaver active state when the service re-appears
- 930ec5e fix: empty list result no longer consumes queued unlock-cycle ids
- e97e22a docs: note that USBGuardClient.remove_rule is intentionally kept
- 3789216 chore: remove stale REVIEW.md
- 5b0dfe2 fix: make QLockFile lifetime explicit, unlock it in _quit()
- d2a6104 docs: note that Device.vendor_id/product_id are intentionally kept
- 414a05b refactor: extract shared D-Bus worker-thread helpers into dbus_common.py
- 437399b fix: specify utf-8 encoding when reading bundled introspection XML
- 19353e0 fix: detect screensaver service loss proactively via NameOwnerChanged
- 6a3b81f fix: narrow connection-drop trigger in _do_list_devices too
- 114a735 fix: narrow connection-drop trigger to real transport errors
- b42eb33 fix: overlapping screensaver-unlock cycles no longer drop device prompts
- 5ad7454 test: fix race in screensaver retry test
- 84efcd5 fix: DeviceActionDialog no longer leaks itself via connection_changed
- f3fc284 Credit pi and qwen.
- 8cea7c6 New screenshot.

## 0.7.3 — 2026-08-30

### Changes since v0.7.2

- 6757fb8 fix: About dialog passes QSystemTrayIcon as QWidget parent

## 0.7.2 — 2026-08-30

### Changes since v0.7.1

- 22f891c refactor: rename Reject button to Close and make it the default
- 86b481d ci: install -devel packages for all Python versions

## 0.7.1 — 2026-08-30

### Changes since v0.7.0

- 2e415d1 feat: add About entry to tray context menu
- 73545c9 docs: fix remaining 'lint + tests' reference in pre-commit checklist

## 0.7.0 — 2026-08-30

### Changes since v0.6.0

- 55d9786 ci: test against all available Python versions (3.10–3.15)
- 623a49b Fix test suite problems and minor issues from review
- f3f8f0d refactor(app): rename screensaver slots to what they actually do
- 6a8afd6 fix(screensaver): disable all allow/deny functionality while lock is unavailable
- 652c6fb fix(device_dialog): no default button — Enter can no longer pick an action
- cf1e7ca fix(lifecycle): bound worker-thread wait in stop() with terminate() fallback
- d1c613b feat(dbus_client): detect daemon loss/appearance via NameOwnerChanged
- 74d658a fix(ui): warn instead of silently dropping actions while daemon is disconnected
- cee07d5 fix(device_list): do not remove permanent allow rules on temporary allow
- 945c742 fix(dbus_client): recycle worker thread on reconnect, make backoff real
- 2f7e823 fix(app): only auto-allow pending HID devices while the screen is locked
- 3b4cf54 Bump actions/checkout from 7.0.0 to 7.0.1
- 8106029 Bump actions/checkout from 4.3.1 to 7.0.0

## 0.6.0 — 2026-06-24

### Changes since v0.5.1

- d646db1 Integrate `usbguard generate-policy` in the RPM post script.
- 09b1e35 Add Dependabot configuration (related to issue #3)
- de6e772 ci: verify the build runs on Fedora (issue #2)
- b2caa3c ci: pin actions/checkout to commit SHA instead of version tag

## 0.5.1 — 2026-06-22

### Changes since v0.5.0

- 6e1a7b5 rpm: replace dasbus/PyGObject deps with dbus-fast, drop PyGObject.md

## 0.5.0 — 2026-06-15

### Changes since v0.4.1

- 67dc7d3 docs: rewrite DESIGN.md for current shipped architecture
- 23cd568 chore: fix type annotations, add pyright and isort
- 331bd70 fix: correct showEvent type annotation, remove dead apply_policy_result signal, clarify HID conditional
- 9aae461 app: cancel deferred HID lock when the triggering device is removed

## 0.4.1 — 2026-05-24

### Changes since v0.4.0

- 3649ee9 app: skip HID treatment for whitelisted devices, delay lock for notification

## 0.4.0 — 2026-05-17

### Changes since v0.3.1

- 17773d9 app: eliminate HID 4-second attack window
- 634cff1 settings: add thread-safe singleton initialization
- 8e4e960 screensaver: fix active property always returning False
- f46873f Makefile generalization.
- 19adc21 Add test_upload and upload targets to Makefile
- bd21b7d README: document COPR auto-update with relaunch

## 0.3.1 — 2026-04-11

### Changes since v0.3.0

- dd7565d Try integrating tags with COPR builds.
- 004266e COPR take 3.
- 393d0bf Fix spec file version sed-s.
- 2acf64f Makefile: fix RPM_VER fallback for empty git output
- d884b58 Makefile: fallback RPM_VER from __version__ if git fails
- 05617c2 Fedora COPR Makefile integration take 2.

## 0.3.0 — 2026-04-11

### Changes since v0.2.3

- a047831 Fix ScreenSaver inhibited detection, update dcs.
- 1b51b2a Fast-fail D-Bus scheduler calls when disconnected
- 6e1c049 Update the RPM spec file description.

## 0.2.3 — 2026-04-11

### Changes since v0.2.2

- 72264b5 Fix f-string without placeholders in test_app.py and improve AGENTS.md
- fbd4070 Increase HID lock delay from 3 to 4 seconds
- bfd0eac Add HID disable option, fix config names, UI polish, and bug fixes

## 0.2.2 — 2026-04-11

### Changes since v0.2.1

- d527c45 Add upgrade restart mechanism with SIGUSR1

## 0.2.1 — 2026-04-11

### Changes since v0.2.0

- 5a70f2d Fedora COPR Makefile integration?

## 0.2.0 — 2026-04-11

### Changes since v0.1.0

- 0aa9fd7 Release 0.2.0
- f5ed81f Add option to disable special HID device treatment
- cd2c7d5 Claude Opus fixes.
- 89d6b07 Cleanup.
- 5508d9b fix: Screen lock not triggered on HID device insertion
- f947d8a fix: Treat composite HID devices with the same security path as pure HID
- 3179df3 chore: Replace ruff format with autopep8 for formatting

## 0.2.0 — 2026-04-11

### Changes since v0.1.0

- f5ed81f Add option to disable special HID device treatment
- cd2c7d5 Claude Opus fixes.
- 89d6b07 Cleanup.
- 5508d9b fix: Screen lock not triggered on HID device insertion
- f947d8a fix: Treat composite HID devices with the same security path as pure HID
- 3179df3 chore: Replace ruff format with autopep8 for formatting

## 0.1.0 — 2026-04-10

### Changes since v0.0.13

- e00caa3 feat: Toggle device list visibility on tray icon click
- 91f6cd9 OpenCode is no Anthropic ;-)
- ebaf3ac CI: add libglvnd-egl for libEGL.so.1 required by PyQt6
- 0c2d19c Return some needed deps.
- 4fad4fa Fix tox: add pytest-qt, tox-uv; run all Pythons in CI via Fedora packages
- 567e4da fix: Fix ImportError: libGL.so.1, CI

## 0.0.13 — 2026-04-10

### Changes since v0.0.12

- dff22be Fix clean exit and persist device list window state

## 0.0.12 — 2026-04-10

### Changes since v0.0.11

- bc80337 Enforce single application instance using QLockFile
- 34bedf1 Improve devices dialog: sortable, resizable, and reorderable columns
- 2cfd0f5 Add documentation on how the application works and its architecture
- cda1066 Clean up test_device_list.py: remove unused variables and noqa comments

## 0.0.11 — 2026-04-05

### Changes since v0.0.10

- 0d5f69e Fix device list never populated due to two independent bugs
- 2d15e00 Fix device list refresh by using refresh ID for signal correlation
- 7f02094 Fix device list not updating due to missing pending_devices storage
- b835a3a Add tests for async signal-based API
- 520b74b Fix app.py and device_list.py for async API
- dbf08f2 Add DESIGN.md documenting the PyGObject replacement approaches
- 3f83c62 Replace PyGObject dependency with dbus-fast (QThread+asyncio)
- db4f6db Update GitHub Actions workflow to use Podman

## 0.0.10 — 2026-04-05

### Changes since v0.0.9

- 3a94720 fix: release.py
- 5b72884 Configure ruff to prefer compact formatting: (by Qwen3.6 Plus Free)
- 059df0f Remove empty file.
- 7af2f9c Fix medium-priority issues: (by Qwen3.6 Plus Free)
- 025d8a1 Fix high-priority issues: (by Qwen3.6 Plus Free)
- 2d8f605 Fix critical bugs: by Qwen3.6 Plus Free - release.py build_impl crash - HID stale device reference - dialog
  WA_DeleteOnClose access
- ef68b4c Fix TODO.md: add trailing newline
- 3d586a3 Add TODO.md with circuit breaker pattern suggestion for future improvements
- 805d07d Improve error handling: Add logging, exponential backoff, and enhanced error context
- f4e668d Fix bug in device.py, add type hints, add __all__ exports, add pyqt6-stubs
- 4cd31a5 expand dbus_client tests to 100% coverage (by big-pickle/OpenCode)
- 3ce112f refactor release.py for testability, add comprehensive tests (by big-pickle/OpenCode)
- 81a1213 make CLAUDE.md a redirect to AGENTS.md

## 0.0.9 — 2026-04-05

### Changes since v0.0.8

- f604cac dynamic versioning from __init__.py (by big-pickle/OpenCode)

## 0.0.8 — 2026-04-05

### Changes since v0.0.7

- 6ac501c release.py: remove automatic dev version bump after release (by big-pickle/OpenCode)
- ad32718 release.py: fix version mismatch after release, format fixes, add AGENTS.md
- 797fb54 README: add credits section
- 69be8be Start 0.0.8-dev

## 0.0.7 — 2026-04-04

### Changes since v0.0.6

- 1e4fc6d rpm: install XDG autostart entry for session auto-start
- e983a43 Start 0.0.7-dev

## 0.0.6 — 2026-04-04

### Changes since v0.0.5

- 0be0a9c app: use usbguard_gui theme icon with fallback to source-tree SVG
- e41aa82 device_list: remove permanent rule when demoting to temporary allow
- 85808c5 device_list: refresh immediately after context-menu action
- b347e57 device_list: blue background for temporarily allowed devices
- ebd9daa app: fix spurious device dialogs for allowed/non-insert events
- dbb035c app: add detailed debug logging for device presence events
- e638935 Makefile: use python -m usbguard_gui in run target
- df30bd7 app: fix spurious device dialogs for allowed/non-insert events
- 713e99b Start 0.0.6-dev

## 0.0.5 — 2026-04-04

### Changes since v0.0.4

- 96bdf78 app: use usbguard_gui theme icon with fallback
- 8c2b9d7 Start 0.0.5-dev

## 0.0.4 — 2026-04-04

### Changes since v0.0.3

- 28396f0 Add whl_local/.gitignore
- 49fbc4d rpm: fix %preun, drop %postun and unused systemd macros
- 7b50b6f rpm: force-enable usbguard-dbus.service on install
- f40e501 Start 0.0.4-dev

## 0.0.3 — 2026-04-04

### Changes since v0.0.2

- 49c55d1 device_list: use dark row colors with white text
- ff03739 rpm: require usbguard-dbus, enable its service on install
- 552a629 Fix duplicate signals, auth errors, add polkit rule
- 58e907d Start 0.0.3-dev

## 0.0.2 — 2026-04-04

### Changes since v0.0.1

- b2408ca Add RPM packaging
- 430cd16 Start 0.0.2-dev

## 0.0.1 — 2026-04-04

### Changes since beginning

- a071a82 Rename to usbguard_gui, python things...
- 76f5233 Add release.py.
- 83838a4 Add Makefile
- adc75c8 Initial implementation of usbguard_gui
