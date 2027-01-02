"""USBGuard D-Bus client using dbus-fast with QThread asyncio integration."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from dbus_fast import BusType, DBusError, MessageFlag
from dbus_fast.aio import MessageBus
from PyQt6.QtCore import QObject, pyqtSignal

from usbguard_gui.dbus_common import DBUS_BUS_NAME, DBUS_BUS_PATH, DBUS_IFACE, THREAD_STOP_TIMEOUT_MS, \
    AsyncWorkerThread, get_introspection, recycle_worker_thread, stop_worker_thread
from usbguard_gui.device import Device, DeviceTarget, Persistence, rule_identity, rule_is_broader_than_device, \
    rule_matches_device, rule_persistence_problem
from usbguard_gui.ui_strings import DEVICE_BRING_UP_ROLLED_BACK, DEVICE_BRING_UP_RULE_NOT_SAVED, \
    DEVICE_BRING_UP_RULE_SAVED, DEVICE_BRING_UP_WARNING

log = logging.getLogger(__name__)

# Kept as a module-level alias: existing tests import this name directly.
_THREAD_STOP_TIMEOUT_MS = THREAD_STOP_TIMEOUT_MS

USBGUARD_BUS_NAME = "org.usbguard1"
USBGUARD_DEVICES_PATH = "/org/usbguard1/Devices"
USBGUARD_POLICY_PATH = "/org/usbguard1/Policy"
USBGUARD_DEVICES_IFACE = "org.usbguard.Devices1"
USBGUARD_POLICY_IFACE = "org.usbguard.Policy1"

# Policy1.appendRule() takes the id of the rule to insert after; UINT32_MAX-2
# means "append at the end".  Verified against usbguard 1.1.4: the rule landed
# after the last existing one and came back with a fresh id.
_APPEND_RULE_AT_END = (1 << 32) - 3

# USBGuard lets polkit ask for a password only when the message carries this flag;
# without it everybody whom the polkit rules do not let through is refused.  Only
# for what follows a click: behind the lock nobody could answer.
_MAY_PROMPT = MessageFlag.ALLOW_INTERACTIVE_AUTHORIZATION

_PERMISSION_ERRORS = frozenset(
    [
        "org.freedesktop.DBus.Error.AccessDenied",
        "org.freedesktop.PolicyKit1.Error.NotAuthorized",
        "org.usbguard.Error.PermissionDenied",
    ]
)


def _is_permission_error(e: DBusError) -> bool:
    error_name = getattr(e, "type", "") or ""
    if error_name in _PERMISSION_ERRORS:
        return True
    msg = str(e)
    return "Not authorized" in msg or "AccessDenied" in msg


# D-Bus error types that indicate the transport/session itself is broken
# (daemon gone, bus torn down) rather than an ordinary per-call failure
# (bad device id, unknown rule id, ...). Only these should flip the
# connection state and trigger a full reconnect.
_CONNECTION_ERRORS = frozenset(
    [
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
        "org.freedesktop.DBus.Error.NoReply",
        "org.freedesktop.DBus.Error.Disconnected",
        "org.freedesktop.DBus.Error.Timeout",
        "org.freedesktop.DBus.Error.IOError",
        "org.freedesktop.DBus.Error.NoServer",
        "org.freedesktop.DBus.Error.NoNetwork",
    ]
)


def _is_connection_error(e: DBusError) -> bool:
    return (getattr(e, "type", "") or "") in _CONNECTION_ERRORS


# The daemon reports a failed sysfs write with its own exception, whose text is
# the C++ syscall expression rather than anything a user can act on:
#
#   SysFSDevice: (rc = write(fd, &value[0], value.size())) != (ssize_t)value.size(): Protocol error
#
# That is the *device* refusing to come up, not USBGuard refusing the decision,
# and the two need different sentences.  On the ALLOW path the write is
# `authorized=1`, and the kernel sets that flag *before* it tries to configure
# the device -- usb_authorize_device() does `authorized = 1; usb_set_configuration();
# return rc;` -- so a failure here leaves the device switched on at the kernel
# level but unconfigured.  `_roll_back_failed_allow` switches it back off; see
# `DEVICE_BRING_UP_ROLLED_BACK` / `DEVICE_BRING_UP_WARNING` for what the user is
# told either way.
_SYSFS_WRITE_ERROR = "SysFSDevice:"

# The sysfs write each target performs, phrased for the user.
_BRING_UP_ACTION: dict[DeviceTarget, str] = {
    DeviceTarget.ALLOW: "switch the device on",
    DeviceTarget.BLOCK: "switch the device off",
    DeviceTarget.REJECT: "remove the device",
}

# errno tail as the daemon reports it -> what it means for the device.
_BRING_UP_ERRNO_MEANING: dict[str, str] = {
    "protocol error": "it did not answer the kernel's configuration request",
    "input/output error": "it stopped responding while being switched",
    "remote i/o error": "it stopped responding while being switched",
    "device or resource busy": "it is being held busy",
    "no such device": "it left the bus mid-change",
    "connection timed out": "it never answered",
}


def device_bring_up_failure(e: BaseException, target: DeviceTarget) -> str | None:
    """Explain a daemon error that is the device itself failing to come up.

    Returns a sentence naming what the kernel could not do, or ``None`` when the
    error is not a sysfs bring-up failure -- a polkit denial, a broken transport
    and a bad device id each keep their own reporting path.
    """
    action = _BRING_UP_ACTION.get(target)
    if action is None:
        return None
    text = str(e)
    if _SYSFS_WRITE_ERROR not in text:
        return None
    # The daemon puts the errno description last, after the final colon.
    errno_text = text.rsplit(":", 1)[-1].strip()
    meaning = _BRING_UP_ERRNO_MEANING.get(errno_text.lower())
    detail = f" ({errno_text})" if errno_text else ""
    if meaning is None:
        return f"The kernel could not {action}{detail}."
    return f"The kernel could not {action}: {meaning}{detail}."


class _DeviceBringUpError(DBusError):
    """A live apply that the device itself failed, explained for the user.

    Still a DBusError, so every existing handler (and `_is_connection_error`,
    which reads `type`) sees it exactly as it saw the daemon's own error.
    `summary` is the one-sentence `device_bring_up_failure()` text for the log;
    `explanation` is what the user is told, grown by each caller that knows
    more (what happened to the permanent rule).
    """

    def __init__(self, cause: DBusError, summary: str, explanation: str) -> None:
        super().__init__(cause.type, cause.text, cause.reply)
        self.summary = summary
        self.explanation = explanation


# Pre-load introspection XML at import time so the async event loop never
# blocks on file I/O.
def _retarget_device_rule(rule: str, target: DeviceTarget) -> str:
    """Return `rule` with only its target verb replaced.

    Every attribute is preserved verbatim — crucially parent-hash and via-port,
    which identify *which* instance of an identical device this is.  A KVM or
    dock presents the same hardware under different topologies, and those must
    coexist as separate permanent rules rather than be collapsed into one rule
    broad enough to match them all.
    """
    parts = rule.strip().split(None, 1)
    return target.name.lower() + (f" {parts[1]}" if len(parts) == 2 else "")


def _normalize_rule(rule: str) -> str:
    """Collapse whitespace so two spellings of one rule compare equal."""
    return " ".join(rule.split())


class _PartialClear(Exception):
    """A `Once` clear that stopped partway, carrying what it had already removed.

    Older policies can hold more than one permanent rule for a device,
    so the clear is a loop, and a loop can fail after it has
    already changed rules.conf.  What it managed is the difference between "your
    decision did not take effect" and "your decision did not take effect *and*
    the stored policy is no longer what it was", which is the user's cue to go
    look at the file.
    """

    def __init__(self, cause: DBusError, removed: list[tuple[int, str]]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        # (rule_id, rule_text) for each rule already deleted.  The id is what the
        # log needs; the text is what the user can actually find in rules.conf.
        self.removed = removed


_DEVICES_INTROSPECTION = get_introspection("org.usbguard.Devices1.xml")
_POLICY_INTROSPECTION = get_introspection("org.usbguard.Policy1.xml")
_DBUS_INTROSPECTION = get_introspection("org.freedesktop.DBus.xml")


class _DBusThread(AsyncWorkerThread):
    finished = pyqtSignal()
    connection_changed = pyqtSignal(bool)
    device_presence_changed = pyqtSignal(int, int, int, str, dict)
    device_policy_changed = pyqtSignal(int, int, int, str, int, dict)
    # None = the query failed transiently (DBusError or daemon away); a real
    # list, including an empty one, is the daemon's answer.
    list_devices_result = pyqtSignal(object)
    list_devices_correlated = pyqtSignal(int, object)  # devices is None on a transient failure
    list_rules_result = pyqtSignal(object)  # list[(rule_id, rule)] on success, None on failure
    remove_rule_result = pyqtSignal(bool)
    error_occurred = pyqtSignal(str)
    # Emitted when the device was authorized live but the durable rule did
    # not land.  Distinct from error_occurred on purpose: the caller needs to
    # know the decision is *temporary*, not merely that something failed.
    permanent_write_failed = pyqtSignal(int, str, str)
    # The `Once` counterpart: the standing rule could not be removed, so the
    # temporary decision the user asked for never took effect either.  The
    # trailing flag says whether rules.conf was *partly* rewritten first -- a
    # bloated policy can hold several rules for one device, and a failure on the
    # second is not the same story as a failure on the first.
    permanent_clear_failed = pyqtSignal(int, str, str, bool)
    # The clear succeeded, but the live Once action failed. The flag says
    # whether any permanent rules were actually removed before that failure.
    temporary_apply_failed = pyqtSignal(int, str, str, bool)
    # device_id, action, explanation: the device itself failed to come up on a
    # path no other failure signal reports (Always, the lock-flow allow).
    device_bring_up_failed = pyqtSignal(int, str, str)
    # device_id, action, reason, refused: any other failure of a live change that
    # none of the signals above reports.  `refused` means that the daemon did
    # nothing; after other errors the change may still have happened.
    apply_failed = pyqtSignal(int, str, str, bool)
    # The `Once` half that succeeded but did not finish: the device's own rule is
    # gone, yet a broader rule that merely *covers* it is still in force.  Those
    # are deliberately not removed -- `allow id 1d6b:0002` is usually hand-written
    # admin policy and a tray click has no business erasing it -- so the user has
    # to be told the device is still permanently decided.
    permanent_rule_remains = pyqtSignal(int, str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bus: MessageBus | None = None
        self._bus_iface: Any = None     # ProxyInterface — dbus-fast dynamic API
        self._devices_iface: Any = None  # ProxyInterface — dbus-fast dynamic API
        self._policy_iface: Any = None   # ProxyInterface — dbus-fast dynamic API
        # Created unbound; acquired only on this worker's asyncio loop. All
        # durable mutations share the lock, including their live half/rollback.
        self._policy_lock = asyncio.Lock()
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def _set_connected(self, connected: bool) -> None:
        """Update the connection state, emitting connection_changed on change."""
        if connected == self._connected:
            return
        self._connected = connected
        self.connection_changed.emit(connected)

    def run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main())
        except Exception as e:
            log.error("DBus thread error: %s", e)
            self.error_occurred.emit(str(e))
            # Report the failure too, so the app schedules a reconnect —
            # without this the app would sit in "connecting..." forever.
            self.connection_changed.emit(False)
        finally:
            self._loop.close()
            self.finished.emit()

    async def _main(self) -> None:
        try:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except Exception as e:
            log.error("Failed to connect to system D-Bus: %s", e)
            self.connection_changed.emit(False)
            return

        try:
            # Watch the bus for ownership of the USBGuard name so the daemon
            # dying or (re)appearing is detected proactively via
            # NameOwnerChanged, instead of staying 'connected' until the next
            # D-Bus call happens to fail.
            dbus_obj = self._bus.get_proxy_object(
                DBUS_BUS_NAME, DBUS_BUS_PATH, _DBUS_INTROSPECTION  # pyright: ignore[reportArgumentType]
            )
            self._bus_iface = dbus_obj.get_interface(DBUS_IFACE)
            self._bus_iface.on_name_owner_changed(self._on_name_owner_changed)

            devices_obj = self._bus.get_proxy_object(
                USBGUARD_BUS_NAME, USBGUARD_DEVICES_PATH, _DEVICES_INTROSPECTION  # pyright: ignore[reportArgumentType]
            )
            self._devices_iface = devices_obj.get_interface(USBGUARD_DEVICES_IFACE)

            policy_obj = self._bus.get_proxy_object(
                USBGUARD_BUS_NAME, USBGUARD_POLICY_PATH, _POLICY_INTROSPECTION  # pyright: ignore[reportArgumentType]
            )
            self._policy_iface = policy_obj.get_interface(USBGUARD_POLICY_IFACE)

            self._devices_iface.on_device_presence_changed(self._on_device_presence_changed)
            self._devices_iface.on_device_policy_changed(self._on_device_policy_changed)

            # Initial state: the proxies above are valid even while the daemon
            # is absent (they target the well-known name), so report
            # 'connected' only when the name is actually owned.  The initial
            # report is unconditional so the app learns the probe happened.
            # An absent daemon must not kill the thread — the
            # NameOwnerChanged subscription flips the state when it appears.
            try:
                owner = await self._bus_iface.call_get_name_owner(USBGUARD_BUS_NAME)
            except DBusError as e:
                # dbus-daemon answers a never-registered name with
                # NameHasNoOwner rather than the spec's empty string.
                if getattr(e, "type", "") != "org.freedesktop.DBus.Error.NameHasNoOwner":
                    raise
                owner = ""
            self._connected = bool(owner)
            self.connection_changed.emit(self._connected)
            if owner:
                log.info("Connected to USBGuard D-Bus service")
            else:
                log.warning("USBGuard daemon not present on the bus — waiting for it to appear")

        except DBusError as e:
            log.error("Failed to connect to USBGuard: %s", e)
            self._set_connected(False)
            return

        while self._running:
            await asyncio.sleep(0.1)

        if self._bus:
            self._bus.disconnect()

    def _on_name_owner_changed(self, name: str, old_owner: str, new_owner: str) -> None:
        """React to the USBGuard daemon taking or releasing its bus name.

        Owner gain (old_owner empty) is the daemon starting, owner loss
        (new_owner empty) is it dying — both flip the connection state
        immediately.  An ownership handover (daemon restart, both non-empty)
        needs no action: the proxies target the well-known name, so calls
        and signal subscriptions keep working against the new owner.
        """
        if name != USBGUARD_BUS_NAME:
            return
        if bool(new_owner) == self._connected:
            return
        if new_owner:
            log.info("USBGuard daemon appeared on the bus (%s)", new_owner)
        else:
            log.warning("USBGuard daemon left the bus (was %s)", old_owner)
        self._set_connected(bool(new_owner))

    def _on_device_presence_changed(self, device_id: int, event: int, target: int, device_rule: str,
                                    attributes: dict[str, str]) -> None:
        self.device_presence_changed.emit(device_id, event, target, device_rule, attributes)

    def _on_device_policy_changed(self, device_id: int, target_old: int, target_new: int, device_rule: str,
                                  rule_id: int, attributes: dict[str, str]) -> None:
        self.device_policy_changed.emit(device_id, target_old, target_new, device_rule, rule_id, attributes)

    async def _do_list_devices(self, query: str) -> None:
        try:
            raw = await self._devices_iface.call_list_devices(query)
            devices = [Device.from_dbus(int(dev_id), str(rule_str)) for dev_id, rule_str in raw]
            self.list_devices_result.emit(devices)
        except DBusError as e:
            log.error("Failed to list devices (query=%s): %s", query, e)
            if _is_connection_error(e):
                self._set_connected(False)
            self.list_devices_result.emit(None)
        except Exception:
            # Anything else -- a rule Device.from_dbus cannot read, a bus torn
            # down mid-call -- still owes the caller an answer.  Without it the
            # task dies in the event loop and the refresh never completes.
            log.exception("Failed to list devices (query=%s)", query)
            self.list_devices_result.emit(None)

    async def _do_fetch_devices(self, request_id: int, query: str) -> None:
        """List devices for one specific caller and hand the snapshot back tagged
        with that caller's request id, so concurrent fetches can never be
        mistaken for each other (see fetch_devices())."""
        try:
            raw = await self._devices_iface.call_list_devices(query)
            devices = [Device.from_dbus(int(dev_id), str(rule_str)) for dev_id, rule_str in raw]
        except DBusError as e:
            log.error("Failed to fetch devices (request=%d, query=%s): %s", request_id, query, e)
            if _is_connection_error(e):
                self._set_connected(False)
            self.list_devices_correlated.emit(request_id, None)
            return
        except Exception:
            # Same promise as fetch_devices() makes: every request is answered.
            # An unanswered unlock cycle would sit in the queue, never retried,
            # until the cap pushed it out and its prompt with it.
            log.exception("Failed to fetch devices (request=%d, query=%s)", request_id, query)
            self.list_devices_correlated.emit(request_id, None)
            return
        self.list_devices_correlated.emit(request_id, devices)

    async def _apply_live(self, device_id: int, target: DeviceTarget, permanent: bool, flags: MessageFlag) -> int:
        """applyDevicePolicy, with a device that will not come up re-raised as
        `_DeviceBringUpError` carrying what the user needs to be told."""
        try:
            return await self._devices_iface.call_apply_device_policy(device_id, int(target), permanent, flags=flags)
        except DBusError as e:
            summary = device_bring_up_failure(e, target)
            if summary is None:
                raise
            explanation = summary
            if target is DeviceTarget.ALLOW:
                # Only Allow leaves a half-state: the kernel set authorized=1
                # before the step that failed, so the device is switched on yet
                # unconfigured while the daemon still records it as blocked.
                explanation += await self._roll_back_failed_allow(device_id, flags)
            if permanent:
                # The daemon upserts the rule before it touches sysfs, so the
                # durable half landed even though the live half did not.
                explanation += DEVICE_BRING_UP_RULE_SAVED
            raise _DeviceBringUpError(e, summary, explanation) from e

    async def _roll_back_failed_allow(self, device_id: int, flags: MessageFlag) -> str:
        """Switch a device whose Allow failed at bring-up back off; return the
        sentence that tells the user where that leaves them.

        Left alone, the kernel keeps authorized=1 on an unconfigured device, so
        the next Allow short-circuits on the flag and "succeeds" without
        retrying anything.  A live BLOCK writes authorized=0, which clears the
        flag and puts the kernel back in step with the daemon (it never
        recorded the failed Allow), so a later Allow really retries.  Live
        only: a permanent rule the daemon already stored is left alone.
        """
        try:
            await self._devices_iface.call_apply_device_policy(device_id, int(DeviceTarget.BLOCK), False, flags=flags)
        except DBusError as e:
            log.error("Could not switch device %d back off after its failed Allow: %s", device_id, e)
            return DEVICE_BRING_UP_WARNING
        log.info("Switched device %d back off after its failed Allow, so a retry starts clean", device_id)
        return DEVICE_BRING_UP_ROLLED_BACK

    async def _do_apply_policy(self, device_id: int, target: DeviceTarget, persistence: Persistence,
                               device_rule: str | None = None) -> None:
        if persistence is Persistence.UNCHANGED:
            # Lock-screen HID allows must not wait behind durable-write polkit
            # prompts. This path never reads or rewrites permanent rules.
            await self._apply_policy(device_id, target, persistence, device_rule)
            return
        async with self._policy_lock:
            await self._apply_policy(device_id, target, persistence, device_rule)

    async def _apply_policy(self, device_id: int, target: DeviceTarget, persistence: Persistence,
                            device_rule: str | None = None) -> None:
        flags = MessageFlag.NONE if persistence is Persistence.UNCHANGED else _MAY_PROMPT
        reported = False  # whether a notice already told the user about the failure
        try:
            if persistence is Persistence.ALWAYS and target is DeviceTarget.REJECT:
                # Ghost guard.  A permanent `reject` fires remove=1 on every
                # match, so the device is gone on sight: never in the device
                # list, nothing to click, no UI path back until the persistent-
                # rules editor lands.  A durable deny is what `block` is for.
                raise ValueError(
                    f"Refusing to persist a `reject` rule for device {device_id}: it removes the "
                    f"device on sight and leaves no UI path back. Use BLOCK for a durable deny."
                )
            if persistence is Persistence.ALWAYS and device_rule and self._policy_iface is not None:
                # applyDevicePolicy(permanent=True) makes USBGuard *upsert* the
                # rule it generates for this device, keyed on the device hash.
                # Chained identical hubs — what a KVM switch produces — hash
                # alike, so allowing one silently replaces the other's rule and
                # every switch cycle prompts again (observed: rule id 16 removed
                # and re-added with a different parent-hash, back and forth).
                #
                # Authorize the connected instance temporarily instead, then
                # append the exact topology-specific rule permanently.  Once each
                # topology has been seen, all of them stay valid at the same time.
                rule = _retarget_device_rule(device_rule, target)
                problem = rule_persistence_problem(rule)
                if problem is not None:
                    # Defence in depth.  This string started life as a
                    # device's own descriptors, and it is about to become
                    # permanent policy.  Anything that is not one
                    # well-formed rule of known device attributes is not
                    # written; the daemon's own upsert is used instead,
                    # which never takes a device-supplied string, so the
                    # user still gets the permanent decision they asked
                    # for -- just not one assembled from a suspect rule.
                    log.warning("Refusing to persist the device-reported rule for device %d: %s; "
                                "falling back to the daemon's upsert", device_id, problem)
                    await self._apply_live(device_id, target, True, flags)
                    return

                try:
                    await self._apply_live(device_id, target, False, flags)
                except _DeviceBringUpError as e:
                    # The live half failed first, so the durable half never ran.
                    e.explanation += DEVICE_BRING_UP_RULE_NOT_SAVED
                    raise
                try:
                    await self._persist_device_rule(device_id, rule)
                except DBusError as e:
                    # The device is live-allowed (or live-blocked) right now
                    # and the durable half never landed.  Silence here is the
                    # actual defect: the denial is a log line nobody reads,
                    # the user believes they granted permanence, and the
                    # decision quietly expires the next time the device is
                    # unplugged.
                    self.permanent_write_failed.emit(device_id, target.name.lower(), str(e))
                    reported = True
                    raise
            elif persistence is Persistence.ONCE and self._policy_iface is not None:
                # Clear first, then apply live.  If the removal fails we have
                # changed nothing and the user sees the error; applying live
                # first and failing to remove would leave the device running
                # under a permanent rule nobody chose -- the divergence this
                # whole change exists to eliminate.
                try:
                    removed = await self._clear_device_rule(device_id, device_rule)
                except _PartialClear as e:
                    # _PartialClear is deliberately NOT a DBusError, so the arm
                    # below cannot swallow it whichever order the two are
                    # written in -- and the `raise e.cause` that ends this arm
                    # is raised from inside a handler, which that arm never
                    # sees either.  One failure, one report, either way.
                    # The dialog has already closed by now.  Without this the
                    # user reads "Allow Once" as done while the standing rule
                    # is untouched -- the same silence permanent_write_failed
                    # exists for, one layer down.  `removed` is what makes the
                    # message honest: on a bloated policy the clear can delete
                    # one rule and then fail on the next, and telling the user
                    # nothing happened would be the same lie in the other
                    # direction.
                    reason = str(e.cause)
                    if e.removed:
                        listed = "; ".join(f"{text} (rule {rule_id})" for rule_id, text in e.removed)
                        reason = (f"{reason}\nAlready removed from the stored policy: {listed}. "
                                  f"The policy for this device has changed even though the temporary "
                                  f"decision did not take effect.")
                    self.permanent_clear_failed.emit(device_id, target.name.lower(), reason, bool(e.removed))
                    reported = True
                    raise e.cause from e
                except DBusError as e:
                    # The clear opens with listRules, before it has removed
                    # anything, and that read can fail on its own -- polkit gates
                    # listRules and removeRule separately, and a daemon restart
                    # mid-call does the same.  Narrowing this handler to
                    # _PartialClear let every such failure escape unreported:
                    # the click did nothing, and the tray said nothing.  Nothing
                    # was removed, so it is not partial -- but it is still the
                    # user's cue that their decision did not land.
                    log.error("Could not read the permanent ruleset to clear device %d's rule: %s",
                              device_id, e)
                    self.permanent_clear_failed.emit(device_id, target.name.lower(), str(e), False)
                    reported = True
                    raise
                try:
                    await self._apply_live(device_id, target, False, flags)
                except DBusError as e:
                    # A sysfs bring-up failure is the device itself refusing to
                    # come up, not a refusal of the user's decision, and it needs
                    # saying: the raw daemon text is a C++ syscall expression.
                    reason = e.explanation if isinstance(e, _DeviceBringUpError) else str(e)
                    if removed:
                        listed = "; ".join(f"{text} (rule {rule_id})" for rule_id, text in removed)
                        reason = f"{reason}\nAlready removed from the stored policy: {listed}."
                    self.temporary_apply_failed.emit(device_id, target.name.lower(), reason, bool(removed))
                    reported = True
                    # Keep permission/business failures connected; the outer
                    # handler alone owns the transport/reconnect decision.
                    raise
                log.info("Applied %s to device %d (ONCE)", target.name, device_id)
            else:
                # No verbatim rule to write (no device_rule, or no policy iface).
                # ALWAYS still has to reach the daemon's own upsert -- dropping it
                # to False here would silently turn a permanent decision into a
                # temporary one.  UNCHANGED/ONCE are live-only.
                daemon_permanent = persistence is Persistence.ALWAYS
                rule_id = await self._apply_live(device_id, target, daemon_permanent, flags)
                log.info("Applied %s to device %d (%s) → rule %d",
                         target.name, device_id, persistence.name, rule_id)
        except DBusError as e:
            refused = _is_permission_error(e)
            # A failure that only reached the log left the user with a dead
            # device and no word.
            if not reported and isinstance(e, _DeviceBringUpError):
                self.device_bring_up_failed.emit(device_id, target.name.lower(), e.explanation)
            elif not reported:
                self.apply_failed.emit(device_id, target.name.lower(), str(e), refused)
            if refused:
                log.error(
                    "Not authorized to apply policy to device %d (target=%s, persistence=%s) — install polkit rule",
                    device_id,
                    target.name,
                    persistence.name,
                )
            else:
                if isinstance(e, _DeviceBringUpError):
                    log.error("Policy %s on device %d failed at the device itself (persistence=%s): %s "
                              "[daemon: %s]",
                              target.name, device_id, persistence.name, e.summary, e.text)
                else:
                    log.error(
                        "Failed to apply policy to device %d (target=%s, persistence=%s): %s",
                        device_id,
                        target.name,
                        persistence.name,
                        e,
                    )
                if _is_connection_error(e):
                    self._set_connected(False)

    async def _do_persist_only(self, device_id: int, target: DeviceTarget, device_rule: str) -> None:
        """Serialize an absent device's durable decision with other policy changes."""
        async with self._policy_lock:
            await self._persist_only(device_id, target, device_rule)

    async def _persist_only(self, device_id: int, target: DeviceTarget, device_rule: str) -> None:
        """Write the durable half of an `Always` decision with no device present.

        A permanent rule is inert data in rules.conf: ``appendRule`` takes a
        rule string and needs nothing else.  What needs a live device is the
        authorize/deauthorize call -- and there is nothing to authorize while
        the device is away.  So `Allow Always` on a device that has already
        dropped off the bus is not a deferred action at all: the durable part
        lands now, and the rule itself admits the device the next time it
        appears.  Only `Once`, whose whole point is a live state that expires,
        actually has to wait for the device.
        """
        try:
            if target is DeviceTarget.REJECT:
                # Same ghost guard as the live path: a persisted `reject`
                # removes the device on sight and leaves no UI path back.
                raise ValueError(
                    f"Refusing to persist a `reject` rule for device {device_id}: it removes the "
                    f"device on sight and leaves no UI path back. Use BLOCK for a durable deny."
                )
            rule = _retarget_device_rule(device_rule, target)
            problem = rule_persistence_problem(rule)
            if problem is not None:
                # The usual fallback is the daemon's own upsert, and that needs
                # a live device we do not have.  Report it instead of dropping
                # the decision quietly.
                log.warning("Cannot persist the device-reported rule for device %d while it is away: %s",
                            device_id, problem)
                self.permanent_write_failed.emit(device_id, target.name.lower(), problem)
                return
            await self._persist_device_rule(device_id, rule)
            log.info("Stored permanent %s rule for device %d while it is off the bus -- it governs "
                     "the next appearance", target.name.lower(), device_id)
        except DBusError as e:
            self.permanent_write_failed.emit(device_id, target.name.lower(), str(e))
            log.error("Failed to persist the %s rule for device %d while it is away: %s",
                      target.name.lower(), device_id, e)
            if _is_connection_error(e):
                self._set_connected(False)

    async def _list_permanent_rules(self) -> list[tuple[int, str]]:
        """The permanent ruleset, in the order the daemon evaluates it."""
        raw = await self._policy_iface.call_list_rules("")
        return [(int(rule_id), str(rule_str)) for rule_id, rule_str in raw]

    @staticmethod
    def _placement_for(others: list[tuple[int, str]], device: Device) -> tuple[int, str | None]:
        """Where to write the new rule so an earlier rule cannot shadow it.

        Walk the ruleset in evaluation order and stop at the first rule that
        provably matches this device.  The new rule belongs directly above
        it: USBGuard is first-match-wins, so anything above that already
        matches turns the new rule into dead code.

        Returns the ``parent_id`` to append after, plus a note for the log.
        Two limits shape it, both verified against the live daemon:

        * The daemon cannot insert above the *first* rule, so when the
          shadowing rule sits there there is nowhere better to go.  The write
          still happens -- dropping the user's decision silently would be
          worse -- but the note says the rule may be shadowed.
        * Rules this matcher cannot decide are skipped rather than counted as
          matches, so an unreadable rule keeps its rank.  Promoting a tray
          decision above administrator-written policy needs better evidence
          than a parsing gap.
        """
        undecidable: list[int] = []

        for index, (rule_id, text) in enumerate(others):
            verdict = rule_matches_device(text, device)
            if verdict is True:
                if index == 0:
                    return _APPEND_RULE_AT_END, (
                        f"rule {rule_id} already matches this device and nothing sits above it to "
                        "insert past; the daemon cannot place a rule before the first one, so this "
                        "rule may be shadowed -- reorder rules.conf if the decision does not hold")
                return others[index - 1][0], f"inserted above rule {rule_id}, which already matches this device"
            if verdict is None:
                undecidable.append(rule_id)

        if undecidable:
            return _APPEND_RULE_AT_END, (f"{len(undecidable)} existing rule(s) could not be checked for "
                                         f"shadowing (ids {undecidable})")
        return _APPEND_RULE_AT_END, None

    async def _clear_device_rule(self, device_id: int, device_rule: str | None) -> list[tuple[int, str]]:
        """Delete the device's permanent rules and return the removed ids/texts.

        The ``Once`` half of the invariant.  Identity-keyed and verb-agnostic,
        so it removes whatever standing rule the device carries -- ``allow`` or
        ``block`` -- and never touches a rule that names no device.  Hand-written
        class policy such as ``reject with-interface all-of { ... }`` has no
        identity to match on, and removing it is not this app's to decide.
        """
        if not device_rule:
            return []

        identity = rule_identity(device_rule)
        if identity is None:
            return []

        rules = await self._list_permanent_rules()
        own = [(rule_id, text) for rule_id, text in rules if rule_identity(text) == identity]
        removed: list[tuple[int, str]] = []
        for rule_id, text in own:
            try:
                await self._policy_iface.call_remove_rule(rule_id, flags=_MAY_PROMPT)
            except DBusError as e:
                # Report what the loop already did, not just that it stopped.
                # Reporting a mid-loop failure as a total one told the user
                # rules.conf was untouched while a rule was already gone.
                log.error("Clearing device %d's permanent rules stopped at rule %d after removing %s: %s",
                          device_id, rule_id, [i for i, _ in removed] or "none", e)
                raise _PartialClear(e, removed) from e
            removed.append((rule_id, text))
            log.info("Cleared permanent rule %d for device %d -- the decision was temporary", rule_id, device_id)

        # Option A: never remove a broader rule, but never hide one either.  This
        # is the exact case where "Allow Once" leaves the user believing the
        # device is clear while a wildcard allow underneath it still governs.
        probe = Device.from_dbus(device_id, device_rule)
        for _rule_id, text in rules:
            if rule_identity(text) == identity:
                continue  # removed above
            if rule_is_broader_than_device(text, probe):
                verb = text.strip().split(None, 1)[0].lower() if text.strip() else "rule"
                log.info("Rule %r still covers device %d and was not removed", text, device_id)
                self.permanent_rule_remains.emit(device_id, verb, text)
                break
        return removed

    async def _persist_device_rule(self, device_id: int, rule: str) -> None:
        """Keep exactly one permanent rule for this device, where it will apply.

        Two things go wrong when writing a permanent rule, and the daemon
        guards against neither:

        * **Accumulation.** ``appendRule`` has no upsert semantics, so
          appending unconditionally grows ``/etc/usbguard/rules.conf`` on
          every decision -- allow, block and re-allow the same KVM port and
          three rules are left behind for one device, and the audit trail
          stops saying what the user chose.
        * **Shadowing.** Rules are evaluated top-down and the first match
          wins, so a rule appended at the end is dead code whenever a rule
          above it already matches the device.

        So read the ruleset, drop the device's previous rule if it has one,
        and put the new one above the first rule that would shadow it.
        """
        identity = rule_identity(rule)

        try:
            rules = await self._list_permanent_rules()
        except DBusError as e:
            # Unreadable ruleset: fall through to a plain append.  Losing
            # the user's permanent decision is worse than a possible
            # duplicate, and a later decision can heal it.  A broken
            # transport still surfaces -- the append below raises, and
            # _do_apply_policy owns the reconnect decision.
            log.warning("Cannot read permanent rules for device %d, appending without a duplicate "
                        "or shadow check: %s", device_id, e)
            rules = []

        if identity is None:
            # A rule naming no device cannot be deduplicated or reasoned
            # about positionally; just write it.
            own, others = [], rules
        else:
            own = [(rule_id, text) for rule_id, text in rules if rule_identity(text) == identity]
            others = [(rule_id, text) for rule_id, text in rules if rule_identity(text) != identity]

        if len(own) > 1:
            log.info("Replacing %d permanent rules for device %d's identity (ids %s)",
                     len(own), device_id, [rule_id for rule_id, _ in own])
        existing = own[0] if own else None

        if len(own) == 1 and existing is not None and _normalize_rule(existing[1]) == _normalize_rule(rule):
            log.info("Permanent rule %d already covers device %d -- not appending a duplicate",
                     existing[0], device_id)
            return

        parent_id, placement_note = (self._placement_for(others, Device.from_dbus(device_id, rule))
                                     if identity is not None else (_APPEND_RULE_AT_END, None))

        removed: list[tuple[int, str]] = []
        try:
            # Every exact-identity rule is device-owned, just as in Once. A
            # retained duplicate allow could otherwise shadow the new block.
            for previous in own:
                await self._policy_iface.call_remove_rule(previous[0], flags=_MAY_PROMPT)
                removed.append(previous)
            rule_id = await self._policy_iface.call_append_rule(rule, parent_id, False, flags=_MAY_PROMPT)
        except DBusError:
            for previous in removed:
                await self._restore_permanent_rule(device_id, previous)
            raise

        log.info("Stored permanent rule %d for device %d%s", rule_id, device_id,
                 f" -- {placement_note}" if placement_note else "")

    async def _restore_permanent_rule(self, device_id: int, previous: tuple[int, str]) -> None:
        """Put back a permanent rule we removed but could not replace.

        Remove-then-append is not atomic.  If the append fails -- a polkit
        denial, a daemon hiccup -- the policy is left holding *less* than it
        did before the user clicked, while the device runs on a temporary
        state nobody chose to make temporary.  Restore best-effort, and if
        that fails too say so loudly: the operator is looking at a policy
        that changed under them and needs to know it.
        """
        rule_id, text = previous
        try:
            await self._policy_iface.call_append_rule(text, _APPEND_RULE_AT_END, False, flags=_MAY_PROMPT)
            log.warning("Restored permanent rule %d for device %d after the replacement failed",
                        rule_id, device_id)
        except DBusError as e:
            log.error("Permanent rule %d for device %d was removed and could NOT be restored: %s",
                      rule_id, device_id, e)

    async def _do_list_rules(self, label: str) -> None:
        try:
            raw = await self._policy_iface.call_list_rules(label)
            rules = [(int(rule_id), str(rule_str)) for rule_id, rule_str in raw]
            self.list_rules_result.emit(rules)
        except DBusError as e:
            log.error("Failed to list rules (label='%s'): %s", label, e)
            if _is_connection_error(e):
                self._set_connected(False)
            # None, not []: an empty list is a real answer ("no rules") and
            # callers must keep the last-known ruleset on a failed read.
            self.list_rules_result.emit(None)

    async def _do_remove_rule(self, rule_id: int) -> None:
        async with self._policy_lock:
            await self._remove_rule(rule_id)

    async def _remove_rule(self, rule_id: int) -> None:
        try:
            await self._policy_iface.call_remove_rule(rule_id, flags=_MAY_PROMPT)
            log.info("Removed rule %d", rule_id)
            self.remove_rule_result.emit(True)
        except DBusError as e:
            if _is_permission_error(e):
                log.error("Not authorized to remove rule %d", rule_id)
            else:
                log.error("Failed to remove rule %d: %s", rule_id, e)
                if _is_connection_error(e):
                    self._set_connected(False)
            self.remove_rule_result.emit(False)

    def list_devices(self, query: str = "match") -> None:
        if not self._connected:
            self.list_devices_result.emit(None)
            return
        if self._devices_iface and self._loop:
            self._schedule(self._do_list_devices(query))
        else:
            # Connected but not wired up yet: a failed query, not silence.
            self.list_devices_result.emit(None)

    def fetch_devices(self, request_id: int, query: str = "match") -> None:
        """Request a device snapshot tagged with ``request_id``.

        Identical to list_devices() except that the result comes back on
        list_devices_correlated with the same id, so the caller can tell its own
        answer from anybody else's and does not care what order the answers
        arrive in.  Always terminates: a fast-fail or a D-Bus error still emits
        ``(request_id, None)`` rather than leaving the caller waiting.
        """
        if not self._connected:
            self.list_devices_correlated.emit(request_id, None)
            return
        if self._devices_iface and self._loop:
            self._schedule(self._do_fetch_devices(request_id, query))
        else:
            self.list_devices_correlated.emit(request_id, None)

    def apply_device_policy(self, device_id: int, target: DeviceTarget,
                            persistence: Persistence = Persistence.UNCHANGED,
                            device_rule: str | None = None) -> None:
        if not self._connected:
            return
        if self._devices_iface and self._loop:
            self._schedule(self._do_apply_policy(device_id, target, persistence, device_rule))

    def persist_rule(self, device_id: int, target: DeviceTarget, device_rule: str) -> None:
        """Durable half only -- safe with the device off the bus."""
        if not self._connected:
            return
        if self._policy_iface and self._loop:
            self._schedule(self._do_persist_only(device_id, target, device_rule))

    def list_rules(self, label: str = "") -> None:
        if not self._connected:
            self.list_rules_result.emit(None)
            return
        if self._policy_iface and self._loop:
            self._schedule(self._do_list_rules(label))

    def remove_rule(self, rule_id: int) -> None:
        if not self._connected:
            self.remove_rule_result.emit(False)
            return
        if self._policy_iface and self._loop:
            self._schedule(self._do_remove_rule(rule_id))


