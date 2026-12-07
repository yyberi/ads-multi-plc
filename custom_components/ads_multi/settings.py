"""Asetusten YAML-vienti ja -palautus ADS Multi -integraatiolle."""

from __future__ import annotations

import logging
from contextlib import suppress
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

import voluptuous as vol
import yaml
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .ads_connection import (
    ADS_TYPES,
    INTEGER_BOUNDS,
    NUMERIC_BOUNDS,
    validate_numeric_range,
)
from .const import (
    CONF_AMS_NET_ID,
    CONF_DEVICE_PROFILES,
    CONF_ENABLE_ROUTE,
    CONF_IP_ADDRESS,
    CONF_IP_PORT,
    CONF_PLC_NAME,
    CONF_PROFILE_TYPE,
    CONF_ROUTE_HOST,
    CONF_ROUTE_NAME,
    CONF_ROUTE_PASSWORD,
    CONF_ROUTE_PASSWORD_SECRET,
    CONF_ROUTE_USERNAME,
    CONF_SENDER_AMS,
    CONF_VARIABLES,
    DEFAULT_SETTINGS_FILE,
    DOMAIN,
    LIGHT_KEY_BRIGHTNESS,
    LIGHT_KEY_COLOR_TEMP,
    LIGHT_KEY_ON_OFF,
    PROFILE_KEY_MAX,
    PROFILE_KEY_MIN,
    PROFILE_KEY_NAME,
    PROFILE_KEY_TYPE,
    PROFILE_TYPE_LIGHT,
    SERVICE_EXPORT_SETTINGS,
    SERVICE_FIELD_FILE_PATH,
    SERVICE_FIELD_OVERWRITE_EXISTING,
    SERVICE_IMPORT_SETTINGS,
)
from .entity_profiles import ensure_profile_ids
from .helpers import (
    AUTO_EXPORT_GUARD_KEY,
    RELOADING_FROM_SETTINGS,
    SERVICES_REGISTERED_KEY,
    SETTINGS_LOCK_KEY,
    domain_state,
    effective_option,
    is_ams_net_id,
    normalize_variables,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall

_LOGGER = logging.getLogger(__name__)

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_YAML_ENTRIES_KEY = "entries"
SETTINGS_YAML_VERSION_KEY = "version"
SETTINGS_YAML_EXPORTED_AT_KEY = "exported_at"
SETTINGS_YAML_PASSWORD_SECRET_KEY = CONF_ROUTE_PASSWORD_SECRET

_PROTECTED_YAML_FILES = {
    "automations.yaml",
    "configuration.yaml",
    "customize.yaml",
    "scenes.yaml",
    "scripts.yaml",
    "secrets.yaml",
}
_NONEMPTY_TEXT = vol.All(str, vol.Strip, vol.Length(min=1))
_VARIABLE_SCHEMA = vol.Schema(
    {
        vol.Required("name"): _NONEMPTY_TEXT,
        vol.Required("type"): vol.All(str, vol.Upper, vol.In(ADS_TYPES)),
        vol.Optional("writable"): cv.boolean,
        vol.Optional("async_read"): cv.boolean,
    },
    extra=vol.ALLOW_EXTRA,
)
_PLC_PAYLOAD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PLC_NAME): _NONEMPTY_TEXT,
        vol.Required(CONF_AMS_NET_ID): _NONEMPTY_TEXT,
        vol.Required(CONF_IP_ADDRESS): _NONEMPTY_TEXT,
        vol.Optional(CONF_IP_PORT, default=851): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
        vol.Optional(CONF_VARIABLES, default=list): [_VARIABLE_SCHEMA],
        vol.Optional(CONF_DEVICE_PROFILES, default=list): [dict],
        vol.Optional(CONF_ENABLE_ROUTE, default=False): cv.boolean,
        vol.Optional(CONF_ROUTE_HOST): vol.All(str, vol.Strip),
        vol.Optional(CONF_ROUTE_NAME, default=""): str,
        vol.Optional(CONF_ROUTE_USERNAME, default=""): str,
        vol.Optional(CONF_SENDER_AMS, default=""): vol.All(str, vol.Strip),
        vol.Optional(SETTINGS_YAML_PASSWORD_SECRET_KEY): vol.All(str, vol.Strip),
    },
    extra=vol.ALLOW_EXTRA,
)


