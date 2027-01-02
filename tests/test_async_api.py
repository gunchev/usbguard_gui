"""Tests for the async signal-based D-Bus client API.

These tests verify that the new async signal-based API is correctly implemented
and that client methods return None (fire-and-forget) while results come via signals.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from dbus_fast import DBusError, MessageFlag

from usbguard_gui.device import DeviceTarget


class TestUSBGuardClientAsyncAPI:
    """Verify the async signal-based API is correctly implemented."""

    def test_client_methods_return_none(self):
        """Test that client methods return None (fire-and-forget pattern)."""
        with patch("usbguard_gui.dbus_client._DBusThread"):
            from usbguard_gui.dbus_client import USBGuardClient

            client = USBGuardClient()

            assert client.list_devices() is None
            assert client.apply_device_policy(1, DeviceTarget.ALLOW) is None
            assert client.list_rules() is None
            assert client.remove_rule(1) is None

    def test_client_has_result_signals(self):
        """Test that client has result signals for async operations."""
        from usbguard_gui.dbus_client import USBGuardClient

        client = USBGuardClient()

        assert hasattr(client, "list_devices_result")
        assert hasattr(client, "list_rules_result")
        assert hasattr(client, "remove_rule_result")

    def test_client_has_device_signals(self):
        """Test that client has device event signals."""
        from usbguard_gui.dbus_client import USBGuardClient

        client = USBGuardClient()

        assert hasattr(client, "device_presence_changed")
        assert hasattr(client, "device_policy_changed")
        assert hasattr(client, "connection_changed")

    def test_connect_returns_true(self):
        """Test that connect() returns True (starts thread)."""
        with patch("usbguard_gui.dbus_client._DBusThread") as mock_thread:
            from usbguard_gui.dbus_client import USBGuardClient

            mock_thread.return_value = MagicMock()
            client = USBGuardClient()

            result = client.connect()

            assert result is True
            mock_thread.return_value.start.assert_called_once()

    def test_stop_method_exists(self):
        """Test that stop() method exists for cleanup."""
        with patch("usbguard_gui.dbus_client._DBusThread") as mock_thread:
            from usbguard_gui.dbus_client import USBGuardClient

            mock_thread.return_value = MagicMock()
            client = USBGuardClient()
            client.connect()

            client.stop()

            mock_thread.return_value.stop.assert_called_once()
            mock_thread.return_value.wait.assert_called_once()

    def test_connected_property_deferred_to_thread(self):
        """Test that connected property is deferred to thread."""
        with patch("usbguard_gui.dbus_client._DBusThread") as mock_thread:
            from usbguard_gui.dbus_client import USBGuardClient

            mock_instance = MagicMock()
            mock_instance.is_connected = True
            mock_thread.return_value = mock_instance

            client = USBGuardClient()
            client.connect()

            assert client.connected is True
            mock_instance.is_connected = False
            assert client.connected is False


class TestScreensaverMonitorAsyncAPI:
    """Verify the screensaver monitor async API."""

    def test_lock_method_exists(self):
        """Test that lock() method exists."""
        with patch("usbguard_gui.screensaver._ScreensaverThread"):
            from usbguard_gui.screensaver import ScreensaverMonitor

            monitor = ScreensaverMonitor()
            assert hasattr(monitor, "lock")

    def test_stop_method_exists(self):
        """Test that stop() method exists for cleanup."""
        with patch("usbguard_gui.screensaver._ScreensaverThread") as mock_thread:
            from usbguard_gui.screensaver import ScreensaverMonitor

            mock_thread.return_value = MagicMock()
            monitor = ScreensaverMonitor()
            monitor.connect()

            monitor.stop()

            mock_thread.return_value.stop.assert_called_once()
            mock_thread.return_value.wait.assert_called_once()

    def test_has_active_changed_signal(self):
        """Test that monitor has active_changed signal."""
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        assert hasattr(monitor, "active_changed")

    def test_has_inhibit_changed_signal(self):
        """Monitor must expose an inhibit_changed signal so the app can react to it."""
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        assert hasattr(monitor, "inhibit_changed")

    def test_inhibited_property_defaults_false(self):
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        assert monitor.inhibited is False

    def test_inhibited_property_follows_thread_signal(self):
        from usbguard_gui.screensaver import ScreensaverMonitor

        with patch("usbguard_gui.screensaver._ScreensaverThread") as mock_cls:
            from PyQt6.QtCore import QObject, pyqtSignal

            class MockThread(QObject):
                connected = pyqtSignal(bool)
                active_changed = pyqtSignal(bool)
                inhibit_changed = pyqtSignal(bool)
                lock_confirmed = pyqtSignal(bool)

                def start(self):
                    pass

                def stop(self):
                    pass

                def wait(self):
                    pass

                def lock(self):
                    pass

            mock_cls.return_value = MockThread()
            monitor = ScreensaverMonitor()
            monitor.connect()

            assert monitor.inhibited is False
            mock_cls.return_value.inhibit_changed.emit(True)
            assert monitor.inhibited is True
            mock_cls.return_value.inhibit_changed.emit(False)
            assert monitor.inhibited is False


class TestScreensaverStopBoundedWait:
    """ScreensaverMonitor.stop() must not wait forever for the worker thread:
    a worker stuck in MessageBus.connect() would hang _quit() indefinitely,
    so the wait is bounded with terminate() as the last-resort fallback."""

    def _monitor_with_thread(self, thread):
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        monitor._thread = thread
        return monitor

    def test_stop_waits_with_bounded_timeout(self):
        from usbguard_gui.screensaver import _THREAD_STOP_TIMEOUT_MS

        thread = MagicMock()
        thread.wait.return_value = True
        monitor = self._monitor_with_thread(thread)

        monitor.stop()

        thread.stop.assert_called_once_with()
        thread.wait.assert_called_once_with(_THREAD_STOP_TIMEOUT_MS)
        thread.terminate.assert_not_called()
        assert monitor._thread is None

    def test_stop_terminates_when_wait_times_out(self):
        from usbguard_gui.screensaver import _THREAD_STOP_TIMEOUT_MS

        thread = MagicMock()
        thread.wait.return_value = False
        monitor = self._monitor_with_thread(thread)

        monitor.stop()

        thread.stop.assert_called_once_with()
        thread.wait.assert_called_once_with(_THREAD_STOP_TIMEOUT_MS)
        thread.terminate.assert_called_once_with()
        assert monitor._thread is None


class TestScreensaverConnectionState:
    """The monitor must expose lock availability (connected /
    connection_changed) so the app can disable all allow/deny functionality
    when screen locking is unavailable instead of letting lock() no-op
    silently."""

    def test_has_connection_changed_signal(self):
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        assert hasattr(monitor, "connection_changed")

    def test_connected_defaults_false(self):
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        assert monitor.connected is False

    def test_connected_follows_thread_signal(self):
        from PyQt6.QtCore import QObject, pyqtSignal

        from usbguard_gui.screensaver import ScreensaverMonitor

        with patch("usbguard_gui.screensaver._ScreensaverThread") as mock_cls:

            class MockThread(QObject):
                connected = pyqtSignal(bool)
                active_changed = pyqtSignal(bool)
                inhibit_changed = pyqtSignal(bool)
                lock_confirmed = pyqtSignal(bool)

                def start(self):
                    pass

                def stop(self):
                    pass

                def wait(self, timeout=None):
                    pass

                def lock(self):
                    pass

            mock_cls.return_value = MockThread()
            monitor = ScreensaverMonitor()
            monitor.connect()

            events: list[bool] = []
            monitor.connection_changed.connect(lambda v: events.append(v))

            mock_cls.return_value.connected.emit(True)
            assert monitor.connected is True
            assert events == [True]

            mock_cls.return_value.connected.emit(False)
            assert monitor.connected is False
            assert events == [True, False]


class TestScreensaverNameOwnerChangedHandler:
    """_on_name_owner_changed must react only to the ScreenSaver bus name,
    emitting connected(False) until the current owner's state is confirmed
    — so a screen-locker crash/restart is detected immediately instead
    of only on the next lock()/GetActive call that happens to fail."""

    def test_ignores_other_names(self):
        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        emitted: list[bool] = []
        thread.connected.connect(lambda v: emitted.append(v))

        thread._on_name_owner_changed("org.example.Other", "", ":1.42")

        assert emitted == []

    def test_service_appearance_waits_for_confirmed_state(self):
        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        emitted: list[bool] = []
        thread.connected.connect(lambda v: emitted.append(v))

        thread._on_name_owner_changed("org.freedesktop.ScreenSaver", "", ":1.42")

        assert emitted == [False]

    def test_service_disappearance_emits_connected_false(self):
        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        emitted: list[bool] = []
        thread.connected.connect(lambda v: emitted.append(v))

        thread._on_name_owner_changed("org.freedesktop.ScreenSaver", ":1.42", "")

        assert emitted == [False]


class TestScreensaverReappearanceReseedsActive:
    """When the ScreenSaver name re-appears on the bus, the cached active
    state must be re-seeded via GetActive: no ActiveChanged signals reach
    the app while the service is down, so the screen could have
    locked/unlocked in the meantime and _active would otherwise stay
    stale (e.g. the app would keep believing the screen is unlocked
    after a locker restart that happened while it was locked)."""

    def test_reappearance_refetches_active(self, qapp, qtbot, mocker) -> None:
        import usbguard_gui.screensaver as sa

        state: dict = {
            "active": False,
            "get_active_calls": 0,
            "name_owner_handler": None,
        }

        class FakeProxy:
            def on_active_changed(self, handler):
                pass

            async def call_get_active(self, flags=MessageFlag.NONE):
                state["get_active_calls"] += 1
                return state["active"]

            async def call_lock(self):
                pass

        class FakeDBusProxy:
            def on_name_owner_changed(self, handler):
                state["name_owner_handler"] = handler

        class FakeLogindProxy:
            async def call_list_inhibitors(self):
                return []

        class FakeProxyObject:
            def __init__(self, bus_name: str) -> None:
                self._bus_name = bus_name

            def get_interface(self, name: str):
                if self._bus_name == sa.DBUS_BUS_NAME:
                    return FakeDBusProxy()
                if self._bus_name == sa.SCREENSAVER_BUS_NAME:
                    return FakeProxy()
                return FakeLogindProxy()

        class FakeBus:
            def get_proxy_object(self, bus_name, path, introspection):
                return FakeProxyObject(bus_name)

            async def introspect(self, bus_name, path):
                return "<node/>"

            def disconnect(self):
                pass

        class FakeMessageBus:
            def __init__(self, bus_type=None, **kwargs):
                self._bus_type = bus_type

            async def connect(self):
                return FakeBus()

        mocker.patch.object(sa, "MessageBus", FakeMessageBus)

        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        active_events: list[bool] = []
        thread.active_changed.connect(lambda v: active_events.append(v))
        thread.start()

        # Initial connect seeds active=False from the first GetActive.
        qtbot.waitUntil(lambda: state["name_owner_handler"] is not None, timeout=5000)
        qtbot.waitUntil(lambda: state["get_active_calls"] >= 1, timeout=5000)
        assert active_events == [False]

        # The screen locks while the service is down: no ActiveChanged
        # signal reaches the app.
        state["active"] = True

        # The service disappears... the cached state must be re-fetched
        # when it comes back, not left at the stale False.
        state["name_owner_handler"](sa.SCREENSAVER_BUS_NAME, ":1.42", "")
        state["name_owner_handler"](sa.SCREENSAVER_BUS_NAME, "", ":1.43")

        qtbot.waitUntil(lambda: len(active_events) >= 2, timeout=5000)
        thread.stop()
        assert thread.wait(2000)

        assert state["get_active_calls"] >= 2
        assert active_events[-1] is True
        assert thread._active is True


class TestScreensaverStateFreshness:
    """Late queries must not reintroduce a stale lock state or service owner."""

    def test_disconnect_invalidates_active_without_reporting_an_unlock(self):
        from usbguard_gui.screensaver import ScreensaverMonitor

        monitor = ScreensaverMonitor()
        monitor._on_active_changed(True)
        events = []
        monitor.active_changed.connect(events.append)

        monitor._on_connected(False)

        assert not monitor.active
        assert events == []

    def test_a_departed_owners_query_cannot_restore_availability(self):
        import asyncio

        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME, _ScreensaverThread

        async def scenario():
            thread = _ScreensaverThread()
            entered = asyncio.Event()
            release = asyncio.Event()
            events = []
            thread.connected.connect(events.append)

            async def get_active():
                entered.set()
                await release.wait()
                return True

            thread._proxy = MagicMock(call_get_active=get_active)
            query = asyncio.create_task(thread._sync_active())
            await entered.wait()
            thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, ":old", "")
            release.set()
            await query
            assert events == [False]
            assert not thread.active

        asyncio.run(scenario())

    def test_a_newer_unlock_signal_outranks_a_delayed_locked_query(self):
        import asyncio

        from usbguard_gui.screensaver import _ScreensaverThread

        async def scenario():
            thread = _ScreensaverThread()
            entered = asyncio.Event()
            release = asyncio.Event()

            async def get_active():
                entered.set()
                await release.wait()
                return True

            thread._proxy = MagicMock(call_get_active=get_active)
            query = asyncio.create_task(thread._sync_active())
            await entered.wait()
            thread._on_active_changed(False)
            release.set()
            await query
            assert not thread.active

        asyncio.run(scenario())


class TestScreensaverRecoversAfterAFailedCall:
    """One failed call must not switch the automatic HID flow off for the session.

    The main loop asks the locker again (end to end in
    test_screensaver_integration.py); these tests pin what is reported around it.
    """

    @staticmethod
    def _thread(**calls):
        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        thread._proxy = MagicMock(**calls)
        events: list[tuple[str, bool]] = []
        thread.connected.connect(lambda value: events.append(("connected", value)))
        thread.active_changed.connect(lambda value: events.append(("active", value)))
        return thread, events

    @pytest.mark.parametrize("error", [DBusError("org.example.Error", "busy"), TimeoutError(), OSError("gone")])
    def test_any_failed_lock_reports_unavailable(self, error) -> None:
        thread, events = self._thread(call_lock=AsyncMock(side_effect=error))

        asyncio.run(thread._do_lock())

        assert events == [("connected", False)]

    def test_any_failed_query_reports_unavailable(self) -> None:
        thread, events = self._thread(call_get_active=AsyncMock(side_effect=OSError("gone")))

        asyncio.run(thread._sync_active())

        assert events == [("connected", False)]

    def test_a_late_lock_is_reported_behind_a_working_locker(self) -> None:
        """A lock slower than the call timeout still lets the new keyboard type
        the password: the locker counts as available again before the lock shows."""
        thread, events = self._thread(call_lock=AsyncMock(side_effect=TimeoutError()))
        asyncio.run(thread._do_lock())

        thread._on_active_changed(True)

        assert events == [("connected", False), ("connected", True), ("active", True)]

    def test_a_lock_that_worked_is_not_a_failure(self) -> None:
        """The screen locked and only the answer to Lock() is missing."""
        thread, events = self._thread()

        async def lock_without_an_answer():
            thread._on_active_changed(True)
            raise TimeoutError

        thread._proxy.call_lock = lock_without_an_answer
        asyncio.run(thread._do_lock())

        assert events == [("active", True)]

    @pytest.mark.parametrize("locked", [True, False])
    def test_a_lock_without_an_effect_is_asked_about(self, locked) -> None:
        """KDE with the lock_screen action forbidden reports success and does nothing."""
        thread, events = self._thread()

        async def lock():
            if locked:
                thread._on_active_changed(True)

        thread._proxy.call_lock = lock
        asyncio.run(thread._do_lock())

        assert (thread._probe_at is None) is locked
        assert events[-1] == ("connected", True)

    def test_a_new_owner_is_not_trusted_for_an_old_failure(self) -> None:
        """After a restart only the new owner's GetActive restores availability."""
        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME

        thread, events = self._thread(call_lock=AsyncMock(side_effect=TimeoutError()))
        asyncio.run(thread._do_lock())
        thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, ":old", ":new")

        thread._on_active_changed(True)

        assert ("connected", True) not in events

    @pytest.mark.parametrize("answer", [True, False])
    def test_a_lock_before_the_first_answer_of_a_new_owner_waits(self, answer) -> None:
        """The app holds a keyboard back while locking counts as unavailable, so a
        lock reported too early would leave the only keyboard blocked behind it."""
        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME

        thread, events = self._thread()

        async def get_active():
            thread._on_active_changed(True)
            assert events == [("connected", False)]
            return answer

        thread._proxy.call_get_active = get_active
        thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, "", ":new")
        asyncio.run(thread._sync_active())

        assert events == [("connected", False), ("connected", True), ("active", True)]
        assert thread.active

    def test_an_unlock_before_the_first_answer_is_reported_at_once(self) -> None:
        """What was allowed behind the lock must not stay live until the locker answers."""
        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME

        thread, events = self._thread()

        async def get_active():
            thread._on_active_changed(True)
            thread._on_active_changed(False)
            assert events == [("connected", False), ("active", False)]
            return True

        thread._proxy.call_get_active = get_active
        thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, "", ":new")
        asyncio.run(thread._sync_active())

        assert events == [("connected", False), ("active", False), ("connected", True)]
        assert not thread.active

    def test_a_newer_answer_outranks_a_lock_that_waited(self) -> None:
        """The screen was unlocked again while the locker did not answer."""
        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME

        thread, events = self._thread()

        async def lock_without_an_answer():
            thread._on_active_changed(True)
            raise TimeoutError

        thread._proxy.call_get_active = lock_without_an_answer
        thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, "", ":new")
        asyncio.run(thread._sync_active())
        thread._proxy.call_get_active = AsyncMock(return_value=False)
        asyncio.run(thread._sync_active())

        assert events == [("connected", False)] * 2 + [("connected", True), ("active", False)]

    def test_a_lock_seen_before_a_restart_is_not_reported_after_it(self) -> None:
        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME

        thread, events = self._thread(call_get_active=AsyncMock(return_value=False))
        thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, "", ":second")
        thread._on_active_changed(True)
        thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, ":second", ":third")
        asyncio.run(thread._sync_active())

        assert events == [("connected", False)] * 2 + [("connected", True), ("active", False)]

    def test_a_departed_owners_failure_says_nothing_about_the_new_one(self) -> None:
        from usbguard_gui.screensaver import SCREENSAVER_BUS_NAME

        thread, events = self._thread(call_get_active=AsyncMock(return_value=False))

        async def lock_while_the_owner_changes():
            thread._on_name_owner_changed(SCREENSAVER_BUS_NAME, ":old", ":new")
            await thread._sync_active()
            raise DBusError("org.freedesktop.DBus.Error.NoReply", "the old owner left")

        thread._proxy.call_lock = lock_while_the_owner_changes
        asyncio.run(thread._do_lock())

        assert ("connected", True) in events
        assert events[-1] != ("connected", False)


