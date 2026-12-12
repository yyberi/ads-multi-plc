"""Yhteiset apufunktiot ADS Multi -integraatiolle."""

from __future__ import annotations

import logging
import socket
from asyncio import Lock
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.device_registry import DeviceInfo

from .const import CONF_ASYNC_READ, DOMAIN
from .entity_profiles import slugify_profile_id

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

DOMAIN_STATE_KEY = "__domain_state"
SERVICES_REGISTERED_KEY = "services_registered"
AUTO_EXPORT_GUARD_KEY = "auto_export_in_progress"
SETTINGS_LOCK_KEY = "settings_lock"
RELOADING_FROM_SETTINGS: ContextVar[str | None] = ContextVar(
    "ads_multi_reloading_from_settings", default=None
)
AMS_NET_ID_OCTETS = 6
MAX_OCTET_DIGITS = 3
MAX_OCTET_VALUE = 255
_ENTITY_SUFFIXES = {
    "binary_sensor": "_bs",
    "light": "_light",
    "number": "_num",
    "switch": "_sw",
}


def entity_unique_id(entry_id: str, key: str, platform: str) -> str:
    """Build the existing registry ID for one configured PLC entity."""
    return f"{DOMAIN}_{entry_id}_{key}{_ENTITY_SUFFIXES.get(platform, '')}"


def light_device_info(entry_id: str, profile: dict[str, Any]) -> DeviceInfo:
    """Group a light and its attached entities on one Home Assistant device."""
    key = profile.get("id") or slugify_profile_id(profile["name"])
    return DeviceInfo(
        identifiers={(DOMAIN, entity_unique_id(entry_id, key, "light"))},
        name=profile["name"],
    )


def domain_state(hass: HomeAssistant) -> dict[str, Any]:
    """Palauta domainin sisäinen tila-avaruus."""
    hass.data.setdefault(DOMAIN, {})
    state = hass.data[DOMAIN].get(DOMAIN_STATE_KEY)
    if isinstance(state, dict):
        return state
    state = {
        SERVICES_REGISTERED_KEY: False,
        AUTO_EXPORT_GUARD_KEY: False,
        SETTINGS_LOCK_KEY: Lock(),
    }
    hass.data[DOMAIN][DOMAIN_STATE_KEY] = state
    return state


def effective_option(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    """Palauta config entryn arvo prioriteetilla options > data."""
    if key in entry.options:
        return entry.options.get(key)
    return entry.data.get(key, default)


def is_ams_net_id(value: str) -> bool:
    """Check that the AMS Net ID contains six octets in decimal notation."""
    parts = value.split(".")
    return len(parts) == AMS_NET_ID_OCTETS and all(
        1 <= len(part) <= MAX_OCTET_DIGITS
        and part.isascii()
        and part.isdecimal()
        and int(part) <= MAX_OCTET_VALUE
        for part in parts
    )


def normalize_variables(variables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalisoi muuttujalista ja lisää puuttuvat oletusarvot."""
    normalized: list[dict[str, Any]] = []
    for variable in variables:
        item = dict(variable)
        item[CONF_ASYNC_READ] = bool(item.get(CONF_ASYNC_READ, False))
        normalized.append(item)
    return normalized


def resolve_local_ip(target_ip: str, *, fallback_to_target: bool = True) -> str:
    """Päättele paikallinen lähde-IP, jota käytettäisiin kohde-IP:lle."""
    local_ip = target_ip
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target_ip, 1))
            local_ip = sock.getsockname()[0]
    except OSError as err:
        if not fallback_to_target:
            raise
        _LOGGER.warning(
            "Paikallisen IP-osoitteen päätteleminen epäonnistui kohteelle %s: %s. "
            "Käytetään fallbackia.",
            target_ip,
            err,
        )
    return local_ip


def sender_ams_from_ip(local_ip: str) -> str:
    """Muodosta lähettäjän AMS Net ID annetusta IP-osoitteesta."""
    return f"{local_ip}.1.1"


def resolve_sender_ams(target_ip: str) -> str:
    """Muodosta lähettäjän AMS Net ID paikallisen lähde-IP:n perusteella."""
    return sender_ams_from_ip(resolve_local_ip(target_ip))
