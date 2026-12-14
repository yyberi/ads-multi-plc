"""Verify room controls with Home Assistant and simulated TwinCAT feedback."""

from pathlib import Path
from unittest.mock import call

import pyads
import yaml
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry

# HA 2026.9 installs its validation backend on import.
import voluptuous as vol
from test_light_device import AdsDeviceTestCase

from custom_components.ads_multi.climate_profiles import (
    validate_climate_profile,
    validate_climate_template,
)
from custom_components.ads_multi.const import DOMAIN
from custom_components.ads_multi.entity_profiles import resolve_mapping
from custom_components.ads_multi.settings import async_import_settings_from_yaml


def room(name="Office", **mapping):
    return validate_climate_profile(
        {
            "name": name,
            "id": name.lower(),
            "profile_type": "climate",
            "target": {"name": "target"},
            **mapping,
        }
    )


class ClimateTests(AdsDeviceTestCase):
    async def test_wall_floor_and_dual_room(self):
        self.samples.update(wall=20.2, floor=26.1, target=21.5)
        entry = await self.setup_light(
            other_profiles=[
                room(wall={"name": "wall"}),
                room("Bath", floor={"name": "floor"}, fixed_mode="cool"),
                room(
                    "Hall",
                    wall={"name": "wall"},
                    floor={"name": "floor"},
                    primary="floor",
                ),
            ]
        )
        get = self.hass.states.get
        self.assertEqual(get("climate.office").attributes["current_temperature"], 20.2)
        self.assertNotIn("control_output", get("climate.office").attributes)
        self.assertEqual(get("climate.bath").state, "cool")
        self.assertEqual(get("climate.bath").attributes["current_temperature"], 26.1)
        self.assertEqual(get("climate.hall").attributes["current_temperature"], 26.1)
        self.assertEqual(get("sensor.hall_wall_temperature").state, "20.2")
        self.assertEqual(get("sensor.hall_floor_temperature").state, "26.1")
        self.assertIsNone(get("sensor.bath_wall_temperature"))
        self.assertIsNone(get("sensor.office_floor_temperature"))
        self.assertEqual(get("light.hall").state, "on")
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        self.assertEqual(len(coordinator.read_points), 4)
        self.assertTrue(all(p["async_read"] for p in coordinator.read_points))
        self.plc.write_by_name.assert_not_called()
        coordinator.async_set_updated_data({**coordinator.data, "floor": float("nan")})
        self.assertIsNone(get("climate.hall").attributes["current_temperature"])
        self.assertEqual(get("sensor.hall_floor_temperature").state, "unknown")
        self.assertEqual(get("sensor.hall_wall_temperature").state, "20.2")
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.office",
                "temperature": 22.5,
            },
            blocking=True,
        )
        self.assertEqual(get("climate.office").attributes["temperature"], 22.5)

    async def test_idle_requires_feedback_for_the_current_mode(self):
        self.samples.update(wall=21, target=22, mode=1, heating=False, cooling=False)
        mode = {
            "name": "mode",
            "values": {"off": 0, "heat": 1, "cool": 2, "auto": 3, "heat_cool": 4},
        }
        entry = await self.setup_light(
            other_profiles=[
                room(
                    name,
                    wall={"name": "wall"},
                    mode=mode,
                    **{key: {"name": key} for key in signals},
                )
                for name, signals in (
                    ("Office", ("heating",)),
                    ("Bath", ("cooling",)),
                    ("Hall", ("heating", "cooling")),
                )
            ]
        )
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]

        def actions(**samples):
            coordinator.async_set_updated_data({**coordinator.data, **samples})
            return tuple(
                self.hass.states.get(f"climate.{name}").attributes.get("hvac_action")
                for name in ("office", "bath", "hall")
            )

        for code, expected in (
            (1, ("idle", None, "idle")),
            (2, (None, "idle", "idle")),
            (3, (None, None, "idle")),
            (4, (None, None, "idle")),
            (0, ("off", "off", "off")),
            (99, (None, None, None)),
        ):
            with self.subTest(code=code):
                self.assertEqual(actions(mode=code), expected)
        self.assertEqual(actions(mode=3, cooling=None), (None, None, None))
        self.assertEqual(actions(heating=True), ("heating", None, "heating"))
        self.assertEqual(actions(cooling=True), ("heating", "cooling", None))
        self.assertEqual(actions(heating=False), (None, "cooling", "cooling"))

    async def test_setpoint_steps_start_at_minimum_and_tolerate_roundoff(self):
        self.samples.update(wall=21, target=20.1)
        await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    target={"name": "target", "min": 15.1, "max": 27, "step": 0.2},
                )
            ]
        )

        async def set_temperature(value):
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.office", "temperature": value},
                blocking=True,
            )

        state = self.hass.states.get("climate.office")
        self.assertEqual(state.attributes["max_temp"], 26.9)
        for value in (20.0, 20.31, 27):
            with self.subTest(value=value), self.assertRaises(ServiceValidationError):
                await set_temperature(value)
        self.plc.write_by_name.assert_not_called()
        for value, expected in (
            (15.1, 15.1),
            (20.3, 20.3),
            (20.1 + 3 * 0.2, 20.7),
            (26.9, 26.9),
        ):
            await set_temperature(value)
            self.plc.write_by_name.assert_called_with(
                "target", expected, pyads.PLCTYPE_REAL
            )

    async def test_temperature_service_normalizes_both_step_boundaries(self):
        self.samples.update(wall=20, target=20)
        await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    target={"name": "target", "min": 16, "max": 24.2, "step": 0.2},
                ),
                room(
                    "Hall",
                    wall={"name": "wall"},
                    target={"name": "target", "min": 16, "max": 16.2, "step": 0.2},
                ),
            ]
        )
        state = self.hass.states.get("climate.office")
        self.assertEqual(state.attributes["min_temp"], 16)
        self.assertEqual(state.attributes["max_temp"], 24.2)
        self.assertEqual(
            self.hass.states.get("climate.hall").attributes["max_temp"], 16.2
        )

        async def send(value):
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.office", "temperature": value},
                blocking=True,
            )

        for invalid in (15.999, 24.201, 24.4):
            with self.assertRaises(ServiceValidationError):
                await send(invalid)
        self.plc.write_by_name.assert_not_called()
        await send(16 + 41 * 0.2)
        await send(24.2 - 41 * 0.2)
        self.assertEqual(
            self.plc.write_by_name.call_args_list,
            [
                call("target", 24.2, pyads.PLCTYPE_REAL),
                call("target", 16.0, pyads.PLCTYPE_REAL),
            ],
        )

    async def test_yaml_rejects_cross_room_commands_before_applying(self):
        entry = await self.setup_light()
        root = Path(self.hass.config.config_dir)
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        original = entry.options
        sensor = room("Hall", wall={"name": "GVL.RoomTemp"})
        control = room("Bath", floor={"name": "floor"}, target={"name": "gvl.roomtemp"})
        source = root / "conflict.yaml"
        for pair in ([sensor, control], [control, sensor]):
            document["entries"][0]["device_profiles"] = pair
            source.write_text(yaml.safe_dump(document))
            with self.assertRaisesRegex(HomeAssistantError, "gvl.roomtemp"):
                await async_import_settings_from_yaml(self.hass, str(source))
            self.assertIs(entry.options, original)
        aborted = await self.hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "import"},
            data={
                **entry.data,
                "ams_net_id": "192.0.2.2.1.1",
                "device_profiles": [control, sensor],
            },
        )
        self.assertEqual(aborted["reason"], "invalid_import")
        self.plc.write_by_name.assert_not_called()

    async def test_existing_conflict_blocks_combined_write_before_setpoint(self):
        self.samples.update(wall=21, target=20, mode=1, feedback=1)
        await self.setup_light(
            other_profiles=[
                room(
                    "Hall",
                    wall={"name": "wall"},
                    preset={
                        "name": "preset",
                        "values": {"Home": 1},
                        "feedback": {"name": "feedback"},
                    },
                ),
                room(
                    wall={"name": "wall"},
                    mode={
                        "name": "feedback",
                        "values": {"heat": 1, "cool": 2},
                    },
                ),
            ]
        )
        with self.assertRaises(ServiceValidationError):
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.office", "temperature": 22, "hvac_mode": "cool"},
                blocking=True,
            )
        self.plc.write_by_name.assert_not_called()

    async def test_commands_use_separate_feedback_and_validate_before_writing(self):
        self.samples.update(
            wall=21.1,
            floor=25.3,
            actual=21.5,
            state=10,
            program=3,
            heating=True,
            cooling=False,
            humidity=42,
            output=65,
        )
        entry = await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    floor={"name": "floor"},
                    target={
                        "name": "cmd",
                        "min": 15,
                        "max": 27,
                        "feedback": {"name": "actual"},
                    },
                    mode={
                        "name": "mode",
                        "feedback": {"name": "state"},
                        "values": {"off": 0, "heat": 10, "cool": 20},
                    },
                    preset={
                        "name": "preset",
                        "feedback": {"name": "program"},
                        "values": {"Home": 3, "Away": 4},
                    },
                    heating={"name": "heating"},
                    cooling={"name": "cooling"},
                    humidity={"name": "humidity"},
                    output={"name": "output"},
                )
            ]
        )
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        self.assertFalse(
            {"cmd", "mode", "preset"} & {p["name"] for p in coordinator.read_points}
        )

        def state():
            return self.hass.states.get("climate.office")

        async def service(action, **fields):
            await self.hass.services.async_call(
                "climate",
                action,
                {
                    "entity_id": "climate.office",
                    **fields,
                },
                blocking=True,
            )

        self.assertEqual(state().state, "heat")
        self.assertEqual(state().attributes["current_temperature"], 21.1)
        self.assertEqual(state().attributes["current_humidity"], 42)
        self.assertEqual(state().attributes["control_output"], 65)
        self.assertEqual(state().attributes["hvac_action"], "heating")
        self.assertEqual(state().attributes["preset_mode"], "Home")
        self.assertEqual(
            self.hass.states.get("sensor.office_controller_output").state, "65"
        )
        for fields in (
            {"temperature": 28},
            {"temperature": 23, "hvac_mode": "auto"},
            {"temperature": 20.3, "hvac_mode": "cool"},
        ):
            with self.assertRaises(ServiceValidationError):
                await service("set_temperature", **fields)
        self.plc.write_by_name.assert_not_called()
        await service("set_temperature", temperature=22, hvac_mode="cool")
        await service("set_preset_mode", preset_mode="Away")
        await service("set_hvac_mode", hvac_mode="off")
        self.assertEqual(
            self.plc.write_by_name.call_args_list,
            [
                call("cmd", 22.0, pyads.PLCTYPE_REAL),
                call("mode", 20, pyads.PLCTYPE_INT),
                call("preset", 4, pyads.PLCTYPE_INT),
                call("mode", 0, pyads.PLCTYPE_INT),
            ],
        )
        self.assertEqual(state().state, "heat")
        self.assertEqual(state().attributes["temperature"], 21.5)
        coordinator.async_set_updated_data(
            {
                **coordinator.data,
                "actual": 22,
                "state": 20,
                "heating": False,
                "cooling": True,
                "program": 4,
            }
        )
        self.assertEqual(state().state, "cool")
        self.assertEqual(state().attributes["hvac_action"], "cooling")
        self.assertEqual(state().attributes["preset_mode"], "Away")
        for value, expected in ((0, 0), (float("nan"), None), (43.5, 43.5)):
            coordinator.async_set_updated_data({**coordinator.data, "output": value})
            self.assertEqual(state().attributes["control_output"], expected)
        coordinator.async_set_updated_data(
            {**coordinator.data, "state": 99, "program": 99}
        )
        self.assertEqual(state().state, "unknown")
        self.assertIsNone(state().attributes["preset_mode"])

    async def test_room_edit_and_removal_keep_light_and_retire_only_removed_sensors(
        self,
    ):
        self.samples.update(wall=21, floor=25, target=22)
        profile = room("Hall", wall={"name": "wall"}, floor={"name": "floor"})
        entry = await self.setup_light(other_profiles=[profile])
        registry = entity_registry.async_get(self.hass)
        original = registry.async_get("climate.hall").id
        path = await self.enable_homekit(
            ["climate.hall", "sensor.hall_floor_temperature", "light.hall"]
        )
        light = entry.options["device_profiles"][0]
        del profile["floor"]
        self.hass.config_entries.async_update_entry(
            entry, options={"device_profiles": [light, {**profile, "name": "Entrance"}]}
        )
        await self.hass.async_block_till_done()
        self.assertEqual(registry.async_get("climate.hall").id, original)
        self.assertIsNone(registry.async_get("sensor.hall_floor_temperature"))
        self.assertEqual(
            yaml.safe_load(path.read_text()), ["climate.hall", "light.hall"]
        )
        await self.hass.config_entries.async_unload(entry.entry_id)
        self.hass.config_entries.async_update_entry(
            entry, options={"device_profiles": [light]}
        )
        await self.hass.async_block_till_done()
        self.assertIsNone(registry.async_get("climate.hall"))
        self.assertIsNone(registry.async_get("sensor.hall_wall_temperature"))
        self.assertEqual(yaml.safe_load(path.read_text()), ["light.hall"])

    async def test_yaml_restores_room_template_and_light(self):
        entry = await self.setup_light()
        template = validate_climate_template(
            {
                "name": "Room",
                "mapping": {
                    "floor": {"name": "floor"},
                    "target": {"name": "target"},
                    "mode": {
                        "name": "mode",
                        "values": {"off": 0, "heat": 1, "cool": 2},
                    },
                },
            }
        )
        profile = room("Bath", **resolve_mapping(template["mapping"], "GVL.Rooms[1]"))
        self.samples.update(
            {
                "GVL.Rooms[1].floor": 25.0,
                "GVL.Rooms[1].target": 24.5,
                "GVL.Rooms[1].mode": 0,
            }
        )
        root = Path(self.hass.config.config_dir)
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = document["entries"][0]
        plc["device_profiles"].append(profile)
        plc["climate_templates"] = [template]
        source = root / "rooms.yaml"
        source.write_text(yaml.safe_dump(document))
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, str(source)), (1, 0)
        )
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["climate_templates"], [template])
        self.assertEqual(self.hass.states.get("climate.bath").state, "off")
        self.assertEqual(self.hass.states.get("light.hall").state, "on")
        self.assertEqual(entry.options["device_profiles"][1], profile)
        self.plc.write_by_name.assert_not_called()

    async def test_native_options_create_and_remove_room_with_plc_offline(self):
        entry = await self.setup_light()
        await self.hass.config_entries.async_unload(entry.entry_id)
        options = self.hass.config_entries.options

        async def open_room(key):
            menu = await options.async_init(entry.entry_id)
            select = await options.async_configure(
                menu["flow_id"], {"next_step_id": "manage_climate"}
            )
            return await options.async_configure(select["flow_id"], {"room": key})

        form = await open_room("-")
        invalid = await options.async_configure(
            form["flow_id"], {"name": "Office", "mapping": {"target": {"name": "cmd"}}}
        )
        self.assertEqual(invalid["errors"]["mapping"], "invalid_climate")
        result = await options.async_configure(
            form["flow_id"],
            {
                "name": "Office",
                "mapping": {"target": {"name": "cmd"}, "floor": {"name": "floor"}},
            },
        )
        self.assertEqual(result["data"]["device_profiles"][1]["primary"], "floor")
        form = await open_room("-")
        invalid = await options.async_configure(
            form["flow_id"],
            {
                "name": "Bath",
                "mapping": {"target": {"name": "FLOOR"}, "wall": {"name": "wall"}},
            },
        )
        self.assertEqual(invalid["errors"]["mapping"], "climate_symbol_conflict")
        form = await open_room("office")
        result = await options.async_configure(form["flow_id"], {"remove": True})
        self.assertEqual(
            [p["profile_type"] for p in result["data"]["device_profiles"]], ["light"]
        )
        self.plc.write_by_name.assert_not_called()

    def test_invalid_profiles(self):
        for mapping in [
            {},
            {"primary": "wall", "floor": {"name": "floor"}},
            {"wall": {"name": "target"}},
            {"floor": {"name": "floor", "type": "BOOL"}},
            {"wall": {"name": "wall"}, "target": {"name": "set", "step": -1}},
            {
                "wall": {"name": "wall"},
                "mode": {"name": "mode", "values": {"heat": 3, "cool": 3}},
            },
            {
                "wall": {"name": "wall"},
                "mode": {"name": "mode", "type": "BYTE", "values": {"heat": 256}},
            },
        ]:
            with (
                self.subTest(mapping=mapping),
                self.assertRaises((vol.Invalid, ValueError)),
            ):
                room(**mapping)