def _settings_file_path(hass: HomeAssistant, path_override: str | None = None) -> Path:
    """Resolve a settings path and require a permitted YAML location."""
    try:
        config_dir = Path(hass.config.config_dir).resolve()
        path = (config_dir / (path_override or DEFAULT_SETTINGS_FILE)).resolve()
        allowed = path.is_relative_to(config_dir) or hass.config.is_allowed_path(
            str(path)
        )
    except (OSError, RuntimeError) as err:
        msg = "ADS Multi settings path could not be resolved"
        raise HomeAssistantError(msg) from err
    if (
        not allowed
        or path.suffix.lower() not in {".yaml", ".yml"}
        or path.name.lower() in _PROTECTED_YAML_FILES
        or ".storage" in path.parts
    ):
        msg = f"ADS Multi settings path is not permitted: '{path}'"
        raise HomeAssistantError(msg)
    return path


def _secrets_file_path(hass: HomeAssistant) -> Path:
    """Palauta Home Assistantin secrets.yaml polku."""
    return Path(hass.config.path("secrets.yaml"))


def _safe_read_yaml(path: Path) -> dict[str, Any]:
    """Lue YAML-tiedosto sanakirjaksi."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            content = yaml.safe_load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, yaml.YAMLError) as err:
        msg = f"Could not read ADS Multi YAML file '{path}'"
        raise HomeAssistantError(msg) from err
    if content is None:
        return {}
    if not isinstance(content, dict):
        msg = f"YAML-tiedoston '{path}' juuressa pitää olla map-rakenne."
        raise HomeAssistantError(msg)
    return content


def _safe_write_yaml(path: Path, payload: dict[str, Any]) -> None:
    """Kirjoita YAML atomisesti."""
    if path.exists():
        existing = _safe_read_yaml(path)
        if not _is_settings_document(existing):
            msg = f"Cannot overwrite '{path}': it is not an ADS Multi settings export"
            raise HomeAssistantError(msg)

    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            yaml.safe_dump(payload, handle, sort_keys=False, allow_unicode=True)
        temp_path.replace(path)
    except (OSError, yaml.YAMLError) as err:
        msg = f"Could not write ADS Multi settings to '{path}'"
        raise HomeAssistantError(msg) from err
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _is_settings_document(document: dict[str, Any]) -> bool:
    entries = document.get(SETTINGS_YAML_ENTRIES_KEY)
    if not isinstance(entries, list):
        return False
    version = document.get(SETTINGS_YAML_VERSION_KEY)
    if version is not None and version != SETTINGS_SCHEMA_VERSION:
        return False
    return (version is not None or bool(entries)) and all(
        isinstance(entry, dict) and CONF_AMS_NET_ID in entry for entry in entries
    )


def _entry_to_export_payload(entry: ConfigEntry) -> dict[str, Any]:
    """Muunna config entry serialisoitavaan muotoon."""
    return {
        CONF_PLC_NAME: entry.data.get(CONF_PLC_NAME, ""),
        CONF_AMS_NET_ID: entry.data.get(CONF_AMS_NET_ID, ""),
        CONF_IP_ADDRESS: entry.data.get(CONF_IP_ADDRESS, ""),
        CONF_IP_PORT: entry.data.get(CONF_IP_PORT, 851),
        CONF_VARIABLES: normalize_variables(
            effective_option(entry, CONF_VARIABLES, [])
        ),
        CONF_DEVICE_PROFILES: ensure_profile_ids(
            effective_option(entry, CONF_DEVICE_PROFILES, [])
        ),
        CONF_ENABLE_ROUTE: bool(
            effective_option(entry, CONF_ENABLE_ROUTE, default=False)
        ),
        CONF_ROUTE_NAME: effective_option(entry, CONF_ROUTE_NAME, ""),
        CONF_ROUTE_HOST: effective_option(entry, CONF_ROUTE_HOST, ""),
        CONF_ROUTE_USERNAME: effective_option(entry, CONF_ROUTE_USERNAME, ""),
        CONF_SENDER_AMS: effective_option(entry, CONF_SENDER_AMS, ""),
    }


def _build_entry_data_from_payload(
    payload: dict[str, Any],
    route_password: str,
) -> dict[str, Any]:
    """Rakenna config entryn data importoitavasta payloadista."""
    return {
        **_build_entry_options_from_payload(payload),
        CONF_PLC_NAME: payload[CONF_PLC_NAME],
        CONF_AMS_NET_ID: payload[CONF_AMS_NET_ID],
        CONF_IP_ADDRESS: payload[CONF_IP_ADDRESS],
        CONF_IP_PORT: payload[CONF_IP_PORT],
        CONF_ROUTE_USERNAME: payload[CONF_ROUTE_USERNAME],
        CONF_ROUTE_PASSWORD: route_password,
    }


def _build_entry_options_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Rakenna config entryn options importoitavasta payloadista."""
    return {
        key: payload[key]
        for key in (
            CONF_VARIABLES,
            CONF_DEVICE_PROFILES,
            CONF_ENABLE_ROUTE,
            CONF_ROUTE_NAME,
            CONF_ROUTE_HOST,
            CONF_SENDER_AMS,
        )
    }


