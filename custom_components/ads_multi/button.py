"""Write-only PLC commands attached to a light device."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .entity_profiles import light_extra_key, light_extras
from .helpers import entity_unique_id, light_device_info

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import AdsPlcCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create one button for each configured command bit."""
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        AdsLightButton(data["coordinator"], entry.entry_id, profile, command)
        for profile, command in light_extras(data["device_profiles"], "button")
    )


class AdsLightButton(CoordinatorEntity, ButtonEntity):
    """Send a request to the PLC, which acknowledges it by clearing the bit."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        entry_id: str,
        profile: dict[str, Any],
        command: dict[str, Any],
    ) -> None:
        """Bind this command to its parent light."""
        super().__init__(coordinator)
        self._attr_device_info = light_device_info(entry_id, profile)
        self._attr_unique_id = entity_unique_id(
            entry_id, light_extra_key(profile, command), "button"
        )
        self._attr_name = command["friendly_name"]
        self._symbol = command["name"]

    async def async_press(self) -> None:
        """Set the command bit once. The PLC owns the reset sequence."""
        await self.coordinator.async_write_variable(self._symbol, "BOOL", value=True)
