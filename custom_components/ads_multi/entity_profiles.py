"""Apuja profiilipohjaisten laitteiden käsittelyyn."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import count
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .const import (
    CONF_PROFILE_TYPE,
    LIGHT_ENTITIES,
    LIGHT_KEY_FEEDBACK,
    LIGHT_POINT_KEYS,
    PROFILE_KEY_ID,
    PROFILE_KEY_NAME,
    PROFILE_KEY_TYPE,
    PROFILE_TYPE_CLIMATE,
    PROFILE_TYPE_LIGHT,
)
from .symbols import index_symbols

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .symbols import SymbolCatalog

_ROOM_COMMANDS = ("target", "mode", "preset")
RELATIVE_PATH = re.compile(
    r"(?:[^.\[\]/\s]+|\[-?\d+(?:,-?\d+)*\])(?:\.[^.\[\]/\s]+|\[-?\d+(?:,-?\d+)*\])*"
)


def normalize_profiles(raw_profiles: Any) -> list[dict[str, Any]]:
    """Palauta profiilit listana, suodattaen virheelliset."""
    if not isinstance(raw_profiles, list):
        return []
    return [profile for profile in raw_profiles if isinstance(profile, dict)]


def profile_name_key(kind: str, name: str) -> str:
    """Keep distinct legacy light names such as Straße and Strasse restorable."""
    name = name.strip()
    return name.lower() if kind == PROFILE_TYPE_LIGHT else name.casefold()


def slugify_profile_id(value: str, fallback: str = "light") -> str:
    """Muodosta vakioitu profiili-ID."""
    slug = re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")
    return slug or fallback


def available_profile_id(
    value: str, used_ids: set[str], fallback: str = "light"
) -> str:
    """Choose a unique profile ID within a platform."""
    base = slugify_profile_id(value, fallback)
    if base not in used_ids:
        return base
    return next(
        candidate
        for suffix in count(2)
        if (candidate := f"{base}_{suffix}") not in used_ids
    )


class ProfileIdConflictError(ValueError):
    """Two explicit IDs normalize to the same ID on the same platform."""


def ensure_profile_ids(
    raw_profiles: Any, *, strict: bool = False
) -> list[dict[str, Any]]:
    """Preserve assigned IDs and resolve collisions within each HA platform."""
    profiles = [dict(p) for p in normalize_profiles(raw_profiles)]
    for kind in (PROFILE_TYPE_LIGHT, PROFILE_TYPE_CLIMATE):
        items = get_profiles_by_type(profiles, kind)
        # Sort the references only. The YAML order of profiles stays unchanged.
        items.sort(key=lambda item: not str(item.get("id", "")).strip())
        preferred = [
            slugify_profile_id(str(p.get("id", "")).strip() or p.get("name", ""), kind)
            for p in items
        ]
        reserved = set(preferred)
        used: set[str] = set()
        for item, preferred_id in zip(items, preferred, strict=True):
            key = preferred_id
            if key in used:
                if strict and str(item.get("id", "")).strip():
                    msg = f"Duplicate {kind} profile ID after normalization: {key}."
                    raise ProfileIdConflictError(msg)
                key = available_profile_id(key, reserved | used, kind)
            item[PROFILE_KEY_ID] = key
            used.add(key)
    return profiles


def get_profiles_by_type(
    profiles: list[dict[str, Any]],
    profile_type: str,
) -> list[dict[str, Any]]:
    """Suodata profiilit tyypin perusteella."""
    return [
        profile
        for profile in profiles
        if str(profile.get(CONF_PROFILE_TYPE, "")).lower() == profile_type
    ]


def collect_profile_points(profiles: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Kerää profiileissa viitatut ADS-pointit muotoon [{name, type}, ...]."""
    points: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for profile in profiles:
        for section in profile.values():
            if not isinstance(section, dict):
                continue
            signal = section.get(LIGHT_KEY_FEEDBACK, section)
            point_name = signal.get(PROFILE_KEY_NAME)
            point_type = signal.get(PROFILE_KEY_TYPE)
            if not point_name or not point_type:
                continue
            key = (str(point_name), str(point_type).upper())
            if key in seen:
                continue
            seen.add(key)
            points.append(
                {
                    PROFILE_KEY_NAME: key[0],
                    PROFILE_KEY_TYPE: key[1],
                }
            )
    return points


