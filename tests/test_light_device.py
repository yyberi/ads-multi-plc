"""Exercise light profiles with real Home Assistant platforms and simulated ADS I/O."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, call, patch

import pyads
import yaml
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry, device_registry, entity_registry, frame

from custom_components import ads_multi
from custom_components.ads_multi.const import CONFIG_ENTRY_MINOR_VERSION, DOMAIN
from custom_components.ads_multi.homekit_export import get_homekit_export
from custom_components.ads_multi.light import AdsPlcLight
from custom_components.ads_multi.light_profiles import validate_light_profile
from custom_components.ads_multi.settings import async_import_settings_from_yaml


class AdsDeviceTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        hass = self.hass = HomeAssistant(self.enterContext(TemporaryDirectory()))
        loader.async_setup(hass)
        frame.async_setup(hass)
        hass.config.skip_pip = True
        path = Path(ads_multi.__file__).parent
        hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = loader.Integration(
            hass,
            ads_multi.__name__,
            path,
            json.loads((path / "manifest.json").read_text()),
            {item.name for item in path.iterdir()},
        )
        hass.config.components.add(DOMAIN)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        if hasattr(device_registry, "async_setup"):
            device_registry.async_setup(hass)
        await device_registry.async_load(hass)
        await entity_registry.async_load(hass)
        await ads_multi.async_setup(hass, {})
        self.plc = Mock()
        self.plc.add_device_notification.side_effect = [
            (index, 0) for index in range(1, 16)
        ]
        self.plc.notification.return_value = lambda callback: callback
        self.samples = {
            "on": True,
            "seconds": 7200,
            "cycles": 42,
            "actualRed": 128,
            "green": 50,
            "blue": 0.0,
            "kelvin": 3000,
            "dim": 80,
        }
        self.plc.read_by_name.side_effect = lambda name, _: self.samples[name]
        self.enterContext(
            patch.object(ads_multi, "create_plc_connection", return_value=self.plc)
        )
        self.enterContext(
            patch.object(ads_multi, "resolve_local_ip", return_value="192.0.2.20")
        )

    async def asyncTearDown(self):
        await self.hass.async_stop(force=True)

    async def setup_light(self, *, other_profiles=(), variables=(), **mapping):
        profile = validate_light_profile(
            {
                "profile_type": "light",
                "id": "hall",
                "name": "Hall",
                "on_off": {"name": "on"},
                **mapping,
            }
        )
        entry = config_entries.ConfigEntry(
            data={
                "plc_name": "PLC",
                "ams_net_id": "192.0.2.1.1.1",
                "ip_address": "192.0.2.1",
            },
            discovery_keys=MappingProxyType({}),
            domain=DOMAIN,
            minor_version=CONFIG_ENTRY_MINOR_VERSION,
            options={
                "device_profiles": [profile, *other_profiles],
                "variables": list(variables),
            },
            source=config_entries.SOURCE_USER,
            subentries_data=(),
            title="PLC",
            unique_id="192.0.2.1.1.1",
            version=1,
        )
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        return entry

    async def enable_homekit(self, selected):
        root = Path(self.hass.config.config_dir)
        (root / "homekit.yaml").write_text(
            "- name: Home Assistant\n  filter:\n    include_entities: [light.manual]\n"
        )
        export = get_homekit_export(self.hass)
        view = await export.async_settings()
        await export.async_settings(
            {"enabled": True, "selected": selected, "revision": view["revision"]}
        )
        path = root / "homekit_ads.yaml"
        self.assertEqual(yaml.safe_load(path.read_text()), sorted(selected))
        return path


class LightDeviceTests(AdsDeviceTestCase):
    async def test_options_remove_variable_revokes_homekit_even_after_readding(self):
        switch = {
            "name": "on",
            "type": "BOOL",
            "writable": True,
            "friendly_name": "Relay",
        }
        entry = await self.setup_light(variables=[switch])
        registry = entity_registry.async_get(self.hass)
        registry.async_update_entity("switch.relay", new_entity_id="switch.renamed")
        await self.hass.async_block_till_done()
        path = await self.enable_homekit(["switch.renamed", "light.hall"])
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        form = await options.async_configure(
            menu["flow_id"], {"next_step_id": "remove_variable"}
        )
        await options.async_configure(form["flow_id"], {"variable_name": "on"})
        await self.hass.async_block_till_done()
        self.assertEqual(yaml.safe_load(path.read_text()), ["light.hall"])
        self.assertIsNone(registry.async_get("switch.renamed"))
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, "variables": [switch]}
        )
        await self.hass.async_block_till_done()
        self.assertIsNotNone(registry.async_get("switch.renamed"))
        self.assertEqual(yaml.safe_load(path.read_text()), ["light.hall"])
        self.assertEqual(
            (await get_homekit_export(self.hass).async_settings())["selected"],
            ["light.hall"],
        )

    async def test_options_remove_variable_while_plc_is_unloaded(self):
        switch = {
            "name": "on",
            "type": "BOOL",
            "writable": True,
            "friendly_name": "Relay",
        }
        entry = await self.setup_light(variables=[switch])
        path = await self.enable_homekit(["switch.relay"])
        await self.hass.config_entries.async_unload(entry.entry_id)
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        form = await options.async_configure(
            menu["flow_id"], {"next_step_id": "remove_variable"}
        )
        await options.async_configure(form["flow_id"], {"variable_name": "on"})
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["variables"], [])
        self.assertIsNone(
            entity_registry.async_get(self.hass).async_get("switch.relay")
        )
        self.assertEqual(yaml.safe_load(path.read_text()), [])

    async def setup_exported_light(self):
        entry = await self.setup_light(
            entities=[
                {
                    "kind": "sensor",
                    "friendly_name": "Runtime",
                    "name": "seconds",
                    "type": "DWORD",
                },
                {
                    "kind": "button",
                    "friendly_name": "Reset",
                    "name": "resetTime",
                    "type": "BOOL",
                },
            ]
        )
        path = await self.enable_homekit(
            ["light.hall", "sensor.hall_runtime", "button.hall_reset"]
        )
        await self.hass.config_entries.async_unload(entry.entry_id)
        return entry, path

    async def test_options_remove_light_while_plc_is_unloaded(self):
        entry, path = await self.setup_exported_light()
        original = dict(entry.options)
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        form = await options.async_configure(
            menu["flow_id"], {"next_step_id": "remove_light"}
        )
        await options.async_configure(form["flow_id"], {"light_name": "Hall"})
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["device_profiles"], [])
        registry = entity_registry.async_get(self.hass)
        for key in ("light.hall", "sensor.hall_runtime", "button.hall_reset"):
            self.assertIsNone(registry.async_get(key))
        self.assertEqual(yaml.safe_load(path.read_text()), [])
        self.hass.config_entries.async_update_entry(entry, options=original)
        await self.hass.config_entries.async_setup(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertIsNotNone(registry.async_get("button.hall_reset"))
        self.assertEqual(
            (await get_homekit_export(self.hass).async_settings())["selected"], []
        )

    async def test_legacy_light_names_keep_both_entities_on_yaml_restore(self):
        other = validate_light_profile(
            {
                "profile_type": "light",
                "id": "second",
                "name": "Strasse",
                "on_off": {"name": "on"},
            }
        )
        entry = await self.setup_light(name="Straße", other_profiles=[other])
        registry = entity_registry.async_get(self.hass)

        def light_ids():
            return {
                item.unique_id: item.id
                for item in entity_registry.async_entries_for_config_entry(
                    registry, entry.entry_id
                )
                if item.domain == "light"
            }

        original = light_ids()
        self.assertEqual(len(original), 2)
        root = Path(self.hass.config.config_dir)
        backup = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = backup["entries"][0]
        plc.pop("climate_templates", None)
        source = root / "legacy.yaml"
        source.write_text(yaml.safe_dump(backup))
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, str(source)), (1, 0)
        )
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["device_profiles"], plc["device_profiles"])
        self.assertEqual(light_ids(), original)
        self.plc.write_by_name.assert_not_called()

    async def test_yaml_import_removes_only_retired_light_button_while_unloaded(self):
        entry, path = await self.setup_exported_light()
        registry = entity_registry.async_get(self.hass)
        retained = {
            key: registry.async_get(key).id
            for key in ("light.hall", "sensor.hall_runtime")
        }
        profile = entry.options["device_profiles"][0]
        updated = {**profile, "entities": profile["entities"][:1]}
        source = path.parent / "restore.yaml"
        source.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "entries": [{**entry.data, "device_profiles": [updated]}],
                }
            )
        )
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, str(source)), (1, 0)
        )
        await self.hass.async_block_till_done()
        self.assertIsNone(registry.async_get("button.hall_reset"))
        self.assertEqual(yaml.safe_load(path.read_text()), sorted(retained))
        for key, registry_id in retained.items():
            self.assertEqual(registry.async_get(key).id, registry_id)

    async def test_yaml_import_removes_only_retired_variable_platforms(self):
        level = {"name": "dim", "type": "INT", "writable": True}
        switch = {
            "name": "on",
            "type": "BOOL",
            "writable": True,
            "friendly_name": "Relay",
        }
        entry = await self.setup_light(variables=[level, switch])
        registry = entity_registry.async_get(self.hass)
        sensor = registry.async_get("sensor.dim")
        path = await self.enable_homekit(["number.dim", "sensor.dim", "switch.relay"])
        await self.hass.config_entries.async_unload(entry.entry_id)
        source = path.parent / "restore.yaml"
        source.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "entries": [
                        {
                            **entry.data,
                            "device_profiles": entry.options["device_profiles"],
                            "variables": [{**level, "writable": False}],
                        }
                    ],
                }
            )
        )
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, str(source)), (1, 0)
        )
        await self.hass.async_block_till_done()
        self.assertEqual(yaml.safe_load(path.read_text()), ["sensor.dim"])
        self.assertIsNone(registry.async_get("switch.relay"))
        self.assertIsNone(registry.async_get("number.dim"))
        self.assertEqual(registry.async_get("sensor.dim").id, sensor.id)
        self.assertIsNotNone(registry.async_get("light.hall"))

    async def test_nonfinite_feedback_does_not_block_light_setup_or_recovery(self):
        self.samples["kelvin"] = float("nan")
        other = validate_light_profile(
            {
                "profile_type": "light",
                "id": "other",
                "name": "Other",
                "on_off": {"name": "on"},
            }
        )
        entry = await self.setup_light(
            other_profiles=[other], color_temp={"name": "kelvin", "type": "LREAL"}
        )
        self.assertEqual(self.hass.states.get("light.other").state, "on")
        self.assertIsNone(
            self.hass.states.get("light.hall").attributes.get("color_temp_kelvin")
        )
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        for value, expected in (
            (float("inf"), None),
            (float("-inf"), None),
            (3200.2, 3200),
        ):
            coordinator.async_set_updated_data({**coordinator.data, "kelvin": value})
            state = self.hass.states.get("light.hall")
            self.assertEqual(state.attributes.get("color_temp_kelvin"), expected)

    async def test_off_during_rgb_write_is_applied_last(self):
        started, resume = asyncio.Event(), asyncio.Event()
        writes = []

        async def write(name, _kind, value):
            writes.append((name, value))
            if name == "red":
                started.set()
                await resume.wait()

        coordinator = Mock(data={})
        coordinator.async_write_variable = write
        profile = validate_light_profile(
            {
                "profile_type": "light",
                "id": "hall",
                "name": "Hall",
                "on_off": {"name": "on"},
                "red": {"name": "red"},
                "green": {"name": "green"},
                "blue": {"name": "blue"},
            }
        )
        light = AdsPlcLight(coordinator, profile, Mock(entry_id="plc"), 0)
        rgb = asyncio.create_task(light.async_turn_on(rgb_color=(255, 0, 100)))
        await asyncio.wait_for(started.wait(), timeout=1)
        off = asyncio.create_task(light.async_turn_off())
        await asyncio.sleep(0)
        resume.set()
        await asyncio.wait_for(asyncio.gather(rgb, off), timeout=1)
        self.assertEqual(
            writes,
            [("red", 255), ("green", 0), ("blue", 100), ("on", True), ("on", False)],
        )

    async def test_feedback_gaps_do_not_switch_color_mode(self):
        entry = await self.setup_light(
            red={"name": "actualRed", "type": "REAL"},
            green={"name": "green"},
            blue={"name": "blue"},
            color_temp={"name": "kelvin", "type": "LREAL"},
        )
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]

        def update(key, value, mode):
            coordinator.async_set_updated_data({**coordinator.data, key: value})
            self.assertEqual(
                self.hass.states.get("light.hall").attributes["color_mode"], mode
            )

        for gap in (None, float("nan")):
            update("actualRed", gap, "color_temp")
            update("actualRed", 128, "color_temp")
        update("actualRed", None, "color_temp")
        update("actualRed", 0, "rgb")
        for gap in (None, float("nan")):
            update("kelvin", gap, "rgb")
            update("kelvin", 3000, "rgb")
        update("kelvin", None, "rgb")
        update("kelvin", 4000, "color_temp")

    async def test_rgb_rounding_respects_fractional_limits(self):
        await self.setup_light(
            red={"name": "actualRed", "type": "BYTE", "min": 0.2, "max": 100.8},
            green={"name": "green", "type": "INT", "min": -100.8, "max": -0.2},
            blue={"name": "blue", "type": "LREAL", "min": 0.25, "max": 0.75},
        )
        for channel, red, green, blue in ((0, 1, -100, 0.25), (255, 100, -1, 0.75)):
            self.plc.write_by_name.reset_mock()
            await self.hass.services.async_call(
                "light",
                "turn_on",
                {"entity_id": "light.hall", "rgb_color": [channel] * 3},
                blocking=True,
            )
            self.assertEqual(
                self.plc.write_by_name.call_args_list,
                [
                    call("actualRed", red, pyads.PLCTYPE_BYTE),
                    call("green", green, pyads.PLCTYPE_INT),
                    call("blue", blue, pyads.PLCTYPE_LREAL),
                    call("on", True, pyads.PLCTYPE_BOOL),
                ],
            )

    def test_rgb_integer_channel_requires_a_representable_value(self):
        with self.assertRaisesRegex(ValueError, "integer"):
            validate_light_profile(
                {
                    "profile_type": "light",
                    "name": "Hall",
                    "on_off": {"name": "on"},
                    "red": {"name": "red", "type": "BYTE", "min": 0.2, "max": 0.8},
                    "green": {"name": "green"},
                    "blue": {"name": "blue"},
                }
            )

    async def test_old_invalid_blue_channel_prevents_partial_rgb_writes(self):
        profile = validate_light_profile(
            {
                "profile_type": "light",
                "name": "Hall",
                "on_off": {"name": "on"},
                "brightness": {"name": "dim"},
                "red": {"name": "red"},
                "green": {"name": "green"},
                "blue": {"name": "blue", "type": "BYTE"},
            }
        )
        profile["blue"].update(min=0.2, max=0.8)
        coordinator = Mock(data={}, async_write_variable=AsyncMock())
        light = AdsPlcLight(coordinator, profile, Mock(entry_id="plc"), 0)
        with self.assertRaisesRegex(ServiceValidationError, "integer"):
            await light.async_turn_on(brightness=50, rgb_color=(10, 20, 30))
        coordinator.async_write_variable.assert_not_awaited()

    async def test_rgb_with_dimming_kelvin_and_separate_feedback(self):
        entry = await self.setup_light(
            red={"name": "red", "type": "BYTE", "feedback": {"name": "actualRed"}},
            green={"name": "green", "max": 100},
            blue={"name": "blue", "type": "REAL", "max": 1},
            brightness={"name": "dim"},
            color_temp={"name": "kelvin"},
        )
        state = self.hass.states.get("light.hall")
        self.assertEqual(
            set(state.attributes["supported_color_modes"]), {"rgb", "color_temp"}
        )
        self.assertEqual(state.attributes["brightness"], 204)
        await self.hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": "light.hall", "rgb_color": [255, 0, 255], "brightness": 51},
            blocking=True,
        )
        self.assertEqual(
            self.plc.write_by_name.call_args_list,
            [
                call("dim", 20, pyads.PLCTYPE_INT),
                call("red", 255, pyads.PLCTYPE_BYTE),
                call("green", 0, pyads.PLCTYPE_INT),
                call("blue", 1.0, pyads.PLCTYPE_REAL),
                call("on", True, pyads.PLCTYPE_BOOL),
            ],
        )
        state = self.hass.states.get("light.hall")
        self.assertEqual(state.attributes["color_mode"], "rgb")
        self.assertEqual(state.attributes["rgb_color"], (128, 0, 255))
        await self.hass.services.async_call(
            "light",
            "turn_on",
            {"entity_id": "light.hall", "color_temp_kelvin": 4000},
            blocking=True,
        )
        self.assertEqual(
            self.hass.states.get("light.hall").attributes["color_mode"], "color_temp"
        )
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        coordinator.async_set_updated_data({**coordinator.data, "actualRed": 10})
        self.assertEqual(
            self.hass.states.get("light.hall").attributes["rgb_color"], (10, 0, 255)
        )

    def assert_only_plc_device(self, entry):
        devices = device_registry.async_entries_for_config_entry(
            device_registry.async_get(self.hass), entry.entry_id
        )
        self.assertEqual(
            [device.identifiers for device in devices], [{(DOMAIN, entry.entry_id)}]
        )
        return devices[0].id

    async def test_reload_detaches_legacy_light_devices_without_recreating_entities(
        self,
    ):
        entry = await self.setup_light(
            entities=[
                {
                    "kind": "sensor",
                    "friendly_name": "Runtime",
                    "name": "seconds",
                    "type": "DWORD",
                },
                {
                    "kind": "button",
                    "friendly_name": "Reset",
                    "name": "resetTime",
                    "type": "BOOL",
                },
            ]
        )
        plc_id = self.assert_only_plc_device(entry)
        devices = device_registry.async_get(self.hass)
        registry = entity_registry.async_get(self.hass)
        await self.hass.config_entries.async_unload(entry.entry_id)
        legacy = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, registry.async_get("light.hall").unique_id)},
            name="Hall",
        )
        await area_registry.async_load(self.hass)
        areas = area_registry.async_get(self.hass)
        downstairs = areas.async_create("Downstairs")
        hallway = areas.async_create("Hallway")
        devices.async_update_device(legacy.id, area_id=downstairs.id)
        registry.async_update_entity(
            "light.hall", new_entity_id="light.front_door", name="Front door"
        )
        registry.async_update_entity("sensor.hall_runtime", area_id=hallway.id)
        registry.async_update_entity(
            "button.hall_reset", disabled_by=entity_registry.RegistryEntryDisabler.USER
        )
        original = {}
        for key in ("light.front_door", "sensor.hall_runtime", "button.hall_reset"):
            original[key] = registry.async_update_entity(key, device_id=legacy.id)
        self.assertTrue(await self.hass.config_entries.async_setup(entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(self.assert_only_plc_device(entry), plc_id)
        for key, previous in original.items():
            current = registry.async_get(key)
            self.assertEqual(current.id, previous.id)
            self.assertEqual(current.unique_id, previous.unique_id)
            self.assertIsNone(current.device_id)
        self.assertEqual(registry.async_get("light.front_door").name, "Front door")
        self.assertEqual(registry.async_get("light.front_door").area_id, downstairs.id)
        self.assertEqual(registry.async_get("sensor.hall_runtime").area_id, hallway.id)
        self.assertTrue(registry.async_get("button.hall_reset").disabled)
        self.assertEqual(self.hass.states.get("light.front_door").state, "on")
        self.plc.write_by_name.assert_not_called()

    async def test_edit_preserves_entities_and_removes_only_retired_entities(self):
        sensor = {
            "kind": "sensor",
            "friendly_name": "Runtime",
            "name": "seconds",
            "type": "DWORD",
            "unit": "s",
        }
        reset = {
            "kind": "button",
            "friendly_name": "Reset",
            "name": "resetTime",
            "type": "BOOL",
        }
        entry = await self.setup_light(entities=[sensor, reset])
        registry = entity_registry.async_get(self.hass)
        plc_id = self.assert_only_plc_device(entry)
        runtime = registry.async_get("sensor.hall_runtime")
        profile = {
            **entry.options["device_profiles"][0],
            "name": "Entrance",
            "entities": [{**sensor, "friendly_name": "Hours on"}],
        }
        self.hass.config_entries.async_update_entry(
            entry, options={"device_profiles": [profile]}
        )
        await self.hass.async_block_till_done()
        self.assertIsNone(registry.async_get("button.hall_reset"))
        self.assertEqual(self.assert_only_plc_device(entry), plc_id)
        self.assertEqual(registry.async_get("sensor.hall_runtime").id, runtime.id)
        self.assertEqual(
            self.hass.states.get("sensor.hall_runtime").attributes["friendly_name"],
            "Entrance Hours on",
        )
        self.assertEqual(self.hass.states.get("sensor.hall_runtime").state, "7200")
        self.plc.write_by_name.assert_not_called()

    async def test_on_off_light_with_two_counters_and_independent_resets(self):
        entry = await self.setup_light(
            entities=[
                {
                    "kind": "sensor",
                    "friendly_name": "Runtime",
                    "name": "seconds",
                    "type": "DWORD",
                    "state_class": "total_increasing",
                    "unit": "s",
                },
                {
                    "kind": "button",
                    "friendly_name": "Reset runtime",
                    "name": "resetTime",
                    "type": "BOOL",
                },
                {
                    "kind": "sensor",
                    "friendly_name": "Cycles",
                    "name": "cycles",
                    "type": "DINT",
                    "async_read": True,
                },
                {
                    "kind": "button",
                    "friendly_name": "Reset cycles",
                    "name": "resetCycles",
                    "type": "BOOL",
                },
            ]
        )
        registry = entity_registry.async_get(self.hass)
        plc_id = self.assert_only_plc_device(entry)
        self.assertEqual(
            self.hass.states.get("light.hall").attributes["supported_color_modes"],
            ["onoff"],
        )
        for entity_id in (
            "light.hall",
            "sensor.hall_runtime",
            "sensor.hall_cycles",
            "button.hall_reset_runtime",
            "button.hall_reset_cycles",
        ):
            self.assertIsNone(registry.async_get(entity_id).device_id)
        self.assertEqual(
            self.hass.states.get("button.hall_reset_cycles").attributes[
                "friendly_name"
            ],
            "Hall Reset cycles",
        )
        runtime = self.hass.states.get("sensor.hall_runtime")
        self.assertEqual(runtime.attributes["device_class"], "duration")
        self.assertEqual(runtime.attributes["state_class"], "total_increasing")
        self.assertEqual(runtime.state, "7200")
        self.assertEqual(self.hass.states.get("sensor.hall_cycles").state, "42")
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        self.assertEqual(
            {point["name"]: point["async_read"] for point in coordinator.read_points},
            {"seconds": False, "cycles": True, "on": True},
        )
        self.plc.write_by_name.assert_not_called()
        for key in ("runtime", "cycles"):
            await self.hass.services.async_call(
                "button",
                "press",
                {"entity_id": f"button.hall_reset_{key}"},
                blocking=True,
            )
        self.assertEqual(
            self.plc.write_by_name.call_args_list,
            [
                call("resetTime", True, pyads.PLCTYPE_BOOL),
                call("resetCycles", True, pyads.PLCTYPE_BOOL),
            ],
        )
        self.assertEqual(self.hass.states.get("sensor.hall_runtime").state, "7200")
        self.samples["seconds"] = 0
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get("sensor.hall_runtime").state, "0")
        self.hass.config_entries.async_update_entry(
            entry, options={"device_profiles": []}
        )
        await self.hass.async_block_till_done()
        self.assertEqual(self.assert_only_plc_device(entry), plc_id)
        self.assertIsNone(registry.async_get("light.hall"))
        self.assertIsNone(registry.async_get("button.hall_reset_cycles"))
        self.assertIsNone(registry.async_get("sensor.hall_runtime"))
