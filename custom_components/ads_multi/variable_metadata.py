"""Home Assistant device classes and native units for PLC variables."""

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_UNITS,
    NON_NUMERIC_DEVICE_CLASSES,
    SensorDeviceClass,
)
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import UnitOfTime

VARIABLE_DEVICE_CLASSES: dict[str, dict[str, list[str]]] = {
    "sensor": {
        str(device_class): sorted(str(unit or "") for unit in units)
        for device_class, units in DEVICE_CLASS_UNITS.items()
        if device_class not in NON_NUMERIC_DEVICE_CLASSES
    },
    # TwinCAT TIME is returned as an integer in milliseconds.
    "time": {SensorDeviceClass.DURATION: [UnitOfTime.MILLISECONDS]},
    "binary_sensor": {str(key): [""] for key in BinarySensorDeviceClass},
    "switch": {str(key): [""] for key in SwitchDeviceClass},
}
