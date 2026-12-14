"""Home Assistant panel and administrator API for browsing PLC symbols."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .climate_profiles import (
    CLIMATE_KEYS,
    validate_climate_profile,
    validate_climate_template,
)
from .const import (
    CLEAR_ROUTE_PASSWORD,
    CONF_AMS_NET_ID,
    CONF_ASYNC_READ,
    CONF_CLIMATE_TEMPLATES,
    CONF_DEVICE_PROFILES,
    CONF_ENABLE_ROUTE,
    CONF_IP_ADDRESS,
    CONF_IP_PORT,
    CONF_LIGHT_TEMPLATES,
    CONF_PLC_NAME,
    CONF_PROFILE_TYPE,
    CONF_ROUTE_HOST,
    CONF_ROUTE_NAME,
    CONF_ROUTE_PASSWORD,
    CONF_ROUTE_USERNAME,
    CONF_VARIABLES,
    DEFAULT_PORT,
    DOMAIN,
    LIGHT_ENTITIES,
    LIGHT_POINT_KEYS,
    PROFILE_KEY_ID,
    PROFILE_KEY_NAME,
    PROFILE_TYPE_CLIMATE,
    PROFILE_TYPE_LIGHT,
)
from .entity_profiles import (
    apply_profiles,
    ensure_profile_ids,
    get_profiles_by_type,
    resolve_mapping,
    validate_controller_symbols,
    validate_symbol_types,
)
from .helpers import effective_option, normalize_variables
from .homekit_export import ExportError, get_homekit_export
from .light_profiles import (
    LIGHT_MAPPING,
    MAX_LIGHTS_PER_SAVE,
    validate_light_profile,
    validate_light_template,
)
from .managed_entities import (
    configured_entities,
    managed_rows,
    registered_ids,
)
from .route_settings import route_settings, update_route_settings
from .settings import async_export_settings_to_yaml, validate_variables
from .symbols import MAX_PREVIEW_SYMBOLS
from .variable_metadata import VARIABLE_DEVICE_CLASSES

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .coordinator import AdsPlcCoordinator
    from .symbols import SymbolCatalog

_PANEL_PATH = "ads-multi-symbol-browser"
_STATIC_PATH = "/ads_multi/frontend"
_PREFIX = f"{DOMAIN}/symbol_browser"
_ENTRY = {vol.Required("entry_id"): str}
_LOGGER = logging.getLogger(__name__)


def _frontend_version(assets: Path) -> str:
    """Fingerprint the frontend modules and stylesheet as a single version."""
    digest = hashlib.sha256()
    for path in sorted(assets.iterdir()):
        if path.suffix in {".js", ".css"}:
            digest.update(path.name.encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


async def async_register_symbol_panel(hass: HomeAssistant) -> None:
    """Expose the panel and its local static assets once per integration setup."""
    assets = Path(__file__).parent / "frontend"
    version = await hass.async_add_executor_job(_frontend_version, assets)
    component = f"{_PANEL_PATH}-{version}"
    static_path = f"{_STATIC_PATH}/{component}"
    await hass.http.async_register_static_paths(
        [StaticPathConfig(static_path, str(assets), cache_headers=False)]
    )
    frontend.add_extra_js_url(hass, f"{static_path}/ads-room-climate-card.js")
    await panel_custom.async_register_panel(
        hass,
        webcomponent_name=component,
        frontend_url_path=_PANEL_PATH,
        module_url=f"{static_path}/plc-symbol-browser.js",
        config={"variable_device_classes": VARIABLE_DEVICE_CLASSES},
        require_admin=True,
        config_panel_domain=DOMAIN,
    )
    for command in (
        _list_plcs,
        _homekit,
        _save_homekit,
        _add_plc,
        _remove_plc,
        _configuration,
        _symbols,
        _preview,
        _save_lights,
        _save_climates,
        _save_template,
        _save_variable,
        _remove_items,
        _get_route_settings,
        _save_route_settings,
    ):
        websocket_api.async_register_command(hass, command)


def _entry(hass: HomeAssistant, entry_id: str) -> ConfigEntry:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        msg = "PLC configuration was not found."
        raise HomeAssistantError(msg)
    return entry


def _coordinator(hass: HomeAssistant, entry_id: str) -> AdsPlcCoordinator:
    _entry(hass, entry_id)
    runtime = hass.data.get(DOMAIN, {}).get(entry_id)
    if runtime is None:
        msg = "The PLC connection is unavailable."
        raise HomeAssistantError(msg)
    return runtime["coordinator"]


def _cached_catalog(hass: HomeAssistant, entry: ConfigEntry) -> SymbolCatalog | None:
    """Validate discovered symbols while allowing manual setup offline."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    return runtime["coordinator"].cached_symbol_catalog if runtime else None


