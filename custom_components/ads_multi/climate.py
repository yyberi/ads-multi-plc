"""Room thermostats backed by TwinCAT control loops."""

from __future__ import annotations

from asyncio import Lock
from math import isclose, isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ads_connection import validate_ads_write
from .climate_profiles import reading
from .const import DOMAIN, PROFILE_TYPE_CLIMATE
from .entity_profiles import get_profiles_by_type
from .helpers import entity_unique_id

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import AdsPlcCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up one thermostat per configured room."""
    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        AdsRoomClimate(data["coordinator"], entry.entry_id, room)
        for room in get_profiles_by_type(data["device_profiles"], PROFILE_TYPE_CLIMATE)
    )


class AdsRoomClimate(CoordinatorEntity, ClimateEntity):
    """Expose the PLC's mode, setpoint and measured state without local regulation."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = 0.1

    def __init__(
        self, coordinator: AdsPlcCoordinator, entry_id: str, room: dict[str, Any]
    ) -> None:
        """Advertise only controls mapped to the PLC."""
        super().__init__(coordinator)
        self._room = room
        self._command_lock = Lock()
        self._attr_name = room["name"]
        self._attr_unique_id = entity_unique_id(
            entry_id, room["id"], PROFILE_TYPE_CLIMATE
        )
        target = room["target"]
        self._attr_min_temp = target["min"]
        self._attr_max_temp = target["max"]
        self._attr_target_temperature_step = target["step"]
        self._attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
        self._attr_hvac_modes = (
            [HVACMode(mode) for mode in room["mode"]["values"]]
            if "mode" in room
            else [HVACMode(room["fixed_mode"])]
        )
        if HVACMode.OFF in self._attr_hvac_modes:
            self._attr_supported_features |= (
                ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
            )
        if "preset" in room:
            self._attr_supported_features |= ClimateEntityFeature.PRESET_MODE
            self._attr_preset_modes = list(room["preset"]["values"])

    def _read(self, role: str) -> Any:
        if role not in self._room:
            return None
        return reading(self.coordinator.data, self._room[role])

    @property
    def native_current_temperature(self) -> float | None:
        """Report only the selected sensor, even when its sample is missing."""
        return self._read(self._room["primary"])

    @property
    def native_target_temperature(self) -> float | None:
        """Return the effective setpoint in degrees Celsius."""
        return self._read("target")

    if not hasattr(ClimateEntity, "native_current_temperature"):
        # Older HA releases use the original temperature property names.
        _attr_temperature_unit = _attr_native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def current_humidity(self) -> float | None:
        """Return relative humidity when configured."""
        return self._read("humidity")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the optional PLC output in percent, also when the sample is lost."""
        if "output" not in self._room:
            return {}
        return {"control_output": self._read("output")}

    def _choice(self, role: str) -> str | None:
        value = self._read(role)
        options = self._room[role]["values"]
        return next((name for name, code in options.items() if code == value), None)

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return unknown for unexpected PLC codes."""
        if "mode" not in self._room:
            return self._attr_hvac_modes[0]
        mode = self._choice("mode")
        return HVACMode(mode) if mode else None

    @property
    def preset_mode(self) -> str | None:
        """Return the PLC's current named preset."""
        return self._choice("preset") if "preset" in self._room else None

    @property
    def hvac_action(self) -> HVACAction | None:
        """Only report an activity backed by PLC feedback."""
        mode = self.hvac_mode
        if mode == HVACMode.OFF:
            return HVACAction.OFF
        heating = self._read("heating")
        cooling = self._read("cooling")
        if heating and cooling:
            return None
        if heating:
            return HVACAction.HEATING
        if cooling:
            return HVACAction.COOLING

        # Idle requires negative feedback for every action the mode can run.
        if (
            mode is None
            or (mode != HVACMode.COOL and heating is None)
            or (mode != HVACMode.HEAT and cooling is None)
        ):
            return None
        return HVACAction.IDLE

    def _code(self, key: str, choice: str) -> int:
        values = self._room.get(key, {}).get("values", {})
        if choice not in values:
            msg = f"Unsupported {key}: {choice}"
            raise ServiceValidationError(msg)
        return values[choice]

    async def _write(self, role: str, value: float) -> None:
        point = self._room[role]
        await self.coordinator.async_write_variable(point["name"], point["type"], value)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Validate both parts of a combined request before writing either one."""
        target = self._room["target"]
        value = kwargs.get(ATTR_TEMPERATURE)
        if value is None or not target["min"] <= value <= target["max"]:
            msg = "Temperature outside the configured setpoint range."
            raise ServiceValidationError(msg)
        value = validate_ads_write(target["type"], value)
        steps = (value - target["min"]) / target["step"]
        # Express tolerance in steps so it cannot grow with the number of steps.
        if not isfinite(steps) or not isclose(
            steps, round(steps), rel_tol=0, abs_tol=1e-6
        ):
            msg = (
                f"Temperature must follow increments of {target['step']} °C "
                f"starting at {target['min']} °C."
            )
            raise ServiceValidationError(msg)
        mode = kwargs.get("hvac_mode")
        if mode is not None and mode not in self._attr_hvac_modes:
            msg = f"Unsupported mode: {mode}"
            raise ServiceValidationError(msg)
        async with self._command_lock:
            await self._write("target", value)
            if mode is not None and "mode" in self._room:
                await self._write("mode", self._code("mode", mode))

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Send a mapped mode request."""
        if "mode" not in self._room and hvac_mode == self.hvac_mode:
            return
        async with self._command_lock:
            await self._write("mode", self._code("mode", hvac_mode))

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Send a mapped preset request."""
        async with self._command_lock:
            await self._write("preset", self._code("preset", preset_mode))