class USBGuardClient(QObject):
    """D-Bus client for the USBGuard daemon.

    Emits Qt signals when device events occur, so the GUI can react
    without direct D-Bus coupling.
    """

    device_presence_changed = pyqtSignal(int, int, int, str, dict)
    device_policy_changed = pyqtSignal(int, int, int, str, int, dict)
    connection_changed = pyqtSignal(bool)
    # None = the query failed transiently (DBusError or daemon away); a real
    # list, including an empty one, is the daemon's answer.
    list_devices_result = pyqtSignal(object)
    list_devices_correlated = pyqtSignal(int, object)  # devices is None on a transient failure
    list_rules_result = pyqtSignal(object)  # list[(rule_id, rule)] on success, None on failure
    remove_rule_result = pyqtSignal(bool)
    permanent_write_failed = pyqtSignal(int, str, str)
    permanent_clear_failed = pyqtSignal(int, str, str, bool)
    temporary_apply_failed = pyqtSignal(int, str, str, bool)
    # device_id, action, explanation: the device itself failed to come up on a
    # path no other failure signal reports (Always, the lock-flow allow).
    device_bring_up_failed = pyqtSignal(int, str, str)
    apply_failed = pyqtSignal(int, str, str, bool)  # device_id, action, reason, refused
    permanent_rule_remains = pyqtSignal(int, str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: _DBusThread | None = None

    @property
    def connected(self) -> bool:
        return self._thread.is_connected if self._thread else False

    def connect(self) -> bool:
        # Recycle any previous worker: the app calls connect() again on every
        # reconnect attempt, and leaving the old thread running would leak a
        # live QThread (with its D-Bus connection and signal subscriptions)
        # that keeps delivering duplicate events after a daemon restart.
        # The non-blocking recycle variant is used deliberately: this runs on
        # the Qt main thread on every backoff retry, so a wedged worker must
        # cost a short grace period, not the full THREAD_STOP_TIMEOUT_MS.
        old, self._thread = self._thread, None
        if old is not None:
            recycle_worker_thread(old, "D-Bus", log)
        self._thread = _DBusThread(self)
        self._thread.connection_changed.connect(self.connection_changed)
        self._thread.device_presence_changed.connect(self.device_presence_changed)
        self._thread.device_policy_changed.connect(self.device_policy_changed)
        self._thread.list_devices_result.connect(self.list_devices_result)
        self._thread.list_devices_correlated.connect(self.list_devices_correlated)
        self._thread.list_rules_result.connect(self.list_rules_result)
        self._thread.remove_rule_result.connect(self.remove_rule_result)
        self._thread.permanent_write_failed.connect(self.permanent_write_failed)
        self._thread.permanent_clear_failed.connect(self.permanent_clear_failed)
        self._thread.temporary_apply_failed.connect(self.temporary_apply_failed)
        self._thread.device_bring_up_failed.connect(self.device_bring_up_failed)
        self._thread.apply_failed.connect(self.apply_failed)
        self._thread.permanent_rule_remains.connect(self.permanent_rule_remains)
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._thread:
            stop_worker_thread(self._thread, "D-Bus", log)
            self._thread = None

    def list_devices(self, query: str = "match") -> None:
        if self._thread:
            self._thread.list_devices(query)

    def fetch_devices(self, request_id: int, query: str = "match") -> None:
        """Correlated variant of list_devices(); the answer arrives on
        list_devices_correlated(request_id, devices).

        With no worker thread there is nothing to ask, but the caller still gets
        its (request_id, None) so no request can be left permanently outstanding.
        """
        if self._thread:
            self._thread.fetch_devices(request_id, query)
        else:
            self.list_devices_correlated.emit(request_id, None)

    def apply_device_policy(self, device_id: int, target: DeviceTarget,
                            persistence: Persistence = Persistence.UNCHANGED,
                            device_rule: str | None = None) -> None:
        if self._thread:
            self._thread.apply_device_policy(device_id, target, persistence, device_rule)

    def persist_rule(self, device_id: int, target: DeviceTarget, device_rule: str) -> None:
        """Write a permanent rule without touching a live device.

        Used when the user makes an `Always` decision about a device that has
        already dropped off the bus.  The rule lands immediately; the live
        half is unnecessary because the rule itself decides the device on its
        next insertion.
        """
        if self._thread:
            self._thread.persist_rule(device_id, target, device_rule)

    def list_rules(self, label: str = "") -> None:
        if self._thread:
            self._thread.list_rules(label)

    # Not currently called from application code — the GUI deliberately never
    # removes rules (see DeviceListWindow._apply: permanent and temporary
    # rules are indistinguishable from the rule string, so removing one could
    # silently revoke persistent authorization).  Kept for interface
    # completeness: it may get used in the future (e.g. an explicit, user-
    # initiated "Remove rule" action in a rules view), so do not treat it as
    # dead code.
    def remove_rule(self, rule_id: int) -> None:
        if self._thread:
            self._thread.remove_rule(rule_id)