class TestConfirmingALock:
    """An active screen is turned into a real lock before anyone relies on it."""

    @staticmethod
    def _thread(*, active_for: float = 60.0, active: bool = True, service: int = 0, lock=None, get_active=None):
        """A worker whose screen became active `active_for` seconds ago."""
        from usbguard_gui.screensaver import _SCREENSAVER_SERVICES, _ScreensaverThread

        thread = _ScreensaverThread()
        thread._service = _SCREENSAVER_SERVICES[service]
        calls: list[str] = []

        async def call_lock(*args):
            calls.append("Lock")
            if lock is not None:
                await lock()

        async def call_get_active():
            calls.append("GetActive")
            return active if get_active is None else await get_active()

        thread._proxy = MagicMock(call_lock=call_lock, call_get_active=call_get_active)
        thread._on_active_changed(True)
        thread._active_since -= active_for
        events: list[tuple[str, bool]] = []
        thread.connected.connect(lambda value: events.append(("connected", value)))
        thread.active_changed.connect(lambda value: events.append(("active", value)))
        thread.lock_confirmed.connect(lambda value: events.append(("confirmed", value)))
        return thread, events, calls

    def test_the_lock_is_asked_for_before_the_state(self) -> None:
        """The answer to GetActive then proves that Lock() was handled."""
        thread, events, calls = self._thread()

        asyncio.run(thread._do_confirm_lock())

        assert calls == ["Lock", "GetActive"]
        assert events == [("confirmed", True)]

    def test_a_confirmed_lock_is_not_asked_for_again(self) -> None:
        thread, events, calls = self._thread()

        asyncio.run(thread._do_confirm_lock())
        asyncio.run(thread._do_confirm_lock())

        assert calls == ["Lock", "GetActive", "GetActive"]
        assert events == [("confirmed", True)] * 2

    def test_the_apps_own_lock_needs_no_second_one(self) -> None:
        """Otherwise the new keyboard misses the first letters of the password."""
        async def lock():
            thread._on_active_changed(True)

        thread, events, calls = self._thread(lock=lock)
        thread._on_active_changed(False)
        asyncio.run(thread._do_lock())
        calls.clear()
        events.clear()

        asyncio.run(thread._do_confirm_lock())

        assert calls == ["GetActive"]
        assert events == [("confirmed", True)]

    def test_an_idle_lock_after_a_failed_one_is_not_the_apps_own(self) -> None:
        thread, _events, calls = self._thread(lock=AsyncMock(side_effect=OSError("busy")))
        thread._on_active_changed(False)
        asyncio.run(thread._do_lock())
        thread._on_active_changed(True)
        thread._active_since -= 60
        calls.clear()

        asyncio.run(thread._do_confirm_lock())

        assert calls == ["Lock", "GetActive"]

    def test_an_idle_lock_after_one_without_an_effect_is_not_the_apps_own(self) -> None:
        """KDE answers a forbidden Lock() with success, and its idle lock has a grace period."""
        thread, _events, calls = self._thread()
        thread._on_active_changed(False)
        asyncio.run(thread._do_lock())
        thread._on_active_changed(True)
        thread._active_since -= 60
        calls.clear()

        asyncio.run(thread._do_confirm_lock())

        assert calls == ["Lock", "GetActive"]

    def test_a_new_activation_is_confirmed_anew(self) -> None:
        thread, _events, calls = self._thread()
        asyncio.run(thread._do_confirm_lock())
        thread._on_active_changed(False)
        thread._on_active_changed(True)
        thread._active_since -= 60
        calls.clear()

        asyncio.run(thread._do_confirm_lock())

        assert calls == ["Lock", "GetActive"]

    def test_a_locker_that_never_answers_lock_is_confirmed(self) -> None:
        """Older MATE locks and sends no reply."""
        thread, events, _calls = self._thread(lock=lambda: asyncio.sleep(3600))

        asyncio.run(asyncio.wait_for(thread._do_confirm_lock(), timeout=5))

        assert events == [("confirmed", True)]

    def test_a_refused_lock_is_not_confirmed(self) -> None:
        thread, events, _calls = self._thread(lock=AsyncMock(side_effect=DBusError("org.example.Error", "no")))

        asyncio.run(thread._do_confirm_lock())

        assert events == [("confirmed", False)]

    def test_a_late_refusal_counts_too(self) -> None:
        """A locker may answer GetActive before it has finished with Lock()."""
        async def refuse_late():
            await asyncio.sleep(0.1)
            raise DBusError("org.example.Error", "no")

        thread, events, _calls = self._thread(lock=refuse_late)

        asyncio.run(thread._do_confirm_lock())

        assert events == [("confirmed", False)]

    def test_a_screen_that_just_became_active_gets_time(self, monkeypatch) -> None:
        import time

        monkeypatch.setattr("usbguard_gui.screensaver._LOCK_SETTLE_TIME", 0.3)
        sent: list[float] = []

        async def lock():
            sent.append(time.monotonic())

        thread, events, _calls = self._thread(active_for=0, lock=lock)

        asyncio.run(thread._do_confirm_lock())

        assert sent[0] - thread._active_since >= 0.2
        assert events == [("confirmed", True)]

    def test_an_unlock_while_waiting_never_locks_again(self, monkeypatch) -> None:
        """The user came back: asking now would lock the screen in their face."""
        monkeypatch.setattr("usbguard_gui.screensaver._LOCK_SETTLE_TIME", 0.3)
        thread, events, calls = self._thread(active_for=0)

        async def unlock_meanwhile():
            confirm = asyncio.ensure_future(thread._do_confirm_lock())
            await asyncio.sleep(0.1)
            thread._on_active_changed(False)
            await confirm

        asyncio.run(unlock_meanwhile())

        assert calls == []
        assert events == [("active", False)]

    def test_an_unlocked_screen_is_never_locked(self) -> None:
        """The request can cross an unlock that the GUI has not seen yet."""
        thread, events, calls = self._thread()
        thread._on_active_changed(False)
        events.clear()

        asyncio.run(thread._do_confirm_lock())

        assert (calls, events) == ([], [])

    def test_a_change_during_the_question_outranks_the_answer(self) -> None:
        thread, events, _calls = self._thread()

        async def unlock_then_answer():
            thread._on_active_changed(False)
            return True

        thread._proxy.call_get_active = unlock_then_answer
        asyncio.run(thread._do_confirm_lock())

        assert events == [("active", False)]

    def test_a_missed_unlock_is_reported(self) -> None:
        thread, events, _calls = self._thread(active=False)

        asyncio.run(thread._do_confirm_lock())

        assert events == [("active", False)]

    def test_a_locker_that_does_not_answer_is_a_failure(self) -> None:
        """The main loop asks it again, and the keyboard keeps waiting."""
        thread, events, _calls = self._thread(get_active=AsyncMock(side_effect=TimeoutError()))

        asyncio.run(thread._do_confirm_lock())

        assert events == [("connected", False)]
        assert thread._probe_at is not None

    @staticmethod
    def _logind(*answers):
        from dbus_fast import Message, MessageType, Variant

        replies = [answer if isinstance(answer, Exception) else
                   Message(message_type=MessageType.METHOD_RETURN, reply_serial=1, signature="v",
                           body=[Variant("b", answer)]) for answer in answers]
        return MagicMock(call=AsyncMock(side_effect=replies))

    @pytest.mark.parametrize(("answers", "confirmed"), [
        ([True], True), ([False, True], True), ([False] * 50, False), ([OSError("gone")], False), (None, False),
    ], ids=["locked", "locked late", "never locked", "logind fails", "no logind"])
    def test_gnome_needs_the_locked_hint(self, answers, confirmed, monkeypatch) -> None:
        """GNOME's Lock() also succeeds when a setting prevents the lock."""
        monkeypatch.setattr("usbguard_gui.screensaver._LOCKED_HINT_TIMEOUT", 0.3)
        thread, events, _calls = self._thread(service=1)
        thread._system_bus = None if answers is None else self._logind(*answers)

        asyncio.run(thread._do_confirm_lock())

        assert events == [("confirmed", confirmed)]

    def test_every_question_to_logind_is_a_new_message(self, monkeypatch) -> None:
        """dbus-fast keeps the serial of a message, and D-Bus wants one per call."""
        thread, _events, _calls = self._thread(service=1)
        thread._system_bus = self._logind(False, True)

        asyncio.run(thread._do_confirm_lock())

        first, second = (call.args[0] for call in thread._system_bus.call.call_args_list)
        assert first is not second

    def test_only_gnome_is_asked_for_the_hint(self) -> None:
        """The other lockers never set it, or set it in a grace period too."""
        from usbguard_gui.screensaver import _SCREENSAVER_SERVICES

        assert [s.bus_name for s in _SCREENSAVER_SERVICES if s.sets_locked_hint] == ["org.gnome.ScreenSaver"]

    @staticmethod
    def _xfconf(answer):
        from dbus_fast import Message, MessageType, Variant

        if isinstance(answer, str):
            answer = Message(message_type=MessageType.ERROR, reply_serial=1, error_name=answer, signature="s",
                             body=["no"])
        elif isinstance(answer, bool | int):
            answer = Message(message_type=MessageType.METHOD_RETURN, reply_serial=1, signature="v",
                             body=[Variant("b" if isinstance(answer, bool) else "i", answer)])
        return MagicMock(call=AsyncMock(side_effect=[answer]))

    @pytest.mark.parametrize(("answer", "confirmed"), [
        (True, True), (False, False), ("org.xfce.Xfconf.Error.PropertyNotFound", True),
        ("org.freedesktop.DBus.Error.ServiceUnknown", False), (1, False), (OSError("gone"), False),
        (TimeoutError(), False),
    ], ids=["on", "off", "never set", "no xfconf", "not a switch", "bus fails", "no answer"])
    def test_xfce_must_have_locking_turned_on(self, answer, confirmed) -> None:
        """Xfce ignores Lock() without an error otherwise, and stays active with a blank screen."""
        thread, events, calls = self._thread(service=4)
        thread._bus = self._xfconf(answer)

        asyncio.run(thread._do_confirm_lock())

        assert calls == ["Lock", "GetActive"]
        assert events == [("confirmed", confirmed)]
        assert thread._bus.call.call_args.args[0].body == ["xfce4-screensaver", "/lock/enabled"]

    def test_only_xfce_has_the_switch(self) -> None:
        from usbguard_gui.screensaver import _SCREENSAVER_SERVICES

        assert [s.bus_name for s in _SCREENSAVER_SERVICES if s.lock_switch] == ["org.xfce.ScreenSaver"]


