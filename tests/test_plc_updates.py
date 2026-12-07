"""Verify ADS health, mixed updates, writes, and automatic routing."""

import asyncio
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pyads
from homeassistant.exceptions import ServiceValidationError

from custom_components.ads_multi import ads_connection
from custom_components.ads_multi.coordinator import AdsPlcCoordinator
from custom_components.ads_multi.number import AdsPlcNumber


class PlcUpdateTests(unittest.IsolatedAsyncioTestCase):
    """Use the actual Home Assistant coordinator with a simulated PLC."""

    def make_coordinator(self, *variables):
        hass = MagicMock(is_stopping=False)
        hass.loop = asyncio.get_running_loop()
        hass.async_add_executor_job = AsyncMock(
            side_effect=lambda job, *args: job(*args)
        )
        plc = MagicMock(spec=pyads.Connection)
        plc.read_state.return_value = (5, 0)
        plc.notification.side_effect = lambda _: lambda callback: callback
        plc.add_device_notification.return_value = (1, 2)
        plc.read_by_name.return_value = False
        with patch("homeassistant.helpers.frame.report_usage"):
            coordinator = AdsPlcCoordinator(
                hass,
                plc,
                "Test PLC",
                "192.0.2.10.1.1",
                list(variables),
                [],
                timedelta(seconds=30),
            )
        return coordinator, plc

    async def test_notifications_do_not_postpone_polling(self):
        coordinator, plc = self.make_coordinator(
            {"name": "poll", "type": "INT"},
            {"name": "push", "type": "BOOL", "async_read": True},
        )
        await coordinator.async_refresh()
        listener = MagicMock()
        remove_listener = coordinator.async_add_listener(listener)
        self.addCleanup(remove_listener)
        timer = coordinator._unsub_refresh
        self.assertIsNotNone(timer)

        notification = plc.add_device_notification.call_args.args[2]
        for value in (True, False, True):
            notification(1, "push", None, value)
            await asyncio.sleep(0)
            self.assertIs(coordinator._unsub_refresh, timer)
            self.assertIs(coordinator.data["push"], value)
        self.assertEqual(listener.call_count, 3)
        plc.read_by_name.side_effect = pyads.ADSError(1808)
        await coordinator.async_refresh()
        self.assertIsNone(coordinator.data["poll"])
        self.assertTrue(coordinator.last_update_success)

    async def test_async_only_connection_is_checked_and_recovers_subscriptions(self):
        coordinator, plc = self.make_coordinator(
            {"name": "push", "type": "BOOL", "async_read": True},
        )
        plc.read_state.side_effect = [(5, 0), pyads.ADSError(1861), (5, 0)]
        await coordinator.async_refresh()
        first_callback = plc.add_device_notification.call_args.args[2]
        await coordinator.async_refresh()
        self.assertFalse(coordinator.last_update_success)
        self.assertEqual(coordinator.active_async_subscription_count, 0)
        plc.del_device_notification.assert_not_called()

        plc.read_by_name.return_value = True
        await coordinator.async_refresh()
        self.assertTrue(coordinator.last_update_success)
        self.assertTrue(coordinator.data["push"])
        self.assertEqual(coordinator.active_async_subscription_count, 1)
        self.assertEqual(plc.read_state.call_count, 3)
        plc.del_device_notification.assert_called_once_with(1, 2)
        plc.close.assert_called_once()
        plc.open.assert_called_once()

        first_callback(1, "push", None, False)
        await asyncio.sleep(0)
        self.assertTrue(coordinator.data["push"])
        plc.add_device_notification.call_args.args[2](1, "push", None, False)
        await asyncio.sleep(0)
        self.assertFalse(coordinator.data["push"])

    async def test_poll_timeout_checks_connection_before_reading_other_symbols(self):
        coordinator, plc = self.make_coordinator(
            {"name": "first", "type": "INT"},
            {"name": "second", "type": "INT"},
        )
        await coordinator.async_refresh()
        plc.read_by_name.reset_mock(side_effect=True)
        plc.read_by_name.side_effect = pyads.ADSError(1861)
        plc.read_state.side_effect = [(5, 0), pyads.ADSError(1861)]
        await coordinator.async_refresh()
        self.assertFalse(coordinator.last_update_success)
        plc.read_by_name.assert_called_once_with("first", pyads.PLCTYPE_INT)

    async def test_write_and_notification_are_not_reverted_by_an_inflight_read(self):
        coordinator, plc = self.make_coordinator(
            {"name": "poll", "type": "INT"},
            {"name": "push", "type": "BOOL", "async_read": True},
        )
        await coordinator.async_refresh()
        reading = asyncio.Event()
        finish_read = asyncio.Event()

        async def submit(job, *args):
            result = job(*args)
            if job == coordinator._refresh_plc:
                reading.set()
                await finish_read.wait()
            return result

        coordinator.hass.async_add_executor_job.side_effect = submit
        refresh = asyncio.create_task(coordinator.async_refresh())
        await reading.wait()
        try:
            await coordinator.async_write_variable("poll", "INT", 42)
            await coordinator.async_write_variable("push", "BOOL", True)
            self.assertTrue(coordinator.data["push"])
            plc.add_device_notification.call_args.args[2](1, "push", None, False)
            await asyncio.sleep(0)
        finally:
            finish_read.set()
            await refresh

        self.assertEqual(coordinator.data, {"poll": 42, "push": False})
        await coordinator.async_write_variable("push", "BOOL", True)
        await coordinator.async_refresh()
        self.assertTrue(coordinator.data["push"])

    async def test_invalid_writes_are_rejected_before_io(self):
        coordinator, plc = self.make_coordinator()
        for var_type, value in (
            ("BYTE", 256),
            ("WORD", -1),
            ("DWORD", 4294967296),
            ("DINT", -2147483649),
            ("INT", 1.5),
            ("REAL", 1e40),
            ("REAL", float("inf")),
            ("LREAL", float("nan")),
            ("UNKNOWN", 1),
        ):
            with (
                self.subTest(var_type=var_type, value=value),
                self.assertRaises(ServiceValidationError),
            ):
                await coordinator.async_write_variable("symbol", var_type, value)
        plc.write_by_name.assert_not_called()
        await coordinator.async_write_variable("symbol", "BYTE", 255.0)
        plc.write_by_name.assert_called_once_with("symbol", 255, pyads.PLCTYPE_BYTE)

    async def test_number_limits_use_twin_cat_ranges_and_preserve_custom_limits(self):
        coordinator, _ = self.make_coordinator()
        entry = SimpleNamespace(entry_id="test")
        for settings, minimum, maximum in (
            ({"type": "BYTE"}, 0, 255),
            ({"type": "DINT"}, -2147483648, 2147483647),
            ({"type": "DWORD"}, 0, 4294967295),
            ({"type": "WORD", "min": 5, "max": 80}, 5, 80),
        ):
            number = AdsPlcNumber(coordinator, {"name": "value", **settings}, entry)
            self.assertEqual(
                (number.native_min_value, number.native_max_value), (minimum, maximum)
            )


