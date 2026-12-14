"""Sensor-platform: lukee numeeriset ja teksti-muuttujat PLC:ltä."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .climate_profiles import MEASUREMENTS, TEMPERATURES, measurement_key, reading
from .const import (
    ATTR_ACTIVE_ASYNC_SUBSCRIPTIONS,
    ATTR_ADS_PORT,
    ATTR_AMS_NET_ID,
    ATTR_CONFIGURED_ASYNC_VARIABLES,
    ATTR_CURRENT_IP_ADDRESS,
    ATTR_FAILED_ASYNC_SUBSCRIPTIONS,
    ATTR_PLC_IP_ADDRESS,
    ATTR_PLC_NAME,
    ATTR_PYADS_VERSION,
    ATTR_VAR_NAME,
    ATTR_VAR_TYPE,
    DOMAIN,
    PROFILE_TYPE_CLIMATE,
)
from .entity_profiles import get_profiles_by_type, light_extra_key, light_extras
from .helpers import entity_unique_id
from .variable_metadata import VARIABLE_DEVICE_CLASSES

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import AdsPlcCoordinator

# Muuttujatyypit jotka kuuluvat sensor-platformille (ei BOOL → binary_sensor)
SENSOR_TYPES = {
    "BYTE",
    "WORD",
    "DWORD",
    "INT",
    "DINT",
    "REAL",
    "LREAL",
    "STRING",
    "TIME",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Luo sensor-entiteetit tämän PLC:n muuttujille."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AdsPlcCoordinator = data["coordinator"]
    variables: list[dict[str, Any]] = data["variables"]
    device_info = DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=coordinator.plc_name,
        manufacturer="Beckhoff",
        model=f"TwinCAT PLC ({data.get('ip_address', 'unknown')})",
        sw_version=f"pyads {data.get('pyads_version', 'unknown')}",
    )

    entities = [
        AdsPlcSensor(coordinator, var, entry)
        for var in variables
        if var["type"].upper() in SENSOR_TYPES
    ]
    entities.extend(
        AdsPlcSensor(coordinator, variable, entry, light=profile)
        for profile, variable in light_extras(data.get("device_profiles", []), "sensor")
    )
    entities.extend(
        AdsRoomSensor(coordinator, entry.entry_id, room, role, hass.config.language)
        for room in get_profiles_by_type(
            data.get("device_profiles", []), PROFILE_TYPE_CLIMATE
        )
        for role in MEASUREMENTS
        if role in room
    )
    entities.extend(
        [
            AdsPlcPyadsVersionSensor(coordinator, entry, device_info, data),
            AdsPlcCurrentIpSensor(coordinator, entry, device_info, data),
            AdsPlcAsyncSubscriptionCountSensor(coordinator, entry, device_info, data),
        ]
    )
    async_add_entities(entities)


class AdsRoomSensor(CoordinatorEntity, SensorEntity):
    """Expose each room measurement independently for charts and automations."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _labels: ClassVar = {
        "wall": ("Wall temperature", "Seinälämpötila"),
        "floor": ("Floor temperature", "Lattialämpötila"),
        "humidity": ("Humidity", "Ilmankosteus"),
        "output": ("Controller output", "Säätimen lähtö"),
    }

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        entry_id: str,
        room: dict[str, Any],
        role: str,
        language: str,
    ) -> None:
        """Bind the measurement to its room and role."""
        super().__init__(coordinator)
        self._point = room[role]
        self._attr_unique_id = entity_unique_id(
            entry_id, measurement_key(room, role), "sensor"
        )
        label = self._labels[role][1 if language == "fi" else 0]
        self._attr_name = f"{room['name']} {label}"
        if role in TEMPERATURES:
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        else:
            self._attr_native_unit_of_measurement = PERCENTAGE
            if role == "humidity":
                self._attr_device_class = SensorDeviceClass.HUMIDITY

    @property
    def native_value(self) -> float | None:
        """Share the exact sample used by the thermostat."""
        return reading(self.coordinator.data, self._point)


class AdsPlcSensor(CoordinatorEntity, SensorEntity):
    """Yksi PLC-muuttuja sensori-entiteettinä."""

    _attr_has_entity_name = False

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        variable: dict[str, Any],
        entry: ConfigEntry,
        *,
        light: dict[str, Any] | None = None,
    ) -> None:
        """Alusta."""
        super().__init__(coordinator)
        self._variable = variable
        self._entry = entry

        var_name: str = variable["name"]
        friendly: str = variable.get("friendly_name") or var_name

        key = light_extra_key(light, variable) if light else var_name
        self._attr_unique_id = entity_unique_id(entry.entry_id, key, "sensor")
        self._attr_name = friendly
        self._attr_native_unit_of_measurement = variable.get("unit") or None

        if light:
            self._attr_name = f"{light['name']} {friendly}"
            if (
                self._attr_native_unit_of_measurement
                in VARIABLE_DEVICE_CLASSES["sensor"]["duration"]
            ):
                self._attr_device_class = SensorDeviceClass.DURATION
            if state_class := variable.get("state_class"):
                self._attr_state_class = SensorStateClass(state_class)

        # Aseta device_class jos annettu
        dc = variable.get("device_class", "")
        if dc:
            with contextlib.suppress(ValueError):
                self._attr_device_class = SensorDeviceClass(dc)

    @property
    def native_value(self) -> Any:
        """Palauta muuttujan nykyinen arvo koordinaattorin datasta."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(self._variable["name"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Lisäattribuutit: PLC-tiedot ja muuttujatyyppi."""
        return {
            ATTR_PLC_NAME: self.coordinator.plc_name,
            ATTR_AMS_NET_ID: self.coordinator.ams_net_id,
            ATTR_VAR_NAME: self._variable["name"],
            ATTR_VAR_TYPE: self._variable["type"],
        }