def _validate_variable_limits(variable: dict[str, Any]) -> None:
    var_type = variable["type"]
    if var_type not in NUMERIC_BOUNDS or not variable.get("writable"):
        return
    low, high = NUMERIC_BOUNDS[var_type]
    defaults = (low, high) if var_type in INTEGER_BOUNDS else (-1e6, 1e6)
    minimum = float(variable.get("min", defaults[0]))
    maximum = float(variable.get("max", defaults[1]))
    if not low <= minimum <= maximum <= high:
        msg = f"{variable['name']}: configured limits are outside the {var_type} range"
        raise ValueError(msg)
    for key in ("min", "max", "step"):
        if key in variable:
            variable[key] = float(variable[key])
    if "step" in variable and (not isfinite(variable["step"]) or variable["step"] <= 0):
        msg = f"{variable['name']}: number step must be positive and finite"
        raise ValueError(msg)


def _validate_light_profile(profile: dict[str, Any]) -> dict[str, Any]:
    light = vol.Schema(
        {
            vol.Required(CONF_PROFILE_TYPE): vol.All(
                str, vol.Lower, PROFILE_TYPE_LIGHT
            ),
            vol.Required(PROFILE_KEY_NAME): _NONEMPTY_TEXT,
            vol.Required(LIGHT_KEY_ON_OFF): vol.Schema(
                {
                    vol.Required(PROFILE_KEY_NAME): _NONEMPTY_TEXT,
                    vol.Optional(PROFILE_KEY_TYPE, default="BOOL"): vol.All(
                        str, vol.Upper, "BOOL"
                    ),
                },
                extra=vol.ALLOW_EXTRA,
            ),
            vol.Optional(LIGHT_KEY_BRIGHTNESS): dict,
            vol.Optional(LIGHT_KEY_COLOR_TEMP): dict,
        },
        extra=vol.ALLOW_EXTRA,
    )(profile)

    for key, default_min, default_max in (
        (LIGHT_KEY_BRIGHTNESS, 0, 100),
        (LIGHT_KEY_COLOR_TEMP, 2700, 6500),
    ):
        if key in light:
            point = vol.Schema(
                {
                    vol.Required(PROFILE_KEY_NAME): _NONEMPTY_TEXT,
                    vol.Optional(PROFILE_KEY_TYPE, default="INT"): vol.All(
                        str, vol.Upper, vol.In(NUMERIC_BOUNDS)
                    ),
                    vol.Optional(PROFILE_KEY_MIN, default=default_min): vol.Coerce(
                        float
                    ),
                    vol.Optional(PROFILE_KEY_MAX, default=default_max): vol.Coerce(
                        float
                    ),
                },
                extra=vol.ALLOW_EXTRA,
            )(light[key])
            validate_numeric_range(
                point[PROFILE_KEY_TYPE], point[PROFILE_KEY_MIN], point[PROFILE_KEY_MAX]
            )
            light[key] = point
    return light