class TestScreensaverThreadRetry:
    """_ScreensaverThread must retry connecting while the session bus /
    ScreenSaver service is unavailable instead of giving up forever:
    the screen locker may start after the app does."""

    def _fake_stack(self, mocker, fail_times: int):
        """Patch MessageBus in the screensaver module with a fake that fails
        the first `fail_times` connect() calls, then succeeds and serves a
        working ScreenSaver + logind proxy."""
        import usbguard_gui.screensaver as sa

        state = {"attempts": 0}

        class FakeProxy:
            def on_active_changed(self, handler):
                pass

            async def call_get_active(self, flags=MessageFlag.NONE):
                return False

            async def call_lock(self):
                pass

        class FakeDBusProxy:
            def on_name_owner_changed(self, handler):
                pass

        class FakeLogindProxy:
            async def call_list_inhibitors(self):
                return []

        class FakeProxyObject:
            def __init__(self, bus_name: str) -> None:
                self._bus_name = bus_name

            def get_interface(self, name: str):
                if self._bus_name == sa.DBUS_BUS_NAME:
                    return FakeDBusProxy()
                if self._bus_name == sa.SCREENSAVER_BUS_NAME:
                    return FakeProxy()
                return FakeLogindProxy()

        class FakeBus:
            def __init__(self, kind: str) -> None:
                self._kind = kind
                self.disconnected = False

            def get_proxy_object(self, bus_name, path, introspection):
                return FakeProxyObject(bus_name)

            async def introspect(self, bus_name, path):
                return "<node/>"

            def disconnect(self):
                self.disconnected = True

        class FakeMessageBus:
            def __init__(self, bus_type=None, **kwargs):
                self._bus_type = bus_type

            async def connect(self):
                state["attempts"] += 1
                if state["attempts"] <= fail_times:
                    raise OSError("no session bus")
                # SYSTEM bus (logind) is served with kind "logind".
                kind = "logind" if self._bus_type == sa.BusType.SYSTEM else "screensaver"
                return FakeBus(kind)

        mocker.patch.object(sa, "MessageBus", FakeMessageBus)
        mocker.patch.object(sa, "_CONNECT_RETRY_INTERVAL", 0.05)
        return state

    def test_retries_until_service_available(self, qapp, qtbot, mocker) -> None:
        self._fake_stack(mocker, fail_times=2)
        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        events: list[bool] = []
        thread.connected.connect(lambda v: events.append(v))
        thread.start()

        # Wait for the actual connected(True) emission, not just the attempt
        # count: attempts is incremented before connect() resolves, and
        # there's a `self._running` check between the successful connect and
        # the emit — stopping the thread as soon as attempts hits 3 can race
        # ahead of that emit and make it never happen.
        qtbot.waitUntil(lambda: True in events, timeout=5000)
        thread.stop()
        assert thread.wait(2000)

        # Failed probes reported disconnected, success reported connected.
        assert events.count(False) >= 2
        assert events[-1] is True

    def test_stop_during_retry_exits_thread(self, qapp, qtbot, mocker) -> None:
        """stop() must be honoured while the thread is stuck in the retry loop."""
        self._fake_stack(mocker, fail_times=10_000)
        from usbguard_gui.screensaver import _ScreensaverThread

        thread = _ScreensaverThread()
        thread.start()
        # Give it a moment to enter the retry loop, then stop it.
        qtbot.waitUntil(lambda: thread.isRunning(), timeout=5000)
        thread.stop()
        assert thread.wait(2000)


