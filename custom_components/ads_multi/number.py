"""Number-platform: kirjoitettavat numeeriset muuttujat liukusäätimiksi."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.components.number.const import DEVICE_CLASS_UNITS
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ads_connection import INTEGER_BOUNDS, NUMERIC_BOUNDS
from .const import ATTR_AMS_NET_ID, ATTR_PLC_NAME, ATTR_VAR_NAME, ATTR_VAR_TYPE, DOMAIN
from .helpers import entity_unique_id

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import AdsPlcCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Luo number-entiteetit kirjoitettaville numeerisille muuttujille."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AdsPlcCoordinator = data["coordinator"]
    variables: list[dict[str, Any]] = data["variables"]

    entities = [
        AdsPlcNumber(coordinator, var, entry)
        for var in variables
        if var["type"].upper() in NUMERIC_BOUNDS and var.get("writable", False)
    ]
    async_add_entities(entities)


class AdsPlcNumber(CoordinatorEntity, NumberEntity):
    """Numeerinen PLC-muuttuja liukusäätimenä."""

    _attr_has_entity_name = False

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        variable: dict[str, Any],
        entry: ConfigEntry,
    ) -> None:
        """Alusta."""
        super().__init__(coordinator)
        self._variable = variable
        var_name: str = variable["name"]
        friendly: str = variable.get("friendly_name") or var_name

        self._attr_unique_id = entity_unique_id(entry.entry_id, var_name, "number")
        self._attr_name = friendly
        unit = variable.get("unit") or None
        self._attr_native_unit_of_measurement = unit
        device_class = variable.get("device_class", "")
        if isinstance(device_class, str) and unit in DEVICE_CLASS_UNITS.get(
            device_class, ()
        ):
            self._attr_device_class = NumberDeviceClass(device_class)
        self._attr_mode = NumberMode.BOX

        var_type = variable["type"].upper()
        low, high = NUMERIC_BOUNDS[var_type]
        default_low, default_high = (
            (low, high) if var_type in INTEGER_BOUNDS else (-1e6, 1e6)
        )
        self._attr_native_min_value = max(float(variable.get("min", default_low)), low)
        self._attr_native_max_value = min(
            float(variable.get("max", default_high)), high
        )
        self._attr_native_step = variable.get(
            "step", 1 if var_type in INTEGER_BOUNDS else 0.1
        )

    @property
    def native_value(self) -> float | None:
        """Palauta arvo."""
        if self.coordinator.data is None:
            return None
        val = self.coordinator.data.get(self._variable["name"])
        return float(val) if val is not None else None

    async def async_set_native_value(self, value: float) -> None:
        """Kirjoita uusi arvo PLC:lle."""
        var_name: str = self._variable["name"]
        var_type: str = self._variable["type"]
        if not self.native_min_value <= value <= self.native_max_value:
            msg = (
                f"{var_name}: value must be within "
                f"{self.native_min_value} to {self.native_max_value}"
            )
            raise ServiceValidationError(msg)
        await self.coordinator.async_write_variable(var_name, var_type, value)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Lisäattribuutit."""
        return {
            ATTR_PLC_NAME: self.coordinator.plc_name,
            ATTR_AMS_NET_ID: self.coordinator.ams_net_id,
            ATTR_VAR_NAME: self._variable["name"],
            ATTR_VAR_TYPE: self._variable["type"],
        }