def _validate_import_payload(raw_entry: Any) -> dict[str, Any]:
    """Validate all PLC, variable, and profile fields used during setup."""
    payload = _PLC_PAYLOAD_SCHEMA(raw_entry)
    if not is_ams_net_id(payload[CONF_AMS_NET_ID]) or (
        payload[CONF_SENDER_AMS] and not is_ams_net_id(payload[CONF_SENDER_AMS])
    ):
        msg = "The PLC or sender AMS Net ID is invalid"
        raise ValueError(msg)
    variables = payload[CONF_VARIABLES]
    if len({variable["name"] for variable in variables}) != len(variables):
        msg = "PLC variable names must be unique"
        raise ValueError(msg)
    for variable in variables:
        _validate_variable_limits(variable)
    payload[CONF_VARIABLES] = normalize_variables(variables)
    profiles = [
        _validate_light_profile(profile) for profile in payload[CONF_DEVICE_PROFILES]
    ]
    if len({profile[PROFILE_KEY_NAME].lower() for profile in profiles}) != len(
        profiles
    ):
        msg = "Light profile names must be unique"
        raise ValueError(msg)
    payload[CONF_DEVICE_PROFILES] = ensure_profile_ids(profiles)
    return payload


async def async_export_settings_to_yaml(
    hass: HomeAssistant,
    path_override: str | None = None,
) -> Path:
    """Vie integraation asetukset YAML-tiedostoon."""
    async with domain_state(hass)[SETTINGS_LOCK_KEY]:
        return await _async_export_settings(hass, path_override)


async def _async_export_settings(
    hass: HomeAssistant, path_override: str | None = None
) -> Path:
    settings_path = await hass.async_add_executor_job(
        _settings_file_path, hass, path_override
    )
    entries = hass.config_entries.async_entries(DOMAIN)
    document = {
        SETTINGS_YAML_VERSION_KEY: SETTINGS_SCHEMA_VERSION,
        SETTINGS_YAML_EXPORTED_AT_KEY: datetime.now(UTC).isoformat(),
        SETTINGS_YAML_ENTRIES_KEY: [
            _entry_to_export_payload(entry) for entry in entries
        ],
    }

    await hass.async_add_executor_job(_safe_write_yaml, settings_path, document)
    return settings_path


async def async_import_settings_from_yaml(
    hass: HomeAssistant,
    path_override: str | None = None,
    *,
    overwrite_existing: bool = True,
) -> tuple[int, int]:
    """Palauta integraation asetukset YAML-tiedostosta."""
    async with domain_state(hass)[SETTINGS_LOCK_KEY]:
        result = await _async_import_settings(
            hass, path_override, overwrite_existing=overwrite_existing
        )
        try:
            await _async_export_settings(hass)
        except HomeAssistantError as err:
            _LOGGER.warning("Asetusten automaattinen YAML-vienti epäonnistui: %s", err)
        return result


async def _async_import_settings(
    hass: HomeAssistant,
    path_override: str | None,
    *,
    overwrite_existing: bool,
) -> tuple[int, int]:
    settings_path = await hass.async_add_executor_job(
        _settings_file_path, hass, path_override
    )
    secrets_path = _secrets_file_path(hass)

    document = await hass.async_add_executor_job(_safe_read_yaml, settings_path)
    if not _is_settings_document(document):
        msg = f"'{settings_path}' is not an ADS Multi settings export"
        raise HomeAssistantError(msg)

    payloads = []
    seen_ams = set()
    for index, raw_entry in enumerate(document[SETTINGS_YAML_ENTRIES_KEY], start=1):
        try:
            payload = _validate_import_payload(raw_entry)
        except (ValueError, TypeError, OverflowError, vol.Invalid) as err:
            msg = f"Invalid PLC entry {index} in '{settings_path}': {err}"
            raise HomeAssistantError(msg) from err
        ams = payload[CONF_AMS_NET_ID]
        if ams in seen_ams:
            msg = f"Duplicate PLC AMS Net ID '{ams}' in '{settings_path}'"
            raise HomeAssistantError(msg)
        seen_ams.add(ams)
        payloads.append(payload)
    secrets_payload = (
        await hass.async_add_executor_job(_safe_read_yaml, secrets_path)
        if any(payload.get(SETTINGS_YAML_PASSWORD_SECRET_KEY) for payload in payloads)
        else {}
    )

    existing_by_ams: dict[str, ConfigEntry] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        ams = str(entry.data.get(CONF_AMS_NET_ID, "")).strip()
        if ams:
            existing_by_ams[ams] = entry

    return await _async_apply_settings(
        hass,
        payloads,
        existing_by_ams,
        secrets_payload,
        overwrite_existing=overwrite_existing,
    )