class AutomaticRouteTests(unittest.TestCase):
    """Verify which addresses are passed to pyads without changing a route."""

    def test_plc_route_points_back_to_home_assistant(self):
        plc_ip = "192.0.2.10"
        sender_id = "192.0.2.20.1.1"
        with (
            patch.object(
                ads_connection, "resolve_local_ip", return_value="192.0.2.20"
            ) as local,
            patch.multiple(
                pyads,
                open_port=MagicMock(),
                close_port=MagicMock(),
                set_local_address=MagicMock(),
                add_route_to_plc=MagicMock(return_value=True),
            ),
        ):
            ads_connection.add_ads_route(
                "192.0.2.10.1.1", plc_ip, {"sender_ams": sender_id}
            )
            local.assert_called_once_with(plc_ip, fallback_to_target=False)
            self.assertEqual(
                pyads.add_route_to_plc.call_args.args[:3],
                (sender_id, "192.0.2.20", plc_ip),
            )
            local.reset_mock()
            ads_connection.add_ads_route(
                "192.0.2.10.1.1",
                plc_ip,
                {"sender_ams": sender_id, "route_host": "ha.example"},
            )
            local.assert_not_called()
            self.assertEqual(
                pyads.add_route_to_plc.call_args.args[:3],
                (sender_id, "ha.example", plc_ip),
            )