def light_extras(
    profiles: list[dict[str, Any]], kind: str
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Pair each configured sensor or button with its parent light."""
    return [
        (profile, entity)
        for profile in get_profiles_by_type(profiles, PROFILE_TYPE_LIGHT)
        for entity in profile.get(LIGHT_ENTITIES, [])
        if entity["kind"] == kind
    ]


def light_extra_key(profile: dict[str, Any], entity: dict[str, Any]) -> str:
    """Keep the entity identity independent of display names and list order."""
    return f"light:{profile[PROFILE_KEY_ID]}:{entity['name']}"


class SymbolTypeConflictError(ValueError):
    """A PLC symbol has incompatible ADS types within one controller."""


class ClimateSymbolConflictError(ValueError):
    """A PLC writer conflicts with a room measurement or another command."""


def climate_read_only_symbols(profiles: list[dict[str, Any]]) -> set[str]:
    """Collect measurements and separate feedback symbols for one PLC."""
    symbols = set()
    for room in get_profiles_by_type(profiles, PROFILE_TYPE_CLIMATE):
        for role, point in room.items():
            if not isinstance(point, dict):
                continue
            name = point["name"].casefold()
            if role not in _ROOM_COMMANDS:
                symbols.add(name)
            elif feedback := point.get("feedback"):
                feedback_name = feedback["name"].casefold()
                if feedback_name != name:
                    symbols.add(feedback_name)
    return symbols


@dataclass
class ClimateWriteRule:
    """A reserved symbol may only accept a matching, validated room command."""

    reason: str
    allowed_role: str | None = None
    conflicts: list[str] = field(default_factory=list)

    def allows(self, climate_role: str | None) -> bool:
        """Allow only commands from the owning thermostat role."""
        return climate_role is not None and climate_role == self.allowed_role


def _external_writers(
    profiles: list[dict[str, Any]], variables: list[dict[str, Any]] | None
) -> Iterator[tuple[str, str]]:
    """Yield the symbol and owner of each non-thermostat command."""
    for variable in variables or ():
        if variable.get("writable"):
            name = variable["name"]
            yield name, f"{variable.get('friendly_name') or name} (variable.writable)"
    for light, button in light_extras(profiles, "button"):
        yield (
            button["name"],
            f"{light['name']} {button['friendly_name']} (light.button)",
        )
    for light in get_profiles_by_type(profiles, PROFILE_TYPE_LIGHT):
        for role in LIGHT_POINT_KEYS:
            if role in light:
                yield light[role]["name"], f"{light['name']} (light.{role})"


def climate_write_blocks(
    profiles: list[dict[str, Any]], variables: list[dict[str, Any]] | None = None
) -> dict[str, ClimateWriteRule]:
    """Compile the same per-PLC rules for configuration and legacy runtime writes."""
    rooms = get_profiles_by_type(profiles, PROFILE_TYPE_CLIMATE)
    if not rooms:
        return {}
    rules = {
        key: ClimateWriteRule("measurement or feedback")
        for key in climate_read_only_symbols(profiles)
    }
    owners = {}
    for room in rooms:
        for role in _ROOM_COMMANDS:
            if role not in room:
                continue
            point = room[role]
            key = point["name"].casefold()
            # Feedback may differ. Only the meaning of the written value matters.
            spec = tuple(
                point.get(field) for field in ("type", "min", "max", "step", "values")
            )
            owner = f"{room['name']} (climate.{role})"
            previous, previous_role, previous_spec = owners.setdefault(
                key, (owner, role, spec)
            )
            if role != previous_role or spec != previous_spec:
                rules[key] = ClimateWriteRule(
                    f"incompatible commands {previous} and {owner}"
                )
            else:
                rules.setdefault(key, ClimateWriteRule(owner, role))

    # Record the incompatible assignments for diagnostics. A legacy external
    # writer must not disable the validated thermostat that owns the command.
    def check(name: str, owner: str, climate_role: str | None = None) -> None:
        rule = rules.get(name.casefold())
        if rule and not rule.allows(climate_role):
            rule.conflicts.append(f"{owner} cannot write to {name}: {rule.reason}.")

    for name, owner in _external_writers(profiles, variables):
        check(name, owner)
    for room in rooms:
        for role in _ROOM_COMMANDS:
            if role in room:
                check(room[role]["name"], f"{room['name']} (climate.{role})", role)
    return rules


def validate_climate_commands(
    profiles: list[dict[str, Any]], variables: list[dict[str, Any]] | None = None
) -> None:
    """Reject configurations with any writer that would be denied at runtime."""
    for rule in climate_write_blocks(profiles, variables).values():
        if rule.conflicts:
            raise ClimateSymbolConflictError(" ".join(rule.conflicts))


def validate_controller_symbols(
    profiles: list[dict[str, Any]], variables: list[dict[str, Any]] | None = None
) -> None:
    """Check permissions and ADS types across a controller's complete configuration."""
    validate_climate_commands(profiles, variables)
    validate_symbol_types(profiles, variables)


def validate_symbol_types(
    profiles: list[dict[str, Any]],
    variables: list[dict[str, Any]] | None = None,
    *,
    catalog: SymbolCatalog | None = None,
) -> None:
    """Require a single ADS type consistent with any known PLC declaration."""
    signals = list(variables or [])
    for profile in profiles:
        for point in profile.values():
            if isinstance(point, dict) and "name" in point and "type" in point:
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


def resolve_mapping(mapping: dict[str, Any], base: str) -> dict[str, Any]:
    """Build full ADS paths from a validated mapping and a structure path."""
    base = vol.All(str, vol.Strip, vol.Length(min=1))(base)

    def full_path(point: dict[str, Any]) -> dict[str, Any]:
        path = point[PROFILE_KEY_NAME]
        separator = "" if path.startswith("[") else "."
        return {**point, PROFILE_KEY_NAME: f"{base}{separator}{path}"}

    result = {}
    for key, point in mapping.items():
        if key == LIGHT_ENTITIES:
            result[key] = [full_path(entity) for entity in point]
            continue
        if not isinstance(point, dict):
            result[key] = point
            continue
        result[key] = full_path(point)
        if LIGHT_KEY_FEEDBACK in point:
            result[key][LIGHT_KEY_FEEDBACK] = full_path(point[LIGHT_KEY_FEEDBACK])
    return result


def apply_profiles(
    kind: str,
    validate: Callable[[dict[str, Any]], dict[str, Any]],
    profiles: list[dict[str, Any]],
    updates: list[dict[str, Any]],
    variables: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate a batch atomically and preserve IDs when editing existing profiles."""
    items = get_profiles_by_type(profiles, kind)
    existing_ids = {profile[PROFILE_KEY_ID] for profile in items}
    edited_ids = [
        profile[PROFILE_KEY_ID] for profile in updates if PROFILE_KEY_ID in profile
    ]
    if len(edited_ids) != len(set(edited_ids)) or not set(edited_ids) <= existing_ids:
        msg = "The profile being edited could not be found or was selected twice."
        raise ValueError(msg)

    reserved_ids = existing_ids.copy()
    edited = set(edited_ids)
    names = {
        profile_name_key(kind, profile[PROFILE_KEY_NAME])
        for profile in items
        if profile[PROFILE_KEY_ID] not in edited
    }
    accepted = []
    for update in updates:
        profile = validate({**update, CONF_PROFILE_TYPE: kind})
        name = profile[PROFILE_KEY_NAME]
        key = profile_name_key(kind, name)
        if key in names:
            msg = f'A {kind} named "{name}" already exists.'
            raise ValueError(msg)
        names.add(key)
        if PROFILE_KEY_ID not in profile:
            profile[PROFILE_KEY_ID] = available_profile_id(name, reserved_ids, kind)
            reserved_ids.add(profile[PROFILE_KEY_ID])
        accepted.append(profile)

    replacements = {
        profile[PROFILE_KEY_ID]: profile
        for profile in accepted
        if profile[PROFILE_KEY_ID] in edited
    }
    result = [
        replacements.get(profile.get(PROFILE_KEY_ID), profile)
        if profile.get(CONF_PROFILE_TYPE) == kind
        else profile
        for profile in profiles
    ]
    result.extend(
        profile for profile in accepted if profile[PROFILE_KEY_ID] not in edited
    )
    validate_controller_symbols(result, variables)
    return result, accepted
