"""Decision engine: the state and rules behind every policy reaction."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from PyQt6.QtCore import QObject, pyqtSignal

from usbguard_gui.dbus_client import USBGuardClient
from usbguard_gui.device import Device, DeviceTarget, Persistence, enum_name, rule_matches_device
from usbguard_gui.gate import lock_gate_open
from usbguard_gui.input_inventory import InputNode, read_input_inventory
from usbguard_gui.screensaver import ScreensaverMonitor
from usbguard_gui.settings import SettingsProtocol
from usbguard_gui.ui_strings import HANDBACK_NOTICE_TITLE, HID_ATTACHED_NOTICE_TITLE, HID_KEEP_FAILED_NOTICE_TITLE, \
    HID_REVOKE_FAILED_NOTICE_TITLE, LOCK_AVAILABLE_NOTICE_TITLE, LOCK_UNAVAILABLE_NOTICE_TITLE

log = logging.getLogger(__name__)

# Semantic notification icons — the engine never names a tray enum; the app
# maps these onto QSystemTrayIcon.MessageIcon when it shows the message.
NOTIFY_INFO = "info"
NOTIFY_WARNING = "warning"

# Cap on queued screensaver-unlock cycles.  Entries are only consumed by a real
# fetch_devices() answer (a failed snapshot, emitted as None, deliberately does
# not consume one, so a transient daemon disconnect cannot drop a prompt), which means
# a daemon that stays down while the user keeps locking/unlocking would otherwise
# grow the queue for the life of the process.  Dropping the oldest cycle loses only
# a prompt; the devices stay blocked.
MAX_PENDING_UNLOCK_CYCLES = 32

# Cap on decisions held for devices that are off the bus.  They normally drain
# within a second or two of the next appearance, but a device the user decided
# about and then threw away would otherwise leave the entry for the life of the
# process.  Dropping the oldest loses a queued decision; nothing is applied
# that nobody asked for.
MAX_PENDING_DECISIONS = 32

# Cap on quarantine warnings.  A dropped warning leaves the device blocked --
# only the prompt is lost -- so a device that re-enumerates with a new identity
# each cycle cannot grow always-on-top windows for the life of the process.
MAX_QUARANTINED = 32

# Seconds an ordinary device prompt waits for an absent owner.
PROMPT_TIMEOUT = 30
# Seconds the "you are at the machine" confirm prompt waits: another live
# input exists, so there is no reason to hold the screen for long.
CONFIRM_PROMPT_TIMEOUT = 16

# USBGuard rule ids that are not real stored rules.  The D-Bus value is
# unsigned, but pyqtSignal(int) is a signed 32-bit int, so they arrive as -1
# and -2; mask before comparing so either representation is recognised.
TEMPORARY_RULE_ID = 0xFFFFFFFF
IMPLICIT_RULE_ID = 0xFFFFFFFE


def is_permanent_rule_id(rule_id: int) -> bool:
    """Whether `rule_id` names a real stored rule rather than a daemon sentinel."""
    unsigned = rule_id & 0xFFFFFFFF
    return unsigned not in (0, TEMPORARY_RULE_ID, IMPLICIT_RULE_ID)


@dataclass(frozen=True)
class _LockedAllow:
    """A temporary HID authorization made while the screen was locked.

    It is kept until the unlock revokes it and the owner has been offered the
    review.  The password that ends the lock proves a person returned, not
    which device typed it, so an allow granted to let them unlock must not
    outlive the unlock unattended.
    """

    #: The daemon's number, or None after the daemon went away, until it reports
    #: the device again: blocking an old number could hit another device.
    number: int | None
    identity: str
    via_port: str
    #: Enumeration failed when this was armed, so it cannot be exempted later.
    unverified: bool = False


@dataclass
class _UnlockReview:
    """What one unlock cycle must resolve for the HID allows it revoked."""

    allows: dict[str, _LockedAllow]
    #: Input inventory taken at unlock, before the revoke calls.
    inventory: list[InputNode] | None
    #: Input inventory taken when the screen locked.
    baseline: list[InputNode] | None


#: Port-agnostic device identity for quarantine: an identical unit replugged on
#: another port still reaches the same warning.
QuarantineKey = tuple[str, str, str]  # (id, serial, hash)


def quarantine_key(device: Device) -> QuarantineKey:
    """The quarantine identity of a device: (id, serial, hash)."""
    return device.id, device.serial, device.hash


@dataclass
class QuarantineEntry:
    """A HID allow revoked at unlock, waiting for the owner's decision."""

    key: QuarantineKey
    number: int
    name: str
    device_id: str
    port: str
    parent_hash: str
    raw_rule: str
    present: bool = True
    #: Whether the running daemon was asked about this device.  False from the
    #: moment the daemon goes away: its numbers restart with it.  `number` names
    #: the device only while it is both located and present.
    located: bool = True
    #: The password may have been typed into this device (baseline shrink or an
    #: unverified cycle), so the warning must say to treat it as compromised.
    compromised: bool = False


def dialog_identity(device: Device) -> str:
    """A device/topology key that survives re-enumeration on the same port.

    Identical hubs can share a hash and even a serial. Include the parent
    and port so one live device cannot inherit another's dialog or queued
    choice. Tuple repr also keeps descriptor delimiters unambiguous.
    """
    return repr((device.id, device.serial, device.hash, device.parent_hash, device.via_port))


