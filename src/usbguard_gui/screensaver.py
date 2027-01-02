"""Desktop screen-locker D-Bus integration for screen lock awareness."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from dbus_fast import BusType, Message, MessageFlag, MessageType
from dbus_fast.aio import MessageBus
from PyQt6.QtCore import QObject, pyqtSignal

from usbguard_gui.dbus_common import DBUS_BUS_NAME, DBUS_BUS_PATH, DBUS_IFACE, THREAD_STOP_TIMEOUT_MS, \
    AsyncWorkerThread, get_introspection, recycle_worker_thread, stop_worker_thread

log = logging.getLogger(__name__)

# Kept as a module-level alias: existing tests import this name directly.
_THREAD_STOP_TIMEOUT_MS = THREAD_STOP_TIMEOUT_MS

SCREENSAVER_BUS_NAME = "org.freedesktop.ScreenSaver"
SCREENSAVER_PATH = "/org/freedesktop/ScreenSaver"
SCREENSAVER_IFACE = "org.freedesktop.ScreenSaver"

# GNOME Shell does not own org.freedesktop.ScreenSaver; it exports the same
# Lock/GetActive/ActiveChanged API under its own name and path instead.
GNOME_SCREENSAVER_BUS_NAME = "org.gnome.ScreenSaver"
GNOME_SCREENSAVER_PATH = "/org/gnome/ScreenSaver"
GNOME_SCREENSAVER_IFACE = "org.gnome.ScreenSaver"

# Cinnamon's native locker.  The csd-screensaver-proxy that owns the
# freedesktop name answers NotSupported, so the GetActive probe skips it and
# reaches this service.  Cinnamon's Lock() takes the away message as its one
# argument.
CINNAMON_SCREENSAVER_BUS_NAME = "org.cinnamon.ScreenSaver"
CINNAMON_SCREENSAVER_PATH = "/org/cinnamon/ScreenSaver"
CINNAMON_SCREENSAVER_IFACE = "org.cinnamon.ScreenSaver"

# Older MATE releases only expose org.mate.ScreenSaver; MATE >= 1.28.1 also
# owns the freedesktop name, which the registry therefore tries first.
MATE_SCREENSAVER_BUS_NAME = "org.mate.ScreenSaver"
MATE_SCREENSAVER_PATH = "/org/mate/ScreenSaver"
MATE_SCREENSAVER_IFACE = "org.mate.ScreenSaver"

# xfce4-screensaver exposes its own name and does not own the freedesktop one.
XFCE_SCREENSAVER_BUS_NAME = "org.xfce.ScreenSaver"
XFCE_SCREENSAVER_PATH = "/org/xfce/ScreenSaver"
XFCE_SCREENSAVER_IFACE = "org.xfce.ScreenSaver"

# Xfce's settings; the lock screen's own D-Bus service does not reveal them.
XFCONF_BUS_NAME = "org.xfce.Xfconf"
XFCONF_PATH = "/org/xfce/Xfconf"
XFCONF_IFACE = "org.xfce.Xfconf"
XFCONF_NOT_SET = "org.xfce.Xfconf.Error.PropertyNotFound"

LOGIN1_BUS_NAME = "org.freedesktop.login1"
LOGIN1_PATH = "/org/freedesktop/login1"
LOGIN1_MANAGER_IFACE = "org.freedesktop.login1.Manager"
# The caller's own session, or the user's graphical one for a user service.
LOGIN1_SESSION_PATH = "/org/freedesktop/login1/session/auto"
LOGIN1_SESSION_IFACE = "org.freedesktop.login1.Session"

# Seconds between polls of logind's inhibitor list. Short enough that a
# user-initiated "prevent screen lock" toggle is picked up before the next
# HID insertion, long enough that we are not hammering the system bus.
_INHIBIT_POLL_INTERVAL = 2.0

# Seconds between attempts to reach the session bus / ScreenSaver service
# while it is unavailable at startup.  The screen locker may start after
# this app does, so the thread keeps retrying instead of giving up for the
# app's lifetime (in which case lock() would silently no-op forever).
# A locker that failed a call later on is asked again after the same pause.
_CONNECT_RETRY_INTERVAL = 5.0

# dbus-fast has no per-call timeout: a service that owns the name but never
# answers would otherwise hang the connect loop or the lock path forever.
_PROBE_TIMEOUT = 2.0
_CALL_TIMEOUT = 5.0

# Seconds a screen has to be active before it is asked to lock.  KDE passes the
# request on as a signal to the process that draws the lock screen.  One that was
# started a moment ago does not expect the signal yet and is killed by it.
_LOCK_SETTLE_TIME = 2.0

# Seconds that a locker gets to refuse a lock after it has answered GetActive.
_LOCK_REFUSAL_TIME = 0.5

# GNOME sets logind's LockedHint without waiting for the answer.
_LOCKED_HINT_TIMEOUT = 2.0

# Pre-load introspection XML at import time so the async event loop never
# blocks on file I/O.
_SCREENSAVER_INTROSPECTION = get_introspection("org.freedesktop.ScreenSaver.xml")
_GNOME_SCREENSAVER_INTROSPECTION = get_introspection("org.gnome.ScreenSaver.xml")
_CINNAMON_SCREENSAVER_INTROSPECTION = get_introspection("org.cinnamon.ScreenSaver.xml")
_MATE_SCREENSAVER_INTROSPECTION = get_introspection("org.mate.ScreenSaver.xml")
_XFCE_SCREENSAVER_INTROSPECTION = get_introspection("org.xfce.ScreenSaver.xml")
_DBUS_INTROSPECTION = get_introspection("org.freedesktop.DBus.xml")


@dataclass(frozen=True)
class _ScreensaverService:
    """A known screen-locker D-Bus service exposing the lock API."""

    bus_name: str
    path: str
    interface: str
    introspection: str
    # Cinnamon's Lock() takes the away message as its one argument; every
    # other known locker takes no arguments.
    lock_takes_message: bool = False
    # GNOME's Lock() answers even when its settings, or an account without a
    # password, prevent the lock.  Its LockedHint in logind tells the truth.
    sets_locked_hint: bool = False
    # Xfce ignores Lock() without an error when the user turned locking off, and
    # a blank screen is still "active" then.  The xfconf channel and property of
    # that switch, which is on unless it is set.
    lock_switch: tuple[str, str] | None = None


# Screen-lock services to probe, in order.  The freedesktop one comes first so
# that desktops providing it (KDE, light-locker, newer MATE, ...)
# keep using it even when another desktop's locker happens to be installed.
# Desktop-specific names are the fallback for sessions where the freedesktop
# proxy only answers NotSupported (GNOME/Cinnamon) or does not exist at all
# (older MATE, xfce4-screensaver).
_SCREENSAVER_SERVICES = (
    _ScreensaverService(SCREENSAVER_BUS_NAME, SCREENSAVER_PATH, SCREENSAVER_IFACE, _SCREENSAVER_INTROSPECTION),
    _ScreensaverService(GNOME_SCREENSAVER_BUS_NAME, GNOME_SCREENSAVER_PATH, GNOME_SCREENSAVER_IFACE,
                        _GNOME_SCREENSAVER_INTROSPECTION, sets_locked_hint=True),
    _ScreensaverService(CINNAMON_SCREENSAVER_BUS_NAME, CINNAMON_SCREENSAVER_PATH, CINNAMON_SCREENSAVER_IFACE,
                        _CINNAMON_SCREENSAVER_INTROSPECTION, lock_takes_message=True),
    _ScreensaverService(MATE_SCREENSAVER_BUS_NAME, MATE_SCREENSAVER_PATH, MATE_SCREENSAVER_IFACE,
                        _MATE_SCREENSAVER_INTROSPECTION),
    _ScreensaverService(XFCE_SCREENSAVER_BUS_NAME, XFCE_SCREENSAVER_PATH, XFCE_SCREENSAVER_IFACE,
                        _XFCE_SCREENSAVER_INTROSPECTION, lock_switch=("xfce4-screensaver", "/lock/enabled")),
)


class _ScreensaverThread(AsyncWorkerThread):
    finished = pyqtSignal()
    connected = pyqtSignal(bool)
    active_changed = pyqtSignal(bool)
    inhibit_changed = pyqtSignal(bool)
    lock_confirmed = pyqtSignal(bool)
    error_occurred = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._bus: MessageBus | None = None
        self._system_bus: MessageBus | None = None
        self._bus_iface: Any = None  # ProxyInterface — dbus-fast dynamic API
        self._proxy: Any = None   # ProxyInterface — dbus-fast dynamic API
        self._logind: Any = None  # ProxyInterface — dbus-fast dynamic API
        # Registry entry of the screen-lock service in use; NameOwnerChanged
        # is only tracked for this service's bus name.
        self._service: _ScreensaverService | None = None
        self._service_name = SCREENSAVER_BUS_NAME
        self._active = False
        self._inhibited = False
        self._connected = False
        self._owner_generation = 0
        self._active_revision = 0
        # When to ask the locker for its state again after it failed a call;
        # None while it answers.
        self._probe_at: float | None = None
        self._service_gone = False  # left the bus, and has not returned
        # Whether the owner of the name has answered or reported since it took it.
        self._owner_confirmed = True
        # A lock reported while the first answer of a new owner is awaited.
        self._early_lock = False
        self._active_since = 0.0
        self._lock_sent_at: float | None = None
        # Whether this activation is known to need a password, because the app
        # asked for the lock.
        self._lock_is_real = False

    @property
    def active(self) -> bool:
        return self._active

    def run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main())
        except Exception as e:
            log.error("Screensaver thread error: %s", e)
            self.error_occurred.emit(str(e))
        finally:
            self._loop.close()
            self.finished.emit()

    async def _main(self) -> None:
        # Retry until the ScreenSaver service is actually reachable — it may
        # start after this app does.  The probe is a real GetActive call:
        # creating the proxy succeeds even while the service is absent, so
        # without it lock() would silently no-op for the app's lifetime.
        # While the service is down, report disconnected so the app can
        # disable all allow/deny functionality instead of pretending
        # locking works.
        connected = False
        first_failure = True
        while self._running and not connected:
            bus: MessageBus | None = None
            try:
                bus = await MessageBus(bus_type=BusType.SESSION).connect()
                # Watch the session bus for ownership of the ScreenSaver name
                # so a screen-locker crash/restart is detected immediately
                # via NameOwnerChanged, instead of staying 'connected' until
                # the next lock()/GetActive call happens to fail — mirrors
                # dbus_client.py's daemon-loss watch.
                dbus_obj = bus.get_proxy_object(
                    DBUS_BUS_NAME, DBUS_BUS_PATH, _DBUS_INTROSPECTION  # pyright: ignore
                )
                self._bus_iface = dbus_obj.get_interface(DBUS_IFACE)
                self._bus_iface.on_name_owner_changed(self._on_name_owner_changed)
                self._use_service(*await self._find_service(bus, MessageFlag.NONE))
                self._bus = bus
                connected = True
            except Exception as e:
                if bus is not None:
                    bus.disconnect()
                self._bus = None
                self._bus_iface = None
                self._proxy = None
                self._service = None
                self._service_name = SCREENSAVER_BUS_NAME
                if first_failure:
                    log.warning("Screensaver D-Bus unavailable: %s — retrying", e)
                    first_failure = False
                else:
                    log.debug("Screensaver D-Bus still unavailable: %s", e)
                self.connected.emit(False)
                if not await self._sleep(_CONNECT_RETRY_INTERVAL):
                    return

        if not self._running:
            return

        log.info("Connected to %s D-Bus", self._service_name)
        await self._sync_active()  # seed the cache from current state

        # Connect to logind on the system bus so we can poll screen-lock
        # inhibitors. Non-fatal: absent logind just means we treat the
        # system as never-inhibited.
        await self._setup_logind()

        # Keep the event loop alive and yielding so that call_soon_threadsafe
        # callbacks (e.g. screen-lock requests) are processed promptly, and
        # periodically poll logind for inhibitor state changes.
        last_inhibit_poll = time.monotonic()
        while self._running:
            if self._logind and time.monotonic() - last_inhibit_poll >= _INHIBIT_POLL_INTERVAL:
                last_inhibit_poll = time.monotonic()
                await self._check_inhibited()
            if self._probe_at is not None and time.monotonic() >= self._probe_at:
                self._probe_at = time.monotonic() + _CONNECT_RETRY_INTERVAL
                # Not awaited: a locker that hangs must not delay stop().
                self._schedule(self._replace_service() if self._service_gone else self._sync_active())
            await asyncio.sleep(0.1)

        if self._bus:
            self._bus.disconnect()
        if self._system_bus:
            self._system_bus.disconnect()

    async def _find_service(self, bus: MessageBus, flags: MessageFlag) -> tuple[_ScreensaverService, Any]:
        """Return the first reachable screen-lock service and its proxy.

        Each candidate in _SCREENSAVER_SERVICES is probed with a real
        GetActive call: creating the proxy succeeds even while the service
        is absent, and desktop proxy services (gsd/csd-screensaver-proxy)
        own the freedesktop name but answer NotSupported.  Raises if none
        of them answers.
        """
        errors = []
        for service in _SCREENSAVER_SERVICES:
            try:
                proxy_obj = bus.get_proxy_object(
                    service.bus_name, service.path, service.introspection  # pyright: ignore
                )
                proxy: Any = proxy_obj.get_interface(service.interface)  # ProxyInterface — dbus-fast dynamic API
                # A service that owns the name but never answers must not
                # stall the connect loop forever.
                await asyncio.wait_for(proxy.call_get_active(flags=flags), timeout=_PROBE_TIMEOUT)
            except Exception as e:
                reason = "timed out" if isinstance(e, TimeoutError) else str(e)
                errors.append(f"{service.bus_name}: {reason}")
                continue
            return service, proxy
        raise RuntimeError("; ".join(errors))

    def _use_service(self, service: _ScreensaverService, proxy: Any) -> None:
        """Make this the one locker that feeds the cached lock state."""
        if self._proxy is not None:
            self._proxy.off_active_changed(self._on_active_changed)
        proxy.on_active_changed(self._on_active_changed)
        self._proxy = proxy
        self._service = service
        self._service_name = service.bus_name
        self._service_gone = False
        self._owner_confirmed = False

    def _report_available(self) -> None:
        """Report a locker that works, always before the state of its screen.

        A waiting keyboard is allowed only behind a locker that is available.
        """
        self._probe_at = None
        self._owner_confirmed = True
        self.connected.emit(True)

    async def _replace_service(self) -> None:
        """Look for another locker while the one in use is not on the bus.

        Only one that is already running is taken.  D-Bus could start any other
        next to a locker that is merely slow to restart.
        """
        if self._bus is None:
            return
        generation = self._owner_generation
        try:
            service, proxy = await self._find_service(self._bus, MessageFlag.NO_AUTOSTART)
        except Exception as e:
            log.debug("No other screen locker: %s", e)
            return
        if generation != self._owner_generation:
            return  # the locker in use is back, or another search was faster
        log.info("The screen locker %s is gone, using %s", self._service_name, service.bus_name)
        self._owner_generation += 1
        self._probe_at = None
        self._use_service(service, proxy)
        await self._sync_active()

    async def _setup_logind(self) -> None:
        """Connect to logind for screen-lock inhibitor detection. Non-fatal."""
        try:
            self._system_bus = await asyncio.wait_for(MessageBus(bus_type=BusType.SYSTEM).connect(),
                                                      timeout=_PROBE_TIMEOUT)
            intro = await asyncio.wait_for(self._system_bus.introspect(LOGIN1_BUS_NAME, LOGIN1_PATH),
                                           timeout=_PROBE_TIMEOUT)
            logind_obj = self._system_bus.get_proxy_object(LOGIN1_BUS_NAME, LOGIN1_PATH, intro)
            self._logind = logind_obj.get_interface(LOGIN1_MANAGER_IFACE)
            log.info("Connected to logind for screen-lock inhibitor detection")
            await self._check_inhibited()  # seed the cache
        except Exception as e:
            log.warning("Logind inhibit detection unavailable: %s", e)
            self._logind = None

    async def _check_inhibited(self) -> None:
        """Poll logind and emit inhibit_changed on transitions."""
        if not self._logind:
            return
        try:
            inhibitors = await asyncio.wait_for(self._logind.call_list_inhibitors(), timeout=_PROBE_TIMEOUT)
        except Exception as e:
            # The caller is the main loop, which also brings back a failed
            # locker: whatever is wrong with logind must not end it.
            log.debug("ListInhibitors failed: %s", "timed out" if isinstance(e, TimeoutError) else e)
            return
        new_state = self._has_idle_block_inhibitor(inhibitors)
        if new_state != self._inhibited:
            self._inhibited = new_state
            log.info(
                "Screen-lock inhibit state changed: %s",
                "active (idle/block inhibitor present)" if new_state else "cleared",
            )
            self.inhibit_changed.emit(new_state)

    @staticmethod
    def _has_idle_block_inhibitor(inhibitors: list[Any] | None) -> bool:
        """Return True if any logind inhibitor blocks idle/screen-lock.

        `ListInhibitors` returns an array of (what, who, why, mode, uid, pid)
        tuples. `what` is a colon-separated list of inhibition classes; we
        care about `idle` (prevents the session from transitioning to idle,
        which is what GNOME/KDE "Prevent screen lock" and dnf/rpm transactions
        acquire). `mode == "block"` means a hard block, while `delay` would
        only delay transitions — we only honor hard blocks.
        """
        for row in inhibitors or ():
            try:
                what = str(row[0])
                mode = str(row[3])
            except (IndexError, TypeError):
                continue
            if mode != "block":
                continue
            if "idle" in what.split(":"):
                return True
        return False

    def _on_active_changed(self, active: bool) -> None:
        self._active_revision += 1
        if self._probe_at is not None:
            # The locker works again, for example after a lock that took longer
            # than _CALL_TIMEOUT.
            self._report_available()
        if not self._owner_confirmed:
            # _sync_active passes a lock on, after it has reported the locker as
            # available.  An unlock cannot wait: it revokes what was allowed.
            self._early_lock = active
            if active:
                return
        if active and not self._active:
            self._active_since = time.monotonic()
            self._lock_is_real = (self._lock_sent_at is not None
                                  and self._active_since - self._lock_sent_at <= _CALL_TIMEOUT)
        if not active:
            self._lock_sent_at = None
        self._active = active
        log.debug("Screensaver active: %s", active)
        self.active_changed.emit(active)

    def _on_name_owner_changed(self, name: str, old_owner: str, new_owner: str) -> None:
        """React to the ScreenSaver service in use taking or releasing its
        bus name, so a screen-locker crash/restart is detected immediately
        instead of only on the next lock()/GetActive call that happens to
        fail.
        """
        if name != self._service_name:
            return
        self._owner_generation += 1
        self._service_gone = not new_owner
        # A restart takes a moment, so wait before looking for another locker.
        self._probe_at = None if new_owner else time.monotonic() + _CONNECT_RETRY_INTERVAL
        self._active = False
        self._owner_confirmed = False
        # Availability is unknown until this owner's GetActive succeeds. In
        # particular, a pre-restart True must never authorize a new keyboard.
        self.connected.emit(False)
        if new_owner:
            log.info("Screensaver D-Bus service appeared on the bus (%s)", new_owner)
            # No ActiveChanged signals reached us while the service was
            # down, so the cached active state may be stale (the screen
            # could have locked/unlocked in the meantime) — re-seed it
            # from the service, as the initial connect does.  Only when a
            # loop exists to run it (a not-yet-started thread has none,
            # and the coroutine would be dropped un-awaited).
            if self._loop is not None and self._running:
                self._schedule(self._sync_active(self._owner_generation))
        else:
            log.warning("Screensaver D-Bus service left the bus (was %s)", old_owner)

    async def _sync_active(self, generation: int | None = None) -> None:
        generation = self._owner_generation if generation is None else generation
        if generation != self._owner_generation or self._proxy is None:
            return
        revision = self._active_revision
        self._early_lock = False  # the answer is newer than anything before this question
        try:
            active = await asyncio.wait_for(self._proxy.call_get_active(), timeout=_CALL_TIMEOUT)
            if generation != self._owner_generation:
                return
            early_lock = self._early_lock and not self._owner_confirmed
            self._report_available()
            # A newer ActiveChanged signal outranks this query's snapshot.
            if early_lock or revision == self._active_revision:
                self._on_active_changed(early_lock or bool(active))
        except Exception as e:
            log.debug("GetActive failed: %s", "timed out" if isinstance(e, TimeoutError) else e)
            self._on_call_failed(generation)

    def _on_call_failed(self, generation: int) -> None:
        """Report locking as unavailable and have the main loop ask again.

        The locker keeps its bus name, so no NameOwnerChanged would ever report
        it back.  A failure of an owner that has left says nothing about the
        current one.
        """
        if generation == self._owner_generation:
            self._probe_at = time.monotonic() + _CONNECT_RETRY_INTERVAL
            self.connected.emit(False)

    async def _sleep(self, seconds: float) -> bool:
        """Sleep in small slices so stop() is noticed promptly.

        Returns False if stop() was requested during the sleep.
        """
        for _ in range(max(1, int(seconds / 0.1))):
            if not self._running:
                return False
            await asyncio.sleep(0.1)
        return True

    async def _do_lock(self) -> None:
        if not self._proxy:
            log.warning("Cannot lock screen: screensaver proxy not available")
            self.connected.emit(False)
            return
        generation = self._owner_generation
        try:
            await asyncio.wait_for(self._call_lock(), timeout=_CALL_TIMEOUT)
            self._probe_at = None
            if not self._active:
                # The lockers report the lock before they answer, so this request
                # had no effect.  KDE reports success even when an administrator
                # has forbidden the lock.  Ask whether the screen did lock, and
                # do not take a later idle lock for this one.
                self._probe_at = time.monotonic() + _CONNECT_RETRY_INTERVAL
                self._lock_sent_at = None
            self.connected.emit(True)
        except Exception as e:
            reason = "timed out" if isinstance(e, TimeoutError) else e
            if self._active:
                log.debug("The screen is locked although Lock() failed: %s", reason)
                return
            log.warning("Failed to lock screen: %s", reason)
            self._lock_sent_at = None
            self._on_call_failed(generation)

    async def _call_lock(self) -> None:
        self._lock_sent_at = time.monotonic()
        if self._service is not None and self._service.lock_takes_message:
            await self._proxy.call_lock("")
        else:
            await self._proxy.call_lock()

    def lock(self) -> None:
        if self._proxy and self._loop:
            self._schedule(self._do_lock())

    async def _do_confirm_lock(self) -> None:
        """Turn an active screen into a real lock and report whether it is one.

        "Active" can mean a screen that any key brings back: KDE has a grace
        period after an idle lock, and the other lockers can blank first and
        lock later.  Asking for the lock ends both.  A keyboard must not be
        allowed before that, or its first key press opens the session.

        No report means that the state changed or the locker did not answer.
        The event that follows either asks again or ends the wait.
        """
        if not self._active:
            return
        generation, revision = self._owner_generation, self._active_revision
        lock: asyncio.Future[None] | None = None
        confirmed = True
        try:
            if not self._lock_is_real:
                settle = self._active_since + _LOCK_SETTLE_TIME - time.monotonic()
                if settle > 0 and not await self._sleep(settle):
                    return
                if (generation, revision) != (self._owner_generation, self._active_revision):
                    return
                # Older MATE never answers Lock(), so no answer is not a failure.
                # D-Bus keeps the order: a locker that answers GetActive has
                # received the Lock() sent before it.
                lock = asyncio.ensure_future(self._call_lock())
                await asyncio.sleep(0)
            active = bool(await asyncio.wait_for(self._proxy.call_get_active(), timeout=_CALL_TIMEOUT))
            if lock is not None:
                answered, _ = await asyncio.wait({lock}, timeout=_LOCK_REFUSAL_TIME)
                if answered and (error := lock.exception()) is not None:
                    log.warning("The active screen could not be locked: %s", error)
                    confirmed = False
        except Exception as e:
            log.warning("The screen lock could not be confirmed: %s", "timed out" if isinstance(e, TimeoutError) else e)
            self._on_call_failed(generation)
            return
        finally:
            if lock is not None:
                lock.cancel()
        if confirmed and active and self._service is not None and self._service.sets_locked_hint:
            confirmed = await self._session_is_locked()
        if confirmed and active and self._service is not None and self._service.lock_switch is not None:
            confirmed = await self._locking_is_on(*self._service.lock_switch)
        if (generation, revision) != (self._owner_generation, self._active_revision):
            return
        if not active:
            self._on_active_changed(False)
            return
        self._lock_is_real = confirmed
        self.lock_confirmed.emit(confirmed)

    async def _session_is_locked(self) -> bool:
        """Whether logind hears from the desktop that the session is locked."""
        if self._system_bus is None:
            return False
        deadline = time.monotonic() + _LOCKED_HINT_TIMEOUT
        while self._running and time.monotonic() < deadline:
            question = Message(destination=LOGIN1_BUS_NAME, path=LOGIN1_SESSION_PATH,
                               interface="org.freedesktop.DBus.Properties", member="Get",
                               signature="ss", body=[LOGIN1_SESSION_IFACE, "LockedHint"])
            try:
                reply = await asyncio.wait_for(self._system_bus.call(question), timeout=_LOCKED_HINT_TIMEOUT)
            except Exception as e:
                log.warning("logind did not say whether the session is locked: %s", e)
                return False
            if reply is None or reply.message_type is not MessageType.METHOD_RETURN:
                log.warning("logind did not say whether the session is locked")
                return False
            if reply.body[0].value:
                return True
            await asyncio.sleep(0.1)
        log.warning("The screen is active, but the session is not locked")
        return False

    async def _locking_is_on(self, channel: str, switch: str) -> bool:
        """Whether Xfce's settings let the screen saver lock the screen."""
        if self._bus is None:
            return False
        question = Message(destination=XFCONF_BUS_NAME, path=XFCONF_PATH, interface=XFCONF_IFACE,
                           member="GetProperty", signature="ss", body=[channel, switch])
        try:
            reply = await asyncio.wait_for(self._bus.call(question), timeout=_CALL_TIMEOUT)
        except Exception as e:
            log.warning("Xfce did not say whether locking is turned on: %s",
                        "timed out" if isinstance(e, TimeoutError) else e)
            return False
        if reply is not None and reply.error_name == XFCONF_NOT_SET:
            return True
        if reply is None or reply.message_type is not MessageType.METHOD_RETURN:
            log.warning("Xfce did not say whether locking is turned on")
            return False
        if reply.body[0].value is not True:
            log.warning("The screen is active, but locking is turned off in Xfce's screen saver settings")
            return False
        return True

    def confirm_lock(self) -> None:
        if self._proxy and self._loop:
            self._schedule(self._do_confirm_lock())


