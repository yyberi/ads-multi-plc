"""Apuja profiilipohjaisten laitteiden käsittelyyn."""

from __future__ import annotations

import re
from itertools import count
from typing import Any

from .const import (
    CONF_PROFILE_TYPE,
    LIGHT_ENTITIES,
    LIGHT_KEY_FEEDBACK,
    PROFILE_KEY_ID,
    PROFILE_KEY_NAME,
    PROFILE_KEY_TYPE,
    PROFILE_TYPE_LIGHT,
)


def normalize_profiles(raw_profiles: Any) -> list[dict[str, Any]]:
    """Palauta profiilit listana, suodattaen virheelliset."""
    if not isinstance(raw_profiles, list):
        return []
    return [profile for profile in raw_profiles if isinstance(profile, dict)]


def slugify_profile_id(value: str) -> str:
    """Muodosta vakioitu profiili-ID."""
    slug = re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")
    return slug or "light"


def available_light_profile_id(value: str, used_ids: set[str]) -> str:
    """Choose an unused entity ID without renaming existing lights."""
    base = slugify_profile_id(value)
    if base not in used_ids:
        return base
    return next(
        candidate
        for suffix in count(2)
        if (candidate := f"{base}_{suffix}") not in used_ids
    )


def _preferred_light_id(profile: dict[str, Any]) -> str:
    existing_id = str(profile.get(PROFILE_KEY_ID, "")).strip()
    return slugify_profile_id(existing_id or str(profile.get(PROFILE_KEY_NAME, "")))


def ensure_profile_ids(raw_profiles: Any) -> list[dict[str, Any]]:
    """Palauta profiilit listana ja varmista valoprofiileille pysyvä ID."""
    profiles = normalize_profiles(raw_profiles)
    reserved_ids = {
        _preferred_light_id(profile)
        for profile in get_profiles_by_type(profiles, PROFILE_TYPE_LIGHT)
    }
    used_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for profile in profiles:
        item = dict(profile)
        if str(item.get(CONF_PROFILE_TYPE, "")).lower() == PROFILE_TYPE_LIGHT:
            preferred_id = _preferred_light_id(item)
            if preferred_id in used_ids:
                preferred_id = available_light_profile_id(
                    preferred_id, reserved_ids | used_ids
                )
            item[PROFILE_KEY_ID] = preferred_id
            used_ids.add(preferred_id)
        normalized.append(item)
    return normalized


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
