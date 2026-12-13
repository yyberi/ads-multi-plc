"""Validation and reusable symbol mappings for PLC lights."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .ads_connection import NUMERIC_BOUNDS, validate_numeric_range
from .const import (
    CONF_PROFILE_TYPE,
    LIGHT_ENTITIES,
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
from .entity_profiles import available_light_profile_id, get_profiles_by_type
from .symbols import index_symbols

if TYPE_CHECKING:
    from .symbols import SymbolCatalog

LIGHT_POINT_KEYS = (
    LIGHT_KEY_ON_OFF,
    LIGHT_KEY_BRIGHTNESS,
    LIGHT_KEY_COLOR_TEMP,
    *LIGHT_RGB_KEYS,
)
LIGHT_RANGES = {
    LIGHT_KEY_BRIGHTNESS: (0, 100),
    LIGHT_KEY_COLOR_TEMP: (2700, 6500),
    **dict.fromkeys(LIGHT_RGB_KEYS, (0, 255)),
}
LIGHT_MAPPING = "mapping"
MAX_LIGHTS_PER_SAVE = 100
_TEXT = vol.All(str, vol.Strip, vol.Length(min=1))
_RELATIVE_PATH = re.compile(
    r"(?:[^.\[\]/\s]+|\[-?\d+(?:,-?\d+)*\])(?:\.[^.\[\]/\s]+|\[-?\d+(?:,-?\d+)*\])*"
)


def _validate_point(section: dict[str, Any], key: str) -> dict[str, Any]:
    numeric = key in LIGHT_RANGES
    valid_type = vol.All(
        str, vol.Upper, vol.In(NUMERIC_BOUNDS if numeric else ["BOOL"])
    )
    schema = {
        vol.Required(PROFILE_KEY_NAME): _TEXT,
        vol.Optional(
            PROFILE_KEY_TYPE, default="INT" if numeric else "BOOL"
        ): valid_type,
        vol.Optional(LIGHT_KEY_FEEDBACK): dict,
    }
    if numeric:
        low, high = LIGHT_RANGES[key]
        schema.update(
            {
                vol.Optional(PROFILE_KEY_MIN, default=low): vol.Coerce(float),
                vol.Optional(PROFILE_KEY_MAX, default=high): vol.Coerce(float),
            }
        )
    point = vol.Schema(schema, extra=vol.ALLOW_EXTRA)(section)
    if LIGHT_KEY_FEEDBACK in point:
        point[LIGHT_KEY_FEEDBACK] = vol.Schema(
            {
                vol.Required(PROFILE_KEY_NAME): _TEXT,
                vol.Optional(
                    PROFILE_KEY_TYPE, default=point[PROFILE_KEY_TYPE]
                ): valid_type,
            },
            extra=vol.ALLOW_EXTRA,
        )(point[LIGHT_KEY_FEEDBACK])
    if numeric:
        minimum, maximum = point[PROFILE_KEY_MIN], point[PROFILE_KEY_MAX]
        for signal in (point, point.get(LIGHT_KEY_FEEDBACK, point)):
            validate_numeric_range(signal[PROFILE_KEY_TYPE], minimum, maximum)
    return point


_SENSOR_SCHEMA = vol.Schema(
    {
        vol.Required("kind"): "sensor",
        vol.Required("friendly_name"): _TEXT,
        vol.Required("name"): _TEXT,
        vol.Required("type"): vol.All(str, vol.Upper, vol.In(NUMERIC_BOUNDS)),
        vol.Optional("unit"): vol.All(str, vol.Strip),
        vol.Optional("state_class"): vol.In(("", "total", "total_increasing")),
        vol.Optional("async_read"): bool,
    }
)
_BUTTON_SCHEMA = vol.Schema(
    {
        vol.Required("kind"): "button",
        vol.Required("friendly_name"): _TEXT,
        vol.Required("name"): _TEXT,
        vol.Required("type"): vol.All(str, vol.Upper, "BOOL"),
    }
)
_MAPPING_SCHEMA = {
    vol.Required(LIGHT_KEY_ON_OFF): dict,
    **{vol.Optional(key): dict for key in LIGHT_RANGES},
    vol.Optional(LIGHT_ENTITIES): [vol.Any(_SENSOR_SCHEMA, _BUTTON_SCHEMA)],
}


class InvalidRGBError(ValueError):
    """The RGB controls are incomplete or reuse another command symbol."""


class SymbolTypeConflictError(ValueError):
    """A PLC symbol has incompatible ADS types within one controller."""


def validate_symbol_types(
    profiles: list[dict[str, Any]],
    variables: list[dict[str, Any]] | None = None,
    *,
    catalog: SymbolCatalog | None = None,
) -> None:
    """Require a single ADS type consistent with any known PLC declaration."""
    signals = list(variables or [])
    for profile in profiles:
        for key in LIGHT_POINT_KEYS:
            if point := profile.get(key):
                signals.append(point)
                if feedback := point.get(LIGHT_KEY_FEEDBACK):
                    signals.append(feedback)
        signals.extend(profile.get(LIGHT_ENTITIES, []))

    known = index_symbols(catalog.symbols) if catalog else {}
    types: dict[str, str] = {}
    for signal in signals:
        name = signal["name"]
        kind = signal["type"].upper()
        key = name.casefold()
        symbol = known.get(key)
        if symbol is not None and symbol.supported_type != kind:
            actual = symbol.supported_type or symbol.type
            msg = f"{symbol.name} ({actual}) is incompatible with {kind}."
            raise SymbolTypeConflictError(msg)
        existing = types.setdefault(key, kind)
        if existing != kind:
            msg = f"Conflicting PLC types for {name}: {existing} and {kind}."
            raise SymbolTypeConflictError(msg)


def _validate_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    rgb = set(LIGHT_RGB_KEYS).intersection(mapping)
    if rgb and len(rgb) != len(LIGHT_RGB_KEYS):
        msg = "RGB requires red, green and blue command symbols."
        raise InvalidRGBError(msg)
    for key in LIGHT_POINT_KEYS:
        if key in mapping:
            mapping[key] = _validate_point(mapping[key], key)
    if rgb:
        channels = {mapping[key]["name"].casefold() for key in rgb}
        other_commands = {
            mapping[key]["name"].casefold()
            for key in LIGHT_POINT_KEYS
            if key in mapping and key not in rgb
        }
        if len(channels) != len(rgb) or channels & other_commands:
            msg = (
                "Use three distinct RGB command symbols unused by other light controls."
            )
            raise InvalidRGBError(msg)
    entities = mapping.get(LIGHT_ENTITIES, [])
    controls = {
        signal["name"].casefold()
        for key in LIGHT_POINT_KEYS
        if key in mapping
        for signal in (mapping[key], mapping[key].get(LIGHT_KEY_FEEDBACK, mapping[key]))
    }
    if any(
        item["kind"] == "button" and item["name"].casefold() in controls
        for item in entities
    ):
        msg = "Use a separate BOOL command for the button."
        raise ValueError(msg)
    if len({item["name"].casefold() for item in entities}) != len(entities):
        msg = "Additional entity symbols must be unique within a light."
        raise ValueError(msg)
    validate_symbol_types([mapping])
    return mapping


def validate_light_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """Validate a stored profile, including profiles with a shared command and state."""
    light = vol.Schema(
        {
            vol.Required(CONF_PROFILE_TYPE): vol.All(
                str, vol.Lower, PROFILE_TYPE_LIGHT
            ),
            vol.Required(PROFILE_KEY_NAME): _TEXT,
            **_MAPPING_SCHEMA,
        },
        extra=vol.ALLOW_EXTRA,
    )(profile)
    return _validate_mapping(light)


def validate_light_template(template: dict[str, Any]) -> dict[str, Any]:
    """Validate a named mapping whose symbol paths are relative to the light."""
    item = vol.Schema(
        {vol.Required(PROFILE_KEY_NAME): _TEXT, vol.Required(LIGHT_MAPPING): dict}
    )(template)
    mapping = _validate_mapping(vol.Schema(_MAPPING_SCHEMA)(item[LIGHT_MAPPING]))
    points = [mapping[key] for key in LIGHT_POINT_KEYS if key in mapping]
    for point in [*points, *mapping.get(LIGHT_ENTITIES, [])]:
        for signal in (point, point.get(LIGHT_KEY_FEEDBACK, point)):
            if not _RELATIVE_PATH.fullmatch(signal[PROFILE_KEY_NAME]):
                msg = f"Invalid relative symbol path: {signal[PROFILE_KEY_NAME]}"
                raise ValueError(msg)
    return {**item, LIGHT_MAPPING: mapping}


def validate_light_templates(templates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate a PLC's templates before storing them."""
    result = [validate_light_template(template) for template in templates]
    if len({item[PROFILE_KEY_NAME].casefold() for item in result}) != len(result):
        msg = "Light template names must be unique."
        raise ValueError(msg)
    return result


