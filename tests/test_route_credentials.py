"""Verify route credentials across setup, options flows, and YAML restores."""

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import yaml
from homeassistant import config_entries, data_entry_flow, loader
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry, entity_registry, frame
from homeassistant.helpers.config_validation import custom_serializer

try:
    from probatio import to_field_list
except ImportError:  # Older Home Assistant releases use Voluptuous directly.
    from voluptuous_serialize import convert as to_field_list

from custom_components import ads_multi
from custom_components.ads_multi import config_flow, light, panel
from custom_components.ads_multi.const import CONFIG_ENTRY_MINOR_VERSION, DOMAIN
from custom_components.ads_multi.settings import (
    async_export_settings_to_yaml,
    async_import_settings_from_yaml,
)

AMS_NET_ID = "192.0.2.10.1.1"
PLC_SETTINGS = {
    "plc_name": "Test PLC",
    "ams_net_id": AMS_NET_ID,
    "ip_address": "192.0.2.10",
    "sender_ams": "192.0.2.20.1.1",
    "enable_route_config": True,
    "route_username": "plc-user",
}
ORIGINAL_PASSWORD = "example initial credential"
UPDATED_PASSWORD = " example replacement credential "
SECRET_KEY = "legacy_ads_route_password"


class RouteCredentialTests(unittest.IsolatedAsyncioTestCase):
    """Run the integration with real Home Assistant storage and mocked PLC I/O."""

    async def asyncSetUp(self):
        self.config_dir = Path(self.enterContext(TemporaryDirectory()))
        self.connect = self.enterContext(
            patch.object(ads_multi, "create_plc_connection")
        )
        self.enterContext(
            patch.object(ads_multi, "resolve_local_ip", return_value="192.0.2.20")
        )
        self.enterContext(
            patch.object(config_entries.ConfigEntries, "async_forward_entry_setups")
        )
        self.enterContext(
            patch.object(
                config_entries.ConfigEntries,
                "async_unload_platforms",
                return_value=True,
            )
        )

    async def asyncTearDown(self):
        if hasattr(self, "hass"):
            await self.hass.async_stop(force=True)

    async def start_hass(self, stored_entries=()):
        self.hass = hass = HomeAssistant(str(self.config_dir))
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
        if stored_entries:
            await config_entries.ConfigEntryStore(hass).async_save(
                {"entries": [entry.as_dict() for entry in stored_entries]}
            )
        await hass.config_entries.async_initialize()
        if hasattr(device_registry, "async_setup"):
            device_registry.async_setup(hass)
        await device_registry.async_load(hass)
        await entity_registry.async_load(hass)
        await ads_multi.async_setup(hass, {})

    def make_entry(
        self, data=None, options=None, minor_version=CONFIG_ENTRY_MINOR_VERSION
    ):
        data = {**PLC_SETTINGS, **(data or {})}
        return config_entries.ConfigEntry(
            data=data,
            discovery_keys=MappingProxyType({}),
            domain=DOMAIN,
            minor_version=minor_version,
            options=options or {},
            source=config_entries.SOURCE_USER,
            subentries_data=(),
            title="Test PLC",
            unique_id=data["ams_net_id"],
            version=1,
        )

    async def open_route_form(self, entry):
        flow = await self.hass.config_entries.options.async_init(entry.entry_id)
        return await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "manage_route"}
        )

    def write_import_file(self, **fields):
        path = self.config_dir / "restore.yaml"
        path.write_text(
            yaml.safe_dump({"version": 1, "entries": [{**PLC_SETTINGS, **fields}]}),
            encoding="utf-8",
        )
        return str(path)

    async def test_migration_persists_effective_credentials_for_both_plcs(self):
        first = self.make_entry(
            {
                "route_password": ORIGINAL_PASSWORD,
                "route_password_secret": SECRET_KEY,
                "device_profiles": [
                    {
                        "profile_type": "light",
                        "id": "hall_light",
                        "name": "Hall light",
                        "on_off": {"name": "MAIN.light", "type": "BOOL"},
                    }
                ],
            },
            {
                "route_password": UPDATED_PASSWORD,
                "route_username": "updated-user",
                "variables": [],
            },
            minor_version=1,
        )
        second = self.make_entry(
            {"ams_net_id": "192.0.2.11.1.1", "route_password": ORIGINAL_PASSWORD},
            {"route_password": ""},
            minor_version=1,
        )

        await self.start_hass((first, second))
        self.assertTrue(await self.hass.config_entries.async_setup(first.entry_id))
        self.assertTrue(await self.hass.config_entries.async_setup(second.entry_id))
        await self.hass.async_stop(force=True)

        await self.start_hass()
        for original, expected_password in ((first, UPDATED_PASSWORD), (second, "")):
            with self.subTest(entry_id=original.entry_id):
                entry = self.hass.config_entries.async_get_known_entry(
                    original.entry_id
                )
                self.assertEqual(entry.unique_id, original.unique_id)
                self.assertEqual(entry.minor_version, CONFIG_ENTRY_MINOR_VERSION)
                self.assertEqual(entry.data["route_password"], expected_password)
                self.assertNotIn("route_password", entry.options)
                self.assertNotIn("route_username", entry.options)
                self.assertNotIn("route_password_secret", entry.data)
                self.assertEqual(
                    entry.data.get("device_profiles"),
                    original.data.get("device_profiles"),
                )
                self.assertTrue(
                    await self.hass.config_entries.async_setup(entry.entry_id)
                )
                self.assertEqual(
                    self.connect.call_args.args[3]["route_password"], expected_password
                )
        entry = self.hass.config_entries.async_get_known_entry(first.entry_id)
        self.assertEqual(entry.data["route_username"], "updated-user")
        self.assertEqual(entry.options["variables"], [])
        lights = []
        await light.async_setup_entry(self.hass, entry, lights.extend)
        self.assertEqual(
            [entity.unique_id for entity in lights],
            [f"ads_multi_{first.entry_id}_hall_light_light"],
        )

    async def test_initial_setup_keeps_the_exact_password_in_data(self):
        await self.start_hass()
        manager = self.hass.config_entries.flow
        form = await manager.async_init(DOMAIN, context={"source": "user"})
        schema = to_field_list(form["data_schema"], custom_serializer=custom_serializer)
        password_field = next(
            item for item in schema if item["name"] == "route_password"
        )
        self.assertEqual(password_field["selector"]["text"]["type"], "password")
        self.assertNotIn("default", password_field)
        fields = {
            key: value for key, value in PLC_SETTINGS.items() if key != "sender_ams"
        }
        with (
            patch.object(
                config_flow, "resolve_sender_ams", return_value="192.0.2.20.1.1"
            ),
            patch.object(config_flow, "test_connection", return_value=True) as probe,
        ):
            result = await manager.async_configure(
                form["flow_id"], {**fields, "route_password": UPDATED_PASSWORD}
            )
        self.assertEqual(result["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        [entry] = self.hass.config_entries.async_entries(DOMAIN)
        self.assertEqual(entry.minor_version, CONFIG_ENTRY_MINOR_VERSION)
        self.assertEqual(entry.data["route_password"], UPDATED_PASSWORD)
        self.assertEqual(probe.call_args.args[3]["route_password"], UPDATED_PASSWORD)
        self.assertEqual(
            self.connect.call_args.args[3]["route_password"], UPDATED_PASSWORD
        )
        self.assertNotIn("route_password", entry.options)

    async def test_manager_add_plc_runs_the_native_flow_and_removes_failed_attempts(
        self,
    ):
        await self.start_hass()
        manager = self.hass.config_entries.flow
        fields = {
            key: value for key, value in PLC_SETTINGS.items() if key != "sender_ams"
        }
        fields.update(
            route_password=UPDATED_PASSWORD,
            route_host=" 192.0.2.20 ",
            route_name="manager-test",
        )

        async def submit(plc, *, admin=True):
            response = self.hass.loop.create_future()
            connection = SimpleNamespace(
                user=SimpleNamespace(is_admin=admin),
                send_result=lambda _, content: response.set_result(content),
                async_handle_exception=lambda _, error: response.set_exception(error),
            )
            panel._add_plc(self.hass, connection, {"id": 1, "plc": plc})
            return await asyncio.wait_for(response, timeout=1)

        with (
            patch.object(
                config_flow, "resolve_sender_ams", return_value="192.0.2.20.1.1"
            ),
            patch.object(
                config_flow, "test_connection", side_effect=[False, True, True]
            ) as probe,
        ):
            with self.assertRaises(Unauthorized):
                await submit(fields, admin=False)
            invalid_port = await submit({**fields, "ip_port": "65536"})
            self.assertEqual(
                invalid_port["errors"], {"base": "invalid_connection_fields"}
            )
            invalid_ams = await submit({**fields, "ams_net_id": "invalid"})
            self.assertEqual(
                invalid_ams["errors"], {"ams_net_id": "invalid_ams_net_id"}
            )
            probe.assert_not_called()
            self.assertEqual(manager.async_progress_by_handler(DOMAIN), [])

            unavailable = await submit(fields)
            self.assertEqual(unavailable["errors"], {"base": "cannot_connect"})
            self.assertEqual(manager.async_progress_by_handler(DOMAIN), [])
            self.assertFalse(self.hass.config_entries.async_entries(DOMAIN))

            created = await submit(fields)
            [entry] = self.hass.config_entries.async_entries(DOMAIN)
            self.assertEqual(created, {"entry_id": entry.entry_id})
            self.assertEqual(entry.data["route_password"], UPDATED_PASSWORD)
            self.assertEqual(entry.data["route_host"], "192.0.2.20")
            self.assertEqual(probe.call_args.args[2], 851)
            self.assertEqual(
                probe.call_args.args[3]["route_password"], UPDATED_PASSWORD
            )
            self.assertEqual(probe.call_args.args[3]["route_name"], "manager-test")

            duplicate = await submit(fields)
            self.assertEqual(duplicate["errors"], {"base": "already_configured"})
            self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
            self.assertEqual(manager.async_progress_by_handler(DOMAIN), [])

    async def test_manager_removes_plc_and_allows_adding_same_ams_id(self):
        await self.start_hass()
        original = self.make_entry()
        other = self.make_entry(
            {"ams_net_id": "192.0.2.11.1.1", "ip_address": "192.0.2.11"}
        )
        await self.hass.config_entries.async_add(original)
        await self.hass.config_entries.async_add(other)
        automatic_backup = self.config_dir / "ads_multi_settings.yaml"
        manual_backup = await async_export_settings_to_yaml(
            self.hass, "manual-backup.yaml"
        )
        before = manual_backup.read_text()
        registry = entity_registry.async_get(self.hass)
        original_sensor = registry.async_get_or_create(
            "sensor", DOMAIN, "original", config_entry=original
        )
        other_sensor = registry.async_get_or_create(
            "sensor", DOMAIN, "other", config_entry=other
        )

        async def call(handler, fields, *, admin=True):
            response = self.hass.loop.create_future()
            connection = SimpleNamespace(
                user=SimpleNamespace(is_admin=admin),
                send_result=lambda _, content: response.set_result(content),
                async_handle_exception=lambda _, error: response.set_exception(error),
            )
            handler(self.hass, connection, {"id": 1, **fields})
            return await asyncio.wait_for(response, timeout=1)

        remove = {"entry_id": original.entry_id}
        with self.assertRaises(Unauthorized):
            await call(panel._remove_plc, remove, admin=False)
        self.assertIn(original.entry_id, self.hass.data[DOMAIN])
        self.assertEqual(
            await call(panel._remove_plc, remove),
            {"require_restart": False, "backup_updated": True},
        )
        self.assertIsNone(self.hass.config_entries.async_get_entry(original.entry_id))
        self.assertNotIn(original.entry_id, self.hass.data[DOMAIN])
        self.connect.return_value.close.assert_called_once()
        self.assertIsNone(registry.async_get(original_sensor.entity_id))
        self.assertIsNotNone(registry.async_get(other_sensor.entity_id))
        snapshot = yaml.safe_load(automatic_backup.read_text())
        self.assertEqual(
            [entry["ams_net_id"] for entry in snapshot["entries"]],
            [other.unique_id],
        )
        self.assertEqual(manual_backup.read_text(), before)

        fields = {
            key: value for key, value in PLC_SETTINGS.items() if key != "sender_ams"
        }
        with (
            patch.object(
                config_flow, "resolve_sender_ams", return_value="192.0.2.20.1.1"
            ),
            patch.object(config_flow, "test_connection", return_value=True),
        ):
            result = await call(panel._add_plc, {"plc": fields})
        replacement = self.hass.config_entries.async_get_entry(result["entry_id"])
        self.assertEqual(replacement.unique_id, original.unique_id)
        self.assertNotEqual(replacement.entry_id, original.entry_id)
        self.assertIs(self.hass.config_entries.async_get_entry(other.entry_id), other)

    async def test_route_form_retains_replaces_and_clears_the_password(self):
        await self.start_hass()
        entry = self.make_entry(
            {"route_password": ORIGINAL_PASSWORD}, {"enable_route_config": False}
        )
        await self.hass.config_entries.async_add(entry)
        form = await self.open_route_form(entry)
        conflict = await self.hass.config_entries.options.async_configure(
            form["flow_id"],
            {"clear_route_password": True, "route_password": UPDATED_PASSWORD},
        )
        self.assertEqual(
            conflict["errors"], {"clear_route_password": "replace_or_clear_password"}
        )
        self.assertNotIn(UPDATED_PASSWORD, str(conflict))
        self.hass.config_entries.options.async_abort(form["flow_id"])
        for fields, expected in (
            (
                {
                    "route_name": "New route name",
                    "route_host": "ha.example",
                    "route_password": "",
                },
                ORIGINAL_PASSWORD,
            ),
            ({"route_password": UPDATED_PASSWORD}, UPDATED_PASSWORD),
            ({"clear_route_password": True}, ""),
        ):
            with self.subTest(field_names=list(fields)):
                form = await self.open_route_form(entry)
                schema = to_field_list(
                    form["data_schema"], custom_serializer=custom_serializer
                )
                password_field = next(
                    item for item in schema if item["name"] == "route_password"
                )
                self.assertEqual(password_field["selector"]["text"]["type"], "password")
                self.assertNotIn("default", password_field)
                self.assertNotIn(ORIGINAL_PASSWORD, str(form))
                self.assertNotIn(UPDATED_PASSWORD, str(form))
                self.assertFalse(form["data_schema"]({})["enable_route_config"])
                result = await self.hass.config_entries.options.async_configure(
                    form["flow_id"], fields
                )
                self.assertEqual(result["type"], data_entry_flow.FlowResultType.ABORT)
                self.assertEqual(result["reason"], "route_settings_saved")
                await self.hass.async_block_till_done()
                self.assertEqual(entry.data["route_password"], expected)
                self.assertEqual(
                    self.connect.call_args.args[3]["route_password"], expected
                )
                self.assertEqual(
                    self.connect.call_args.args[3]["route_host"], "ha.example"
                )
                self.assertNotIn("route_password", entry.options)

    async def test_export_and_new_yaml_restore_do_not_need_the_secrets_file(self):
        await self.start_hass()
        entry = self.make_entry({"route_password": ORIGINAL_PASSWORD})
        secrets_path = self.config_dir / "secrets.yaml"
        secrets = "# Managed by the user\nvalid_key: !include private.yaml\n"
        secrets_path.write_text(secrets, encoding="utf-8")
        await self.hass.config_entries.async_add(entry)
        path = await async_export_settings_to_yaml(self.hass)
        self.assertNotIn(
            "route_password", yaml.safe_load(path.read_text())["entries"][0]
        )
        self.assertNotIn(ORIGINAL_PASSWORD, path.read_text())
        self.assertNotIn("route_password_secret", path.read_text())
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, str(path)), (1, 0)
        )
        await self.hass.async_block_till_done()
        self.assertEqual(entry.data["route_password"], ORIGINAL_PASSWORD)
        self.assertEqual(secrets_path.read_text(), secrets)

        await self.hass.config_entries.async_remove(entry.entry_id)
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, str(path)), (0, 1)
        )
        [restored] = self.hass.config_entries.async_entries(DOMAIN)
        self.assertEqual(restored.data["route_password"], "")
        self.assertEqual(restored.state, config_entries.ConfigEntryState.LOADED)
        self.assertEqual(secrets_path.read_text(), secrets)

    async def test_legacy_yaml_restore_reads_the_secret_without_rewriting_it(self):
        await self.start_hass()
        secrets_path = self.config_dir / "secrets.yaml"
        secrets = "# Legacy backup\n" + yaml.safe_dump({SECRET_KEY: UPDATED_PASSWORD})
        secrets_path.write_text(secrets, encoding="utf-8")
        source = self.write_import_file(route_password_secret=SECRET_KEY)
        self.assertEqual(
            await async_import_settings_from_yaml(self.hass, source), (0, 1)
        )
        [entry] = self.hass.config_entries.async_entries(DOMAIN)
        self.assertEqual(entry.data["route_password"], UPDATED_PASSWORD)
        self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)
        self.assertNotIn("route_password", entry.options)
        self.assertNotIn("route_password_secret", entry.data)
        snapshot = self.config_dir / "ads_multi_settings.yaml"
        self.assertNotIn("route_password_secret", snapshot.read_text())
        self.assertEqual(secrets_path.read_text(), secrets)

    async def test_an_invalid_second_plc_does_not_change_the_first(self):
        await self.start_hass()
        entry = self.make_entry()
        await self.hass.config_entries.async_add(entry)
        source = self.config_dir / "restore.yaml"
        changed = {**PLC_SETTINGS, "plc_name": "Changed"}
        invalid = {
            **PLC_SETTINGS,
            "ams_net_id": "192.0.2.11.1.1",
            "variables": [
                {"name": "output", "type": "BYTE", "writable": True, "max": 256}
            ],
        }

        for second in (invalid, PLC_SETTINGS):
            with self.subTest(second=second):
                source.write_text(
                    yaml.safe_dump({"version": 1, "entries": [changed, second]}),
                    encoding="utf-8",
                )
                with self.assertRaises(HomeAssistantError):
                    await async_import_settings_from_yaml(self.hass, str(source))
                self.assertEqual(entry.title, "Test PLC")
                self.assertEqual(
                    self.hass.config_entries.async_entries(DOMAIN), [entry]
                )
        self.assertEqual(self.connect.call_count, 1)

    async def test_exports_are_serialized_and_restricted_to_backup_paths(self):
        await self.start_hass()
        outside = Path(self.enterContext(TemporaryDirectory()))
        path = outside / "backup.yaml"
        with self.assertRaisesRegex(HomeAssistantError, "not permitted"):
            await async_export_settings_to_yaml(self.hass, str(path))
        self.hass.config.allowlist_external_dirs.add(outside)

        results = await asyncio.gather(
            *(async_export_settings_to_yaml(self.hass, str(path)) for _ in range(8))
        )
        self.assertEqual(results, [path] * 8)
        self.assertEqual(list(outside.iterdir()), [path])
        self.assertEqual(yaml.safe_load(path.read_text())["entries"], [])

        other_yaml = self.config_dir / "existing.yaml"
        other_yaml.write_text("test: original\n", encoding="utf-8")
        with self.assertRaisesRegex(HomeAssistantError, "Cannot overwrite"):
            await async_export_settings_to_yaml(self.hass, str(other_yaml))
        self.assertEqual(other_yaml.read_text(), "test: original\n")

    async def test_yaml_services_require_an_admin_for_user_calls(self):
        await self.start_hass()
        self.hass.auth = SimpleNamespace(
            async_get_user=AsyncMock(
                side_effect=lambda uid: SimpleNamespace(is_admin=uid == "admin")
            )
        )
        for service in ("export_settings", "import_settings"):
            with self.subTest(service=service), self.assertRaises(Unauthorized):
                await self.hass.services.async_call(
                    DOMAIN, service, blocking=True, context=Context(user_id="viewer")
                )
        await self.hass.services.async_call(
            DOMAIN, "export_settings", blocking=True, context=Context(user_id="admin")
        )
        self.assertTrue((self.config_dir / "ads_multi_settings.yaml").is_file())

    async def test_yaml_restore_assigns_unique_light_ids_and_refreshes_open_options(
        self,
    ):
        await self.start_hass()
        entry = self.make_entry({"variables": [{"name": "old", "type": "BOOL"}]})
        await self.hass.config_entries.async_add(entry)
        flow = await self.hass.config_entries.options.async_init(entry.entry_id)
        self.assertEqual(flow["description_placeholders"]["variables"], "old")
        form = await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "import_settings"}
        )
        source = self.write_import_file(
            variables=[],
            device_profiles=[
                {
                    "profile_type": "light",
                    "name": label,
                    **({"id": profile_id} if profile_id else {}),
                    "on_off": {"name": point, "type": "BOOL"},
                }
                for label, profile_id, point in (
                    ("Hall 1", "hall_1", "first"),
                    ("Hall-1", None, "second"),
                    ("Porch", "hall_1_2", "third"),
                )
            ],
        )
        menu = await self.hass.config_entries.options.async_configure(
            form["flow_id"], {"file_path": source}
        )
        self.assertEqual(menu["description_placeholders"]["variables"], "-")
        await self.hass.config_entries.options.async_configure(
            menu["flow_id"], {"next_step_id": "finish"}
        )
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["variables"], [])
        self.assertEqual(
            [profile["id"] for profile in entry.options["device_profiles"]],
            ["hall_1", "hall_1_3", "hall_1_2"],
        )
        self.assertEqual(self.connect.call_count, 2)

        flow = await self.hass.config_entries.options.async_init(entry.entry_id)
        form = await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "add_light"}
        )
        await self.hass.config_entries.options.async_configure(
            form["flow_id"], {"profile_name": "Hall_1", "on_off_symbol": "fourth"}
        )
        await self.hass.async_block_till_done()
        self.assertEqual(
            [profile["id"] for profile in entry.options["device_profiles"]],
            ["hall_1", "hall_1_3", "hall_1_2", "hall_1_4"],
        )
