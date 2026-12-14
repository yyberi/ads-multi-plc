"""Validate room thermostats and their relative PLC mappings."""

from __future__ import annotations

from fractions import Fraction
from math import isfinite
from typing import Any

import voluptuous as vol

from .ads_connection import INTEGER_BOUNDS, NUMERIC_BOUNDS, validate_numeric_range
from .const import PROFILE_TYPE_CLIMATE
from .entity_profiles import RELATIVE_PATH, validate_symbol_types

TEMPERATURES = ("wall", "floor")
MEASUREMENTS = (*TEMPERATURES, "humidity", "output")
OPERATING_MODES = ("heat", "cool", "heat_cool", "auto")
_TEXT = vol.All(str, vol.Strip, vol.Length(min=1))


def _point(types: dict | tuple, default: str) -> dict:
    return {
        vol.Required("name"): _TEXT,
        vol.Optional("type", default=default): vol.All(str, vol.Upper, vol.In(types)),
    }


_NUMERIC = _point(NUMERIC_BOUNDS, "REAL")
_INTEGER = _point(INTEGER_BOUNDS, "INT")
_CHOICE = {
    **_INTEGER,
    vol.Optional("feedback"): _INTEGER,
    vol.Required("values"): vol.All({_TEXT: int}, vol.Length(min=1)),
}
_FIELDS = {
    **{vol.Optional(key): _NUMERIC for key in MEASUREMENTS},
    vol.Optional("primary"): vol.In(TEMPERATURES),
    vol.Required("target"): {
        **_NUMERIC,
        vol.Optional("feedback"): _NUMERIC,
        vol.Optional("min", default=5): vol.Coerce(float),
        vol.Optional("max", default=35): vol.Coerce(float),
        vol.Optional("step"): vol.Coerce(float),
    },
    vol.Optional("fixed_mode"): vol.In(OPERATING_MODES),
    vol.Optional("mode"): _CHOICE,
    vol.Optional("preset"): _CHOICE,
    vol.Optional("heating"): _point(("BOOL",), "BOOL"),
    vol.Optional("cooling"): _point(("BOOL",), "BOOL"),
}
CLIMATE_KEYS = tuple(str(key) for key in _FIELDS)


def setpoint_grid(target: dict[str, Any]) -> tuple[Fraction, Fraction, int]:
    """Return the minimum, increment and last index using the configured decimals."""
    low = Fraction(str(target["min"]))
    step = Fraction(str(target["step"]))
    return low, step, (Fraction(str(target["max"])) - low) // step


def _validate_target(target: dict[str, Any]) -> None:
    step = target.setdefault("step", 1.0 if target["type"] in INTEGER_BOUNDS else 0.5)
    low, high = target["min"], target["max"]
    validate_numeric_range(target["type"], low, high)
    if not isfinite(step) or step <= 0 or setpoint_grid(target)[2] < 1:
        msg = "Set a positive temperature step within the configured range."
        raise ValueError(msg)
    if target["type"] in INTEGER_BOUNDS and not all(
        value.is_integer() for value in (low, high, step)
    ):
        msg = "An integer setpoint requires whole degrees for min, max and step."
        raise ValueError(msg)
    if "feedback" in target:
        validate_numeric_range(target["feedback"]["type"], low, high)


def _validate_choices(item: dict[str, Any]) -> None:
    for key in ("mode", "preset"):
        if key not in item:
            continue
        point = item[key]
        values = list(point["values"].values())
        if len(set(values)) != len(values):
            msg = f"Each {key} must have a unique PLC value."
            raise ValueError(msg)
        for signal in (point, point.get("feedback", point)):
            minimum, maximum = INTEGER_BOUNDS[signal["type"]]
            if any(isinstance(v, bool) or not minimum <= v <= maximum for v in values):
                msg = f"Invalid {key} code for {signal['type']}."
                raise ValueError(msg)


def _validate_mapping(item: dict[str, Any]) -> dict[str, Any]:
    sensors = [key for key in TEMPERATURES if key in item]
    if not sensors or item.setdefault("primary", sensors[0]) not in sensors:
        msg = "Select a mapped wall or floor sensor as the primary temperature."
        raise ValueError(msg)
    _validate_target(item["target"])
    if "mode" in item:
        modes = set(item["mode"]["values"])
        if (
            "fixed_mode" in item
            or not modes <= {"off", *OPERATING_MODES}
            or modes == {"off"}
        ):
            msg = "Configure a fixed mode or map supported thermostat modes."
            raise ValueError(msg)
    else:
        item.setdefault("fixed_mode", "heat")

    _validate_choices(item)
    # A writable command must never double as an unrelated measurement.
    owners = {}
    for key, point in item.items():
        if isinstance(point, dict):
            for signal in (point, point.get("feedback", point)):
                name = signal["name"].casefold()
                if owners.setdefault(name, key) != key:
                    msg = f"Use separate PLC symbols for {owners[name]} and {key}."
                    raise ValueError(msg)
    validate_symbol_types([item])
    return item


def validate_climate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Validate a complete room and materialize the defaults."""
    schema = vol.Schema(
        {
            vol.Required("profile_type"): vol.All(str, vol.Lower, PROFILE_TYPE_CLIMATE),
            vol.Optional("id"): _TEXT,
            vol.Required("name"): _TEXT,
            **_FIELDS,
        }
    )
    return _validate_mapping(schema(profile))


def validate_climate_template(template: dict[str, Any]) -> dict[str, Any]:
    """Check relative paths before resolving a room template against a PLC."""
    item = vol.Schema({vol.Required("name"): _TEXT, vol.Required("mapping"): _FIELDS})(
        template
    )
    mapping = _validate_mapping(item["mapping"])
    for point in mapping.values():
        if isinstance(point, dict):
            for signal in (point, point.get("feedback", point)):
                if not RELATIVE_PATH.fullmatch(signal["name"]):
                    msg = f"Invalid relative symbol path: {signal['name']}"
                    raise ValueError(msg)
    return item


def measurement_key(profile: dict[str, Any], role: str) -> str:
    """Keep measurement registry IDs independent of room names and primary selection."""
    return f"climate:{profile['id']}:{role}"


def reading(data: dict[str, Any] | None, point: dict[str, Any]) -> Any:
    """Only use the configured feedback, including when a sample is missing."""
    signal = point.get("feedback", point)
    value = (data or {}).get(signal["name"])
    return None if isinstance(value, float) and not isfinite(value) else value