def resolve_light_mapping(mapping: dict[str, Any], base: str) -> dict[str, Any]:
    """Build full ADS paths from a validated mapping and a structure path."""
    base = _TEXT(base)

    def full_path(point: dict[str, Any]) -> dict[str, Any]:
        path = point[PROFILE_KEY_NAME]
        separator = "" if path.startswith("[") else "."
        return {**point, PROFILE_KEY_NAME: f"{base}{separator}{path}"}

    result = {}
    for key, point in mapping.items():
        if key == LIGHT_ENTITIES:
            result[key] = [full_path(entity) for entity in point]
            continue
        result[key] = full_path(point)
        if LIGHT_KEY_FEEDBACK in point:
            result[key][LIGHT_KEY_FEEDBACK] = full_path(point[LIGHT_KEY_FEEDBACK])
    return result


def apply_light_profiles(
    profiles: list[dict[str, Any]],
    updates: list[dict[str, Any]],
    variables: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate a batch atomically and preserve IDs when editing existing lights."""
    lights = get_profiles_by_type(profiles, PROFILE_TYPE_LIGHT)
    existing_ids = {profile[PROFILE_KEY_ID] for profile in lights}
    edited_ids = [
        profile[PROFILE_KEY_ID] for profile in updates if PROFILE_KEY_ID in profile
    ]
    if len(edited_ids) != len(set(edited_ids)) or not set(edited_ids) <= existing_ids:
        msg = "A light being edited could not be found or was selected twice."
        raise ValueError(msg)

    reserved_ids = existing_ids.copy()
    edited = set(edited_ids)
    names = {
        profile[PROFILE_KEY_NAME].casefold()
        for profile in lights
        if profile[PROFILE_KEY_ID] not in edited
    }
    accepted = []
    for update in updates:
        profile = validate_light_profile(
            {**update, CONF_PROFILE_TYPE: PROFILE_TYPE_LIGHT}
        )
        name = profile[PROFILE_KEY_NAME]
        if name.casefold() in names:
            msg = f'A light named "{name}" already exists.'
            raise ValueError(msg)
        names.add(name.casefold())
        if PROFILE_KEY_ID not in profile:
            profile[PROFILE_KEY_ID] = available_light_profile_id(name, reserved_ids)
            reserved_ids.add(profile[PROFILE_KEY_ID])
        accepted.append(profile)

    replacements = {
        profile[PROFILE_KEY_ID]: profile
        for profile in accepted
        if profile[PROFILE_KEY_ID] in edited
    }
    result = [
        replacements.get(profile.get(PROFILE_KEY_ID), profile)
        if profile.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
        else profile
        for profile in profiles
    ]
    result.extend(
        profile for profile in accepted if profile[PROFILE_KEY_ID] not in edited
    )
    validate_symbol_types(result, variables)
    return result, accepted