class TestScreenSaverRegistry:
    """Every known locker is described once, with the right D-Bus
    coordinates and Lock() signature."""

    @pytest.mark.parametrize("bus_name, path, iface, lock_takes_message", [
        ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver", "org.freedesktop.ScreenSaver", False),
        ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver", False),
        ("org.cinnamon.ScreenSaver", "/org/cinnamon/ScreenSaver", "org.cinnamon.ScreenSaver", True),
        ("org.mate.ScreenSaver", "/org/mate/ScreenSaver", "org.mate.ScreenSaver", False),
        ("org.xfce.ScreenSaver", "/org/xfce/ScreenSaver", "org.xfce.ScreenSaver", False),
    ])
    def test_entry(self, bus_name, path, iface, lock_takes_message):
        import usbguard_gui.screensaver as sa

        service = next(s for s in sa._SCREENSAVER_SERVICES if s.bus_name == bus_name)
        assert service.path == path
        assert service.interface == iface
        assert service.lock_takes_message is lock_takes_message
        assert f'interface name="{iface}"' in service.introspection

    def test_freedesktop_is_preferred(self):
        import usbguard_gui.screensaver as sa

        assert sa._SCREENSAVER_SERVICES[0].bus_name == sa.SCREENSAVER_BUS_NAME


class TestScreensaverServiceFallback:
    """Desktop lockers expose the same API under different bus names.
    The thread must fall back to them, while still preferring the
    freedesktop service wherever that one really answers."""

    def _probe(self, available: set[str], not_supported: set[str] | None = None,
               hanging: set[str] | None = None):
        """Run _find_service against fake services; only names in
        `available` answer GetActive.  Returns (thread, result, state)."""
        import asyncio

        from dbus_fast import DBusError

        from usbguard_gui.screensaver import _ScreensaverThread

        not_supported = not_supported or set()
        hanging = hanging or set()
        state: dict = {"subscribed": {}, "probed": []}

        class FakeProxy:
            def __init__(self, bus_name: str) -> None:
                self._bus_name = bus_name

            def on_active_changed(self, handler):
                state["subscribed"][self._bus_name] = handler

            def off_active_changed(self, handler):
                del state["subscribed"][self._bus_name]

            async def call_get_active(self, flags=MessageFlag.NONE):
                state["probed"].append(self._bus_name)
                if self._bus_name in hanging:
                    await asyncio.Event().wait()
                if self._bus_name in not_supported:
                    raise DBusError("org.freedesktop.DBus.Error.NotSupported", "not implemented")
                if self._bus_name not in available:
                    raise OSError(f"{self._bus_name} not provided")
                return False

        class FakeProxyObject:
            def __init__(self, bus_name: str, path: str) -> None:
                self._bus_name = bus_name
                state.setdefault("paths", {})[bus_name] = path

            def get_interface(self, name: str):
                state.setdefault("ifaces", {})[self._bus_name] = name
                return FakeProxy(self._bus_name)

        class FakeBus:
            def get_proxy_object(self, bus_name, path, introspection):
                return FakeProxyObject(bus_name, path)

        thread = _ScreensaverThread()

        async def scenario():
            try:
                service, proxy = await thread._find_service(FakeBus(), MessageFlag.NONE)
                thread._use_service(service, proxy)
                return proxy
            except Exception as e:
                return e

        return thread, asyncio.run(scenario()), state

    @pytest.mark.parametrize("bus_name, path, iface", [
        ("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", "org.gnome.ScreenSaver"),
        ("org.cinnamon.ScreenSaver", "/org/cinnamon/ScreenSaver", "org.cinnamon.ScreenSaver"),
        ("org.mate.ScreenSaver", "/org/mate/ScreenSaver", "org.mate.ScreenSaver"),
        ("org.xfce.ScreenSaver", "/org/xfce/ScreenSaver", "org.xfce.ScreenSaver"),
    ])
    def test_falls_back_to_desktop_locker(self, bus_name, path, iface):
        thread, result, state = self._probe({bus_name})

        assert not isinstance(result, Exception)
        assert thread._service_name == bus_name
        assert state["paths"][bus_name] == path
        assert state["ifaces"][bus_name] == iface
        # Only the service in use may feed ActiveChanged.
        assert list(state["subscribed"]) == [bus_name]

    def test_skips_not_supported_freedesktop_proxy(self):
        import usbguard_gui.screensaver as sa

        thread, result, state = self._probe(
            {sa.GNOME_SCREENSAVER_BUS_NAME},
            not_supported={sa.SCREENSAVER_BUS_NAME},
        )

        assert not isinstance(result, Exception)
        assert thread._service_name == sa.GNOME_SCREENSAVER_BUS_NAME
        assert state["probed"] == [sa.SCREENSAVER_BUS_NAME, sa.GNOME_SCREENSAVER_BUS_NAME]
        assert list(state["subscribed"]) == [sa.GNOME_SCREENSAVER_BUS_NAME]

    def test_skips_a_hanging_service(self, mocker):
        import usbguard_gui.screensaver as sa

        mocker.patch.object(sa, "_PROBE_TIMEOUT", 0.01)
        thread, result, state = self._probe(
            {sa.GNOME_SCREENSAVER_BUS_NAME},
            hanging={sa.SCREENSAVER_BUS_NAME},
        )

        assert not isinstance(result, Exception)
        assert thread._service_name == sa.GNOME_SCREENSAVER_BUS_NAME
        assert state["probed"] == [sa.SCREENSAVER_BUS_NAME, sa.GNOME_SCREENSAVER_BUS_NAME]
        assert list(state["subscribed"]) == [sa.GNOME_SCREENSAVER_BUS_NAME]

    def test_prefers_freedesktop_screensaver(self):
        import usbguard_gui.screensaver as sa

        thread, result, state = self._probe({sa.SCREENSAVER_BUS_NAME, sa.GNOME_SCREENSAVER_BUS_NAME})

        assert not isinstance(result, Exception)
        assert thread._service_name == sa.SCREENSAVER_BUS_NAME
        assert state["probed"] == [sa.SCREENSAVER_BUS_NAME]
        assert list(state["subscribed"]) == [sa.SCREENSAVER_BUS_NAME]

    def test_no_service_raises_with_every_candidate(self):
        import usbguard_gui.screensaver as sa

        _, result, state = self._probe(set())

        assert isinstance(result, Exception)
        for service in sa._SCREENSAVER_SERVICES:
            assert service.bus_name in str(result)
        assert state["subscribed"] == {}

    def test_name_owner_changes_track_the_service_in_use(self):
        import usbguard_gui.screensaver as sa

        thread, _, _ = self._probe({sa.GNOME_SCREENSAVER_BUS_NAME})
        emitted: list[bool] = []
        thread.connected.connect(lambda v: emitted.append(v))

        thread._on_name_owner_changed(sa.SCREENSAVER_BUS_NAME, "", ":1.42")
        assert emitted == []

        thread._on_name_owner_changed(sa.GNOME_SCREENSAVER_BUS_NAME, ":1.42", "")
        assert emitted == [False]