def _get_configuration(entry: ConfigEntry) -> dict[str, Any]:
    profiles = ensure_profile_ids(
        effective_option(entry, CONF_DEVICE_PROFILES, []) or []
    )
    templates = effective_option(entry, CONF_LIGHT_TEMPLATES, []) or []
    lights = get_profiles_by_type(profiles, PROFILE_TYPE_LIGHT)
    climates = get_profiles_by_type(profiles, PROFILE_TYPE_CLIMATE)
    climate_templates = effective_option(entry, CONF_CLIMATE_TEMPLATES, []) or []
    variables = normalize_variables(effective_option(entry, CONF_VARIABLES, []) or [])
    revision = hashlib.sha256(
        json.dumps(
            [lights, variables, templates, climates, climate_templates], sort_keys=True
        ).encode()
    ).hexdigest()
    return {
        "lights": lights,
        "climates": climates,
        "climate_templates": climate_templates,
        "variables": variables,
        "templates": templates,
        "revision": revision,
    }


def _configuration_payload(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    configuration = _get_configuration(entry)
    registry = er.async_get(hass)
    entities = managed_rows(configuration)
    for row in entities:
        members = row.pop("members", None)
        if members is None:
            members = [(row["id"], platform) for platform in row["platforms"]]
        row["entity_ids"] = [
            entity_id
            for key, platform in members
            for entity_id in registered_ids(registry, entry.entry_id, key, (platform,))
        ]
        row["available"] = any(
            (state := hass.states.get(entity_id)) is not None
            and state.state not in {"unavailable", "unknown"}
            for entity_id in row["entity_ids"]
        )
    return {**configuration, "entities": entities}


def _plc_summary(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator: AdsPlcCoordinator | None = data.get("coordinator")
    loaded = entry.state is ConfigEntryState.LOADED
    return {
        "id": entry.entry_id,
        "name": entry.data.get(CONF_PLC_NAME, entry.title),
        "loaded": loaded,
        "online": bool(loaded and coordinator and coordinator.last_update_success),
        "ams_net_id": entry.data.get(CONF_AMS_NET_ID),
        "ip_address": entry.data.get(CONF_IP_ADDRESS),
        "ads_port": entry.data.get(CONF_IP_PORT, DEFAULT_PORT),
        "current_ip_address": data.get("current_ip_address"),
        "pyads_version": data.get("pyads_version"),
        "symbol_count": coordinator.cached_symbol_count if coordinator else None,
        "entity_count": sum(
            len(row["platforms"]) for row in managed_rows(_get_configuration(entry))
        ),
        "configured_subscriptions": coordinator.configured_async_variable_count
        if coordinator
        else None,
        "active_subscriptions": coordinator.active_async_subscription_count
        if coordinator
        else None,
        "failed_subscriptions": coordinator.failed_async_subscription_count
        if coordinator
        else None,
    }


def _check_revision(configuration: dict[str, Any], msg: dict[str, Any]) -> None:
    if configuration["revision"] != msg["revision"]:
        error = "The PLC configuration changed. Reload the panel and try again."
        raise HomeAssistantError(error)


@websocket_api.websocket_command({vol.Required("type"): f"{_PREFIX}/plcs"})
@websocket_api.require_admin
@websocket_api.async_response
async def _list_plcs(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entries = hass.config_entries.async_entries(DOMAIN)
    connection.send_result(
        msg["id"],
        [
            _plc_summary(hass, entry)
            for entry in sorted(entries, key=lambda entry: entry.title.casefold())
        ],
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{_PREFIX}/add_plc", vol.Required("plc"): dict}
)
@websocket_api.require_admin
@websocket_api.async_response
async def _add_plc(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Run the native validation, connection test and entry setup for the panel."""
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    if result["type"] == FlowResultType.FORM:
        flow_id = result["flow_id"]
        try:
            result = await flows.async_configure(flow_id, msg["plc"])
        except InvalidData:
            connection.send_result(
                msg["id"], {"errors": {"base": "invalid_connection_fields"}}
            )
            return
        finally:
            # A failed submission returns a form, but the panel manages its own draft.
            with suppress(UnknownFlow):
                flows.async_abort(flow_id)

    if result["type"] == FlowResultType.CREATE_ENTRY:
        connection.send_result(msg["id"], {"entry_id": result["result"].entry_id})
    else:
        errors = result.get("errors") or {"base": result.get("reason", "failed")}
        connection.send_result(msg["id"], {"errors": errors})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{_PREFIX}/remove_plc", **_ENTRY}
)
@websocket_api.require_admin
@websocket_api.async_response
async def _remove_plc(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Remove the PLC, then save an updated automatic YAML snapshot."""
    entry = _entry(hass, msg["entry_id"])
    result = await hass.config_entries.async_remove(entry.entry_id)
    backup_updated = True
    try:
        await async_export_settings_to_yaml(hass)
    except HomeAssistantError as err:
        backup_updated = False
        _LOGGER.warning("Automatic YAML export after PLC removal failed: %s", err)
    connection.send_result(msg["id"], {**result, "backup_updated": backup_updated})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{_PREFIX}/configuration", **_ENTRY}
)
@websocket_api.require_admin
@websocket_api.async_response
async def _configuration(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    connection.send_result(
        msg["id"], _configuration_payload(hass, _entry(hass, msg["entry_id"]))
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{_PREFIX}/route_settings", **_ENTRY}
)
@websocket_api.require_admin
@websocket_api.async_response
async def _get_route_settings(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entry = _entry(hass, msg["entry_id"])
    connection.send_result(msg["id"], route_settings(entry))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/save_route_settings",
        **_ENTRY,
        vol.Optional(CONF_ENABLE_ROUTE): bool,
        vol.Optional(CONF_ROUTE_HOST): str,
        vol.Optional(CONF_ROUTE_NAME): str,
        vol.Optional(CONF_ROUTE_USERNAME): str,
        vol.Optional(CONF_ROUTE_PASSWORD): str,
        vol.Optional(CLEAR_ROUTE_PASSWORD): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _save_route_settings(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entry = _entry(hass, msg["entry_id"])
    errors = update_route_settings(hass, entry, msg)
    connection.send_result(msg["id"], {"errors": errors})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/symbols",
        **_ENTRY,
        vol.Optional("refresh", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _symbols(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    coordinator = _coordinator(hass, msg["entry_id"])
    catalog = await coordinator.async_get_symbol_catalog(refresh=msg["refresh"])
    connection.send_result(
        msg["id"],
        {
            "symbols": [
                {
                    "name": symbol.name,
                    "type": symbol.type,
                    "supported_type": symbol.supported_type,
                }
                for symbol in catalog.symbols.values()
            ],
            "limited": catalog.limited,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/preview",
        **_ENTRY,
        vol.Required("names"): vol.All(
            [str], vol.Length(min=1, max=MAX_PREVIEW_SYMBOLS)
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _preview(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    coordinator = _coordinator(hass, msg["entry_id"])
    connection.send_result(
        msg["id"], await coordinator.async_preview_symbols(msg["names"])
    )


_PROFILE_DRAFT = vol.Schema(
    {
        vol.Optional("id"): str,
        vol.Required("name"): str,
        vol.Optional("base"): str,
        vol.Optional(LIGHT_MAPPING): dict,
    }
)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/save_lights",
        **_ENTRY,
        vol.Required("revision"): str,
        vol.Optional("template"): str,
        vol.Required("lights"): vol.All(
            [_PROFILE_DRAFT], vol.Length(min=1, max=MAX_LIGHTS_PER_SAVE)
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _save_lights(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    _save_profiles(hass, connection, msg, PROFILE_TYPE_LIGHT)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/save_climates",
        **_ENTRY,
        vol.Required("revision"): str,
        vol.Optional("template"): str,
        vol.Required("climates"): vol.All(
            [_PROFILE_DRAFT], vol.Length(min=1, max=MAX_LIGHTS_PER_SAVE)
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _save_climates(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    _save_profiles(hass, connection, msg, PROFILE_TYPE_CLIMATE)


def _save_profiles(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    kind: str,
) -> None:
    climate = kind == PROFILE_TYPE_CLIMATE
    entry = _entry(hass, msg["entry_id"])
    configuration = _get_configuration(entry)
    _check_revision(configuration, msg)
    templates = {
        item[PROFILE_KEY_NAME]: item[LIGHT_MAPPING]
        for item in configuration["climate_templates" if climate else "templates"]
    }
    try:
        updates = []
        for draft in msg["climates" if climate else "lights"]:
            fields = {}
            if "base" in draft:
                fields = resolve_mapping(templates[msg["template"]], draft["base"])
            if LIGHT_MAPPING in draft:
                supplied = draft[LIGHT_MAPPING]
                if climate:
                    supplied = vol.Schema(
                        {key: vol.Any(dict, str, None) for key in CLIMATE_KEYS}
                    )(supplied)
                else:
                    supplied = vol.Schema(
                        {
                            **{key: vol.Any(dict, None) for key in LIGHT_POINT_KEYS},
                            LIGHT_ENTITIES: vol.Any(list, None),
                        }
                    )(supplied)
                fields = {**fields, **supplied}
                fields = {
                    key: value for key, value in fields.items() if value is not None
                }
            update = {PROFILE_KEY_NAME: draft["name"], **fields}
            if "id" in draft:
                update["id"] = draft["id"]
            updates.append(update)
        current = ensure_profile_ids(
            effective_option(entry, CONF_DEVICE_PROFILES, []) or []
        )
        profiles, saved = apply_profiles(
            kind,
            validate_climate_profile if climate else validate_light_profile,
            current,
            updates,
            configuration["variables"],
        )
        validate_symbol_types(saved, catalog=_cached_catalog(hass, entry))
    except KeyError:
        connection.send_error(msg["id"], "invalid_mapping", "Select a saved template.")
        return
    except (ValueError, TypeError, OverflowError, vol.Invalid) as err:
        connection.send_error(msg["id"], "invalid_mapping", str(err))
        return
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_DEVICE_PROFILES: profiles}
    )
    connection.send_result(
        msg["id"], {**_configuration_payload(hass, entry), "saved": len(saved)}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/save_template",
        **_ENTRY,
        vol.Required("revision"): str,
        vol.Optional("original_name"): str,
        vol.Optional("base"): str,
        vol.Required("template"): dict,
        vol.Optional("profile_type", default=PROFILE_TYPE_LIGHT): vol.In(
            (PROFILE_TYPE_LIGHT, PROFILE_TYPE_CLIMATE)
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _save_template(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entry = _entry(hass, msg["entry_id"])
    configuration = _get_configuration(entry)
    _check_revision(configuration, msg)
    climate = msg["profile_type"] == PROFILE_TYPE_CLIMATE
    key = CONF_CLIMATE_TEMPLATES if climate else CONF_LIGHT_TEMPLATES
    collection = configuration["climate_templates" if climate else "templates"]
    templates = {item[PROFILE_KEY_NAME]: item for item in collection}
    try:
        if (original := msg.get("original_name")) is not None:
            del templates[original]
        validator = validate_climate_template if climate else validate_light_template
        template = validator(msg["template"])
        if base := msg.get("base", "").strip():
            sample = resolve_mapping(template[LIGHT_MAPPING], base)
            validate_symbol_types([sample], catalog=_cached_catalog(hass, entry))
        if template[PROFILE_KEY_NAME].casefold() in {
            name.casefold() for name in templates
        }:
            connection.send_error(
                msg["id"],
                "invalid_mapping",
                "A template with that name already exists.",
            )
            return
        templates[template[PROFILE_KEY_NAME]] = template
        templates = list(templates.values())
    except KeyError:
        connection.send_error(
            msg["id"], "invalid_mapping", "The template was not found."
        )
        return
    except (ValueError, TypeError, OverflowError, vol.Invalid) as err:
        connection.send_error(msg["id"], "invalid_mapping", str(err))
        return
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, key: templates}
    )
    connection.send_result(msg["id"], _configuration_payload(hass, entry))


_VARIABLE_DRAFT = vol.Schema(
    {
        vol.Required("name"): str,
        vol.Required("type"): str,
        vol.Optional("friendly_name"): str,
        vol.Optional("unit"): str,
        vol.Optional("device_class"): str,
        vol.Optional("writable"): bool,
        vol.Optional(CONF_ASYNC_READ): bool,
    }
)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/save_variable",
        **_ENTRY,
        vol.Required("revision"): str,
        vol.Optional("original_name"): str,
        vol.Required("variable"): _VARIABLE_DRAFT,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _save_variable(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entry = _entry(hass, msg["entry_id"])
    configuration = _get_configuration(entry)
    _check_revision(configuration, msg)
    variables = configuration["variables"]
    draft = msg["variable"]
    original = msg.get("original_name")
    previous = next((item for item in variables if item["name"] == original), None)
    if original is not None and (previous is None or original != draft["name"].strip()):
        error = "The original PLC variable could not be edited."
        raise HomeAssistantError(error)
    try:
        [variable] = validate_variables([{**(previous or {}), **draft}])
        validate_symbol_types([], [variable], catalog=_cached_catalog(hass, entry))
        rows = (
            [variable if item is previous else item for item in variables]
            if previous
            else [*variables, variable]
        )
        validate_controller_symbols(
            [*configuration["lights"], *configuration["climates"]], rows
        )
    except (ValueError, TypeError, OverflowError, vol.Invalid) as err:
        connection.send_error(msg["id"], "invalid_variable", str(err))
        return
    if previous is None and any(item["name"] == variable["name"] for item in variables):
        connection.send_error(
            msg["id"], "invalid_variable", "PLC variable names must be unique"
        )
        return
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_VARIABLES: rows}
    )
    connection.send_result(msg["id"], _configuration_payload(hass, entry))


_REMOVAL = vol.Schema(
    {
        vol.Required("kind"): vol.In(
            ("light", "climate", "variable", "template", "climate_template")
        ),
        vol.Required("id"): str,
    }
)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/remove_items",
        **_ENTRY,
        vol.Required("revision"): str,
        vol.Required("items"): vol.All(
            [_REMOVAL], vol.Length(min=1, max=MAX_LIGHTS_PER_SAVE)
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _remove_items(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    entry = _entry(hass, msg["entry_id"])
    configuration = _get_configuration(entry)
    _check_revision(configuration, msg)
    rows = {(row["kind"], row["id"]) for row in managed_rows(configuration)}
    targets = {(item["kind"], item["id"]) for item in msg["items"]}
    templates = configuration["templates"]
    available = {*rows, *(("template", item[PROFILE_KEY_NAME]) for item in templates)}
    available.update(
        ("climate_template", item["name"])
        for item in configuration["climate_templates"]
    )
    if not targets <= available:
        error = "One or more selected items no longer exist."
        raise HomeAssistantError(error)

    options = dict(entry.options)
    if any(kind in ("light", "climate") for kind, _ in targets):
        profiles = ensure_profile_ids(
            effective_option(entry, CONF_DEVICE_PROFILES, []) or []
        )
        options[CONF_DEVICE_PROFILES] = [
            profile
            for profile in profiles
            if (
                str(profile.get(CONF_PROFILE_TYPE, "")).lower(),
                profile.get(PROFILE_KEY_ID),
            )
            not in targets
        ]
    if any(kind == "variable" for kind, _ in targets):
        options[CONF_VARIABLES] = [
            item
            for item in configuration["variables"]
            if ("variable", item["name"]) not in targets
        ]
    if any(kind == "climate_template" for kind, _ in targets):
        options[CONF_CLIMATE_TEMPLATES] = [
            item
            for item in configuration["climate_templates"]
            if ("climate_template", item["name"]) not in targets
        ]
    if any(kind == "template" for kind, _ in targets):
        options[CONF_LIGHT_TEMPLATES] = [
            item
            for item in templates
            if ("template", item[PROFILE_KEY_NAME]) not in targets
        ]
    hass.config_entries.async_update_entry(entry, options=options)
    connection.send_result(msg["id"], _configuration_payload(hass, entry))


def _homekit_plcs(hass: HomeAssistant) -> list[dict[str, Any]]:
    """List configured entities with their actual registry IDs across all PLCs."""
    registry = er.async_get(hass)
    plcs = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        entities = []
        for name, platform, entity in configured_entities(registry, entry):
            entities.append(
                {
                    "name": (entity.name or entity.original_name or name)
                    if entity
                    else name,
                    "platform": platform,
                    "id": entity.entity_id if entity else None,
                    "disabled": not entity or entity.disabled,
                }
            )
        plcs.append(
            {"name": entry.data.get(CONF_PLC_NAME, entry.title), "entities": entities}
        )
    return sorted(plcs, key=lambda plc: plc["name"].casefold())


@websocket_api.websocket_command({vol.Required("type"): f"{_PREFIX}/homekit"})
@websocket_api.require_admin
@websocket_api.async_response
async def _homekit(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Show the global export configuration after any pending registry updates."""
    try:
        settings = await get_homekit_export(hass).async_settings()
    except ExportError as err:
        settings = {"error": str(err)}
    connection.send_result(msg["id"], {**settings, "plcs": _homekit_plcs(hass)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{_PREFIX}/save_homekit",
        vol.Required("enabled"): bool,
        vol.Required("selected"): [str],
        vol.Required("revision"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _save_homekit(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Accept only user-configured ADS entities, never arbitrary glob patterns."""
    plcs = _homekit_plcs(hass)
    allowed = {row["id"] for plc in plcs for row in plc["entities"] if row["id"]}
    if not set(msg["selected"]) <= allowed:
        connection.send_error(msg["id"], "invalid_selection", "hkChanged")
        return
    try:
        settings = await get_homekit_export(hass).async_settings(msg)
    except ExportError as err:
        connection.send_error(msg["id"], "homekit_error", str(err))
        return
    connection.send_result(msg["id"], {**settings, "plcs": _homekit_plcs(hass)})
