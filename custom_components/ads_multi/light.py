"""Light-platform: profiilipohjaiset valot (on/off, himmennys, värilämpötila, RGB)."""

from __future__ import annotations

from asyncio import Lock
from math import isfinite
from typing import TYPE_CHECKING, Any

from homeassistant.components import light as light_comp
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .ads_connection import INTEGER_BOUNDS, integer_limits
from .const import (
    ATTR_AMS_NET_ID,
    ATTR_PLC_NAME,
    CONF_PROFILE_TYPE,
    DOMAIN,
    LIGHT_KEY_BRIGHTNESS,
    LIGHT_KEY_COLOR_TEMP,
    LIGHT_KEY_FEEDBACK,
    LIGHT_KEY_ON_OFF,
    LIGHT_RGB_KEYS,
    PROFILE_KEY_ID,
    PROFILE_KEY_MAX,
    PROFILE_KEY_MIN,
    PROFILE_KEY_NAME,
    PROFILE_KEY_TYPE,
    PROFILE_TYPE_LIGHT,
)
from .entity_profiles import get_profiles_by_type, slugify_profile_id
from .helpers import entity_unique_id

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import AdsPlcCoordinator

ATTR_BRIGHTNESS = light_comp.ATTR_BRIGHTNESS
ATTR_COLOR_TEMP = getattr(light_comp, "ATTR_COLOR_TEMP", "color_temp")
ATTR_COLOR_TEMP_KELVIN = getattr(
    light_comp, "ATTR_COLOR_TEMP_KELVIN", "color_temp_kelvin"
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Luo light-entiteetit profiileista."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AdsPlcCoordinator = data["coordinator"]
    device_profiles: list[dict[str, Any]] = data.get("device_profiles", [])
    light_profiles = get_profiles_by_type(device_profiles, PROFILE_TYPE_LIGHT)

    entities = [
        AdsPlcLight(coordinator, profile, entry, index)
        for index, profile in enumerate(light_profiles)
    ]
    async_add_entities(entities)


class AdsPlcLight(CoordinatorEntity, LightEntity):
    """Yksi PLC-valo, joka voi sisältää useita ADS-pointteja."""

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        profile: dict[str, Any],
        entry: ConfigEntry,
        index: int,
    ) -> None:
        """Alusta."""
        super().__init__(coordinator)
        self._command_lock = Lock()
        self._profile = profile
        self._on_off = profile[LIGHT_KEY_ON_OFF]
        self._brightness = profile.get(LIGHT_KEY_BRIGHTNESS)
        self._color_temp = profile.get(LIGHT_KEY_COLOR_TEMP)

        profile_name: str = profile.get(PROFILE_KEY_NAME, f"Light {index + 1}")
        profile_id = str(profile.get(PROFILE_KEY_ID, "")).strip() or str(profile_name)
        unique_slug = slugify_profile_id(profile_id)
        self._attr_unique_id = entity_unique_id(entry.entry_id, unique_slug, "light")
        self._attr_name = profile_name
        self._rgb = [profile[key] for key in LIGHT_RGB_KEYS if key in profile]
        modes = set()
        if self._color_temp:
            modes.add(ColorMode.COLOR_TEMP)
        if self._rgb:
            modes.add(ColorMode.RGB)
        if not modes:
            modes.add(ColorMode.BRIGHTNESS if self._brightness else ColorMode.ONOFF)
        self._attr_supported_color_modes = modes
        self._attr_color_mode = (
            ColorMode.COLOR_TEMP if self._color_temp else next(iter(modes))
        )
        self._last_rgb = self.rgb_color
        self._last_kelvin = self.color_temp_kelvin

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow external color changes when the PLC exposes both controls."""
        if self._rgb and self._color_temp:
            rgb, kelvin = self.rgb_color, self.color_temp_kelvin
            if rgb is not None and rgb != self._last_rgb:
                self._attr_color_mode = ColorMode.RGB
            elif kelvin is not None and kelvin != self._last_kelvin:
                self._attr_color_mode = ColorMode.COLOR_TEMP
            if rgb is not None:
                self._last_rgb = rgb
            if kelvin is not None:
                self._last_kelvin = kelvin
        super()._handle_coordinator_update()

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Read all three feedback channels in Home Assistant's 0..255 range."""
        if not self._rgb:
            return None
        values = []
        for point in self._rgb:
            value = self._read_value(point)
            if value is None:
                return None
            values.append(self._scale_to_ha(float(value), point["min"], point["max"]))
        return values[0], values[1], values[2]

    @property
    def is_on(self) -> bool | None:
        """Palauta valon on/off-tila."""
        value = self._read_value(self._on_off)
        return bool(value) if value is not None else None

    @property
    def brightness(self) -> int | None:
        """Palauta kirkkaus Home Assistantin 0..255-asteikolla."""
        if not self._brightness:
            return None
        value = self._read_value(self._brightness)
        if value is None:
            return None
        return self._scale_to_ha(
            float(value),
            float(self._brightness[PROFILE_KEY_MIN]),
            float(self._brightness[PROFILE_KEY_MAX]),
        )

    @property
    def color_temp_kelvin(self) -> int | None:
        """Palauta valolämpötila kelvineinä."""
        if not self._color_temp:
            return None
        value = self._read_value(self._color_temp)
        if value is None:
            return None
        return round(float(value))

    @property
    def min_color_temp_kelvin(self) -> int | None:
        """Palauta alin sallittu valolämpötila kelvineinä."""
        if not self._color_temp:
            return None
        return round(float(self._color_temp[PROFILE_KEY_MIN]))

    @property
    def max_color_temp_kelvin(self) -> int | None:
        """Palauta ylin sallittu valolämpötila kelvineinä."""
        if not self._color_temp:
            return None
        return round(float(self._color_temp[PROFILE_KEY_MAX]))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Keep all writes for this light in the order commands were received."""
        async with self._command_lock:
            await self._turn_on(kwargs)

    async def _turn_on(self, kwargs: dict[str, Any]) -> None:
        # Validate all channels before sending any part of the command to the PLC.
        commands = []
        mode = None
        if self._brightness and ATTR_BRIGHTNESS in kwargs:
            brightness = int(kwargs[ATTR_BRIGHTNESS])
            target = self._scale_from_ha(
                brightness,
                float(self._brightness[PROFILE_KEY_MIN]),
                float(self._brightness[PROFILE_KEY_MAX]),
            )
            commands.append(self._prepare_write(self._brightness, target))

        if self._rgb and (rgb := kwargs.get(light_comp.ATTR_RGB_COLOR)) is not None:
            for point, channel in zip(self._rgb, rgb, strict=True):
                target = self._scale_from_ha(channel, point["min"], point["max"])
                commands.append(self._prepare_write(point, target))
            mode = ColorMode.RGB
        elif self._color_temp:
            kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
            if kelvin is None and ATTR_COLOR_TEMP in kwargs:
                mired = int(kwargs[ATTR_COLOR_TEMP])
                if mired > 0:
                    kelvin = round(1_000_000 / mired)
            if kelvin is not None:
                kelvin_value = self._clamp(
                    float(kelvin),
                    float(self._color_temp[PROFILE_KEY_MIN]),
                    float(self._color_temp[PROFILE_KEY_MAX]),
                )
                commands.append(self._prepare_write(self._color_temp, kelvin_value))
                mode = ColorMode.COLOR_TEMP

        commands.append(self._prepare_write(self._on_off, value=True))
        for name, _, _ in commands:
            self.coordinator.check_writable(name)
        for command in commands:
            await self.coordinator.async_write_variable(*command)
        if mode is not None:
            self._attr_color_mode = mode

    async def async_turn_off(self, **_kwargs: Any) -> None:
        """Kytke valo pois päältä."""
        async with self._command_lock:
            await self.coordinator.async_write_variable(
                *self._prepare_write(self._on_off, value=False)
            )

    def _read_value(self, point: dict[str, Any]) -> Any:
        if self.coordinator.data is None:
            return None
        signal = point.get(LIGHT_KEY_FEEDBACK, point)
        value = self.coordinator.data.get(signal[PROFILE_KEY_NAME])
        if isinstance(value, float) and not isfinite(value):
            return None
        return value

    @staticmethod
    def _prepare_write(point: dict[str, Any], value: Any) -> tuple[str, str, Any]:
        var_name = str(point[PROFILE_KEY_NAME])
        var_type = str(point[PROFILE_KEY_TYPE]).upper()
        if var_type in INTEGER_BOUNDS:
            try:
                low, high = integer_limits(
                    point[PROFILE_KEY_MIN], point[PROFILE_KEY_MAX]
                )
            except ValueError as err:
                # A profile saved before range validation may have no valid value.
                raise ServiceValidationError(str(err)) from err
            value = max(low, min(high, round(value)))
        elif var_type == "BOOL":
            value = bool(value)
        else:
            value = float(value)
        return var_name, var_type, value

    @staticmethod
    def _scale_to_ha(value: float, min_value: float, max_value: float) -> int:
        if max_value <= min_value:
            return 0
        normalized = (value - min_value) / (max_value - min_value)
        return round(AdsPlcLight._clamp(normalized, 0.0, 1.0) * 255)

    @staticmethod
    def _scale_from_ha(value: int, min_value: float, max_value: float) -> float:
        normalized = AdsPlcLight._clamp(float(value) / 255.0, 0.0, 1.0)
        return min_value + normalized * (max_value - min_value)

    @staticmethod
    def _clamp(value: float, min_value: float, max_value: float) -> float:
        return max(min_value, min(max_value, value))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Lisäattribuutit."""
        attrs: dict[str, Any] = {
            ATTR_PLC_NAME: self.coordinator.plc_name,
            ATTR_AMS_NET_ID: self.coordinator.ams_net_id,
            CONF_PROFILE_TYPE: self._profile.get(CONF_PROFILE_TYPE),
            "on_off_symbol": self._on_off.get(PROFILE_KEY_NAME),
        }
        if self._brightness:
            attrs["brightness_symbol"] = self._brightness.get(PROFILE_KEY_NAME)
            attrs["brightness_min"] = self._brightness.get(PROFILE_KEY_MIN)
            attrs["brightness_max"] = self._brightness.get(PROFILE_KEY_MAX)
        if self._color_temp:
            attrs["color_temp_symbol"] = self._color_temp.get(PROFILE_KEY_NAME)
            attrs["color_temp_min"] = self._color_temp.get(PROFILE_KEY_MIN)
            attrs["color_temp_max"] = self._color_temp.get(PROFILE_KEY_MAX)
        return attrs