class TestLogindThatDoesNotAnswer:
    """The main loop also brings a failed locker back, so logind must not stop it."""

    @pytest.mark.parametrize("answer", [lambda: asyncio.sleep(3600), AsyncMock(side_effect=EOFError())],
                             ids=["hangs", "connection lost"])
    def test_the_poll_ends(self, answer, monkeypatch) -> None:
        from usbguard_gui.screensaver import _ScreensaverThread

        monkeypatch.setattr("usbguard_gui.screensaver._PROBE_TIMEOUT", 0.05)
        thread = _ScreensaverThread()
        thread._logind = MagicMock(call_list_inhibitors=answer)
        changes: list[bool] = []
        thread.inhibit_changed.connect(changes.append)

        asyncio.run(asyncio.wait_for(thread._check_inhibited(), timeout=5))

        assert changes == []

    @pytest.mark.parametrize("hangs", ["connect", "introspect"])
    def test_the_setup_ends(self, hangs, monkeypatch) -> None:
        from usbguard_gui import screensaver

        monkeypatch.setattr(screensaver, "_PROBE_TIMEOUT", 0.05)
        bus = MagicMock(introspect=AsyncMock(return_value="<node/>"))
        bus.connect = AsyncMock(return_value=bus)
        setattr(bus, hangs, lambda *_args: asyncio.sleep(3600))
        monkeypatch.setattr(screensaver, "MessageBus", lambda **_kwargs: bus)
        thread = screensaver._ScreensaverThread()

        asyncio.run(asyncio.wait_for(thread._setup_logind(), timeout=5))

        assert thread._logind is None


