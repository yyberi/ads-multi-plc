"""Map ADS configuration rows to their Home Assistant entities."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory

from .ads_connection import NUMERIC_BOUNDS
from .const import (
    DOMAIN,
    LIGHT_ENTITIES,
    LIGHT_KEY_ON_OFF,
    PROFILE_KEY_ID,
    PROFILE_KEY_NAME,
    PROFILE_TYPE_LIGHT,
)
from .entity_profiles import get_profiles_by_type, light_extra_key
from .helpers import entity_unique_id
from .sensor import SENSOR_TYPES

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_registry import EntityRegistry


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


def remove_retired_lights(
    hass: HomeAssistant,
    entry_id: str,
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> None:
    """Remove only entities whose light or mapping was removed."""

    def members(profiles: list[dict[str, Any]]) -> set[tuple[str, str]]:
        return {
            member
            for profile in get_profiles_by_type(profiles, PROFILE_TYPE_LIGHT)
            for member in light_members(profile)
        }

    registry = er.async_get(hass)
    for key, platform in members(previous) - members(current):
        for entity_id in registered_ids(registry, entry_id, key, (platform,)):
            registry.async_remove(entity_id)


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
    return lights + variables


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
