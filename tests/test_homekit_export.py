"""Regression tests for safe edits to the administrator's HomeKit bridge."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from homeassistant.helpers.entityfilter import FILTER_SCHEMA
from homeassistant.util.yaml import load_yaml

from custom_components.ads_multi.homekit_export import ExportError, _settings, _write

BRIDGE = """# Keep this comment
- name: Home Assistant
  filter:
    # Manually published
    include_entities: [sensor.sauna_lampotila]
  entity_config:
    sensor.sauna_lampotila:
      name: Sauna
"""
LINK = "include_entity_globs: !include homekit_ads.yaml"


class HomeKitFileTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.directory / "homekit.yaml"
        self.export = self.directory / "homekit_ads.yaml"
        self.source.write_bytes(BRIDGE.replace("\n", "\r\n").encode())

    def save(self, *entities, enabled=True):
        settings = _settings(self.directory)
        return _settings(
            self.directory,
            {
                **settings,
                "enabled": enabled,
                "selected": entities,
                "bindings": {
                    name: f"{index:032x}" for index, name in enumerate(entities, 1)
                },
            },
        )

    def test_new_export_requires_registry_ids_for_all_selected_entities(self):
        current = _settings(self.directory)
        with self.assertRaisesRegex(ExportError, "hkChanged"):
            _settings(
                self.directory,
                {**current, "enabled": True, "selected": ["button.reset"]},
            )
        self.assertFalse(self.export.exists())
        self.assertNotIn(LINK, self.source.read_text())

    def test_round_trip_empty_manual_and_repeated_activation(self):
        original = self.source.read_bytes()
        first = self.save("light.house")
        self.assertEqual(self.save("light.house"), first)
        self.assertEqual(self.source.read_text().count(LINK), 1)
        self.assertEqual(self.save()["selected"], [])
        self.assertEqual(load_yaml(str(self.export)), [])
        include = FILTER_SCHEMA(load_yaml(str(self.source))[0]["filter"])
        self.assertTrue(include("sensor.sauna_lampotila"))
        self.assertFalse(include("light.house"))
        self.save(enabled=False)
        self.assertEqual(self.source.read_bytes(), original)

    def test_preserve_manual_edits_secret_tags_and_no_final_newline(self):
        original = BRIDGE.replace("name: Sauna", "name: !secret sauna_name").strip()
        self.source.write_text(original)
        self.save("light.house")
        edited = self.source.read_text().replace(
            "Manually published", "Edited outside HA"
        )
        self.source.write_text(edited)
        self.save(enabled=False)
        self.assertEqual(
            self.source.read_text(),
            original.replace("Manually published", "Edited outside HA"),
        )

    def test_unmanaged_or_edited_output_is_not_overwritten(self):
        self.export.write_text("- light.unrelated\n")
        original = self.source.read_bytes()
        with self.assertRaisesRegex(ExportError, "hkOwned"):
            self.save("light.house")
        self.assertEqual(self.export.read_text(), "- light.unrelated\n")
        self.assertEqual(self.source.read_bytes(), original)
        self.export.unlink()
        self.save("light.house")
        custom = self.export.read_text() + "- light.other\n"
        self.export.write_text(custom)
        with self.assertRaisesRegex(ExportError, "hkOwned"):
            self.save()
        self.assertEqual(self.export.read_text(), custom)

    def test_ambiguous_or_invalid_filters_never_write_files(self):
        for source in (
            BRIDGE + "- name: Another bridge\n",
            BRIDGE.replace("include_entities", "include_entity_globs"),
            BRIDGE.replace("include_entities", "exclude_entities"),
            BRIDGE.replace("[sensor.sauna_lampotila]", "[]"),
            BRIDGE.replace("  filter:", "  filter: {}\n  filter:"),
            BRIDGE.replace("  filter:", "  filter: ["),
            BRIDGE.replace("  filter:", "  mode: accessory\n  filter:"),
        ):
            with self.subTest(source=source):
                self.source.write_text(source)
                with self.assertRaises(ExportError):
                    self.save("light.house")
                self.assertEqual(self.source.read_text(), source)
                self.assertFalse(self.export.exists())

    def test_concurrent_manual_edit_refused(self):
        settings = _settings(self.directory)
        self.source.write_text(BRIDGE + "# edited\n")
        with self.assertRaisesRegex(ExportError, "hkChanged"):
            _settings(self.directory, {**settings, "enabled": True})
        self.assertFalse(self.export.exists())

    def test_manual_edit_during_export_aborts_link_and_restores_previous_list(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                if not enabled:
                    self.save("light.house")
                original = self.export.read_bytes() if self.export.exists() else None
                edited = self.source.read_bytes() + b"# New manual setting\r\n"

                def edit_after_export(path, content):
                    _write(path, content)
                    if path == self.export and "button.reset" in content:
                        self.source.write_bytes(edited)

                with (
                    patch(
                        "custom_components.ads_multi.homekit_export._write",
                        side_effect=edit_after_export,
                    ),
                    self.assertRaisesRegex(ExportError, "hkChanged"),
                ):
                    self.save("button.reset", enabled=enabled)
                self.assertEqual(self.source.read_bytes(), edited)
                if original is None:
                    self.assertFalse(self.export.exists())
                else:
                    self.assertEqual(self.export.read_bytes(), original)

    def test_rollback_preserves_concurrent_edits_to_both_files(self):
        self.save("light.house")
        edited_source = self.source.read_bytes() + b"# Edited\n"
        edited_export = b"- light.custom\n"

        def edit_both(path, content):
            _write(path, content)
            if path == self.export and "button.reset" in content:
                self.source.write_bytes(edited_source)
                self.export.write_bytes(edited_export)

        with (
            patch(
                "custom_components.ads_multi.homekit_export._write",
                side_effect=edit_both,
            ),
            self.assertRaisesRegex(ExportError, "hkChanged"),
        ):
            self.save("button.reset", enabled=False)
        self.assertEqual(self.source.read_bytes(), edited_source)
        self.assertEqual(self.export.read_bytes(), edited_export)

    def test_link_write_failure_restores_export(self):
        original = self.source.read_bytes()
        with (
            patch.object(Path, "replace", side_effect=OSError("simulated failure")),
            self.assertRaisesRegex(ExportError, "hkFile"),
        ):
            self.save("light.house")
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse(self.export.exists())

    def test_symlink_cannot_redirect_a_write(self):
        other = self.directory / "elsewhere"
        self.export.symlink_to(other)
        with self.assertRaisesRegex(ExportError, "hkFile"):
            self.save("light.house")
        self.assertFalse(other.exists())