class TestReplacingALockerThatIsGone:
    """Another locker is used only when the first one has really left."""

    @staticmethod
    def _gone(find_service):
        import usbguard_gui.screensaver as sa

        thread = sa._ScreensaverThread()
        thread._bus = MagicMock()
        thread._proxy = MagicMock()
        thread._on_name_owner_changed(sa.SCREENSAVER_BUS_NAME, ":1.42", "")
        thread._find_service = find_service
        return thread

    def test_the_main_loop_looks_for_one_after_a_moment(self) -> None:
        thread = self._gone(AsyncMock())

        assert thread._service_gone is True
        assert thread._probe_at is not None

    def test_no_locker_is_started_for_it(self) -> None:
        find_service = AsyncMock(side_effect=RuntimeError("none"))
        thread = self._gone(find_service)

        asyncio.run(thread._replace_service())

        find_service.assert_awaited_once_with(thread._bus, MessageFlag.NO_AUTOSTART)
        assert thread._service_gone is True

    def test_the_first_locker_wins_when_it_returns_during_the_search(self) -> None:
        import usbguard_gui.screensaver as sa

        other = MagicMock()

        async def find_service(_bus, _flags):
            thread._on_name_owner_changed(sa.SCREENSAVER_BUS_NAME, "", ":1.43")
            return sa._SCREENSAVER_SERVICES[1], other

        thread = self._gone(find_service)
        first = thread._proxy

        asyncio.run(thread._replace_service())

        assert thread._proxy is first
        assert thread._service_name == sa.SCREENSAVER_BUS_NAME
        other.on_active_changed.assert_not_called()


