"""Map ADS configuration rows to their Home Assistant entities."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.helpers.entity import EntityCategory

from .ads_connection import NUMERIC_BOUNDS
from .const import DOMAIN, LIGHT_KEY_ON_OFF, PROFILE_KEY_ID, PROFILE_KEY_NAME
from .helpers import entity_unique_id
from .sensor import SENSOR_TYPES

if TYPE_CHECKING:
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


def managed_rows(configuration: dict[str, Any]) -> list[dict[str, Any]]:
    """Describe the configured lights and variables, including their platform IDs."""
    lights = [
        {
            "id": profile[PROFILE_KEY_ID],
            "kind": "light",
            "name": profile[PROFILE_KEY_NAME],
            "path": profile[LIGHT_KEY_ON_OFF][PROFILE_KEY_NAME],
            "platforms": ("light",),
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