class AdsPlcPyadsVersionSensor(CoordinatorEntity, SensorEntity):
    """Diagnostiikkasensori pyads-version näyttämiseen."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:package-variant-closed"

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        entry: ConfigEntry,
        device_info: DeviceInfo,
        integration_data: dict[str, Any],
    ) -> None:
        """Alusta PLC-yhteyden diagnostiikkasensori."""
        super().__init__(coordinator)
        self._data = integration_data
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_pyads_version"
        self._attr_name = f"{coordinator.plc_name} pyads-versio"
        self._attr_device_info = device_info

    @property
    def available(self) -> bool:
        """Pidä diagnostiikka saatavilla myös yhteyskatkon aikana."""
        return True

    @property
    def native_value(self) -> str:
        """Palauta yhteyden tallennettu diagnostiikka-arvo."""
        return str(self._data.get("pyads_version", "unknown"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Palauta PLC-yhteyden diagnostiikkatiedot."""
        return {
            ATTR_PLC_NAME: self.coordinator.plc_name,
            ATTR_AMS_NET_ID: self.coordinator.ams_net_id,
            ATTR_PLC_IP_ADDRESS: self._data.get("ip_address"),
            ATTR_CURRENT_IP_ADDRESS: self._data.get("current_ip_address"),
            ATTR_ADS_PORT: self._data.get("ip_port"),
            "sender_ams": self._data.get("sender_ams"),
            "connection_status": "connected"
            if self.coordinator.last_update_success
            else "disconnected",
        }


class AdsPlcCurrentIpSensor(CoordinatorEntity, SensorEntity):
    """Diagnostiikkasensori nykyisen IP-osoitteen näyttämiseen."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:ip-network-outline"

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        entry: ConfigEntry,
        device_info: DeviceInfo,
        integration_data: dict[str, Any],
    ) -> None:
        """Alusta PLC-yhteyden diagnostiikkasensori."""
        super().__init__(coordinator)
        self._data = integration_data
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_current_ip"
        self._attr_name = f"{coordinator.plc_name} nykyinen IP"
        self._attr_device_info = device_info

    @property
    def available(self) -> bool:
        """Pidä diagnostiikka saatavilla myös yhteyskatkon aikana."""
        return True

    @property
    def native_value(self) -> str:
        """Palauta yhteyden tallennettu diagnostiikka-arvo."""
        return str(self._data.get("current_ip_address", "unknown"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Palauta PLC-yhteyden diagnostiikkatiedot."""
        return {
            ATTR_PLC_NAME: self.coordinator.plc_name,
            ATTR_AMS_NET_ID: self.coordinator.ams_net_id,
            ATTR_PLC_IP_ADDRESS: self._data.get("ip_address"),
            ATTR_ADS_PORT: self._data.get("ip_port"),
            ATTR_PYADS_VERSION: self._data.get("pyads_version"),
            ATTR_ACTIVE_ASYNC_SUBSCRIPTIONS: (
                self.coordinator.active_async_subscription_count
            ),
            "sender_ams": self._data.get("sender_ams"),
            "connection_status": "connected"
            if self.coordinator.last_update_success
            else "disconnected",
        }


class AdsPlcAsyncSubscriptionCountSensor(CoordinatorEntity, SensorEntity):
    """Diagnostiikkasensori aktiivisten async-tilausten määrälle."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:lan-connect"

    def __init__(
        self,
        coordinator: AdsPlcCoordinator,
        entry: ConfigEntry,
        device_info: DeviceInfo,
        integration_data: dict[str, Any],
    ) -> None:
        """Alusta PLC-yhteyden diagnostiikkasensori."""
        super().__init__(coordinator)
        self._data = integration_data
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_async_subscriptions"
        self._attr_name = f"{coordinator.plc_name} asynkroniset tilaukset"
        self._attr_device_info = device_info

    @property
    def available(self) -> bool:
        """Pidä diagnostiikka saatavilla myös yhteyskatkon aikana."""
        return True

    @property
    def native_value(self) -> int:
        """Palauta aktiivisten ADS-tilausten määrä."""
        return self.coordinator.active_async_subscription_count

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Palauta PLC-yhteyden diagnostiikkatiedot."""
        return {
            ATTR_PLC_NAME: self.coordinator.plc_name,
            ATTR_AMS_NET_ID: self.coordinator.ams_net_id,
            ATTR_PLC_IP_ADDRESS: self._data.get("ip_address"),
            ATTR_ADS_PORT: self._data.get("ip_port"),
            ATTR_CONFIGURED_ASYNC_VARIABLES: (
                self.coordinator.configured_async_variable_count
            ),
            ATTR_ACTIVE_ASYNC_SUBSCRIPTIONS: (
                self.coordinator.active_async_subscription_count
            ),
            ATTR_FAILED_ASYNC_SUBSCRIPTIONS: (
                self.coordinator.failed_async_subscription_count
            ),
            "sender_ams": self._data.get("sender_ams"),
            "connection_status": "connected"
            if self.coordinator.last_update_success
            else "disconnected",
        }