async def _async_apply_settings(
    hass: HomeAssistant,
    payloads: list[dict[str, Any]],
    existing_by_ams: dict[str, ConfigEntry],
    secrets_payload: dict[str, Any],
    *,
    overwrite_existing: bool,
) -> tuple[int, int]:
    updated = created = 0
    state = domain_state(hass)
    state[AUTO_EXPORT_GUARD_KEY] = True
    try:
        for payload in payloads:
            ams = payload[CONF_AMS_NET_ID]

            existing_entry = existing_by_ams.get(ams)
            if existing_entry and not overwrite_existing:
                continue

            route_password = ""
            secret_key = payload.get(SETTINGS_YAML_PASSWORD_SECRET_KEY, "")
            if secret_key:
                route_password = str(secrets_payload.get(secret_key, "") or "")
                if not route_password:
                    _LOGGER.warning(
                        "Secret-avain '%s' puuttuu tiedostosta secrets.yaml (PLC %s).",
                        secret_key,
                        ams,
                    )
            if not route_password and existing_entry:
                route_password = str(
                    effective_option(existing_entry, CONF_ROUTE_PASSWORD, "") or ""
                )

            if existing_entry:
                payload.setdefault(
                    CONF_ROUTE_HOST,
                    effective_option(existing_entry, CONF_ROUTE_HOST, ""),
                )
                new_data = _build_entry_data_from_payload(payload, route_password)
                new_options = _build_entry_options_from_payload(payload)
                # The update listener inherits this context and skips its own reload.
                token = RELOADING_FROM_SETTINGS.set(existing_entry.entry_id)
                try:
                    hass.config_entries.async_update_entry(
                        existing_entry,
                        title=payload[CONF_PLC_NAME],
                        data=new_data,
                        options=new_options,
                    )
                finally:
                    RELOADING_FROM_SETTINGS.reset(token)
                await hass.config_entries.async_reload(existing_entry.entry_id)
                updated += 1
                continue

            flow_result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "import"},
                data={**payload, CONF_ROUTE_PASSWORD: route_password},
            )
            if flow_result.get("type") == "create_entry":
                created += 1
            elif flow_result.get("type") == "abort":
                _LOGGER.warning(
                    "Asetusten import keskeytyi PLC:lle %s (syy: %s)",
                    ams,
                    flow_result.get("reason"),
                )
            else:
                _LOGGER.warning(
                    "Asetusten import PLC:lle %s palautti odottamattoman tuloksen: %s",
                    ams,
                    flow_result.get("type"),
                )
    finally:
        state[AUTO_EXPORT_GUARD_KEY] = False

    return updated, created


async def async_register_settings_services(hass: HomeAssistant) -> None:
    """Rekisteröi integraation asetusten service actionit."""
    state = domain_state(hass)
    if state.get(SERVICES_REGISTERED_KEY):
        return

    export_schema = vol.Schema({vol.Optional(SERVICE_FIELD_FILE_PATH): str})
    import_schema = vol.Schema(
        {
            vol.Optional(SERVICE_FIELD_FILE_PATH): str,
            vol.Optional(SERVICE_FIELD_OVERWRITE_EXISTING, default=True): bool,
        }
    )

    async def _handle_export(call: ServiceCall) -> None:
        settings_path = await async_export_settings_to_yaml(
            hass,
            call.data.get(SERVICE_FIELD_FILE_PATH),
        )
        _LOGGER.info("ADS Multi asetukset viety tiedostoon: %s", settings_path)

    async def _handle_import(call: ServiceCall) -> None:
        updated, created = await async_import_settings_from_yaml(
            hass,
            call.data.get(SERVICE_FIELD_FILE_PATH),
            overwrite_existing=bool(
                call.data.get(SERVICE_FIELD_OVERWRITE_EXISTING, True)
            ),
        )
        _LOGGER.info(
            "ADS Multi asetukset palautettu YAML:stä (päivitetty=%s, luotu=%s)",
            updated,
            created,
        )

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_EXPORT_SETTINGS,
        _handle_export,
        schema=export_schema,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_IMPORT_SETTINGS,
        _handle_import,
        schema=import_schema,
    )
    state[SERVICES_REGISTERED_KEY] = True
