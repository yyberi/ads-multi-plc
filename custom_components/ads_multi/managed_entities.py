"""Map ADS configuration rows to their Home Assistant entities."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from .ads_connection import NUMERIC_BOUNDS
from .climate_profiles import MEASUREMENTS, measurement_key
from .const import (
    CONF_DEVICE_PROFILES,
    CONF_VARIABLES,
    DOMAIN,
    LIGHT_ENTITIES,
    LIGHT_KEY_ON_OFF,
    PROFILE_KEY_ID,
    PROFILE_KEY_NAME,
    PROFILE_TYPE_CLIMATE,
    PROFILE_TYPE_LIGHT,
)
from .entity_profiles import ensure_profile_ids, get_profiles_by_type, light_extra_key
from .helpers import effective_option, entity_unique_id
from .sensor import SENSOR_TYPES

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_registry import EntityRegistry, RegistryEntry


def variable_platforms(variable: dict[str, Any]) -> tuple[str, ...]:
    """Return all platforms that create an entity for this variable."""
    data_type = variable["type"].upper()
    writable = variable.get("writable", False)
    if data_type == "BOOL":
        return ("switch",) if writable else ("binary_sensor",)
    if writable and data_type in NUMERIC_BOUNDS:
        return ("number", "sensor")
    return ("sensor",) if data_type in SENSOR_TYPES else ()


def light_members(profile: dict[str, Any]) -> list[tuple[str, str]]:
    """Return registry keys and domains owned by a light configuration."""
    return [
        (profile[PROFILE_KEY_ID], "light"),
        *(
            (light_extra_key(profile, item), item["kind"])
            for item in profile.get(LIGHT_ENTITIES, [])
        ),
    ]


def climate_members(profile: dict[str, Any]) -> list[tuple[str, str]]:
    """Include all measurements in room edits, cleanup and HomeKit export."""
    return [
        (profile["id"], PROFILE_TYPE_CLIMATE),
        *(
            (measurement_key(profile, role), "sensor")
            for role in MEASUREMENTS
            if role in profile
        ),
    ]


def _remove_members(
    hass: HomeAssistant, entry_id: str, members: set[tuple[str, str]]
) -> None:
    if not members:
        return
    registry = er.async_get(hass)
    for key, platform in members:
        for entity_id in registered_ids(registry, entry_id, key, (platform,)):
            registry.async_remove(entity_id)


def _configured_profiles(entry: ConfigEntry, kind: str) -> list[dict[str, Any]]:
    profiles = ensure_profile_ids(
        effective_option(entry, CONF_DEVICE_PROFILES, []) or []
    )
    return get_profiles_by_type(profiles, kind)


@callback
def async_track_entities(hass: HomeAssistant) -> None:
    """Retire removed variables, lights and extras even when a PLC is not loaded."""

    def members(entry: ConfigEntry) -> set[tuple[str, str]]:
        result = {
            (variable["name"], platform)
            for variable in effective_option(entry, CONF_VARIABLES, []) or []
            for platform in variable_platforms(variable)
        }
        for profile in _configured_profiles(entry, PROFILE_TYPE_LIGHT):
            result.update(light_members(profile))
        for profile in _configured_profiles(entry, PROFILE_TYPE_CLIMATE):
            result.update(climate_members(profile))
        return result

    known = {
        entry.entry_id: members(entry)
        for entry in hass.config_entries.async_entries(DOMAIN)
    }

    @callback
    def changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain != DOMAIN:
            return
        if change == ConfigEntryChange.REMOVED:
            known.pop(entry.entry_id, None)
            return
        previous = known.get(entry.entry_id, set())
        current = known[entry.entry_id] = members(entry)
        _remove_members(hass, entry.entry_id, previous - current)

    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, changed)


def detach_legacy_light_devices(hass: HomeAssistant, entry_id: str) -> None:
    """Keep existing entities when retiring the old per-light device rows."""
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    legacy_id = re.compile(rf"{DOMAIN}_{re.escape(entry_id)}_[a-z0-9_]+_light")
    for device in dr.async_entries_for_config_entry(devices, entry_id):
        if not any(
            domain == DOMAIN and legacy_id.fullmatch(key)
            for domain, key in device.identifiers
        ):
            continue
        members = er.async_entries_for_device(
            registry, device.id, include_disabled_entities=True
        )
        for entity in members:
            if entity.platform != DOMAIN or entity.config_entry_id != entry_id:
                continue
            # Preserve inherited room assignments and user-disabled lights.
            disabled_by = entity.disabled_by
            if disabled_by == er.RegistryEntryDisabler.DEVICE:
                disabled_by = er.RegistryEntryDisabler.USER
            registry.async_update_entity(
                entity.entity_id,
                device_id=None,
                area_id=entity.area_id or device.area_id,
                disabled_by=disabled_by,
            )
        if not er.async_entries_for_device(
            registry, device.id, include_disabled_entities=True
        ):
            devices.async_update_device(device.id, remove_config_entry_id=entry_id)


def managed_rows(configuration: dict[str, Any]) -> list[dict[str, Any]]:
    """Describe the configured lights and variables, including their platform IDs."""
    lights = [
        {
            "id": profile[PROFILE_KEY_ID],
            "kind": "light",
            "name": profile[PROFILE_KEY_NAME],
            "path": profile[LIGHT_KEY_ON_OFF][PROFILE_KEY_NAME],
            "platforms": (
                "light",
                *(item["kind"] for item in profile.get(LIGHT_ENTITIES, [])),
            ),
            "members": light_members(profile),
        }
        for profile in configuration["lights"]
    ]
    rooms = []
    for profile in configuration.get("climates", []):
        members = climate_members(profile)
        rooms.append(
            {
                "id": profile["id"],
                "kind": PROFILE_TYPE_CLIMATE,
                "name": profile["name"],
                "path": profile["target"]["name"],
                "platforms": tuple(domain for _, domain in members),
                "members": members,
            }
        )
    variables = [
        {
            "id": variable["name"],
            "kind": "variable",
            "name": variable.get("friendly_name") or variable["name"],
            "path": variable["name"],
            "platforms": variable_platforms(variable),
        }
        for variable in configuration["variables"]
    ]
    return lights + rooms + variables


def configured_entities(
    registry: EntityRegistry, entry: ConfigEntry
) -> Iterator[tuple[str, str, RegistryEntry | None]]:
    """Yield the same configured PLC entities for the panel and HomeKit export."""
    configuration = {
        "climates": _configured_profiles(entry, PROFILE_TYPE_CLIMATE),
        "lights": _configured_profiles(entry, PROFILE_TYPE_LIGHT),
        "variables": effective_option(entry, CONF_VARIABLES, []) or [],
    }
    for row in managed_rows(configuration):
        members = row.get("members") or [
            (row["id"], platform) for platform in row["platforms"]
        ]
        for key, platform in members:
            ids = registered_ids(registry, entry.entry_id, key, (platform,))
            yield row["name"], platform, registry.async_get(ids[0]) if ids else None


def registered_ids(
    registry: EntityRegistry, entry_id: str, key: str, platforms: tuple[str, ...]
) -> list[str]:
    """Find registry IDs owned by the selected config entry."""
    ids = []
    for platform in platforms:
        unique_id = entity_unique_id(entry_id, key, platform)
        if (
            (entity_id := registry.async_get_entity_id(platform, DOMAIN, unique_id))
            is not None
            and (entity := registry.async_get(entity_id))
            and entity.config_entry_id == entry_id
            and entity.entity_category is not EntityCategory.DIAGNOSTIC
        ):
            ids.append(entity_id)
    return ids