class DecisionEngine(QObject):
    """Owns every piece of state a policy decision is made from.

    The effect signals below are the engine's only UI surface — dialogs,
    tray notices and the deferred lock are requests, never actions it
    performs itself.  The HID lock-first contract is specified in
    `docs/USAGE.md`; this class and `gate.py` are where it is enforced.

    The public methods are the app's whole interface to it: the signal slots
    (`on_*`), the decision entry points, and four small accessors for what
    the app's own presentation needs (`has_pending_hid`, `needs_relocation`,
    `last_prompted`, `mark_prompted`).  The underscore state is the engine's
    alone; only the tests reach into it.
    """

    show_dialog = pyqtSignal(object, int)  # Device to prompt for, timeout seconds
    dialog_retarget = pyqtSignal(object)  # Device whose open dialog must follow it
    notify = pyqtSignal(str, str, str, int)  # title, body, icon (NOTIFY_*), timeout
    schedule_lock = pyqtSignal()  # the deferred HID lock may be scheduled
    quarantine_opened = pyqtSignal(object)  # QuarantineEntry needs a persistent warning
    quarantine_updated = pyqtSignal(object)  # QuarantineEntry changed (present/port)
    quarantine_closed = pyqtSignal(object)  # QuarantineKey resolved
    devices_relocated = pyqtSignal(object)  # list[Device] of a daemon that came back, None: ask again

    def __init__(self, client: USBGuardClient, screensaver: ScreensaverMonitor, settings: SettingsProtocol,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._client = client
        self._screensaver = screensaver
        self._settings = settings

        self._last_prompted_at: dict[str, float] = {}
        # Decisions made while the device was off the bus, keyed by identity:
        # a flapping device is worth deciding about in the gap between one
        # incarnation and the next.  They stand until that device shows up
        # again, which is exactly what "block this even though it was only
        # plugged in for a second" means.
        self._pending_decisions: dict[str, tuple[DeviceTarget, Persistence]] = {}
        # Identities of the devices that wait for the unlock prompt, here and in
        # the cycles below.  Not their numbers: those restart with the daemon.
        self._screensaver_pending_devices: set[str] = set()
        self._hid_pending_devices: set[int] = set()
        # Device behind each pending HID id, so an allow issued on lock can be
        # remembered as a specific device (identity, port) rather than a
        # reusable number.
        self._hid_pending_info: dict[int, Device] = {}
        # HID devices temporarily allowed while the screen was locked, keyed by
        # identity.  Unlock revokes them before offering any review.
        self._locked_allows: dict[str, _LockedAllow] = {}
        # Identities the app itself permanently denied this session.  The
        # ruleset snapshot lags a durable write, so without this a device the
        # user just blocked could still take the automatic behind-lock allow.
        self._denied_identities: set[QuarantineKey] = set()
        # Revoked HID allows waiting for the owner, keyed port-agnostically.
        self._quarantined: dict[QuarantineKey, QuarantineEntry] = {}
        # Outstanding screensaver-unlock cycles, keyed by the request id of the
        # fetch_devices() call whose snapshot answers that cycle.  A FIFO list
        # here had to assume that every list_devices_result on the shared signal
        # belonged to an unlock cycle, and that answers arrived in call order.
        # Neither holds: the device-list window issues its own list_devices()
        # calls on that same signal, and D-Bus makes no ordering promise, so a
        # cycle could be matched against somebody else's (or a later cycle's)
        # snapshot and its prompt silently dropped.  Keyed by id, a cycle is
        # resolved only by its own snapshot, arriving in any order.
        self._pending_unlock_cycles: dict[int, set[str]] = {}
        # Review lists carried by the same correlated fetch, keyed by the same
        # request id.
        self._pending_review_cycles: dict[int, _UnlockReview] = {}
        self._next_unlock_cycle_id: int = 0
        # The fetch that finds the devices again after the daemon was away.
        self._relocate_request: int | None = None
        # Identities of HID devices that waited for the lock when the daemon went
        # away.  The automatic allow must not go to their old numbers.
        self._interrupted_hid: set[str] = set()
        # The last-known ruleset in daemon order, or None before the first
        # successful read.  It is security state: a permanent deny rule above
        # a device suppresses the automatic HID flow.
        self._ruleset: list[tuple[int, str]] | None = None
        # Keyboards left to a rule that allows them, by number, until an answer
        # about the rules confirms that the rule still exists.
        self._left_to_a_rule: dict[int, Device] = {}
        # Kernel input inventory captured at the top of the lock, before any
        # behind-the-lock allow.  None means the lock-time enumeration failed.
        self._input_baseline: list[InputNode] | None = None
        # Whether the baseline belongs to a lock that has not ended yet.
        self._baseline_taken: bool = False
        # Whether screen locking is available (ScreenSaver service reachable).
        # While False the automatic HID flows do not run: no allow behind the
        # lock, no deferred lock.  Manual allows are never lock-gated.
        self._lock_available: bool = screensaver.connected
        self._lock_state_confirmed: bool = False
        # Whether the delay before the lock is over for the waiting keyboards.
        self._hid_lock_due: bool = False

    @property
    def has_pending_hid(self) -> bool:
        """Whether any HID device still awaits the deferred lock."""
        return bool(self._hid_pending_devices)

    @property
    def needs_relocation(self) -> bool:
        """Whether a device must be looked for when the daemon is back."""
        return bool(self._interrupted_hid or self._pending_decisions
                    or any(not entry.located for entry in self._quarantined.values())
                    or any(record.number is None for record in self._locked_allows.values()))

    def last_prompted(self, identity: str) -> float | None:
        """The monotonic time this identity was last prompted for, if ever."""
        return self._last_prompted_at.get(identity)

    def mark_prompted(self, identity: str, at: float) -> None:
        """Start the prompt cooldown for this identity."""
        self._last_prompted_at[identity] = at

    def _register_unlock_cycle(self, identities: set[str], review: _UnlockReview | None = None) -> int:
        """Record one deferred-unlock cycle and return the request id its fetch
        must carry.

        `review` carries HID allows that were revoked at unlock and must be
        confirmed blocked before the owner is offered them.  Both lists ride
        the same correlated answer, keyed by the same request id.

        Past MAX_PENDING_UNLOCK_CYCLES the oldest cycle is dropped, so a daemon
        that stays down across many lock/unlock cycles cannot grow the map for
        the life of the process.  A dropped cycle loses only its prompt/review
        — the devices stay blocked by USBGuard's policy.
        """
        cycle_id = self._next_unlock_cycle_id
        self._next_unlock_cycle_id += 1
        self._pending_unlock_cycles[cycle_id] = set(identities)
        if review:
            self._pending_review_cycles[cycle_id] = review
        while len(self._pending_unlock_cycles) > MAX_PENDING_UNLOCK_CYCLES:
            oldest = next(iter(self._pending_unlock_cycles))
            dropped = self._pending_unlock_cycles.pop(oldest)
            self._pending_review_cycles.pop(oldest, None)
            log.warning(
                "Unlock-cycle queue full (%d) — dropping the oldest pending set (%d device(s)); "
                "those devices stay blocked",
                MAX_PENDING_UNLOCK_CYCLES,
                len(dropped),
            )
        return cycle_id

    def retry_pending_unlock_cycles(self) -> None:
        """Re-fetch every cycle still outstanding once the daemon is back.

        A cycle keeps its id across retries, so a late answer to the failed
        attempt resolves it just as well, while an answer for a cycle that has
        already been resolved is ignored.  A revoke that could not be delivered
        at unlock is restarted here too, but only while the session is
        confirmed unlocked: revoking a HID allow behind a lock would take the
        keyboard the owner needs to get back in.
        """
        if (self._locked_allows and not self._pending_review_cycles and self._lock_available
                and not self._screensaver.active and self._client.connected):
            self._register_unlock_fetch()
        if not self._pending_unlock_cycles:
            return
        log.info("Reconnected — retrying %d outstanding unlock cycle(s)", len(self._pending_unlock_cycles))
        for cycle_id in list(self._pending_unlock_cycles):
            self._client.fetch_devices(cycle_id)

    def forget_device_numbers(self) -> None:
        """Stop trusting the device numbers of a daemon that went away.

        USBGuard numbers devices with a counter that restarts with the daemon,
        so a number kept across the gap can name another device.
        """
        self._relocate_request = None
        for allows in (self._locked_allows, *(review.allows for review in self._pending_review_cycles.values())):
            for identity, record in allows.items():
                allows[identity] = replace(record, number=None)
        self._interrupted_hid.update(dialog_identity(device) for number, device in self._hid_pending_info.items()
                                     if number in self._hid_pending_devices)
        self._hid_pending_devices.clear()
        self._hid_pending_info.clear()
        self._left_to_a_rule.clear()
        for entry in self._quarantined.values():
            if entry.located:
                entry.located = False
                self.quarantine_updated.emit(entry)

    def relocate_devices(self) -> None:
        """Ask the daemon that came back for its current device numbers."""
        self._relocate_request = self._next_unlock_cycle_id
        self._next_unlock_cycle_id += 1
        self._client.fetch_devices(self._relocate_request)

    def _relocate(self, devices: list[Device]) -> None:
        """Find every device held here again by what it is, not by its number."""
        self._relocate_quarantined(devices)
        by_identity = {dialog_identity(d): d for d in devices}
        for identity, record in list(self._locked_allows.items()):
            if record.number is not None:
                continue
            device = by_identity.get(identity)
            if device is None:
                # Gone: the temporary allow died with the device.
                del self._locked_allows[identity]
            else:
                self._locked_allows[identity] = replace(record, number=device.number)
        self.devices_relocated.emit(devices)
        # For these the snapshot is the insertion that the daemon will not report:
        # a device that waited for the lock, or that the owner already decided about.
        for identity, device in by_identity.items():
            if identity not in self._interrupted_hid and identity not in self._pending_decisions:
                continue
            if quarantine_key(device) in self._quarantined:
                # Its warning already asks.  It was found, not replugged, so it
                # must not reach the replug recovery.
                self.apply_pending_decision(device)
                continue
            self.on_device_inserted(device, int(DeviceTarget.ALLOW if device.is_allowed() else DeviceTarget.BLOCK))
        self._interrupted_hid.clear()
        # A revoke that had to wait for the numbers can go out now.
        self.retry_pending_unlock_cycles()

    def _relocate_quarantined(self, devices: list[Device]) -> None:
        for key, entry in list(self._quarantined.items()):
            if entry.located:
                continue  # a later event told more than this snapshot can
            # One that is allowed behind the lock is reviewed at unlock, not here.
            matches = [d for d in devices
                       if quarantine_key(d) == key and dialog_identity(d) not in self._locked_allows]
            matches.sort(key=lambda d: d.via_port != entry.port)  # its own port first
            if not matches:
                entry.located = True
                entry.present = False
                self.quarantine_updated.emit(entry)
            elif matches[0].is_allowed():
                log.info("Quarantined HID device %s is allowed by the daemon that came back", key)
                self._resolve_quarantine(key)
            else:
                self._follow_quarantined(entry, matches[0])

    def on_correlated_devices(self, request_id: int, devices: list[Device] | None) -> None:
        """Resolve one unlock cycle against the snapshot fetched for it.

        Anything that is not a cycle still waiting — another caller's fetch, or a
        late answer for a cycle already resolved — is ignored.  That is the whole
        point of the correlation: the device-list window's refreshes can no
        longer consume an unlock cycle, and answers may arrive in any order.
        """
        if request_id == self._relocate_request:
            self._relocate_request = None
            if devices is None:
                log.warning("Looking up the devices after the daemon came back failed -- asking again")
                self.devices_relocated.emit(None)
            else:
                self._relocate(devices)
            return

        waiting = self._pending_unlock_cycles.pop(request_id, None)
        review = self._pending_review_cycles.pop(request_id, None)
        if waiting is None and review is None:
            return

        if devices is None:
            # None means the fetch fast-failed (daemon disconnected) or hit a
            # DBusError.  Put the cycle back: the devices may still be present,
            # and dropping the entry here is how a transient disconnect
            # silently lost the prompt.  It gets retried when the daemon
            # returns — see retry_pending_unlock_cycles().  An empty list is
            # the daemon's real answer (nothing on the bus) and resolves the
            # cycle.
            if waiting is not None:
                self._pending_unlock_cycles[request_id] = waiting
            if review is not None:
                self._pending_review_cycles[request_id] = review
            return

        if waiting:
            pending_devices = [d for d in devices if dialog_identity(d) in waiting and not d.is_allowed()]
            if pending_devices:
                count = len(pending_devices)
                names = "\n".join(f"  - {d.name or d.id} ({d.class_description_string()})"
                                  for d in pending_devices)
                self.notify.emit(f"{count} USB device(s) connected during absence", names, NOTIFY_INFO, 10000)
                for device in pending_devices:
                    self.show_dialog.emit(device, PROMPT_TIMEOUT)

        if review:
            self._resolve_locked_allow_review(review, devices)

    def on_list_rules_result(self, rules: list[tuple[int, str]] | None) -> None:
        """Remember a fresh ruleset snapshot.

        None means the read failed (daemon away or a D-Bus error): keep the
        last-known ruleset instead of treating the failure as "no rules".
        An empty list is a real answer and clears it.
        """
        if rules is None:
            log.warning("Rules read failed -- keeping the last-known ruleset")
            return
        self._ruleset = list(rules)
        left, self._left_to_a_rule = self._left_to_a_rule, {}
        for device in left.values():
            if not self._is_permanently_allowed(device):
                log.info("No rule allows device %d any more -- handling it now", device.number)
                self.on_device_inserted(device, int(DeviceTarget.BLOCK))

    def on_list_devices_result(self, devices: list[Device] | None) -> None:
        # Opportunistic HID safety net: a fresh snapshot taken while the screen
        # is actually locked lets any pending HID device in — that is the moment
        # a newly-attached keyboard is safe to activate (unlocking requires a
        # password).  The primary path is on_screensaver_locked(); this only
        # matters if that signal was missed.  Allowing them while the screen is
        # still unlocked would hand a just-plugged keyboard keystrokes on an
        # unlocked session, so the active check stays.  Deferred-unlock cycles
        # are NOT resolved here — they need the snapshot fetched specifically
        # for them, see on_correlated_devices.
        if devices is None:
            # A failed query is not an empty bus: keep the pending set and let
            # the next snapshot take the safety net.
            log.debug("list_devices failed transiently — HID safety net unchanged")
            return
        if self._hid_pending_devices and self._screensaver.active:
            if self._settings.disable_hid_treatment() or not lock_gate_open(self._lock_available):
                self._defer_pending_hid(prompt_now=False)
                return
            present = {d.number for d in devices}
            self._hid_pending_devices &= present
            self._allow_behind_lock()

    def cancel_pending_device(self, device: Device) -> None:
        """Invalidate deferred work and outstanding snapshots for one incarnation."""
        identity = dialog_identity(device)
        self._hid_pending_devices.discard(device.number)
        self._hid_pending_info.pop(device.number, None)
        self._left_to_a_rule.pop(device.number, None)
        self._screensaver_pending_devices.discard(identity)
        for cycle_id, waiting in list(self._pending_unlock_cycles.items()):
            waiting.discard(identity)
            review = self._pending_review_cycles.get(cycle_id)
            if review is not None:
                for allowed, record in list(review.allows.items()):
                    if record.number == device.number:
                        del review.allows[allowed]
                if not review.allows:
                    del self._pending_review_cycles[cycle_id]
            if not waiting and cycle_id not in self._pending_review_cycles:
                del self._pending_unlock_cycles[cycle_id]

    def on_device_removed(self, device: Device) -> None:
        """Forget per-incarnation records for a device that left the bus.

        A temporary allow dies with the device, so a locked-allow record must
        not outlive it and later revoke a different device that reuses the
        daemon id.
        """
        self._hid_pending_info.pop(device.number, None)
        for identity, record in list(self._locked_allows.items()):
            # One without a number is known by its identity only.
            if record.number == device.number or (record.number is None and identity == dialog_identity(device)):
                del self._locked_allows[identity]
        entry = self._warned_about(device)
        if entry is not None:
            entry.present = False
            # A lookup that still runs can hold an older answer.
            entry.located = self._client.connected
            self.quarantine_updated.emit(entry)

    def keep_quarantined(self, key: QuarantineKey, *, always: bool = False) -> None:
        """The owner recognises a quarantined device: restore it.

        ``always`` writes a permanent allow; otherwise the allow is
        ``UNCHANGED`` so the decision leaves no rule behind.
        """
        entry = self._quarantined.get(key)
        if entry is None or not entry.present or not entry.located:
            return
        if not self._client.connected:
            # The client drops the call, so resolving here would close the
            # warning over a device that stays blocked.
            self.notify.emit(
                HID_KEEP_FAILED_NOTICE_TITLE,
                "The HID device could not be kept: the USBGuard daemon is disconnected. "
                "It stays blocked for now; try again when the daemon is back.",
                NOTIFY_WARNING,
                10000,
            )
            return
        persistence = Persistence.ALWAYS if always else Persistence.UNCHANGED
        self._client.apply_device_policy(entry.number, DeviceTarget.ALLOW, persistence,
                                         entry.raw_rule if always else None)
        if always:
            self._denied_identities.discard(key)
        self._resolve_quarantine(key)

    def block_quarantined(self, key: QuarantineKey) -> None:
        """The owner rejects a quarantined device: write a permanent block."""
        entry = self._quarantined.get(key)
        if entry is None:
            return
        if not self._client.connected:
            self.notify.emit(
                HID_REVOKE_FAILED_NOTICE_TITLE,
                "The HID device could not be blocked permanently: the USBGuard daemon is "
                "disconnected. It stays blocked for now; try again when the daemon is back.",
                NOTIFY_WARNING,
                10000,
            )
            return
        self._client.persist_rule(entry.number, DeviceTarget.BLOCK,
                                  entry.raw_rule or self._synthesized_quarantine_rule(entry))
        self._denied_identities.add(key)
        self._resolve_quarantine(key)

    @staticmethod
    def _synthesized_quarantine_rule(entry: QuarantineEntry) -> str:
        """A block rule from the stored identity when no raw rule is left."""
        device_id, serial, device_hash = entry.key
        return (f'block id {device_id} serial "{serial}" hash "{device_hash}" '
                f'parent-hash "{entry.parent_hash}" via-port "{entry.port}"')

    def _warned_about(self, device: Device) -> QuarantineEntry | None:
        """The open warning about this very device, if there is one.

        An identical unit shares the key, so while the warned one is present only
        the port tells them apart.  The number would not do: it can be from
        before a daemon restart.
        """
        entry = self._quarantined.get(quarantine_key(device))
        if entry is None or (entry.present and entry.port != device.via_port):
            return None
        return entry

    def _follow_quarantined(self, entry: QuarantineEntry, device: Device) -> None:
        """Point a warning at the instance of its device that is on the bus now."""
        self._notify_port_change(entry, device)
        entry.number = device.number
        entry.port = device.via_port
        entry.parent_hash = device.parent_hash
        entry.raw_rule = device.raw_rule
        entry.present = True
        # An insertion can still be queued when its daemon is already gone.
        entry.located = self._client.connected
        self.quarantine_updated.emit(entry)

    def _notify_port_change(self, entry: QuarantineEntry, device: Device) -> None:
        if entry.port != (device.via_port or ""):
            self.notify.emit(
                "HID device returned on another port",
                f"The device you were warned about is back on port {device.via_port or '(unknown)'} "
                f"instead of {entry.port or '(unknown)'}. An identical unit on another port cannot "
                "be told apart from the original.",
                NOTIFY_WARNING,
                10000,
            )

    def _resolve_quarantine(self, key: QuarantineKey) -> None:
        if self._quarantined.pop(key, None) is not None:
            self.quarantine_closed.emit(key)

    def _quarantine(self, device: Device, *, compromised: bool = False) -> None:
        """Put a revoked device in front of the owner until they decide."""
        key = quarantine_key(device)
        entry = QuarantineEntry(
            key=key,
            number=device.number,
            name=device.name,
            device_id=device.id,
            port=device.via_port,
            parent_hash=device.parent_hash,
            raw_rule=device.raw_rule,
            compromised=compromised,
        )
        existing = self._quarantined.get(key)
        self._quarantined[key] = entry
        if existing is None:
            self.quarantine_opened.emit(entry)
        else:
            self.quarantine_updated.emit(entry)
        while len(self._quarantined) > MAX_QUARANTINED:
            oldest = next(iter(self._quarantined))
            dropped = self._quarantined.pop(oldest)
            log.warning("Quarantine full (%d) -- dropping the oldest warning for %s; "
                        "the device stays blocked", MAX_QUARANTINED, dropped.name or dropped.device_id)
            self.quarantine_closed.emit(oldest)

    def _handle_quarantine_replug(self, device: Device, target: int) -> bool:
        """A quarantined device came back while unlocked: re-allow it only when
        nothing else could click Keep.

        A device can fake a replug by disconnecting itself, so with another
        live input the return proves nothing: the device stays blocked and its
        warning follows it.  Without one the replug is the owner's only way to
        answer, unless they already answered with a permanent block.  While the
        screen is locked it is never confirmation: the normal flow runs and the
        entry stays for the next unlock.

        `target` is the kernel's state, because USBGuard reports an insertion
        before it applies its policy.  A rule that allows the device shows up
        right after this, in `on_device_allowed`.
        """
        key = quarantine_key(device)
        entry = self._quarantined.get(key)
        if entry is None or self._screensaver.active:
            return False
        if entry.present and entry.port != device.via_port:
            # The warned device never left: this is a second, identical unit.
            return False
        if dialog_identity(device) in self._pending_decisions:
            return False
        # A device that is already live needs no answer: fall through and close
        # the warning, which would otherwise claim it is disabled.  Without the
        # daemon the allow would be dropped, and the warning must outlive that.
        if target != int(DeviceTarget.ALLOW) and (not self._client.connected
                                                  or self._hid_flow_suppressed_by_rule(device)
                                                  or self._has_other_live_input(device)):
            log.info("Quarantined HID device %s returned as id %d -- it stays blocked until the "
                     "owner decides", key, device.number)
            self._follow_quarantined(entry, device)
            return True
        self._notify_port_change(entry, device)
        log.info("Quarantined HID device %s returned as id %d -- re-allowing", key, device.number)
        self._client.apply_device_policy(device.number, DeviceTarget.ALLOW, Persistence.UNCHANGED)
        self._resolve_quarantine(key)
        return True

    def lock_for_pending_hid(self) -> None:
        """Lock the screen for a deferred HID insert, unless every triggering
        device was unplugged during the notification delay."""
        if not self._hid_pending_devices:
            log.debug("HID lock timer fired with no pending devices — skipping lock")
            return
        self._hid_lock_due = True
        if not lock_gate_open(self._lock_available):
            # Locking became unavailable while the delay was running — do
            # not claim to lock.  The pending devices stay blocked (safe)
            # until removal, the next lock, or a locker that answers again.
            log.warning("HID lock timer fired but screen locking is unavailable — devices stay blocked")
            return
        self._screensaver.lock()

    def _defer_pending_hid(self, *, prompt_now: bool) -> None:
        """Move queued HID allows out of the automatic flow.

        Used when the flow stops applying between insertion and lock (treatment
        disabled, locking unavailable or failed).  A locked screen defers to the
        unlock summary; an unlocked one can prompt at once.
        """
        devices = [device for number, device in self._hid_pending_info.items() if number in self._hid_pending_devices]
        self._hid_pending_devices = set()
        self._hid_pending_info.clear()
        for device in devices:
            if self._screensaver.active:
                self._screensaver_pending_devices.add(dialog_identity(device))
            elif prompt_now:
                self.show_dialog.emit(device, PROMPT_TIMEOUT)

    def _remember_auto_allow(self, device: Device, *, unverified: bool) -> None:
        """Remember a temporary HID allow made behind the lock.

        The unlock revokes these before offering any review.  The known rules
        are not asked whether the device is allowed anyway: they can be out of
        date.  The daemon reports its own allow, and `on_device_allowed` then
        forgets the device.
        """
        identity = dialog_identity(device)
        self._locked_allows[identity] = _LockedAllow(device.number, identity, device.via_port, unverified)
        log.info("HID device %s (id %d) auto-allowed behind the lock -- it is revoked at unlock",
                 identity, device.number)

    @staticmethod
    def _input_key(node: InputNode) -> tuple[str, int, str | None]:
        return node.name, node.bus, node.usb_port

    @staticmethod
    def _other_live_keyboard(device: Device, nodes: list[InputNode] | None) -> bool:
        """Is a keyboard other than `device` live in this inventory?

        None (enumeration failed) answers False: arming must fail open for
        anti-lockout.
        """
        if nodes is None:
            return False
        port = device.via_port or None
        return any(n.is_keyboard and n.usb_port != port for n in nodes)

    def _has_other_live_input(self, device: Device) -> bool:
        """Can some other live input operate a dialog right now?"""
        nodes = read_input_inventory()
        if nodes is None:
            return False
        port = device.via_port or None
        return any((n.is_keyboard or n.can_click) and n.usb_port != port for n in nodes)

    def _armed_device_may_be_only_keyboard(self, device: Device, inventory: list[InputNode] | None) -> bool:
        """The union rule: no other keyboard now or in the lock-time baseline."""
        return not (self._other_live_keyboard(device, inventory)
                    or self._other_live_keyboard(device, self._input_baseline))

    def _baseline_shrank(self, review: _UnlockReview) -> bool:
        """Whether a keyboard known at lock is gone, or that cannot be checked.

        Unknown is treated as a shrink: the exemption must fail closed.
        """
        if review.baseline is None or review.inventory is None:
            return True
        baseline = {self._input_key(n) for n in review.baseline if n.is_keyboard}
        current = {self._input_key(n) for n in review.inventory if n.is_keyboard}
        return not baseline <= current

    def _may_exempt(self, record: _LockedAllow, review: _UnlockReview) -> bool:
        """Did this armed device provably carry the unlock password?

        Requires a verified cycle, an inventory taken at unlock, a baseline
        from the lock, the device owning the only live keyboard, no baseline
        keyboard vanished, and no touchscreen (an on-screen keyboard can type
        the password too).
        """
        if record.unverified or self._baseline_shrank(review):
            return False
        assert review.inventory is not None
        port = record.via_port or None
        keyboards = [n for n in review.inventory if n.is_keyboard]
        if not keyboards or any(n.usb_port != port for n in keyboards):
            return False
        return not any(n.is_touchscreen for n in review.inventory)

    def _revoke_locked_allows(self) -> _UnlockReview | None:
        """Block every HID auto-allow and describe what the unlock must resolve."""
        if not self._locked_allows:
            return None
        # Taken before the block calls: once the device is blocked its input
        # node is gone, and the exemption would have nothing to compare.
        inventory = read_input_inventory()
        if not self._client.connected:
            log.warning("Cannot revoke %d HID allow(s): USBGuard daemon disconnected",
                        len(self._locked_allows))
            self.notify.emit(
                HID_REVOKE_FAILED_NOTICE_TITLE,
                "A HID device was activated while the screen was locked and could not be "
                "disabled after unlock: the USBGuard daemon is disconnected. It stays active "
                "until the daemon is back; the app retries on reconnect.",
                NOTIFY_WARNING,
                15000,
            )
            return None
        already_queued = {identity for review in self._pending_review_cycles.values()
                          for identity in review.allows}
        allows: dict[str, _LockedAllow] = {}
        for identity, record in list(self._locked_allows.items()):
            if identity in already_queued:
                continue
            if record.number is None:
                # The answer restarts this revoke.  The device is live, so do not
                # wait for the app to ask again after a failed lookup.
                if self._relocate_request is None:
                    self.relocate_devices()
                continue
            log.info("Revoking HID auto-allow for %s (device %d) after unlock", identity, record.number)
            self._client.apply_device_policy(record.number, DeviceTarget.BLOCK,
                                             persistence=Persistence.UNCHANGED)
            allows[identity] = record
        if not allows:
            return None
        return _UnlockReview(allows, inventory, self._input_baseline)

    def _register_unlock_fetch(self) -> int | None:
        """Revoke HID auto-allows and register the snapshot that resolves them.

        Returns the cycle id, or None when there is nothing to ask the daemon
        about.  The fetch itself is left to the caller so a reconnect retry can
        queue the new cycle together with the outstanding ones.
        """
        review = self._revoke_locked_allows()
        if not self._screensaver_pending_devices and review is None:
            return None
        cycle_id = self._register_unlock_cycle(self._screensaver_pending_devices, review)
        self._screensaver_pending_devices.clear()
        return cycle_id

    def _resolve_locked_allow_review(self, review: _UnlockReview, devices: list[Device]) -> None:
        """Confirm a locked HID allow was revoked before offering the review.

        The snapshot is the only trustworthy presence and identity check: a
        daemon id is reused after unplug.  Only a device that is still the one
        we allowed and is now blocked is exempted or handed to the owner.
        Still allowed means the revoke did not stick, so it is retried and
        never offered as a one-click Keep.
        """
        by_identity = {dialog_identity(d): d for d in devices}
        for identity, record in review.allows.items():
            if identity not in self._locked_allows:
                # Removed, permanently allowed or already decided while the
                # snapshot was in flight: nothing left to revoke or review.
                continue
            device = by_identity.get(identity)
            if device is None:
                # Gone: the temporary allow died with the device.
                self._locked_allows.pop(identity, None)
                continue
            if device.is_allowed():
                if self._is_permanently_allowed(device):
                    log.info("Device %s is kept by a permanent allow -- not revoking it", identity)
                    self._locked_allows.pop(identity, None)
                    continue
                log.warning("Device %s is still allowed after the unlock revoke -- retrying block", identity)
                self._client.apply_device_policy(device.number, DeviceTarget.BLOCK,
                                                 persistence=Persistence.UNCHANGED)
                self._locked_allows[identity] = _LockedAllow(device.number, identity, device.via_port,
                                                             record.unverified)
                self.notify.emit(
                    HID_REVOKE_FAILED_NOTICE_TITLE,
                    f"Device {device.number} is still active after unlock. The block was "
                    "requested again; check the device list if it stays active.",
                    NOTIFY_WARNING,
                    10000,
                )
                continue
            if self._may_exempt(record, review):
                self._locked_allows.pop(identity, None)
                log.info("HID device %s carried the password as the only live keyboard -- exempt",
                         identity)
                self._client.apply_device_policy(device.number, DeviceTarget.ALLOW,
                                                 persistence=Persistence.UNCHANGED)
                # An older warning for the same identity is now wrong: the
                # device is in use and must not offer Block Always as if it
                # were unplugged.
                self._resolve_quarantine(quarantine_key(device))
                continue
            self._locked_allows.pop(identity, None)
            self._quarantine(device, compromised=record.unverified or self._baseline_shrank(review))

    def on_screensaver_unlocked(self, active: bool) -> None:
        """Screen unlocked: revoke HID auto-allows first, then collect the
        devices deferred while the screen was locked.

        Also reached when a locker that failed to lock reports its state: a
        keyboard still waiting for that lock is prompted for, because asking the
        same locker again could fail forever.
        """
        if active:
            return
        self._baseline_taken = False
        cycle_id = self._register_unlock_fetch()
        if cycle_id is not None:
            self._client.fetch_devices(cycle_id)
        if self._hid_lock_due:
            self._defer_pending_hid(prompt_now=True)

    def on_screensaver_locked(self, active: bool) -> None:
        """Screen locked: snapshot the input baseline, then have the lock
        confirmed for the keyboards that wait for it."""
        if not active:
            return
        # Before any behind-the-lock allow: the union of this baseline and the
        # live inventory is what arming and the unlock exemption trust.  A locker
        # that recovers reports the same lock again, when keyboards may be gone.
        if not self._baseline_taken:
            self._baseline_taken = True
            self._input_baseline = read_input_inventory()
        if self._settings.disable_hid_treatment() or not lock_gate_open(self._lock_available):
            log.info("HID treatment no longer applies at lock -- leaving pending devices for the "
                     "unlock prompt")
            self._defer_pending_hid(prompt_now=False)
            return
        self._allow_behind_lock()

    def _allow_behind_lock(self) -> None:
        """Have the locker confirm a real lock for the waiting keyboards.

        The allow follows in `on_lock_confirmed`.  Without an answer they are
        prompted for at unlock.
        """
        if self._hid_pending_devices:
            self._hid_lock_due = True
            self._screensaver.confirm_lock()

    def on_lock_confirmed(self, confirmed: bool) -> None:
        """Allow one waiting keyboard, now that the unlock needs a password."""
        if not self._hid_pending_devices or not self._screensaver.active:
            return
        if not confirmed or self._settings.disable_hid_treatment() or not lock_gate_open(self._lock_available):
            self._defer_pending_hid(prompt_now=False)
            return
        devices = [device for number, device in self._hid_pending_info.items() if number in self._hid_pending_devices]
        self._hid_pending_devices = set()
        self._hid_pending_info.clear()
        inventory = read_input_inventory()
        for device in devices:
            if self._locked_allows or not self._armed_device_may_be_only_keyboard(device, inventory):
                log.info("HID device %d is not the first possible only-keyboard -- deferring it to the unlock "
                         "prompt", device.number)
                self._screensaver_pending_devices.add(dialog_identity(device))
                continue
            self._client.apply_device_policy(device.number, DeviceTarget.ALLOW, persistence=Persistence.UNCHANGED)
            self._remember_auto_allow(device, unverified=inventory is None or self._input_baseline is None)

    def on_apply_failed(self, device_id: int, action: str, _reason: str, refused: bool) -> None:
        """Have a keyboard that polkit kept blocked behind the lock prompted for.

        The unlock would otherwise revoke it and warn about a device that was
        never active.  After any error but a refused allow it may be active, so
        that one is still revoked.
        """
        if action != "allow" or not refused or not self._screensaver.active:
            return
        for identity, record in list(self._locked_allows.items()):
            if record.number == device_id:
                del self._locked_allows[identity]
                self._screensaver_pending_devices.add(identity)

    def on_lock_availability_changed(self, available: bool) -> None:
        """Track lock availability; notice the user on the first confirmed
        report of a problem or on an actual transition.

        With special HID treatment disabled nothing is lock-gated, so the
        changes are log-only then — a tray notice about actions being
        unavailable would describe a gate that is not armed.
        """
        # The monitor reports its state repeatedly (initial report plus
        # every failed retry), so notify only on the first confirmed report
        # or an actual transition.
        changed = available != self._lock_available
        first = not self._lock_state_confirmed
        self._lock_available = available
        self._lock_state_confirmed = True
        if self._settings.disable_hid_treatment():
            if changed or first:
                log.info("Screen locking is %s (special HID treatment disabled — nothing is gated)",
                         "available" if available else "unavailable")
            return
        if not available and (changed or first):
            self._notify_lock_unavailable()
        elif available and changed and not first:
            self.notify.emit(
                LOCK_AVAILABLE_NOTICE_TITLE,
                "Screen locking is available again — HID devices can be allowed.",
                NOTIFY_INFO,
                5000,
            )

    def _notify_lock_unavailable(self) -> None:
        self.notify.emit(
            LOCK_UNAVAILABLE_NOTICE_TITLE,
            "Screen locking is unavailable, so automatic HID handling is off: HID devices "
            "prompt instead of being allowed behind a lock. Allow, Block and Reject still "
            "work from the prompt. Devices remain blocked by USBGuard's policy until you decide.",
            NOTIFY_WARNING,
            10000,
        )

    def on_hid_treatment_changed(self, enabled: bool) -> None:
        """React to the special HID treatment being switched.

        Turning it off releases anything queued for the automatic flow: a
        pending keyboard is prompted (or deferred to unlock) instead of being
        allowed behind the next lock.  Turning it on during a confirmed lock
        outage announces it, since availability changes were log-only while
        the treatment was off.
        """
        if not enabled:
            self._defer_pending_hid(prompt_now=True)
            return
        if self._lock_state_confirmed and not lock_gate_open(self._lock_available):
            self._notify_lock_unavailable()

    def _hid_lock_flow_applies(self, device: Device) -> bool:
        """Would this device take the auto-allow-then-lock path?

        `has_hid_interface()` catches composite devices (HID + MSC) too — any
        HID interface can send keystrokes.  The flow is off when the user
        disabled it, and skipped when locking is unavailable, or inhibited while
        the screen is still unlocked: a deferred lock that never fires would
        auto-allow a keyboard with no password prompt to gate it.  Behind the
        lock the password gate stands already, whatever holds an inhibitor.
        """
        return (device.has_hid_interface()
                and not self._settings.disable_hid_treatment()
                and (self._screensaver.active or not self._screensaver.inhibited)
                and lock_gate_open(self._lock_available))

    def _hid_flow_suppressed_by_rule(self, device: Device) -> bool:
        """Would a permanent deny rule above this device forbid the HID flow?

        Rules are first-match-wins, so only the first matching rule matters.
        An unreadable rule is not treated as a deny: the anti-lockout flow is
        the reason, and the unlock quarantine still revokes whatever it lets
        through.
        """
        if quarantine_key(device) in self._denied_identities:
            return True
        if self._ruleset is None:
            return False
        for _, rule_str in self._ruleset:
            verdict = rule_matches_device(rule_str, device)
            if verdict is None:
                log.debug("Rule %r cannot be matched against device %d -- not suppressing on it",
                          rule_str, device.number)
                continue
            if not verdict:
                continue
            verb = rule_str.strip().split(None, 1)[0] if rule_str.strip() else ""
            return verb in {"block", "reject"}
        return False

    def _is_permanently_allowed(self, device: Device) -> bool:
        """Does the daemon allow this device by itself, now or in a moment?

        The first matching rule decides, as in the daemon.  Behind a rule that
        cannot be read the answer is unknown and counts as no: a wrong yes
        leaves a device blocked without a prompt, or live after the unlock
        without a warning.
        """
        for _, rule_str in self._ruleset or ():
            verdict = rule_matches_device(rule_str, device)
            if verdict is not False:
                return verdict is True and rule_str.split(None, 1)[0] == "allow"
        return False

    def apply_pending_decision(self, device: Device) -> bool:
        """Replay a held decision; return True if it consumes this insertion.

        Called before every other reaction to an insertion, because none of them
        apply to a device the user has already decided about.  Draining only
        from the prompt path meant the returns that never reach a prompt --
        the device came back already allowed, or it is a HID device heading for
        the lock-first flow -- silently dropped the decision and did the default
        instead.  For a queued `Block` on a keyboard that default was an
        auto-allow: the exact opposite of the click.

        The one thing a queued decision may not do is authorize a HID device
        outside the lock.  That contract is about proving a person is at the
        machine *now*, and a click made minutes ago while the device was off the
        bus does not prove it, so a queued `Allow` on such a device is handed
        back: the lock-first flow authorizes it behind the password prompt, or
        -- when the device returns already allowed -- there was never a live
        change left to make.  Which of the two happens is decided after this
        method returns, so the notice speaks of neither as a promise.

        What the handback does not carry is the other half of `Once`: the
        standing permanent rule stays.  It is not deferred to the lock either --
        dropping a permanent `block` widens what the *next* insertion is
        allowed to do, which is the same stale-click problem one layer down,
        and the lock-first flow authorizes with `UNCHANGED` so nothing else
        makes the change.  Rather than lose it silently, the user is told the
        rule survived and can decide again with the device in hand.
        """
        identity = dialog_identity(device)
        pending = self._pending_decisions.get(identity)
        if pending is None:
            return False
        target, persistence = pending

        # The HID contract does not disappear when the automatic lock flow
        # cannot run. Inhibited/unavailable locking requires a fresh decision,
        # never an unattended allow from a click made while the device was away.
        if target is DeviceTarget.ALLOW and device.has_hid_interface() and not self._settings.disable_hid_treatment():
            del self._pending_decisions[identity]
            self._last_prompted_at.pop(identity, None)
            log.info("Device %s is back as id %d with a queued ALLOW, but it is a HID device -- "
                     "refusing the held authorize and the %s clear is not made",
                     identity, device.number, persistence.name)
            self.notify.emit(
                HANDBACK_NOTICE_TITLE,
                f"Device {device.number}'s held Allow cleared no permanent rule: a device with a "
                f"keyboard interface is authorized behind the lock screen, never from a click made "
                f"while it was away.\n"
                f"Decide again with the device connected if you meant to change it.",
                NOTIFY_WARNING,
                15000,
            )
            return False

        # Nothing else is lock-gated on a drain: a queued Block or Reject
        # needs no lock, a non-HID allow never relied on one, and a HID allow
        # with treatment on was handed back above (treatment off means no
        # gating at all).
        del self._pending_decisions[identity]
        if target is DeviceTarget.ALLOW:
            self._last_prompted_at.pop(identity, None)
        log.info("Device %s is back as id %d -- applying the queued %s / %s",
                 identity, device.number, target.name, persistence.name)
        self._client.apply_device_policy(device.number, target, persistence,
                                         device.raw_rule if persistence is not Persistence.UNCHANGED else None)
        return True

    def apply_user_decision(self, device: Device, target: DeviceTarget, persistence: Persistence,
                            device_present: bool = True) -> None:
        """Supersede pending work and dispatch a fresh choice.

        The app calls this after its dialog bookkeeping and the
        `_cancel_pending_device` wrapper (which also stops the deferred
        lock); everything from here is decision state and client calls.
        """
        identity = dialog_identity(device)
        self._pending_decisions.pop(identity, None)
        # A fresh owner decision supersedes any pending post-unlock review.
        self._locked_allows.pop(identity, None)
        if persistence is Persistence.ALWAYS:
            # Keep the suppression view current without waiting for a ruleset
            # refresh: the snapshot lags every durable write.
            key = quarantine_key(device)
            if target is DeviceTarget.BLOCK:
                self._denied_identities.add(key)
                if self._warned_about(device) is not None:
                    # The same answer as the warning's own Block Always.
                    self._resolve_quarantine(key)
            elif target is DeviceTarget.ALLOW:
                self._denied_identities.discard(key)
        if target is DeviceTarget.ALLOW:
            # The user wanted this device usable, not quietly blocked on return.
            # Clear at dispatch too: an unsuccessful apply or durable write must
            # not suppress the next chance to decide, waiting for an ALLOW signal.
            self._last_prompted_at.pop(identity, None)
        if not device_present and persistence is Persistence.ALWAYS:
            log.info("Device %s is off the bus -- writing the permanent %s rule now", identity, target.name.lower())
            self._client.persist_rule(device.number, target, device.raw_rule)
            return
        if not device_present:
            log.info("Device %s is off the bus -- queuing %s / %s until it returns",
                     identity, target.name, persistence.name)
            if len(self._pending_decisions) >= MAX_PENDING_DECISIONS:
                dropped_ident = next(iter(self._pending_decisions))
                del self._pending_decisions[dropped_ident]
                log.warning("Pending-decision cap (%d) reached -- dropping the oldest queued decision for %s",
                            MAX_PENDING_DECISIONS, dropped_ident)
            self._pending_decisions[identity] = (target, persistence)
            return
        self._client.apply_device_policy(device.number, target, persistence,
                                         device.raw_rule if persistence is not Persistence.UNCHANGED else None)

    def on_device_allowed(self, device: Device, rule_id: int) -> None:
        """React to a device becoming allowed by policy.

        Clears the prompt cooldown — an allow lets a later blocked insertion
        prompt again — and asks for the rules again when they do not name the
        one behind this allow, so that the next insertion skips HID treatment.
        Cancelling pending work stays in the app's `_cancel_pending_device`
        wrapper: only it knows when the deferred-lock timer may stop.
        """
        self._last_prompted_at.pop(dialog_identity(device), None)
        # A permanent allow also settles any pending post-unlock review: the
        # device is meant to stay.
        if is_permanent_rule_id(rule_id):
            if not self._is_permanently_allowed(device):
                self._client.list_rules()
            self._locked_allows.pop(dialog_identity(device), None)
            self._denied_identities.discard(quarantine_key(device))
        # A warning that the device is disabled is now wrong, unless the allow is
        # the app's own behind the lock: that one is reviewed at unlock.
        if self._warned_about(device) is not None and dialog_identity(device) not in self._locked_allows:
            self._resolve_quarantine(quarantine_key(device))

    def on_device_inserted(self, device: Device, target: int) -> None:
        """React to a new insertion: replay held decisions, run the HID
        lock-first flow, defer while locked, or emit the prompt.

        Removals never reach here — the app handles them alongside its dialog
        bookkeeping and calls `_cancel_pending_device` directly.
        """
        self._interrupted_hid.discard(dialog_identity(device))

        # No signal tells of a rule that was added or removed on the command line.
        self._client.list_rules()

        # Synchronize retained dialogs even when this insertion will not
        # prompt (already allowed, HID lock flow, or screensaver deferral).
        self.dialog_retarget.emit(device)

        # Before anything else: a decision the user already made about this
        # device outranks every reaction below, including the ones that never
        # reach a prompt.  A device that comes back already allowed, or a HID
        # device heading for the lock-first flow, used to skip straight past
        # the queue and do the default instead.
        if self.apply_pending_decision(device):
            return

        # A quarantined device that returns while unlocked either waits for the
        # owner's click or is the design's replug recovery; a queued decision
        # above still outranks it.
        if self._handle_quarantine_replug(device, target):
            return

        # Use the target from the signal directly — more reliable than
        # parsing the rule string, which may not reflect the applied target.
        if target == int(DeviceTarget.ALLOW):
            log.debug("DevicePresenceChanged: id=%d skipped (target=ALLOW)", device.number)
            return

        log.info("INSERT device %d %s %r identity=%s target=%s", device.number, device.id,
                 device.name or "", dialog_identity(device), enum_name(DeviceTarget, target))

        # HID devices are handled before the screensaver check so that a
        # newly-attached keyboard can be used to unlock the screen.
        # has_hid_interface() catches composite devices (e.g. HID + MSC)
        # too — any HID interface can send keystrokes.
        #
        # The special-treatment path (auto-allow then lock) is skipped
        # entirely when the user has disabled it in settings OR when locking
        # a screen that is still unlocked is inhibited by a logind idle/block
        # inhibitor (dnf/rpm transaction, GNOME/KDE "Prevent screen
        # lock", systemd-inhibit --what=idle, ...). Auto-allowing a HID
        # device while lock is inhibited would hand an attached-keyboard
        # attacker typed input with no password prompt to gate it.
        has_hid = device.has_hid_interface()
        hid_treatment_enabled = not self._settings.disable_hid_treatment()
        lock_inhibited = self._screensaver.inhibited
        # The auto-allow-then-lock flow additionally requires that
        # locking is actually available: without it the deferred lock
        # would no-op, the 'Locking screen…' notice would be a lie, and
        # the pending device could never be auto-allowed.  Fall back to
        # the normal prompt path instead.
        # The automatic-flow conjunction lives in _hid_lock_flow_applies.
        # A held HID Allow must obey the contract even when that flow cannot
        # run; apply_pending_decision then requires a fresh choice instead.
        hid_special_treatment = self._hid_lock_flow_applies(device)
        rule_suppressed = self._hid_flow_suppressed_by_rule(device)
        if rule_suppressed:
            log.info(
                "HID device %d matches a permanent deny rule above it -- prompting instead of the automatic flow",
                device.number,
            )
            hid_special_treatment = False
        if hid_special_treatment:
            if self._screensaver.active:
                log.info("HID device %d inserted while the screen is locked", device.number)
                self._hid_pending_devices.add(device.number)
                self._hid_pending_info[device.number] = device
                self._allow_behind_lock()
                return
            else:
                # Unlocked: if another live input can answer a prompt, the user
                # is at the machine and there is nothing to lock for.
                if self._has_other_live_input(device):
                    log.info("HID device %d inserted while unlocked with another live input -- prompting",
                             device.number)
                    self.show_dialog.emit(device, CONFIRM_PROMPT_TIMEOUT)
                    return
                # Skip HID treatment for devices that are already whitelisted
                # (matching a permanent allow rule from the daemon's policy).
                if self._is_permanently_allowed(device):
                    log.debug("DevicePresenceChanged: id=%d skipped (the daemon's rules allow it)",
                              device.number)
                    self._left_to_a_rule[device.number] = device
                    return
                self._hid_pending_devices.add(device.number)
                self._hid_pending_info[device.number] = device
                self.notify.emit(
                    HID_ATTACHED_NOTICE_TITLE,
                    "Locking screen. Enter your password to activate the device. "
                    "If you did not attach a keyboard, check for malicious devices.",
                    NOTIFY_WARNING,
                    5000,
                )
                # Never restart an already-running lock timer: a second HID insert
                # would push the first device's lock back by another full delay.
                # _hid_pending_devices already covers every waiting device, so the
                # earliest scheduled lock serves them all.  The QTimer lives
                # app-side; its schedule_lock slot owns the isActive guard.
                self._hid_lock_due = False
                self.schedule_lock.emit()
                return
        elif has_hid and hid_treatment_enabled and not rule_suppressed:
            # lock_inhibited or not lock_available — fall through to the
            # normal prompt path
            reason = "screen locking is inhibited" if lock_inhibited else "screen locking is unavailable"
            log.info(
                "HID device %d inserted while %s — falling back to prompt (will not auto-allow)",
                device.number,
                reason,
            )

        # Non-HID device: defer while screen is locked, otherwise prompt.
        if self._screensaver.active:
            self._screensaver_pending_devices.add(dialog_identity(device))
            log.info("Device %d inserted while screen locked, deferring", device.number)
            return

        self.show_dialog.emit(device, PROMPT_TIMEOUT)
