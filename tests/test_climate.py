"""Verify room controls with Home Assistant and simulated TwinCAT feedback."""

from ctypes import c_float
from pathlib import Path
from unittest.mock import call

import pyads
import yaml
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

# HA 2026.9 installs its validation backend on import.
import voluptuous as vol
from test_light_device import AdsDeviceTestCase

from custom_components.ads_multi.climate_profiles import (
    validate_climate_profile,
    validate_climate_template,
)
from custom_components.ads_multi.const import DOMAIN
from custom_components.ads_multi.entity_profiles import (
    ensure_profile_ids,
    resolve_mapping,
)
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
        self.samples.update(wall=20, target=20, hall_target=16)
        await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    target={"name": "target", "min": 16, "max": 24.2, "step": 0.2},
                ),
                room(
                    "Hall",
                    wall={"name": "wall"},
                    target={"name": "hall_target", "min": 16, "max": 16.2, "step": 0.2},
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

    async def test_legacy_external_writers_cannot_bypass_room_commands(self):
        self.samples.update(wall=20, target=21, mode=1, preset=1, red=0)
        office = room(
            wall={"name": "wall"},
            target={"name": "target", "min": 16, "max": 25, "step": 0.5},
            mode={"name": "mode", "values": {"off": 0, "heat": 1}},
            preset={"name": "preset", "values": {"Home": 1, "Away": 2}},
        )
        entry = await self.setup_light(
            other_profiles=[office, {**office, "id": "den", "name": "Den"}],
            variables=[
                {
                    "name": "target",
                    "type": "REAL",
                    "friendly_name": "Override",
                    "writable": True,
                },
                {
                    "name": "mode",
                    "type": "INT",
                    "friendly_name": "Control",
                    "writable": True,
                },
            ],
            brightness={"name": "mode", "type": "INT"},
            red={"name": "red"},
            green={"name": "green"},
            blue={"name": "preset"},
        )
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        for entity, value in (
            ("override", 35),
            ("override", 15),
            ("override", 20.3),
            ("override", 22),
            ("control", 23),
        ):
            with self.subTest(entity=entity, value=value):
                with self.assertRaises(ServiceValidationError):
                    await self.hass.services.async_call(
                        "number",
                        "set_value",
                        {"entity_id": f"number.{entity}", "value": value},
                        blocking=True,
                    )
                self.plc.write_by_name.assert_not_called()
        for fields in ({"brightness": 255}, {"rgb_color": [32, 64, 128]}):
            with self.subTest(fields=fields):
                with self.assertRaises(ServiceValidationError):
                    await self.hass.services.async_call(
                        "light",
                        "turn_on",
                        {"entity_id": "light.hall", **fields},
                        blocking=True,
                    )
                self.plc.write_by_name.assert_not_called()
        with self.assertRaises(ServiceValidationError):
            coordinator.write_variable("TaRgEt", "REAL", 35)
        with self.assertRaises(ServiceValidationError) as caught:
            await coordinator.async_write_variable("MODE", "INT", 23)
        for detail in (
            "Control",
            "Hall",
            "Office",
            "climate.mode",
            "light.brightness",
            "variable.writable",
        ):
            self.assertIn(detail, str(caught.exception))
        with self.assertRaises(ServiceValidationError):
            await coordinator.async_write_variable(
                "mode", "INT", 2, climate_role="preset"
            )
        self.plc.write_by_name.assert_not_called()
        state = self.hass.states.get("climate.office")
        self.assertEqual((state.state, state.attributes["temperature"]), ("heat", 21))
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.den", "temperature": 22.5, "hvac_mode": "heat"},
            blocking=True,
        )
        await self.hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": "climate.office", "preset_mode": "Away"},
            blocking=True,
        )
        self.assertEqual(
            self.plc.write_by_name.call_args_list,
            [
                call("target", 22.5, pyads.PLCTYPE_REAL),
                call("mode", 1, pyads.PLCTYPE_INT),
                call("preset", 2, pyads.PLCTYPE_INT),
            ],
        )
        self.assertEqual(
            self.hass.states.get("climate.office").attributes["temperature"], 22.5
        )

    async def test_yaml_reserves_every_thermostat_command_for_climate_writes(self):
        entry = await self.setup_light()
        root = Path(self.hass.config.config_dir)
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = document["entries"][0]
        light = plc["device_profiles"][0]
        office = room(
            wall={"name": "wall"},
            mode={"name": "operating", "values": {"off": 0, "heat": 1}},
            preset={"name": "program", "values": {"Home": 1}},
        )
        source = root / "commands.yaml"
        original = entry.options
        for role, symbol, kind, channels in (
            ("target", "TaRgEt", "REAL", ["variable.writable", "light.brightness"]),
            (
                "mode",
                "operating",
                "INT",
                [
                    "variable.writable",
                    "light.brightness",
                    "light.on_off",
                    "light.button",
                ],
            ),
            (
                "preset",
                "program",
                "INT",
                ["light.color_temp", "light.red", "light.green", "light.blue"],
            ),
        ):
            for channel in channels:
                extra = {}
                variables = []
                writer = "Hall"
                if channel == "variable.writable":
                    writer = "Override"
                    variables = [
                        {
                            "name": symbol,
                            "type": kind,
                            "friendly_name": writer,
                            "writable": True,
                        }
                    ]
                elif channel == "light.button":
                    extra["entities"] = [
                        {
                            "kind": "button",
                            "name": symbol,
                            "friendly_name": "Reset",
                            "type": "BOOL",
                        }
                    ]
                elif channel == "light.on_off":
                    extra["on_off"] = {"name": symbol}
                else:
                    key = channel.split(".")[1]
                    if key in ("red", "green", "blue"):
                        extra = {
                            color: {"name": color} for color in ("red", "green", "blue")
                        }
                    extra[key] = {"name": symbol, "type": kind}
                with self.subTest(role=role, channel=channel):
                    plc.update(
                        device_profiles=[{**light, **extra}, office],
                        variables=variables,
                    )
                    source.write_text(yaml.safe_dump(document))
                    with self.assertRaises(HomeAssistantError) as caught:
                        await async_import_settings_from_yaml(self.hass, str(source))
                    for detail in (
                        symbol,
                        "Office",
                        writer,
                        f"climate.{role}",
                        channel,
                    ):
                        self.assertIn(detail, str(caught.exception))
                    self.assertIs(entry.options, original)
        aborted = await self.hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "import"},
            data={
                **entry.data,
                "ams_net_id": "192.0.2.2.1.1",
                "device_profiles": [office],
                "variables": [
                    {
                        "name": "target",
                        "type": "REAL",
                        "friendly_name": "Override",
                        "writable": True,
                    }
                ],
            },
        )
        self.assertEqual(aborted["reason"], "invalid_import")
        for detail in ("Office", "Override", "climate.target", "variable.writable"):
            self.assertIn(detail, aborted["description_placeholders"]["detail"])
        self.plc.write_by_name.assert_not_called()

    async def test_read_only_command_sensor_and_independent_plc_writer(self):
        self.samples.update(wall=20, target=21)
        entry = await self.setup_light()
        root = Path(self.hass.config.config_dir)
        source = root / "sensors.yaml"
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = document["entries"][0]
        plc["device_profiles"].extend(
            [room(name, wall={"name": "wall"}) for name in ("Office", "Den")]
        )
        sensor = {
            "name": "target",
            "type": "REAL",
            "friendly_name": "Setpoint",
            "writable": False,
        }
        plc["variables"] = [sensor]
        source.write_text(yaml.safe_dump(document))
        await async_import_settings_from_yaml(self.hass, str(source))
        await self.hass.async_block_till_done()
        self.assertEqual(float(self.hass.states.get("sensor.setpoint").state), 21)
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.office", "temperature": 22.5},
            blocking=True,
        )
        self.assertEqual(self.hass.states.get("sensor.setpoint").state, "22.5")
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "import"},
            data={
                **entry.data,
                "plc_name": "Other",
                "ams_net_id": "192.0.2.2.1.1",
                "ip_address": "192.0.2.2",
                "device_profiles": [],
                "variables": [{**sensor, "writable": True}],
            },
        )
        await self.hass.async_block_till_done()
        other = self.hass.data[DOMAIN][result["result"].entry_id]["coordinator"]
        await other.async_write_variable("target", "REAL", 35)
        self.plc.write_by_name.assert_called_with("target", 35, pyads.PLCTYPE_REAL)
        self.assertEqual(
            self.hass.states.get("climate.office").attributes["temperature"], 22.5
        )

    async def test_old_settings_protect_all_writers_and_preflight_light(self):
        self.samples.update(wall=20, heating=False, cooling=False, actual=21)
        entry = await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    heating={"name": "heating"},
                    cooling={"name": "cooling"},
                    target={"name": "target", "feedback": {"name": "actual"}},
                )
            ],
            variables=[
                {
                    "name": "wall",
                    "type": "REAL",
                    "friendly_name": "Override",
                    "writable": True,
                },
                {
                    "name": "heating",
                    "type": "BOOL",
                    "friendly_name": "Relay",
                    "writable": True,
                },
                {
                    "name": "actual",
                    "type": "REAL",
                    "friendly_name": "Feedback",
                    "writable": True,
                },
            ],
            on_off={"name": "cooling"},
            brightness={"name": "dim"},
            entities=[
                {
                    "kind": "button",
                    "name": "heating",
                    "type": "BOOL",
                    "friendly_name": "Reset",
                }
            ],
        )
        for entity, action, fields in (
            ("number.override", "set_value", {"value": 33}),
            ("number.feedback", "set_value", {"value": 22}),
            ("switch.relay", "turn_on", {}),
            ("button.hall_reset", "press", {}),
            ("light.hall", "turn_on", {"brightness": 128}),
            ("light.hall", "turn_off", {}),
        ):
            with self.subTest(entity=entity, action=action):
                self.assertIsNotNone(self.hass.states.get(entity))
                with self.assertRaises(ServiceValidationError):
                    await self.hass.services.async_call(
                        entity.split(".")[0],
                        action,
                        {"entity_id": entity, **fields},
                        blocking=True,
                    )
                self.plc.write_by_name.assert_not_called()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        with self.assertRaises(ServiceValidationError):
            coordinator.write_variable("WALL", "REAL", 33)
        self.plc.write_by_name.assert_not_called()
        self.assertEqual(
            self.hass.states.get("climate.office").attributes["current_temperature"], 20
        )

    async def test_old_light_dimmer_cannot_write_floor(self):
        self.samples.update(floor=20, target=21)
        await self.setup_light(
            other_profiles=[room(floor={"name": "floor"})],
            brightness={"name": "floor", "type": "REAL"},
        )
        with self.assertRaises(ServiceValidationError):
            await self.hass.services.async_call(
                "light",
                "turn_on",
                {"entity_id": "light.hall", "brightness": 128},
                blocking=True,
            )
        self.plc.write_by_name.assert_not_called()

    async def test_yaml_rejects_all_writers_and_incompatible_rooms(self):
        entry = await self.setup_light()
        root = Path(self.hass.config.config_dir)
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = document["entries"][0]
        light = plc["device_profiles"][0]
        source = root / "conflict.yaml"
        original = entry.options
        office = room(
            wall={"name": "wall"},
            cooling={"name": "cooling"},
            heating={"name": "heating"},
            mode={"name": "mode", "values": {"off": 0, "heat": 1}},
            target={"name": "target", "feedback": {"name": "actual"}},
        )
        for key, extra, variables in (
            ("wall", {}, [{"name": "WALL", "type": "REAL", "writable": True}]),
            ("actual", {}, [{"name": "actual", "type": "REAL", "writable": True}]),
            ("heating", {}, [{"name": "heating", "type": "BOOL", "writable": True}]),
            ("cooling", {"on_off": {"name": "cooling"}}, []),
            ("wall", {"brightness": {"name": "wall", "type": "REAL"}}, []),
            (
                "heating",
                {
                    "entities": [
                        {
                            "name": "heating",
                            "type": "BOOL",
                            "kind": "button",
                            "friendly_name": "Reset",
                        }
                    ]
                },
                [],
            ),
        ):
            with self.subTest(key=key, extra=extra):
                plc.update(
                    device_profiles=[office, {**light, **extra}], variables=variables
                )
                source.write_text(yaml.safe_dump(document))
                with self.assertRaisesRegex(HomeAssistantError, "(?i)" + key):
                    await async_import_settings_from_yaml(self.hass, str(source))
                self.assertIs(entry.options, original)
        for role, other, point in (
            ("mode", "target", {"name": "MODE", "type": "INT"}),
            ("mode", "preset", {"name": "mode", "values": {"Home": 1}}),
            ("mode", "mode", {"name": "mode", "values": {"heat": 2}}),
            ("target", "target", {"name": "target", "min": 10}),
            ("target", "target", {"name": "target", "max": 28}),
            ("target", "target", {"name": "target", "step": 0.2}),
        ):
            den = room("Den", wall={"name": "wall"}, **{other: point})
            for pair in ([office, den], [den, office]):
                with self.subTest(
                    role=role, other=other, point=point, first=pair[0]["name"]
                ):
                    plc.update(device_profiles=pair, variables=[])
                    source.write_text(yaml.safe_dump(document))
                    with self.assertRaises(HomeAssistantError) as caught:
                        await async_import_settings_from_yaml(self.hass, str(source))
                    for detail in ("Office", "Den", role, other, point["name"]):
                        self.assertIn(detail.lower(), str(caught.exception).lower())
                    self.assertIs(entry.options, original)
        self.plc.write_by_name.assert_not_called()

    async def test_legacy_room_commands_conflict_before_combined_write(self):
        self.samples.update(wall=20, target=21, mode=1)
        await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    mode={"name": "mode", "values": {"off": 0, "heat": 1}},
                ),
                room(
                    "Den", wall={"name": "wall"}, target={"name": "mode", "type": "INT"}
                ),
            ]
        )
        for name, fields in (("office", {"hvac_mode": "heat"}), ("den", {})):
            with self.assertRaises(ServiceValidationError) as caught:
                await self.hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {"entity_id": f"climate.{name}", "temperature": 23, **fields},
                    blocking=True,
                )
            for detail in ("Office", "Den", "mode", "target"):
                self.assertIn(detail, str(caught.exception))
        self.plc.write_by_name.assert_not_called()

    async def test_compatible_rooms_and_separate_plcs(self):
        self.samples.update(wall=20, target=21, mode=1)
        mapping = dict(
            wall={"name": "wall"},
            mode={"name": "mode", "values": {"off": 0, "heat": 1}},
        )
        await self.setup_light(other_profiles=[room(**mapping), room("Den", **mapping)])
        await self.hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.den", "temperature": 23, "hvac_mode": "heat"},
            blocking=True,
        )
        self.assertEqual(
            self.hass.states.get("climate.office").attributes["temperature"], 23
        )
        result = await self.hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "import"},
            data={
                "plc_name": "Other",
                "ams_net_id": "192.0.2.2.1.1",
                "ip_address": "192.0.2.2",
                "variables": [
                    {
                        "name": "wall",
                        "friendly_name": "Other",
                        "type": "REAL",
                        "writable": True,
                    }
                ],
            },
        )
        await self.hass.async_block_till_done()
        other = self.hass.data[DOMAIN][result["result"].entry_id]["coordinator"]
        await other.async_write_variable("wall", "REAL", 33)
        self.plc.write_by_name.assert_called_with("wall", 33, pyads.PLCTYPE_REAL)
        self.assertEqual(
            self.hass.states.get("climate.office").attributes["current_temperature"], 20
        )

    async def test_yaml_explicit_ids_keep_registry_homekit_and_write_targets(self):
        self.samples.update(wall=20, target=21, other=22, other_on=False)
        entry = await self.setup_light(other_profiles=[room(wall={"name": "wall"})])
        registry = entity_registry.async_get(self.hass)
        selected = ["climate.office", "light.hall"]
        path = await self.enable_homekit(selected)

        def identities():
            return [
                (registry.async_get(key).id, registry.async_get(key).unique_id)
                for key in [*selected, "sensor.office_wall_temperature"]
            ]

        original = identities()
        root = path.parent
        source = root / "restore.yaml"
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = document["entries"][0]
        light, office = plc["device_profiles"]
        existing = [{**office, "name": "Original"}, {**light, "name": "Original light"}]
        new = [
            {
                "name": "Office",
                "profile_type": "climate",
                "wall": {"name": "wall"},
                "target": {"name": "other"},
            },
            {"name": "Hall", "profile_type": "light", "on_off": {"name": "other_on"}},
        ]
        for rows in (new + existing, existing + new):
            plc["device_profiles"] = rows
            source.write_text(yaml.safe_dump(document))
            self.assertEqual(
                await async_import_settings_from_yaml(self.hass, str(source)), (1, 0)
            )
            await self.hass.async_block_till_done()
            self.assertEqual(identities(), original)
            self.assertEqual(yaml.safe_load(path.read_text()), selected)
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.office", "temperature": 23},
                blocking=True,
            )
            self.plc.write_by_name.assert_called_with("target", 23, pyads.PLCTYPE_REAL)
            await self.hass.services.async_call(
                "light", "turn_on", {"entity_id": "light.hall"}, blocking=True
            )
            self.plc.write_by_name.assert_called_with("on", True, pyads.PLCTYPE_BOOL)
            self.assertEqual(
                {p["name"]: p["id"] for p in entry.options["device_profiles"]},
                {
                    "Original": "office",
                    "Original light": "hall",
                    "Office": "office_2",
                    "Hall": "hall_2",
                },
            )

    def test_existing_light_ids_still_load_with_legacy_suffixes(self):
        profiles = [
            {"profile_type": "light", "name": label, "id": profile_id}
            for label, profile_id in (
                ("Hall 1", "hall_1"),
                ("Hall-1", "hall_1"),
                ("Porch", "hall_1_2"),
            )
        ]
        self.assertEqual(
            [p["id"] for p in ensure_profile_ids(profiles)],
            ["hall_1", "hall_1_3", "hall_1_2"],
        )

    async def test_yaml_rejects_normalized_duplicate_ids_per_platform(self):
        entry = await self.setup_light()
        root = Path(self.hass.config.config_dir)
        source = root / "restore.yaml"
        document = yaml.safe_load((root / "ads_multi_settings.yaml").read_text())
        plc = document["entries"][0]
        light = plc["device_profiles"][0]
        self.samples.update(wall=20, target=21)
        hall = room("Hall", wall={"name": "wall"})
        original = entry.options
        for profile in (light, hall):
            for duplicate in ("hall", "Hall!"):
                with self.subTest(kind=profile["profile_type"], duplicate=duplicate):
                    plc["device_profiles"] = [
                        profile,
                        {**profile, "name": "New", "id": duplicate},
                    ]
                    source.write_text(yaml.safe_dump(document))
                    with self.assertRaisesRegex(HomeAssistantError, "(?i)id.*hall"):
                        await async_import_settings_from_yaml(self.hass, str(source))
                    self.assertIs(entry.options, original)
        options = self.hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        form = await options.async_configure(
            menu["flow_id"], {"next_step_id": "import_settings"}
        )
        invalid = await options.async_configure(
            form["flow_id"], {"file_path": str(source)}
        )
        self.assertEqual(invalid["errors"]["base"], "import_failed")
        self.assertIn("hall", invalid["description_placeholders"]["conflict"])
        self.assertIs(entry.options, original)
        plc["device_profiles"] = [light, hall]
        source.write_text(yaml.safe_dump(document))
        await async_import_settings_from_yaml(self.hass, str(source))
        await self.hass.async_block_till_done()
        self.assertEqual(
            [p["id"] for p in entry.options["device_profiles"]], ["hall", "hall"]
        )

    async def test_real_feedback_preserves_off_grid_and_decodes_float32(self):
        self.samples.update(wall=20, actual=c_float(20.15).value)
        entry = await self.setup_light(
            other_profiles=[
                room(
                    wall={"name": "wall"},
                    floor={"name": "wall"},
                    target={
                        "name": "cmd",
                        "feedback": {"name": "actual"},
                        "step": 0.05,
                    },
                )
            ]
        )

        def read():
            return self.hass.states.get("climate.office").attributes["temperature"]

        self.assertEqual(read(), 20.15)
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        coordinator.async_set_updated_data({**coordinator.data, "actual": 20.163})
        self.assertEqual(read(), 20.163)
        self.plc.write_by_name.assert_not_called()

    async def test_precise_setpoint_attributes_and_commands(self):
        cases = [
            (5, 0.25, 20.25),
            (5, 0.05, 20.15),
            (15.25, 0.5, 20.25),
            (5, 0.1, 20.1),
            (15.1, 0.2, 20.1),
            (5, 0.5, 20.5),
            (5, 1, 20),
        ]
        self.samples.update(wall=20)
        rooms = []
        for i, (minimum, step, value) in enumerate(cases):
            key = f"room{i}"
            self.samples[key] = value
            rooms.append(
                room(
                    key,
                    wall={"name": "wall"},
                    target={"name": key, "min": minimum, "step": step},
                )
            )
        await self.setup_light(other_profiles=rooms)
        for i, (minimum, step, value) in enumerate(cases):
            with self.subTest(step=step, minimum=minimum):
                entity = f"climate.room{i}"
                attrs = self.hass.states.get(entity).attributes
                self.assertEqual(
                    (
                        attrs["min_temp"],
                        attrs["target_temp_step"],
                        attrs["temperature"],
                    ),
                    (minimum, step, value),
                )
                await self.hass.services.async_call(
                    "climate",
                    "set_temperature",
                    {"entity_id": entity, "temperature": value + step},
                    blocking=True,
                )
                self.plc.write_by_name.assert_called_with(
                    f"room{i}", round(value + step, 2), pyads.PLCTYPE_REAL
                )

    async def test_fahrenheit_step_and_celsius_write_boundaries(self):
        self.hass.config.units = US_CUSTOMARY_SYSTEM
        self.samples.update(wall=20, target=20, integer=20, precise=20.25)
        await self.setup_light(
            other_profiles=[
                room(wall={"name": "wall"}),
                room(
                    "Den",
                    wall={"name": "wall"},
                    target={"name": "integer", "type": "INT"},
                ),
                room(
                    "Bath",
                    wall={"name": "wall"},
                    target={"name": "precise", "min": 15.25, "step": 0.25},
                ),
            ]
        )
        for name, key, low, step, value, next_value, expected, kind in (
            ("office", "target", 41, 0.9, 68, 68.9, 20.5, pyads.PLCTYPE_REAL),
            ("den", "integer", 41, 1.8, 68, 69.8, 21, pyads.PLCTYPE_INT),
            ("bath", "precise", 59.45, 0.45, 68.45, 68.9, 20.5, pyads.PLCTYPE_REAL),
        ):
            with self.subTest(name=name):
                entity = f"climate.{name}"
                attrs = self.hass.states.get(entity).attributes
                self.assertEqual(
                    (
                        attrs["min_temp"],
                        attrs["max_temp"],
                        attrs["target_temp_step"],
                        attrs["temperature"],
                    ),
                    (low, 95, step, value),
                )

                async def send(temp):
                    await self.hass.services.async_call(
                        "climate",
                        "set_temperature",
                        {"entity_id": entity, "temperature": temp},
                        blocking=True,
                    )

                self.plc.write_by_name.reset_mock()
                for invalid in (68.5, low - 0.01, 95.01):
                    with self.assertRaises(ServiceValidationError):
                        await send(invalid)
                self.plc.write_by_name.assert_not_called()
                for requested, native in (
                    (next_value, expected),
                    (value, self.samples[key]),
                    (low, 15.25 if name == "bath" else 5),
                    (95, 35),
                ):
                    await send(requested)
                    self.plc.write_by_name.assert_called_with(key, native, kind)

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
