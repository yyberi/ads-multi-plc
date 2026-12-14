"""Verify symbol discovery, configuration mappings, and panel permissions."""

import asyncio
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pyads
from homeassistant import loader
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntryChange,
    ConfigEntryState,
    ConfigEntries,
)
from homeassistant.const import EVENT_HOMEASSISTANT_START
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import frame
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pyads.symbol import AdsSymbol

from custom_components.ads_multi import async_setup, homekit_export
from custom_components.ads_multi.config_flow import AdsMultiOptionsFlow
from custom_components.ads_multi.const import DOMAIN
from custom_components.ads_multi.coordinator import AdsPlcCoordinator
from custom_components.ads_multi.helpers import entity_unique_id
from custom_components.ads_multi.light import AdsPlcLight
from custom_components.ads_multi.panel import _frontend_version
from custom_components.ads_multi.settings import (
    _entry_to_export_payload,
    _validate_import_payload,
)
from custom_components.ads_multi.symbols import PlcSymbol, read_symbol_catalog


def type_entry(name, kind="", *, children=(), dimensions=()):
    """Encode the fixed ADS data-type header and the variable-length fields."""
    data = b"\0".join((name.encode(), kind.encode(), b"", b""))
    data += b"".join(struct.pack("<iI", *bounds) for bounds in dimensions)
    data += b"".join(children)
    return (
        struct.pack(
            "<8I5H",
            42 + len(data),
            1,
            0,
            0,
            0,
            0,
            0,
            0,
            len(name),
            len(kind),
            0,
            len(dimensions),
            len(children),
        )
        + data
    )


def ads_symbol(plc, name, symbol_type):
    """Create the same pyads object that a symbol upload returns."""
    return AdsSymbol(
        plc=plc, name=name, index_group=0x4020, index_offset=0, symbol_type=symbol_type
    )


class SymbolDiscoveryTests(unittest.TestCase):
    def test_frontend_version_changes_when_a_dependency_changes(self):
        assets = Path(self.enterContext(TemporaryDirectory()))
        (assets / "plc-symbol-browser.js").write_text('import "./strings.js";')
        (assets / "strings.js").write_text('export const label = "old";')
        version = _frontend_version(assets)
        (assets / "strings.js").write_text('export const label = "new";')
        self.assertNotEqual(_frontend_version(assets), version)

    def test_expands_arrays_even_when_plc_only_uploads_parent_symbols(self):
        data_types = type_entry(
            "ST_Light",
            children=(
                type_entry("command", "BOOL"),
                type_entry("feedback", "BOOL"),
            ),
        )
        plc = Mock()
        plc.get_all_symbols.return_value = [
            ads_symbol(plc, "GVL.Lights", "ARRAY [-1..0,3..4] OF ST_Light"),
            ads_symbol(plc, "GVL.Lights[-1,3].feedback", "BYTE"),
        ]
        plc.read.side_effect = [
            struct.pack("<6I", 2, 0, 1, len(data_types), 0, 0),
            data_types,
        ]
        catalog = read_symbol_catalog(plc)
        self.assertEqual(catalog.symbols["GVL.Lights[-1,3]"].type, "ST_Light")
        self.assertEqual(
            catalog.symbols["GVL.Lights[0,4].command"].supported_type, "BOOL"
        )
        self.assertEqual(
            catalog.symbols["GVL.Lights[-1,3].feedback"].supported_type, "BYTE"
        )
        self.assertFalse(catalog.limited)

    def test_native_bool_fields_keep_their_type_when_plc_reports_byte_storage(self):
        types = (
            type_entry("BOOL", "BYTE"),
            type_entry("T_SWITCH", "BOOL"),
            type_entry(
                "FB_Dimmer",
                children=(
                    type_entry("bRemoteControl", "BOOL"),
                    type_entry("bState", "T_SWITCH"),
                    type_entry("nLevel", "BYTE"),
                ),
            ),
        )
        data = b"".join(types)
        plc = Mock()
        plc.get_all_symbols.return_value = [
            ads_symbol(plc, "LIGHTS.fbRoom", "FB_Dimmer"),
            ads_symbol(plc, "LIGHTS.states", "ARRAY [1..2] OF BOOL"),
        ]
        plc.read.side_effect = [
            struct.pack("<6I", 2, 0, len(types), len(data), 0, 0),
            data,
        ]
        symbols = read_symbol_catalog(plc).symbols
        self.assertEqual(symbols["LIGHTS.fbRoom.bRemoteControl"].supported_type, "BOOL")
        self.assertEqual(symbols["LIGHTS.fbRoom.bState"].supported_type, "BOOL")
        self.assertEqual(symbols["LIGHTS.fbRoom.nLevel"].supported_type, "BYTE")
        self.assertEqual(symbols["LIGHTS.states[1]"].supported_type, "BOOL")

    def test_scalar_aliases_preserve_declarations_and_resolve_for_forms(self):
        types = (
            type_entry("T_LEVEL", "BYTE"),
            type_entry("T_DIMMER", "t_level"),
            type_entry("T_LABEL", "STRING(40)"),
            type_entry("ST_Light", children=(type_entry("level", "T_DIMMER"),)),
        )
        data = b"".join(types)
        plc = Mock()
        plc.get_all_symbols.return_value = [
            ads_symbol(plc, "GVL.Level", "T_LEVEL"),
            ads_symbol(plc, "GVL.Lights", "ARRAY [1..2] OF ST_Light"),
            ads_symbol(plc, "GVL.Lights[2].level", "INT"),
            ads_symbol(plc, "GVL.Label", "T_LABEL"),
        ]
        plc.read.side_effect = [
            struct.pack("<6I", 4, 0, len(types), len(data), 0, 0),
            data,
        ]
        symbols = read_symbol_catalog(plc).symbols
        self.assertEqual(symbols["GVL.Level"].type, "T_LEVEL")
        self.assertEqual(symbols["GVL.Level"].supported_type, "BYTE")
        self.assertEqual(symbols["GVL.Lights[1].level"].type, "T_DIMMER")
        self.assertEqual(symbols["GVL.Lights[1].level"].supported_type, "BYTE")
        self.assertEqual(symbols["GVL.Lights[2].level"].supported_type, "INT")
        self.assertEqual(symbols["GVL.Label"].supported_type, "STRING")
        self.assertIsNone(symbols["GVL.Lights[1]"].supported_type)

        schema = AdsMultiOptionsFlow._variable_form_schema(symbols)
        options = schema.schema["name"].config["options"]
        self.assertIn("GVL.Level", {item["value"] for item in options})
        values = {"name": "GVL.Level", "type": "BOOL"}
        errors = {}
        AdsMultiOptionsFlow._apply_catalog_type(
            values, symbols, ("name", "type"), ("BOOL", "BYTE"), errors
        )
        self.assertEqual(errors, {})
        self.assertEqual(values["type"], "BYTE")

    def test_array_and_unresolved_aliases_are_not_selectable_as_scalars(self):
        types = (
            type_entry("T_LEVELS", "BYTE", dimensions=((1, 2),)),
            type_entry("ST_Light", children=(type_entry("levels", "T_LEVELS"),)),
            type_entry("T_UNKNOWN", "MISSING"),
            type_entry("T_LOOP", "T_OTHER"),
            type_entry("T_OTHER", "T_LOOP"),
        )
        data = b"".join(types)
        plc = Mock()
        plc.get_all_symbols.return_value = [
            ads_symbol(plc, "GVL.Light", "ST_Light"),
            ads_symbol(plc, "GVL.Unknown", "T_UNKNOWN"),
            ads_symbol(plc, "GVL.Loop", "T_LOOP"),
        ]
        plc.read.side_effect = [
            struct.pack("<6I", 3, 0, len(types), len(data), 0, 0),
            data,
        ]
        catalog = read_symbol_catalog(plc)
        self.assertIsNone(catalog.symbols["GVL.Light.levels"].supported_type)
        self.assertEqual(catalog.symbols["GVL.Light.levels[1]"].supported_type, "BYTE")
        self.assertIsNone(catalog.symbols["GVL.Unknown"].supported_type)
        self.assertIsNone(catalog.symbols["GVL.Loop"].supported_type)
        self.assertTrue(catalog.limited)

    def test_symbol_upload_remains_usable_without_data_type_table(self):
        plc = Mock()
        plc.get_all_symbols.return_value = [
            ads_symbol(plc, "GVL.Lights", "ARRAY [1..50000] OF ST_Light"),
            ads_symbol(plc, "GVL.Existing", "BOOL"),
        ]
        plc.read.side_effect = pyads.ADSError(1793)
        catalog = read_symbol_catalog(plc)
        self.assertTrue(catalog.limited)
        self.assertEqual(list(catalog.symbols), ["GVL.Lights", "GVL.Existing"])

    def test_options_form_infers_known_types_and_accepts_manual_paths(self):
        symbols = {
            "GVL.Level": PlcSymbol("GVL.Level", "BYTE"),
            "GVL.State": PlcSymbol("GVL.State", "BOOL"),
        }
        schema = AdsMultiOptionsFlow._light_form_schema(symbols)
        data = schema(
            {
                "profile_name": "Light",
                "on_off_symbol": "GVL.Manual",
                "brightness_symbol": "gvl.level",
                "on_off_feedback_symbol": "GVL.State",
            }
        )
        errors = {}
        values = AdsMultiOptionsFlow._light_catalog_values(data, symbols, errors)
        self.assertEqual(errors, {})
        self.assertEqual(values["on_off_symbol"], "GVL.Manual")
        self.assertEqual(values["brightness_type"], "BYTE")
        self.assertEqual(values["on_off_feedback_type"], "BOOL")


class SymbolBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(self.directory)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        await self.hass.config_entries.async_initialize()
        if hasattr(dr, "async_setup"):
            dr.async_setup(self.hass)
        await dr.async_load(self.hass)
        await er.async_load(self.hass)
        self.hass.http = SimpleNamespace(async_register_static_paths=AsyncMock())
        self.hass.config.components.add("frontend")
        self.add_module = self.enterContext(
            patch("homeassistant.components.frontend.add_extra_js_url")
        )
        self.entry = SimpleNamespace(
            entry_id="test_plc",
            domain=DOMAIN,
            title="PLC",
            options={},
            state=ConfigEntryState.LOADED,
            pref_disable_new_entities=False,
            disabled_by=None,
            data={
                "plc_name": "PLC",
                "ams_net_id": "192.0.2.1.1.1",
                "ip_address": "192.0.2.1",
            },
        )
        self.hass.config_entries = SimpleNamespace(
            async_get_entry=lambda entry_id: (
                self.entry if entry_id == self.entry.entry_id else None
            ),
            async_entries=lambda domain: [self.entry] if domain == DOMAIN else [],
            async_get_known_entry=lambda _entry_id: self.entry,
            async_update_entry=self.update_entry,
        )
        await async_setup(self.hass, {})

    async def asyncTearDown(self):
        await self.hass.async_stop(force=True)

    def update_entry(self, entry, *, options, data=None):
        entry.options = options
        if data is not None:
            entry.data = data
        async_dispatcher_send(
            self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, entry
        )

    def send(self, command, *, admin=True, **fields):
        handler, schema = self.hass.data["websocket_api"][
            f"{DOMAIN}/symbol_browser/{command}"
        ]
        message = {"id": 1, "type": f"{DOMAIN}/symbol_browser/{command}", **fields}
        if command not in {"homekit", "save_homekit"}:
            message["entry_id"] = self.entry.entry_id
        if schema is not False:
            message = schema(message)
        response = self.hass.loop.create_future()
        connection = SimpleNamespace(
            user=SimpleNamespace(is_admin=admin),
            send_result=lambda _, content: response.set_result(content),
            send_error=lambda _, code, text: response.set_exception(
                HomeAssistantError(f"{code}: {text}")
            ),
            async_handle_exception=lambda _, error: response.set_exception(error),
        )
        handler(self.hass, connection, message)
        return asyncio.wait_for(response, timeout=1)

    async def test_panel_registration_and_api_access(self):
        panel = self.hass.data[DATA_PANELS]["ads-multi-symbol-browser"]
        self.assertTrue(panel.require_admin)
        self.assertEqual(panel.config_panel_domain, DOMAIN)
        self.assertIsNone(panel.sidebar_title)
        classes = panel.config["variable_device_classes"]
        self.assertEqual(set(classes["sensor"]["temperature"]), {"°C", "°F", "K"})
        self.assertEqual(classes["sensor"]["humidity"], ["%"])
        self.assertEqual(classes["sensor"]["aqi"], [""])
        self.assertNotIn("timestamp", classes["sensor"])
        self.assertEqual(classes["time"], {"duration": ["ms"]})
        self.assertEqual(classes["binary_sensor"]["door"], [""])
        self.assertEqual(classes["switch"]["outlet"], [""])
        paths = self.hass.http.async_register_static_paths.await_args.args[0]
        self.assertTrue((Path(paths[0].path) / "plc-symbol-browser.js").is_file())
        for extension in ("js", "css"):
            self.assertTrue(
                (Path(paths[0].path) / f"ads-room-climate-card.{extension}").is_file()
            )
        self.add_module.assert_called_once_with(
            self.hass, paths[0].url_path + "/ads-room-climate-card.js"
        )
        custom_panel = panel.config["_panel_custom"]
        self.assertTrue(paths[0].url_path.endswith("/" + custom_panel["name"]))
        self.assertEqual(
            custom_panel["module_url"], paths[0].url_path + "/plc-symbol-browser.js"
        )
        with self.assertRaises(Unauthorized):
            self.send("configuration", admin=False)
        with self.assertRaises(Unauthorized):
            self.send(
                "save_lights",
                admin=False,
                revision="ignored",
                lights=[{"name": "Light"}],
            )

    def homekit_buttons(self):
        """Configure two different PLC commands that can trade entity IDs."""
        Path(self.directory, "homekit.yaml").write_text(
            "- name: Home Assistant\n  filter:\n    include_entities: [light.manual]\n"
        )
        buttons = [
            {"name": name, "kind": "button", "type": "BOOL", "friendly_name": name}
            for name in ("resetTime", "resetCycles")
        ]
        self.entry.options = {
            "device_profiles": [
                {
                    "id": "hall",
                    "name": "Hall",
                    "profile_type": "light",
                    "on_off": {"name": "MAIN.on", "type": "BOOL"},
                    "entities": buttons,
                }
            ]
        }
        registry = er.async_get(self.hass)
        return [
            registry.async_get_or_create(
                "button",
                DOMAIN,
                entity_unique_id(
                    self.entry.entry_id, "light:hall:" + item["name"], "button"
                ),
                config_entry=self.entry,
                suggested_object_id=item["name"].lower(),
            )
            for item in buttons
        ]

    def homekit_switch(self):
        registry = er.async_get(self.hass)
        return registry.async_get_or_create(
            "switch",
            DOMAIN,
            entity_unique_id(self.entry.entry_id, "relay", "switch"),
            config_entry=self.entry,
            suggested_object_id="relay",
        )

    async def export_switch(self):
        self.homekit_buttons()
        self.entry.options["variables"] = [
            {"name": "relay", "type": "BOOL", "writable": True}
        ]
        switch = self.homekit_switch()
        view = await self.send("homekit")
        saved = await self.send(
            "save_homekit",
            enabled=True,
            selected=[switch.entity_id],
            revision=view["revision"],
        )
        self.assertEqual(saved["selected"], [switch.entity_id])
        return switch

    async def test_homekit_does_not_restore_recreated_switch_before_sync(self):
        switch = await self.export_switch()
        export = homekit_export.get_homekit_export(self.hass)
        # Recreate the variable before the registry listener can read the files.
        async with export.lock:
            er.async_get(self.hass).async_remove(switch.entity_id)
            await asyncio.sleep(0)
            self.assertEqual(self.homekit_switch().id, switch.id)
        await self.hass.async_block_till_done()
        self.assertEqual((await self.send("homekit"))["selected"], [])

    async def test_homekit_rename_remove_and_recreate_while_locked(self):
        switch = await self.export_switch()
        export = homekit_export.get_homekit_export(self.hass)
        registry = er.async_get(self.hass)
        async with export.lock:
            registry.async_update_entity(switch.entity_id, new_entity_id="switch.moved")
            registry.async_remove("switch.moved")
            restored = self.homekit_switch()
            self.assertEqual(restored.id, switch.id)
            await asyncio.sleep(0)
        await self.hass.async_block_till_done()
        self.assertEqual(
            homekit_export._selection(
                Path(self.directory, "homekit_ads.yaml").read_text()
            ),
            set(),
        )
        self.assertEqual(export.tracked, {})
        view = await self.send("homekit")
        saved = await self.send(
            "save_homekit",
            enabled=True,
            selected=[restored.entity_id],
            revision=view["revision"],
        )
        self.assertEqual(saved["selected"], [restored.entity_id])

    async def test_homekit_removal_during_first_save_precedes_reload(self):
        self.homekit_buttons()
        self.entry.options["variables"] = [
            {"name": "relay", "type": "BOOL", "writable": True}
        ]
        switch = self.homekit_switch()
        view = await self.send("homekit")
        registry = er.async_get(self.hass)
        executor = self.hass.async_add_executor_job
        reloads = []

        async def change_after_write(func, *args):
            result = await executor(func, *args)
            if (
                func is homekit_export._settings
                and len(args) == 2
                and result["selected"] == [switch.entity_id]
            ):
                registry.async_update_entity(
                    switch.entity_id, new_entity_id="switch.moved"
                )
                registry.async_remove("switch.moved")
                self.assertEqual(self.homekit_switch().id, switch.id)
            return result

        async def reload_homekit(_call):
            settings = await executor(homekit_export._settings, Path(self.directory))
            reloads.append(settings["selected"])

        self.hass.services.async_register("homekit", "reload", reload_homekit)
        with patch.object(
            HomeAssistant, "async_add_executor_job", side_effect=change_after_write
        ):
            saved = await self.send(
                "save_homekit",
                enabled=True,
                selected=[switch.entity_id],
                revision=view["revision"],
            )
            await self.hass.async_block_till_done()
        self.assertEqual(saved["selected"], [])
        self.assertEqual(reloads, [[]])

    async def test_homekit_drops_orphaned_variable_on_startup(self):
        switch = await self.export_switch()
        registry = er.async_get(self.hass)
        self.entry.options["variables"] = []
        restarted = homekit_export.HomeKitExport(self.hass)
        await restarted.async_start()
        self.assertIsNotNone(registry.async_get(switch.entity_id))
        self.assertEqual(restarted.tracked, {})
        self.assertEqual(
            homekit_export._selection(
                Path(self.directory, "homekit_ads.yaml").read_text()
            ),
            set(),
        )

    async def test_homekit_rejects_reused_button_id_before_saving(self):
        first, second = self.homekit_buttons()
        view = await self.send("homekit")
        registry = er.async_get(self.hass)
        registry.async_update_entity(first.entity_id, new_entity_id="button.moved")
        replacement = registry.async_update_entity(
            second.entity_id, new_entity_id=first.entity_id
        )
        registry.async_update_entity("button.moved", new_entity_id=second.entity_id)
        self.assertNotEqual(first.id, replacement.id)
        with self.assertRaisesRegex(HomeAssistantError, "hkChanged"):
            await self.send(
                "save_homekit",
                enabled=True,
                selected=[first.entity_id],
                revision=view["revision"],
            )
        self.assertFalse(Path(self.directory, "homekit_ads.yaml").exists())
        self.assertNotIn("!include", Path(self.directory, "homekit.yaml").read_text())

    async def test_homekit_rename_during_write_follows_original_button_before_reload(
        self,
    ):
        first, second = self.homekit_buttons()
        view = await self.send("homekit")
        registry = er.async_get(self.hass)
        executor = self.hass.async_add_executor_job
        reloads = []

        async def change_after_write(func, *args):
            result = await executor(func, *args)
            if (
                func is homekit_export._settings
                and len(args) == 2
                and result["selected"] == [first.entity_id]
            ):
                registry.async_update_entity(
                    first.entity_id, new_entity_id="button.moved"
                )
                registry.async_update_entity(
                    second.entity_id, new_entity_id=first.entity_id
                )
            return result

        async def reload_homekit(_call):
            settings = await executor(homekit_export._settings, Path(self.directory))
            reloads.append(settings["selected"])

        self.hass.services.async_register("homekit", "reload", reload_homekit)
        with patch.object(
            HomeAssistant, "async_add_executor_job", side_effect=change_after_write
        ):
            result = await self.send(
                "save_homekit",
                enabled=True,
                selected=[first.entity_id],
                revision=view["revision"],
            )
            await self.hass.async_block_till_done()
        self.assertEqual(reloads, [["button.moved"]])
        self.assertEqual(result["selected"], ["button.moved"])

    async def test_homekit_disabled_selection_is_preserved_but_cannot_be_added(self):
        first, second = self.homekit_buttons()
        view = await self.send("homekit")
        await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id],
            revision=view["revision"],
        )
        registry = er.async_get(self.hass)
        for item in (first, second):
            registry.async_update_entity(
                item.entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
        view = await self.send("homekit")
        with self.assertRaisesRegex(HomeAssistantError, "hkChanged"):
            await self.send(
                "save_homekit",
                enabled=True,
                selected=[second.entity_id],
                revision=view["revision"],
            )
        off = await self.send(
            "save_homekit",
            enabled=False,
            selected=[first.entity_id],
            revision=view["revision"],
        )
        self.assertEqual(off["selected"], [first.entity_id])
        on = await self.send(
            "save_homekit", enabled=True, selected=[], revision=off["revision"]
        )
        self.assertEqual(on["selected"], [first.entity_id])

    async def test_homekit_concurrent_view_keeps_pending_rename_and_removal(self):
        first, second = self.homekit_buttons()
        view = await self.send("homekit")
        await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id, second.entity_id],
            revision=view["revision"],
        )
        registry = er.async_get(self.hass)
        reading, resume = asyncio.Event(), asyncio.Event()
        executor = self.hass.async_add_executor_job

        async def pause_read(func, *args):
            result = await executor(func, *args)
            if func is homekit_export._settings and not reading.is_set():
                reading.set()
                await resume.wait()
            return result

        with patch.object(
            HomeAssistant, "async_add_executor_job", side_effect=pause_read
        ):
            pending = asyncio.create_task(self.send("homekit"))
            await asyncio.wait_for(reading.wait(), timeout=1)
            registry.async_update_entity(first.entity_id, new_entity_id="button.moved")
            registry.async_remove(second.entity_id)
            await asyncio.sleep(0)
            resume.set()
            await pending
            await self.hass.async_block_till_done()
        current = await self.send("homekit")
        self.assertEqual(current["selected"], ["button.moved"])
        self.assertEqual(
            homekit_export.get_homekit_export(self.hass).tracked,
            {"button.moved": first.id},
        )

    async def test_homekit_recovers_after_failed_registry_sync(self):
        first, second = self.homekit_buttons()
        source = Path(self.directory, "homekit.yaml")
        export = Path(self.directory, "homekit_ads.yaml")
        original = source.read_text()
        view = await self.send("homekit")
        saved = await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id, second.entity_id],
            revision=view["revision"],
        )
        enabled = source.read_text()
        source.write_text("[")
        registry = er.async_get(self.hass)
        with self.assertLogs(homekit_export.__name__, level="WARNING"):
            registry.async_remove(second.entity_id)
            registry.async_update_entity(
                first.entity_id, new_entity_id=second.entity_id
            )
            await self.hass.async_block_till_done()
        self.assertIn("error", await self.send("homekit"))
        self.assertEqual(
            homekit_export._selection(export.read_text()), set(saved["selected"])
        )

        source.write_text(enabled)
        recovered = await self.send("homekit")
        self.assertEqual(recovered["selected"], [second.entity_id])
        self.assertEqual(
            homekit_export._selection(export.read_text()), {second.entity_id}
        )
        self.assertEqual(
            homekit_export.get_homekit_export(self.hass).tracked,
            {second.entity_id: first.id},
        )
        with self.assertRaisesRegex(HomeAssistantError, "hkChanged"):
            await self.send(
                "save_homekit",
                enabled=True,
                selected=[second.entity_id],
                revision=saved["revision"],
            )
        off = await self.send(
            "save_homekit", enabled=False, selected=[], revision=recovered["revision"]
        )
        self.assertFalse(off["enabled"])
        self.assertEqual(off["selected"], [])
        self.assertEqual(source.read_text(), original)

    async def test_homekit_restart_after_failed_button_swap(self):
        first, second = self.homekit_buttons()
        source = Path(self.directory, "homekit.yaml")
        export = Path(self.directory, "homekit_ads.yaml")
        view = await self.send("homekit")
        await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id],
            revision=view["revision"],
        )
        enabled = source.read_text()
        source.write_text("[")
        registry = er.async_get(self.hass)
        with self.assertLogs(homekit_export.__name__, level="WARNING"):
            registry.async_update_entity(first.entity_id, new_entity_id="button.moved")
            registry.async_update_entity(
                second.entity_id, new_entity_id=first.entity_id
            )
            registry.async_update_entity("button.moved", new_entity_id=second.entity_id)
            await self.hass.async_block_till_done()
        self.assertEqual(
            homekit_export._selection(export.read_text()), {first.entity_id}
        )

        source.write_text(enabled)
        reloads = []

        async def reload_homekit(_call):
            reloads.append(homekit_export._selection(export.read_text()))

        self.hass.services.async_register("homekit", "reload", reload_homekit)
        restarted = homekit_export.HomeKitExport(self.hass)
        await restarted.async_start()
        self.assertEqual(restarted.tracked, {second.entity_id: first.id})
        self.assertEqual(
            homekit_export._selection(export.read_text()), {second.entity_id}
        )
        self.assertEqual(
            (await restarted.async_settings())["selected"], [second.entity_id]
        )
        again = homekit_export.HomeKitExport(self.hass)
        await again.async_start()
        self.assertEqual(again.tracked, restarted.tracked)
        self.hass.bus.async_fire(EVENT_HOMEASSISTANT_START)
        await self.hass.async_block_till_done()
        self.assertEqual(reloads, [{second.entity_id}])

    async def test_homekit_pending_removal_survives_restart_and_allows_reselection(
        self,
    ):
        switch = await self.export_switch()
        source = Path(self.directory, "homekit.yaml")
        target = Path(self.directory, "homekit_ads.yaml")
        enabled = source.read_text()
        original = target.read_bytes()
        source.write_text("[")
        with self.assertLogs(homekit_export.__name__, level="WARNING"):
            er.async_get(self.hass).async_remove(switch.entity_id)
            await self.hass.async_block_till_done()
            restored = self.homekit_switch()
            self.assertEqual(restored.id, switch.id)
            restarted = homekit_export.HomeKitExport(self.hass)
            await restarted.async_start()
        self.assertEqual(target.read_bytes(), original)

        source.write_text(enabled)
        view = await restarted.async_settings()
        self.assertEqual(view["selected"], [])
        self.assertNotIn(switch.id, target.read_text())
        await restarted.async_settings(
            {
                "enabled": True,
                "selected": [restored.entity_id],
                "revision": view["revision"],
            }
        )
        again = homekit_export.HomeKitExport(self.hass)
        await again.async_start()
        self.assertEqual(
            (await again.async_settings())["selected"], [restored.entity_id]
        )

    async def test_homekit_failed_export_write_keeps_removal_until_next_start(self):
        switch = await self.export_switch()
        target = Path(self.directory, "homekit_ads.yaml")
        original = target.read_bytes()
        with (
            patch.object(
                homekit_export, "_write", side_effect=homekit_export.WriteError("busy")
            ),
            self.assertLogs(homekit_export.__name__, level="WARNING"),
        ):
            er.async_get(self.hass).async_remove(switch.entity_id)
            await self.hass.async_block_till_done()
        self.assertEqual(self.homekit_switch().id, switch.id)
        self.assertEqual(target.read_bytes(), original)
        restarted = homekit_export.HomeKitExport(self.hass)
        await restarted.async_start()
        self.assertNotIn(switch.id, target.read_text())
        self.assertEqual((await restarted.async_settings())["selected"], [])

    async def test_homekit_restart_retries_when_yaml_is_still_invalid(self):
        first, second = self.homekit_buttons()
        view = await self.send("homekit")
        await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id],
            revision=view["revision"],
        )
        source = Path(self.directory, "homekit.yaml")
        enabled = source.read_text()
        source.write_text("[")
        registry = er.async_get(self.hass)
        with self.assertLogs(homekit_export.__name__, level="WARNING"):
            registry.async_remove(first.entity_id)
            registry.async_update_entity(
                second.entity_id, new_entity_id=first.entity_id
            )
            await self.hass.async_block_till_done()
            restarted = homekit_export.HomeKitExport(self.hass)
            await restarted.async_start()
        source.write_text(enabled)
        self.assertEqual((await restarted.async_settings())["selected"], [])
        self.assertEqual(restarted.tracked, {})

    async def test_homekit_automatic_reload_failure_is_visible_and_retryable(self):
        first, _ = self.homekit_buttons()
        calls = []

        async def reload_homekit(_call):
            calls.append(None)
            if len(calls) == 2:
                raise RuntimeError("simulated integration failure")
            if len(calls) == 3:
                raise HomeAssistantError("simulated failure")

        self.hass.services.async_register("homekit", "reload", reload_homekit)
        view = await self.send("homekit")
        await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id],
            revision=view["revision"],
        )
        with self.assertLogs(homekit_export.__name__, level="ERROR"):
            er.async_get(self.hass).async_update_entity(
                first.entity_id, new_entity_id="button.renamed"
            )
            await self.hass.async_block_till_done()
            self.assertEqual(len(calls), 2)
            failed = await self.send("homekit")
        self.assertEqual(failed["selected"], ["button.renamed"])
        self.assertEqual(failed.get("message"), "hkReloadFailed")
        recovered = await self.send("homekit")
        self.assertNotIn(recovered.get("message"), ("hkNoReload", "hkReloadFailed"))
        self.assertEqual(recovered["revision"], failed["revision"])
        await self.send("homekit")
        self.assertEqual(len(calls), 4)

    async def test_homekit_legacy_list_requires_explicit_reselection(self):
        first, _ = self.homekit_buttons()
        source = Path(self.directory, "homekit.yaml")
        export = Path(self.directory, "homekit_ads.yaml")
        manual = source.read_text()
        source.write_text(
            manual.replace(
                "    include_entities:",
                "    include_entity_globs: !include homekit_ads.yaml\n    include_entities:",
            )
        )
        legacy = homekit_export._encoded({first.entity_id})
        export.write_text(legacy)
        restarted = homekit_export.HomeKitExport(self.hass)
        await restarted.async_start()
        self.assertEqual(source.read_text(), manual)
        self.assertEqual(export.read_text(), legacy)
        view = await restarted.async_settings()
        self.assertTrue(view["reselect"])
        self.assertFalse(view["enabled"])
        self.assertEqual(view["selected"], [])
        saved = await restarted.async_settings(
            {
                "enabled": True,
                "revision": view["revision"],
                "selected": [first.entity_id],
            }
        )
        self.assertTrue(saved["enabled"])
        self.assertNotIn("reselect", saved)
        self.assertNotIn("bindings", saved)
        self.assertIn(first.id, export.read_text())

    async def test_homekit_tampered_registry_id_is_never_used(self):
        first, second = self.homekit_buttons()
        view = await self.send("homekit")
        await self.send(
            "save_homekit",
            enabled=True,
            selected=[first.entity_id],
            revision=view["revision"],
        )
        export = Path(self.directory, "homekit_ads.yaml")
        text = export.read_text()
        self.assertIn(first.id, text)
        modified = text.replace(first.id, second.id)
        export.write_text(modified)
        self.assertEqual((await self.send("homekit"))["error"], "hkOwned")
        self.assertEqual(export.read_text(), modified)

    async def test_homekit_reload_status_and_manual_entries(self):
        source = Path(self.directory) / "homekit.yaml"
        source.write_text(
            "- name: Home Assistant\n  filter:\n    include_entities: [light.etuovi]\n"
        )
        self.entry.options = {
            "device_profiles": [
                {
                    "id": "etuovi",
                    "profile_type": "light",
                    "name": "Etuovi",
                    "on_off": {"name": "MAIN.on", "type": "BOOL"},
                }
            ]
        }
        light = er.async_get(self.hass).async_get_or_create(
            "light",
            DOMAIN,
            entity_unique_id(self.entry.entry_id, "etuovi", "light"),
            config_entry=self.entry,
            suggested_object_id="etuovi",
        )
        current = await self.send("homekit")
        saved = await self.send(
            "save_homekit",
            enabled=True,
            selected=[light.entity_id],
            revision=current["revision"],
        )
        self.assertEqual(saved["message"], "hkNoReload")
        self.assertEqual(saved["selected"], [])
        self.assertEqual(saved["manual"], ["light.etuovi"])

        async def failed_reload(call):
            raise HomeAssistantError("simulated failure")

        self.hass.services.async_register("homekit", "reload", failed_reload)
        with self.assertLogs(
            "custom_components.ads_multi.homekit_export", level="ERROR"
        ):
            result = await self.send(
                "save_homekit", enabled=False, selected=[], revision=saved["revision"]
            )
        self.assertEqual(result["message"], "hkReloadFailed")
        self.assertNotIn("!include", source.read_text())

    async def test_homekit_export_multiple_plcs_permissions_and_registry_changes(self):
        from homeassistant.helpers.entityfilter import FILTER_SCHEMA
        from homeassistant.util.yaml import load_yaml

        with self.assertRaises(Unauthorized):
            self.send("homekit", admin=False)
        with self.assertRaises(Unauthorized):
            self.send(
                "save_homekit",
                admin=False,
                enabled=True,
                selected=[],
                revision="ignored",
            )
        root = Path(self.directory)
        source = root / "homekit.yaml"
        export = root / "homekit_ads.yaml"
        self.assertEqual((await self.send("homekit"))["error"], "hkMissing")
        self.assertFalse(export.exists())
        original = """# Example for HomeKit setup
- name: Home Assistant
  filter:
    include_entities:
      - light.etuovi
      # Sauna
      - sensor.sauna_lampotila
      - select.iv_kone_1_mode
  entity_config:
    light.etuovi:
      name: Etuovi
"""
        source.write_text(original)
        (root / "configuration.yaml").write_text("homekit: !include homekit.yaml\n")
        registry = er.async_get(self.hass)
        self.entry.options = {
            "device_profiles": [
                {
                    "profile_type": "light",
                    "id": "porch",
                    "name": "Porch",
                    "on_off": {"name": "MAIN.bOn", "type": "BOOL"},
                    "entities": [
                        {
                            "name": "MAIN.reset",
                            "kind": "button",
                            "type": "BOOL",
                            "friendly_name": "Reset",
                        }
                    ],
                },
            ]
        }
        second = SimpleNamespace(
            **{
                **vars(self.entry),
                "entry_id": "second",
                "data": {"plc_name": "Garage"},
                "options": {"variables": [{"name": "GVL.Door", "type": "BOOL"}]},
            }
        )
        entries = {item.entry_id: item for item in (self.entry, second)}
        self.hass.config_entries.async_get_entry = entries.get
        self.hass.config_entries.async_get_known_entry = entries.__getitem__
        self.hass.config_entries.async_entries = lambda domain: (
            [self.entry, second] if domain == DOMAIN else []
        )
        light = registry.async_get_or_create(
            "light",
            DOMAIN,
            entity_unique_id(self.entry.entry_id, "porch", "light"),
            config_entry=self.entry,
            suggested_object_id="yard",
        )
        door = registry.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            entity_unique_id(second.entry_id, "GVL.Door", "binary_sensor"),
            config_entry=second,
            suggested_object_id="door",
        )
        extra = registry.async_get_or_create(
            "button",
            DOMAIN,
            entity_unique_id(self.entry.entry_id, "light:porch:MAIN.reset", "button"),
            config_entry=self.entry,
            suggested_object_id="reset",
        )
        registry.async_get_or_create(
            "sensor", DOMAIN, "unrelated", config_entry=self.entry
        )
        settings = await self.send("homekit")
        self.assertEqual([plc["name"] for plc in settings["plcs"]], ["Garage", "PLC"])
        self.assertEqual(
            {row["id"] for plc in settings["plcs"] for row in plc["entities"]},
            {door.entity_id, light.entity_id, extra.entity_id},
        )
        self.assertIn("light.etuovi", settings["manual"])
        self.assertFalse(settings["enabled"])
        for invalid in ("light.*", "light.etuovi", "sensor.unrelated"):
            with self.assertRaisesRegex(HomeAssistantError, "invalid_selection"):
                await self.send(
                    "save_homekit",
                    enabled=True,
                    selected=[invalid],
                    revision=settings["revision"],
                )
        self.assertFalse(export.exists())
        self.assertEqual(source.read_text(), original)
        reloads = []

        async def reload_homekit(call):
            reloads.append(call)

        self.hass.services.async_register("homekit", "reload", reload_homekit)
        selected = [light.entity_id, door.entity_id]
        saved = await self.send(
            "save_homekit",
            enabled=True,
            selected=selected,
            revision=settings["revision"],
        )
        self.assertTrue(saved["enabled"])
        self.assertEqual(len(reloads), 1)
        self.assertEqual((root / "homekit.yaml.ads_multi.bak").read_text(), original)
        self.assertEqual(
            source.read_text().count("include_entity_globs: !include homekit_ads.yaml"),
            1,
        )
        self.assertIn("# Sauna", source.read_text())
        self.assertEqual(load_yaml(str(export)), sorted(selected))
        config = load_yaml(str(root / "configuration.yaml"))
        included = FILTER_SCHEMA(config["homekit"][0]["filter"])
        for key in [
            "light.etuovi",
            "sensor.sauna_lampotila",
            "select.iv_kone_1_mode",
            *selected,
        ]:
            self.assertTrue(included(key))
        self.assertFalse(included(extra.entity_id))
        self.assertFalse(included("light.yard_2"))
        with self.assertRaisesRegex(HomeAssistantError, "hkChanged"):
            await self.send(
                "save_homekit", enabled=True, selected=[], revision=settings["revision"]
            )
        registry.async_update_entity(light.entity_id, new_entity_id="light.renamed")
        await self.hass.async_block_till_done()
        self.assertEqual(load_yaml(str(export)), [door.entity_id, "light.renamed"])
        registry.async_remove(door.entity_id)
        await self.hass.async_block_till_done()
        self.assertEqual(load_yaml(str(export)), ["light.renamed"])
        current = await self.send("homekit")
        disabled = await self.send(
            "save_homekit",
            enabled=False,
            selected=current["selected"],
            revision=current["revision"],
        )
        self.assertFalse(disabled["enabled"])
        self.assertEqual(source.read_text(), original)
        self.assertEqual(disabled["selected"], ["light.renamed"])
        self.assertEqual(len(reloads), 4)

    async def test_manager_route_settings_keep_replace_and_clear_the_password(self):
        stored_password = "existing test credential"
        replacement = " newly entered test credential "
        self.entry.data.update(
            route_username="plc-user", route_password=stored_password
        )
        self.entry.options = {"light_templates": [], "route_name": "existing"}

        with self.assertRaises(Unauthorized):
            self.send("route_settings", admin=False)
        with self.assertRaises(Unauthorized):
            self.send("save_route_settings", admin=False, route_name="unauthorized")
        route = await self.send("route_settings")
        self.assertEqual(route["route_username"], "plc-user")
        self.assertNotIn("route_password", route)
        self.assertEqual(route["route_name"], "existing")

        result = await self.send(
            "save_route_settings",
            route_username=" changed-user ",
            route_host=" 192.0.2.20 ",
            route_password="",
            enable_route_config=True,
        )
        self.assertEqual(result, {"errors": {}})
        self.assertEqual(self.entry.data["route_password"], stored_password)
        self.assertEqual(self.entry.data["route_username"], "changed-user")
        self.assertEqual(self.entry.options["route_host"], "192.0.2.20")
        self.assertTrue(self.entry.options["enable_route_config"])
        self.assertIn("light_templates", self.entry.options)

        invalid = await self.send(
            "save_route_settings", route_password=replacement, clear_route_password=True
        )
        self.assertEqual(
            invalid["errors"], {"clear_route_password": "replace_or_clear_password"}
        )
        invalid = await self.send("save_route_settings", route_username="")
        self.assertEqual(
            invalid["errors"], {"route_username": "password_without_username"}
        )
        self.assertEqual(self.entry.data["route_password"], stored_password)

        result = await self.send("save_route_settings", route_password=replacement)
        self.assertEqual(result, {"errors": {}})
        self.assertEqual(self.entry.data["route_password"], replacement)
        result = await self.send(
            "save_route_settings", clear_route_password=True, route_username=""
        )
        self.assertEqual(result, {"errors": {}})
        self.assertEqual(self.entry.data["route_password"], "")
        self.assertEqual(self.entry.data["route_username"], "")

    async def test_native_remove_light_preserves_changes_to_templates(self):
        light = {
            "id": "test_light",
            "name": "Test light",
            "profile_type": "light",
            "on_off": {"name": "GVL.On", "type": "BOOL"},
        }
        self.entry.options = {"device_profiles": [light]}
        flow = AdsMultiOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "test_remove"
        flow.context = {}
        await flow.async_step_init()
        self.entry.options = {
            **self.entry.options,
            "light_templates": [{"name": "New template"}],
        }
        result = await flow.async_step_remove_light({"light_name": "Test light"})
        self.assertEqual(result["data"]["device_profiles"], [])
        self.assertEqual(result["data"]["light_templates"], [{"name": "New template"}])

    async def test_manager_removes_all_entities_for_a_variable_and_keeps_other_items(
        self,
    ):
        registry = er.async_get(self.hass)
        name = "GVL.Level"
        baseline = await self.send("configuration")
        configuration = await self.send(
            "save_variable",
            revision=baseline["revision"],
            variable={"name": name, "type": "BYTE", "writable": True},
        )
        self.assertEqual(
            configuration["entities"][0]["platforms"], ("number", "sensor")
        )
        registered = [
            registry.async_get_or_create(
                platform,
                DOMAIN,
                entity_unique_id(self.entry.entry_id, name, platform),
                config_entry=self.entry,
            ).entity_id
            for platform in ("number", "sensor")
        ]
        diagnostic = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_{self.entry.entry_id}_pyads_version",
            config_entry=self.entry,
        )
        removal = {"kind": "variable", "id": name}
        with self.assertRaises(Unauthorized):
            self.send(
                "remove_items",
                admin=False,
                revision=configuration["revision"],
                items=[removal],
            )
        with self.assertRaisesRegex(HomeAssistantError, "configuration changed"):
            await self.send(
                "remove_items", revision=baseline["revision"], items=[removal]
            )
        with self.assertRaisesRegex(HomeAssistantError, "no longer exist"):
            await self.send(
                "remove_items",
                revision=configuration["revision"],
                items=[removal, {"kind": "light", "id": "missing"}],
            )
        self.assertTrue(all(registry.async_get(entity_id) for entity_id in registered))

        updated = await self.send(
            "remove_items", revision=configuration["revision"], items=[removal]
        )
        self.assertEqual(updated["variables"], [])
        self.assertTrue(
            all(registry.async_get(entity_id) is None for entity_id in registered)
        )
        self.assertIsNotNone(registry.async_get(diagnostic.entity_id))

    async def test_native_add_variable_offers_units_for_the_selected_class(self):
        loader.async_setup(self.hass)
        flow = AdsMultiOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "test_add"
        flow.context = {}
        self.hass.data[DOMAIN][self.entry.entry_id] = {
            "coordinator": SimpleNamespace(
                async_get_symbol_catalog=AsyncMock(
                    return_value=SimpleNamespace(
                        symbols={"GVL.Temp": PlcSymbol("GVL.Temp", "REAL")}
                    )
                )
            )
        }
        await flow.async_step_init()
        classes = await flow.async_step_add_variable(
            {"name": "GVL.Temp", "type": "BOOL"}
        )
        self.assertEqual(classes["step_id"], "variable_device_class")
        selector = classes["data_schema"].schema["device_class"]
        self.assertEqual(selector.config["mode"], "dropdown")
        self.assertIn(
            "temperature", {item["value"] for item in selector.config["options"]}
        )
        units = await flow.async_step_variable_device_class(
            {"device_class": "temperature"}
        )
        self.assertEqual(units["step_id"], "variable_unit")
        selector = units["data_schema"].schema["unit"]
        self.assertEqual(selector.config["mode"], "dropdown")
        self.assertEqual(set(selector.config["options"]), {"°C", "°F", "K"})
        result = await flow.async_step_variable_unit({"unit": "°C"})
        self.assertEqual(
            result["data"]["variables"],
            [
                {
                    "name": "GVL.Temp",
                    "type": "REAL",
                    "device_class": "temperature",
                    "unit": "°C",
                }
            ],
        )

    async def test_manager_template_deletion_keeps_materialized_lights(self):
        self.entry.options = {
            "light_templates": [
                {
                    "name": "Basic",
                    "mapping": {"on_off": {"name": "cmd", "type": "BOOL"}},
                }
            ],
            "device_profiles": [
                {
                    "name": "Hall",
                    "id": "hall",
                    "profile_type": "light",
                    "on_off": {"name": "GVL.Light.cmd", "type": "BOOL"},
                }
            ],
        }
        configuration = await self.send("configuration")
        updated = await self.send(
            "remove_items",
            revision=configuration["revision"],
            items=[{"kind": "template", "id": "Basic"}],
        )
        self.assertEqual(updated["templates"], [])
        self.assertEqual(updated["lights"], configuration["lights"])

    async def test_command_ownership_in_manager_batches_edits_and_options(self):
        view = await self.send("configuration")

        def mapping(target):
            return {
                "wall": {"name": "wall"},
                "target": {"name": target},
                "mode": {"name": "operating", "values": {"heat": 1}},
            }

        def light(name, symbol):
            return {
                "name": name,
                "mapping": {
                    "on_off": {"name": name + "On"},
                    "brightness": {"name": symbol},
                },
            }

        variable = {
            "name": "TaRgEt",
            "type": "REAL",
            "friendly_name": "Override",
            "writable": True,
        }
        view = await self.send(
            "save_variable", revision=view["revision"], variable=variable
        )
        office = {"name": "Office", "mapping": mapping("target")}
        den = {"name": "Den", "mapping": mapping("other")}
        before = self.entry.options
        with self.assertRaises(HomeAssistantError) as caught:
            await self.send(
                "save_climates", revision=view["revision"], climates=[den, office]
            )
        for detail in (
            "TaRgEt",
            "Office",
            "Override",
            "variable.writable",
            "climate.target",
        ):
            self.assertIn(detail, str(caught.exception))
        self.assertIs(self.entry.options, before)
        view = await self.send(
            "save_climates", revision=view["revision"], climates=[den]
        )
        with self.assertRaisesRegex(HomeAssistantError, "climate.target"):
            await self.send(
                "save_climates",
                revision=view["revision"],
                climates=[{**office, "id": view["climates"][0]["id"]}],
            )
        bad = light("Hall", "operating")
        good = light("Porch", "dim")
        with self.assertRaisesRegex(HomeAssistantError, "light.brightness"):
            await self.send(
                "save_lights", revision=view["revision"], lights=[good, bad]
            )
        view = await self.send("save_lights", revision=view["revision"], lights=[good])
        before = self.entry.options
        with self.assertRaisesRegex(HomeAssistantError, "climate.mode"):
            await self.send(
                "save_lights",
                revision=view["revision"],
                lights=[{**bad, "id": view["lights"][0]["id"]}],
            )
        other = {**variable, "name": "OTHER"}
        with self.assertRaisesRegex(HomeAssistantError, "variable.writable"):
            await self.send("save_variable", revision=view["revision"], variable=other)
        flow = AdsMultiOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "test_command_owners"
        flow.context = {}
        await flow.async_step_init()
        form = await flow.async_step_add_variable(other)
        self.assertEqual(form["errors"]["name"], "climate_symbol_conflict")
        for detail in (
            "Override",
            "Den",
            "climate.target",
            "variable.writable",
            "OTHER",
        ):
            self.assertIn(detail, str(form["description_placeholders"]))
        fields = {
            "profile_name": "Hall",
            "on_off_symbol": "on",
            "brightness_symbol": "operating",
        }
        form = await flow.async_step_add_light(fields)
        self.assertEqual(form["errors"]["base"], "climate_symbol_conflict")
        for detail in ("Hall", "Den", "climate.mode", "light.brightness", "operating"):
            self.assertIn(detail, str(form["description_placeholders"]))
        await flow.async_step_edit_light_select({"light_name": "Porch"})
        form = await flow.async_step_edit_light({**fields, "profile_name": "Porch"})
        self.assertIn("climate.mode", str(form["description_placeholders"]))
        await flow.async_step_manage_climate({"room": "-"})
        form = await flow.async_step_climate(office)
        self.assertIn("variable.writable", str(form["description_placeholders"]))
        self.assertIs(self.entry.options, before)

    async def test_manager_and_options_validate_every_room_writer(self):
        original = await self.send("configuration")
        office = {
            "name": "Office",
            "mapping": {
                "wall": {"name": "wall"},
                "heating": {"name": "heat"},
                "target": {"name": "target"},
                "mode": {"name": "modeCmd", "values": {"heat": 1}},
            },
        }
        den = {
            "name": "Den",
            "mapping": {
                "floor": {"name": "wall"},
                "target": {"name": "modeCmd", "type": "INT"},
            },
        }
        with self.assertRaises(HomeAssistantError) as caught:
            await self.send(
                "save_climates", revision=original["revision"], climates=[den, office]
            )
        for detail in ("Office", "Den", "mode", "target", "modeCmd"):
            self.assertIn(detail, str(caught.exception))
        saved = await self.send(
            "save_climates", revision=original["revision"], climates=[office]
        )
        revision = saved["revision"]
        variable = {"name": "WALL", "type": "REAL", "writable": True}
        before = self.entry.options
        with self.assertRaisesRegex(HomeAssistantError, "WALL"):
            await self.send("save_variable", revision=revision, variable=variable)
        for mapping in (
            {"on_off": {"name": "heat"}},
            {"on_off": {"name": "on"}, "brightness": {"name": "wall", "type": "REAL"}},
            {
                "on_off": {"name": "on"},
                "entities": [
                    {
                        "kind": "button",
                        "type": "BOOL",
                        "name": "HEAT",
                        "friendly_name": "Reset",
                    }
                ],
            },
        ):
            with (
                self.subTest(mapping=mapping),
                self.assertRaisesRegex(HomeAssistantError, "invalid_mapping"),
            ):
                await self.send(
                    "save_lights",
                    revision=revision,
                    lights=[{"name": "Hall", "mapping": mapping}],
                )
        self.assertIs(self.entry.options, before)
        flow = AdsMultiOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "test_climate"
        flow.context = {}
        await flow.async_step_init()
        form = await flow.async_step_add_variable(variable)
        self.assertIn("climate_symbol_conflict", form["errors"].values())
        errors, _ = flow._validate_and_build_light_profile(
            {"profile_name": "Hall", "on_off_symbol": "heat"}
        )
        self.assertEqual(errors, {"base": "climate_symbol_conflict"})
        await flow.async_step_manage_climate({"room": "-"})
        form = await flow.async_step_climate(den)
        self.assertEqual(form["errors"]["mapping"], "climate_symbol_conflict")
        for detail in ("Office", "Den", "mode", "target", "modeCmd"):
            self.assertIn(detail, str(form["description_placeholders"]))
        read_only = await self.send(
            "save_variable", revision=revision, variable={**variable, "writable": False}
        )
        self.assertFalse(read_only["variables"][0]["writable"])

    async def test_room_commands_cannot_overwrite_shared_readings(self):
        original = await self.send("configuration")
        rooms = [
            {
                "name": name,
                "mapping": {
                    "wall": {"name": "GVL.Shared"},
                    "target": {"name": f"GVL.{name}.set"},
                },
            }
            for name in ("Hall", "Office")
        ]
        revision = original["revision"]
        with self.assertRaisesRegex(HomeAssistantError, "GVL.Shared"):
            await self.send(
                "save_climates",
                revision=revision,
                climates=[
                    rooms[0],
                    {
                        "name": "Bath",
                        "mapping": {
                            "floor": {"name": "floor"},
                            "target": {"name": "GVL.Shared"},
                        },
                    },
                ],
            )
        saved = await self.send("save_climates", revision=revision, climates=rooms)
        self.assertEqual(saved["saved"], 2)
        before = self.entry.options
        edited = {
            "id": saved["climates"][1]["id"],
            "name": "Office",
            "mapping": {
                "wall": {"name": "GVL.Other"},
                "target": {"name": "gvl.shared"},
            },
        }
        with self.assertRaisesRegex(HomeAssistantError, "gvl.shared"):
            await self.send("save_climates", revision=saved["revision"], climates=[edited])
        self.assertIs(self.entry.options, before)

    async def test_room_templates_batch_edit_and_yaml(self):
        original = await self.send("configuration")
        saved = await self.send(
            "save_template", revision=original["revision"], profile_type="climate",
            template={"name": "Room", "mapping": {
                "wall": {"name": "wall"}, "floor": {"name": "floor"},
                "target": {"name": "cmd", "feedback": {"name": "actual"}},
                "mode": {"name": "mode", "values": {"heat": 1, "cool": 2}},
            }},
        )
        with self.assertRaisesRegex(HomeAssistantError, "configuration changed"):
            await self.send("save_climates", revision=original["revision"],
                            climates=[{"name": "Room"}])
        rooms = await self.send(
            "save_climates", revision=saved["revision"], template="Room",
            climates=[{"name": "Bedroom", "base": "Rooms[1]"},
                      {"name": "Bath", "base": "Rooms[2]",
                       "mapping": {"wall": None, "primary": "floor", "mode": None}}],
        )
        bedroom, bath = rooms["climates"]
        self.assertEqual(bedroom["target"]["feedback"]["name"], "Rooms[1].actual")
        self.assertEqual(bath["floor"]["name"], "Rooms[2].floor")
        self.assertEqual(bath["fixed_mode"], "heat")
        self.assertEqual(rooms["entities"][0]["platforms"], ("climate", "sensor", "sensor"))
        restored = _validate_import_payload(_entry_to_export_payload(self.entry))
        self.assertEqual(restored["device_profiles"], rooms["climates"])
        self.assertEqual(restored["climate_templates"], rooms["climate_templates"])
        with self.assertRaisesRegex(HomeAssistantError, "Conflicting PLC types"):
            await self.send("save_variable", revision=rooms["revision"],
                            variable={"name": "Rooms[1].wall", "type": "INT"})
        changed = await self.send("save_climates", revision=rooms["revision"], climates=[{
            "name": "Suite", "id": bedroom["id"], "mapping": {
                "wall": {"name": "New.wall"}, "target": {"name": "New.target"},
            }}])
        self.assertEqual(changed["climates"][0]["id"], bedroom["id"])
        result = await self.send("remove_items", revision=changed["revision"], items=[
            {"kind": "climate", "id": bedroom["id"]},
            {"kind": "climate_template", "id": "Room"},
        ])
        self.assertEqual(result["climates"], [bath])
        self.assertEqual(result["climate_templates"], [])

    async def test_light_editors_and_yaml_agree_on_unicode_names(self):
        original = await self.send("configuration")
        saved = await self.send(
            "save_lights",
            revision=original["revision"],
            lights=[
                {"name": "Straße", "mapping": {"on_off": {"name": "GVL.first"}}},
                {"name": "Strasse", "mapping": {"on_off": {"name": "GVL.second"}}},
            ],
        )
        self.assertEqual(saved["saved"], 2)
        flow = AdsMultiOptionsFlow()
        flow._variables = []
        flow._device_profiles = saved["lights"]
        data = {"profile_name": "Straße", "on_off_symbol": "GVL.first"}
        errors, updated = flow._validate_and_build_light_profile(data, "Straße")
        self.assertEqual(errors, {})
        self.assertEqual(updated, saved["lights"][0])
        data["profile_name"] = "STRASSE"
        errors, _ = flow._validate_and_build_light_profile(data, "Straße")
        self.assertEqual(errors, {"profile_name": "light_exists"})

        payload = _entry_to_export_payload(self.entry)
        self.assertEqual(
            _validate_import_payload(payload)["device_profiles"], saved["lights"]
        )
        payload["device_profiles"] = [
            {**saved["lights"][0], "name": "STRASSE"},
            saved["lights"][1],
        ]
        with self.assertRaisesRegex(ValueError, "Profile names must be unique"):
            _validate_import_payload(payload)

        with self.assertRaisesRegex(HomeAssistantError, "already exists"):
            await self.send(
                "save_lights",
                revision=saved["revision"],
                lights=[
                    {"name": "STRASSE", "mapping": {"on_off": {"name": "GVL.third"}}}
                ],
            )

    async def test_template_batch_and_feedback_survive_yaml_and_keep_entity_ids(self):
        original = await self.send("configuration")
        configuration = await self.send(
            "save_template",
            revision=original["revision"],
            template={
                "name": "Dimmer",
                "mapping": {
                    "on_off": {"name": "cmd", "feedback": {"name": "state"}},
                    "brightness": {
                        "name": "level",
                        "type": "BYTE",
                        "feedback": {"name": "actual"},
                    },
                },
            },
        )
        drafts = [
            {"name": "Hall", "base": "GVL.Lights[1]"},
            {
                "name": "Kitchen",
                "base": "GVL.Lights[2]",
                "mapping": {"brightness": None, "on_off": {"name": "GVL.Special"}},
            },
        ]
        configuration = await self.send(
            "save_lights",
            revision=configuration["revision"],
            template="Dimmer",
            lights=drafts,
        )
        self.assertEqual(configuration["saved"], 2)
        hall, kitchen = configuration["lights"]
        self.assertEqual(hall["on_off"]["feedback"]["name"], "GVL.Lights[1].state")
        self.assertEqual(hall["brightness"]["feedback"]["type"], "BYTE")
        self.assertNotIn("brightness", kitchen)
        self.assertEqual(kitchen["on_off"]["name"], "GVL.Special")
        exported = _validate_import_payload(_entry_to_export_payload(self.entry))
        self.assertEqual(exported["light_templates"], configuration["templates"])
        self.assertEqual(exported["device_profiles"], configuration["lights"])
        with self.assertRaisesRegex(HomeAssistantError, "configuration changed"):
            await self.send(
                "save_lights", revision=original["revision"], lights=[{"name": "Other"}]
            )
        before = self.entry.options
        with self.assertRaisesRegex(HomeAssistantError, "already exists"):
            await self.send(
                "save_lights",
                revision=configuration["revision"],
                template="Dimmer",
                lights=[{"name": "Bedroom", "base": "GVL.More"}, *drafts],
            )
        self.assertIs(self.entry.options, before)

        coordinator = SimpleNamespace(
            data={"GVL.Lights[1].state": True, "GVL.Lights[1].actual": 50},
            async_write_variable=AsyncMock(),
        )
        light = AdsPlcLight(coordinator, hall, self.entry, 0)
        self.assertTrue(light.is_on)
        self.assertIn(light.brightness, (127, 128))
        await light.async_turn_off()
        coordinator.async_write_variable.assert_awaited_once_with(
            "GVL.Lights[1].cmd", "BOOL", False
        )
        self.assertTrue(light.is_on)
        points = AdsPlcCoordinator._build_read_points([], [hall, kitchen])
        self.assertEqual(
            {point["name"] for point in points},
            {"GVL.Lights[1].state", "GVL.Lights[1].actual", "GVL.Special"},
        )

        updated = await self.send(
            "save_lights",
            revision=configuration["revision"],
            lights=[
                {
                    "id": hall["id"],
                    "name": "Entrance",
                    "mapping": {"on_off": hall["on_off"]},
                }
            ],
        )
        self.assertEqual(updated["lights"][0]["id"], hall["id"])
        self.assertEqual(updated["lights"][0]["name"], "Entrance")

    async def test_light_template_extra_entities_and_rgb_round_trip(self):
        template = {
            "name": "RGB",
            "mapping": {
                "on_off": {"name": "on"},
                "red": {"name": "r", "type": "BYTE", "feedback": {"name": "actualR"}},
                "green": {"name": "g", "type": "BYTE"},
                "blue": {"name": "b", "type": "BYTE"},
                "entities": [
                    {
                        "kind": "sensor",
                        "friendly_name": "Runtime",
                        "name": "seconds",
                        "type": "DWORD",
                        "unit": "s",
                    },
                    {
                        "kind": "button",
                        "friendly_name": "Reset",
                        "name": "reset",
                        "type": "BOOL",
                    },
                ],
            },
        }
        original = await self.send("configuration")
        saved = await self.send(
            "save_template", revision=original["revision"], template=template
        )
        result = await self.send(
            "save_lights",
            revision=saved["revision"],
            template="RGB",
            lights=[
                {"name": "Hall", "base": "Lights[1]"},
                {"name": "Porch", "base": "Lights[2]", "mapping": {"entities": None}},
            ],
        )
        hall, porch = result["lights"]
        self.assertEqual(hall["red"]["feedback"]["name"], "Lights[1].actualR")
        self.assertEqual(hall["blue"]["max"], 255)
        self.assertEqual(
            [item["name"] for item in hall["entities"]],
            ["Lights[1].seconds", "Lights[1].reset"],
        )
        self.assertEqual(
            result["entities"][0]["platforms"], ("light", "sensor", "button")
        )
        self.assertNotIn("entities", porch)
        restored = _validate_import_payload(_entry_to_export_payload(self.entry))
        self.assertEqual(restored["device_profiles"], result["lights"])
        self.assertEqual(restored["light_templates"], result["templates"])

        flow = AdsMultiOptionsFlow()
        flow._variables = []
        flow._device_profiles = result["lights"]
        defaults = flow._light_form_defaults(hall)
        data = flow._light_form_schema({}, defaults)(defaults)
        errors, updated = flow._validate_and_build_light_profile(data, "Hall")
        self.assertEqual(errors, {})
        self.assertEqual(updated, hall)
        data["blue_symbol"] = ""
        errors, _ = flow._validate_and_build_light_profile(data, "Hall")
        self.assertIn("red_symbol", errors)

    async def test_light_sensor_must_match_feedback_type(self):
        original = await self.send("configuration")
        sensor = {
            "kind": "sensor",
            "friendly_name": "Actual",
            "name": "MAIN.actual",
            "type": "WORD",
        }
        mapping = {
            "on_off": {"name": "on"},
            "brightness": {
                "name": "dim",
                "type": "BYTE",
                "feedback": {"name": "MAIN.actual", "type": "INT"},
            },
            "entities": [sensor],
        }
        light = {"name": "Hall", "mapping": mapping}
        for command, args in (
            ("save_template", {"template": light}),
            ("save_lights", {"lights": [light]}),
        ):
            with (
                self.subTest(command=command),
                self.assertRaisesRegex(HomeAssistantError, "invalid_mapping"),
            ):
                await self.send(command, revision=original["revision"], **args)
        self.assertEqual(self.entry.options, {})

        sensor["type"] = "INT"
        result = await self.send(
            "save_lights", revision=original["revision"], lights=[light]
        )
        self.assertEqual(result["lights"][0]["entities"][0]["type"], "INT")
        payload = _entry_to_export_payload(self.entry)
        payload["device_profiles"][0]["entities"][0]["type"] = "WORD"
        with self.assertRaisesRegex(ValueError, "MAIN.actual"):
            _validate_import_payload(payload)

    async def test_sensor_type_conflict_across_lights_is_rejected(self):
        original = await self.send("configuration")
        hall = {
            "name": "Hall",
            "mapping": {"on_off": {"name": "on"}, "brightness": {"name": "MAIN.dim"}},
        }
        porch = {
            "name": "Porch",
            "mapping": {
                "on_off": {"name": "other"},
                "entities": [
                    {
                        "kind": "sensor",
                        "friendly_name": "Dim",
                        "name": "main.DIM",
                        "type": "WORD",
                    }
                ],
            },
        }
        with self.assertRaisesRegex(HomeAssistantError, "invalid_mapping"):
            await self.send(
                "save_lights", revision=original["revision"], lights=[hall, porch]
            )
        self.assertEqual(self.entry.options, {})

    async def test_variable_type_conflict_with_light_is_rejected_in_both_editors(self):
        original = await self.send("configuration")
        light = {
            "name": "Hall",
            "mapping": {"on_off": {"name": "on"}, "brightness": {"name": "MAIN.dim"}},
        }
        saved = await self.send(
            "save_lights", revision=original["revision"], lights=[light]
        )
        variable = {"name": "MAIN.dim", "type": "WORD"}
        with self.assertRaisesRegex(HomeAssistantError, "invalid_variable"):
            await self.send(
                "save_variable", revision=saved["revision"], variable=variable
            )
        flow = AdsMultiOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "test_conflict"
        flow.context = {}
        await flow.async_step_init()
        form = await flow.async_step_add_variable(variable)
        self.assertEqual(form["errors"], {"type": "symbol_type_conflict"})

        self.entry.options = {"variables": [variable]}
        view = await self.send("configuration")
        with self.assertRaisesRegex(HomeAssistantError, "invalid_mapping"):
            await self.send("save_lights", revision=view["revision"], lights=[light])
        await flow.async_step_init()
        errors, _ = flow._validate_and_build_light_profile(
            {
                "profile_name": "Hall",
                "on_off_symbol": "on",
                "brightness_symbol": "MAIN.dim",
            }
        )
        self.assertEqual(errors, {"base": "symbol_type_conflict"})

    async def test_native_save_rechecks_types_after_concurrent_light_addition(self):
        flow = AdsMultiOptionsFlow()
        flow.hass = self.hass
        flow.handler = self.entry.entry_id
        flow.flow_id = "test_concurrent_types"
        flow.context = {}
        await flow.async_step_init()
        flow._variables.append({"name": "dim", "type": "WORD"})
        original = await self.send("configuration")
        await self.send(
            "save_lights",
            revision=original["revision"],
            lights=[
                {
                    "name": "Hall",
                    "mapping": {
                        "on_off": {"name": "on"},
                        "brightness": {"name": "dim"},
                    },
                }
            ],
        )
        result = await flow._save_and_finish("variables")
        self.assertEqual(result["reason"], "configuration_changed")
        self.assertNotIn("variables", self.entry.options)

    async def test_rgb_commands_cannot_overlap_other_light_controls(self):
        original = await self.send("configuration")
        flow = AdsMultiOptionsFlow()
        flow._variables = []
        flow._device_profiles = []
        for control, channel in (
            ("brightness", "red"),
            ("color_temp", "green"),
            ("on_off", "blue"),
        ):
            mapping = {
                "on_off": {"name": "on"},
                "red": {"name": "r"},
                "green": {"name": "g"},
                "blue": {"name": "b"},
                control: {"name": "MAIN.shared"},
                channel: {"name": "main.SHARED"},
            }
            light = {"name": "Hall", "mapping": mapping}
            for command, args in (
                ("save_template", {"template": light}),
                ("save_lights", {"lights": [light]}),
            ):
                with (
                    self.subTest(control=control, command=command),
                    self.assertRaisesRegex(HomeAssistantError, "invalid_mapping"),
                ):
                    await self.send(command, revision=original["revision"], **args)
            errors, _ = flow._validate_and_build_light_profile(
                {
                    "profile_name": "Hall",
                    **{
                        f"{key}_symbol": point["name"] for key, point in mapping.items()
                    },
                }
            )
            self.assertEqual(errors, {"red_symbol": "invalid_rgb"})
        self.assertEqual(self.entry.options, {})

    async def test_invalid_light_mappings_leave_the_configuration_unchanged(self):
        original = await self.send("configuration")
        sensor = {
            "kind": "sensor",
            "friendly_name": "Cycles",
            "name": "count",
            "type": "DINT",
        }
        for invalid in (
            {"red": {"name": "r"}},
            {"red": {"name": "r"}, "green": {"name": "g"}, "blue": {"name": "R"}},
            {"entities": [sensor, sensor]},
            {"entities": [{**sensor, "type": "BOOL"}]},
            {"entities": [{**sensor, "kind": "button"}]},
            {"entities": [{**sensor, "kind": "button", "type": "BOOL", "name": "on"}]},
        ):
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(HomeAssistantError, "invalid_mapping"),
            ):
                await self.send(
                    "save_lights",
                    revision=original["revision"],
                    lights=[
                        {"name": "Valid", "mapping": {"on_off": {"name": "ok"}}},
                        {
                            "name": "Invalid",
                            "mapping": {"on_off": {"name": "on"}, **invalid},
                        },
                    ],
                )
            self.assertEqual(self.entry.options, {})

    def setup_catalog(self, *symbols):
        from datetime import timedelta

        frame.async_setup(self.hass)
        plc = Mock()
        plc.get_all_symbols.return_value = [ads_symbol(plc, *item) for item in symbols]

        coordinator = AdsPlcCoordinator(
            self.hass,
            plc,
            "PLC",
            "192.0.2.1.1.1",
            [],
            [],
            timedelta(seconds=30),
        )
        self.hass.data[DOMAIN][self.entry.entry_id] = {"coordinator": coordinator}
        return plc

    async def test_loaded_catalog_rejects_mistyped_manual_symbols(self):
        plc = self.setup_catalog(("MAIN.seconds", "DWORD"), ("MAIN.reset", "BOOL"))
        await self.send("symbols")
        current = await self.send("configuration")
        revision = current["revision"]
        button = {
            "kind": "button",
            "friendly_name": "Reset",
            "name": " main.Seconds ",
            "type": "BOOL",
        }
        mapping = {"on_off": {"name": "MAIN.on"}, "entities": [button]}
        for invalid in (
            mapping,
            {"on_off": {"name": "MAIN.seconds"}},
            {"on_off": {"name": "MAIN.on", "feedback": {"name": "MAIN.seconds"}}},
            {
                "on_off": {"name": "MAIN.on"},
                "brightness": {"name": "MAIN.seconds", "type": "INT"},
            },
        ):
            with (
                self.subTest(mapping=invalid),
                self.assertRaisesRegex(HomeAssistantError, "invalid_mapping.*DWORD"),
            ):
                await self.send(
                    "save_lights",
                    revision=revision,
                    lights=[{"name": "Hall", "mapping": invalid}],
                )
        with self.assertRaisesRegex(HomeAssistantError, "invalid_variable.*DWORD"):
            await self.send(
                "save_variable",
                revision=revision,
                variable={"name": "MAIN.seconds", "type": "BOOL"},
            )
        self.assertEqual(self.entry.options, {})

        button["name"] = "MAIN.manualReset"
        saved = await self.send(
            "save_lights",
            revision=revision,
            lights=[{"name": "Hall", "mapping": mapping}],
        )
        self.assertEqual(saved["lights"][0]["entities"], [button])
        plc.get_all_symbols.assert_called_once()

    async def test_loaded_catalog_checks_resolved_template_paths(self):
        self.setup_catalog(("MAIN.seconds", "DWORD"))
        await self.send("symbols")
        current = await self.send("configuration")
        template = {"name": "Switch", "mapping": {"on_off": {"name": "seconds"}}}
        with self.assertRaisesRegex(HomeAssistantError, "invalid_mapping.*DWORD"):
            await self.send(
                "save_template",
                revision=current["revision"],
                template=template,
                base="MAIN",
            )
        saved = await self.send(
            "save_template", revision=current["revision"], template=template
        )
        with self.assertRaisesRegex(HomeAssistantError, "invalid_mapping.*DWORD"):
            await self.send(
                "save_lights",
                revision=saved["revision"],
                template="Switch",
                lights=[
                    {"name": "Hall", "base": "UNKNOWN"},
                    {"name": "Porch", "base": "MAIN"},
                ],
            )
        self.assertEqual((await self.send("configuration"))["lights"], [])

    async def test_catalog_cache_and_preview_only_use_selected_published_values(self):
        plc = self.setup_catalog(("GVL.State", "BOOL"), ("GVL.Level", "REAL"))
        plc.read_by_name.side_effect = [True, float("nan")]
        first, second = await asyncio.gather(self.send("symbols"), self.send("symbols"))
        self.assertEqual(first, second)
        plc.get_all_symbols.assert_called_once()
        values = await self.send(
            "preview", names=["GVL.State", "GVL.Missing", "GVL.Level"]
        )
        self.assertEqual(values, {"GVL.State": True, "GVL.Level": None})
        self.assertEqual(plc.read_by_name.call_count, 2)
        await self.send("symbols", refresh=True)
        self.assertEqual(plc.get_all_symbols.call_count, 2)