class TestScreenSaverLockSignature:
    """Cinnamon's Lock() takes the away message; every other locker's does
    not.  Calling the wrong signature would raise and leave HID Allow gated
    even though the screen is lockable."""

    @pytest.mark.parametrize("bus_name, expected", [
        ("org.cinnamon.ScreenSaver", ("",)),
        ("org.gnome.ScreenSaver", ()),
        ("org.freedesktop.ScreenSaver", ()),
    ])
    def test_lock_arguments(self, bus_name, expected):
        import asyncio

        import usbguard_gui.screensaver as sa

        calls: list[tuple] = []

        class FakeProxy:
            async def call_lock(self, *args):
                calls.append(args)

        service = next(s for s in sa._SCREENSAVER_SERVICES if s.bus_name == bus_name)
        thread = sa._ScreensaverThread()
        thread._proxy = FakeProxy()
        thread._service = service

        asyncio.run(thread._do_lock())

        assert calls == [expected]

    def test_lock_timeout_reports_disconnected(self, mocker):
        import asyncio

        import usbguard_gui.screensaver as sa

        class HangingProxy:
            async def call_lock(self):
                await asyncio.Event().wait()

        mocker.patch.object(sa, "_CALL_TIMEOUT", 0.01)
        thread = sa._ScreensaverThread()
        thread._proxy = HangingProxy()
        thread._service = sa._SCREENSAVER_SERVICES[0]
        events: list[bool] = []
        thread.connected.connect(events.append)

        asyncio.run(thread._do_lock())

        assert events == [False]