class ScreensaverMonitor(QObject):
    """Monitor the desktop screen locker (freedesktop, GNOME, Cinnamon, MATE, Xfce)."""

    active_changed = pyqtSignal(bool)
    inhibit_changed = pyqtSignal(bool)

    connection_changed = pyqtSignal(bool)
    lock_confirmed = pyqtSignal(bool)  # the answer to confirm_lock()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: _ScreensaverThread | None = None
        self._active = False
        self._inhibited = False
        self._connected = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def inhibited(self) -> bool:
        """Whether a logind idle/block inhibitor is currently preventing screen lock."""
        return self._inhibited

    @property
    def connected(self) -> bool:
        """Whether screen locking is available (ScreenSaver service reachable).

        While this is False, lock() cannot work, so the app must disable all
        allow/deny functionality rather than silently drop policy actions.
        """
        return self._connected

    def connect(self) -> bool:
        # Symmetric with USBGuardClient.connect(): retire any previous worker
        # before starting a new one.  Without this, a repeated connect() would
        # leave the old thread alive with its own session-bus connection and
        # ActiveChanged subscription, so every screen lock/unlock would be
        # delivered twice.
        old, self._thread = self._thread, None
        if old is not None:
            recycle_worker_thread(old, "Screensaver", log)
        self._thread = _ScreensaverThread(self)
        self._thread.connected.connect(self._on_connected)
        self._thread.active_changed.connect(self._on_active_changed)
        self._thread.inhibit_changed.connect(self._on_inhibit_changed)
        self._thread.lock_confirmed.connect(self.lock_confirmed)
        self._thread.start()
        return True

    def _on_connected(self, connected: bool) -> None:
        # The signal is re-emitted unconditionally (the app deduplicates)
        # because the thread reports the initial state even when it matches
        # the default; log only on actual transitions to avoid retry spam.
        if connected != self._connected:
            if connected:
                log.info("Screen locking available")
            else:
                log.warning("Screen locking unavailable — device actions must be disabled")
        self._connected = connected
        if not connected:
            # Losing the state source invalidates the cache, but is not an
            # actual unlock event and must not generate unlock-cycle prompts.
            self._active = False
        self.connection_changed.emit(connected)

    def _on_active_changed(self, active: bool) -> None:
        self._active = active
        self.active_changed.emit(active)

    def _on_inhibit_changed(self, inhibited: bool) -> None:
        self._inhibited = inhibited
        self.inhibit_changed.emit(inhibited)

    def stop(self) -> None:
        if self._thread:
            stop_worker_thread(self._thread, "Screensaver", log)
            self._thread = None

    def lock(self) -> None:
        if self._thread:
            self._thread.lock()

    def confirm_lock(self) -> None:
        """Ask for a real lock behind the active screen; `lock_confirmed` answers."""
        if self._thread:
            self._thread.confirm_lock()