class TestHasIdleBlockInhibitor:
    """Unit tests for the logind inhibitor filter."""

    def _f(self, inhibitors):
        from usbguard_gui.screensaver import _ScreensaverThread

        return _ScreensaverThread._has_idle_block_inhibitor(inhibitors)

    def test_empty_list(self):
        assert self._f([]) is False

    def test_none_input(self):
        assert self._f(None) is False

    def test_single_idle_block(self):
        assert self._f([("idle", "dnf", "updating system", "block", 0, 1234)]) is True

    def test_single_idle_delay(self):
        """delay mode does not hard-block, so should be ignored."""
        assert self._f([("idle", "gnome-session", "reason", "delay", 1000, 4321)]) is False

    def test_sleep_block_without_idle(self):
        assert self._f([("sleep:shutdown", "packagekit", "txn", "block", 0, 100)]) is False

    def test_composite_what_with_idle(self):
        assert self._f([("idle:sleep:shutdown", "dnf", "txn", "block", 0, 1)]) is True

    def test_multiple_inhibitors_one_matches(self):
        rows = [
            ("sleep", "who1", "w1", "block", 0, 1),
            ("handle-lid-switch", "who2", "w2", "block", 0, 2),
            ("idle", "who3", "w3", "block", 0, 3),
        ]
        assert self._f(rows) is True

    def test_multiple_inhibitors_none_match(self):
        rows = [
            ("sleep", "who1", "w1", "block", 0, 1),
            ("handle-lid-switch", "who2", "w2", "delay", 0, 2),
            ("shutdown", "who3", "w3", "block", 0, 3),
        ]
        assert self._f(rows) is False

    def test_malformed_row_skipped(self):
        rows = [
            (),  # too short
            ("idle", "ok", "ok", "block", 0, 1),
        ]
        assert self._f(rows) is True


class TestRecycleWorkerThread:
    """connect() recycles the previous worker on the Qt main thread, so the
    teardown must not block for the full THREAD_STOP_TIMEOUT_MS — a wedged worker
    would otherwise freeze the tray for 3 s on every backoff retry."""

    @staticmethod
    def _thread(*, exited_in_grace: bool, still_running: bool = False) -> MagicMock:
        thread = MagicMock()
        thread.wait.return_value = exited_in_grace
        thread.isRunning.return_value = still_running
        return thread

    def test_grace_period_is_shorter_than_the_quit_timeout(self) -> None:
        from usbguard_gui.dbus_common import RECYCLE_GRACE_MS, THREAD_STOP_TIMEOUT_MS

        assert RECYCLE_GRACE_MS < THREAD_STOP_TIMEOUT_MS

    def test_worker_that_exits_in_grace_is_deleted_without_a_timer(self) -> None:
        from usbguard_gui.dbus_common import RECYCLE_GRACE_MS, recycle_worker_thread

        thread = self._thread(exited_in_grace=True)
        with patch("usbguard_gui.dbus_common.QTimer.singleShot") as single_shot:
            recycle_worker_thread(thread, "Test", logging.getLogger(__name__))

        thread.stop.assert_called_once_with()
        thread.wait.assert_called_once_with(RECYCLE_GRACE_MS)
        thread.deleteLater.assert_called_once_with()
        single_shot.assert_not_called()
        thread.terminate.assert_not_called()

    def test_wedged_worker_is_deferred_instead_of_blocked_on(self) -> None:
        from usbguard_gui.dbus_common import RECYCLE_GRACE_MS, THREAD_STOP_TIMEOUT_MS, recycle_worker_thread

        thread = self._thread(exited_in_grace=False, still_running=True)
        with patch("usbguard_gui.dbus_common.QTimer.singleShot") as single_shot:
            recycle_worker_thread(thread, "Test", logging.getLogger(__name__))

        # Only the short grace wait happens inline — never the full quit timeout.
        thread.wait.assert_called_once_with(RECYCLE_GRACE_MS)
        assert THREAD_STOP_TIMEOUT_MS not in [c.args[0] for c in thread.wait.call_args_list]
        # Nothing is terminated while the UI thread is still inside recycle().
        thread.terminate.assert_not_called()
        thread.deleteLater.assert_not_called()

        single_shot.assert_called_once()
        assert single_shot.call_args.args[0] == THREAD_STOP_TIMEOUT_MS
        single_shot.call_args.args[1]()  # deferred teardown fires
        thread.terminate.assert_called_once_with()
        thread.deleteLater.assert_called_once_with()

    def test_deferred_teardown_does_not_terminate_a_worker_that_recovered(self) -> None:
        from usbguard_gui.dbus_common import recycle_worker_thread

        thread = self._thread(exited_in_grace=False, still_running=False)
        with patch("usbguard_gui.dbus_common.QTimer.singleShot") as single_shot:
            recycle_worker_thread(thread, "Test", logging.getLogger(__name__))

        single_shot.call_args.args[1]()
        thread.terminate.assert_not_called()
        thread.deleteLater.assert_called_once_with()


class TestConnectRecyclesWithoutBlocking:
    """Both facades must retire a previous worker through the non-blocking path,
    and ScreensaverMonitor must do it too — an un-retired screensaver thread keeps
    its own ActiveChanged subscription, so every lock/unlock would be delivered
    twice."""

    def test_client_connect_recycles_the_previous_worker(self) -> None:
        from usbguard_gui.dbus_client import USBGuardClient

        first, second = MagicMock(), MagicMock()
        with patch("usbguard_gui.dbus_client._DBusThread", side_effect=[first, second]), \
                patch("usbguard_gui.dbus_client.recycle_worker_thread") as recycle:
            client = USBGuardClient()
            client.connect()
            assert recycle.call_count == 0  # nothing to retire yet
            client.connect()

        recycle.assert_called_once_with(first, "D-Bus", ANY)
        assert client._thread is second

    def test_screensaver_monitor_connect_recycles_the_previous_worker(self) -> None:
        from usbguard_gui.screensaver import ScreensaverMonitor

        first, second = MagicMock(), MagicMock()
        with patch("usbguard_gui.screensaver._ScreensaverThread", side_effect=[first, second]), \
                patch("usbguard_gui.screensaver.recycle_worker_thread") as recycle:
            monitor = ScreensaverMonitor()
            monitor.connect()
            assert recycle.call_count == 0
            monitor.connect()

        recycle.assert_called_once_with(first, "Screensaver", ANY)
        assert monitor._thread is second
