"""Shared PLC route settings for the options flow and the configuration panel."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import (
    CLEAR_ROUTE_PASSWORD,
    CONF_ENABLE_ROUTE,
    CONF_ROUTE_HOST,
    CONF_ROUTE_NAME,
    CONF_ROUTE_PASSWORD,
    CONF_ROUTE_USERNAME,
)
from .helpers import effective_option

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def route_settings(entry: ConfigEntry) -> dict[str, Any]:
    """Return editable route values without including the stored password."""
    return {
        CONF_ENABLE_ROUTE: effective_option(entry, CONF_ENABLE_ROUTE, default=False),
        CONF_ROUTE_NAME: effective_option(entry, CONF_ROUTE_NAME, ""),
        CONF_ROUTE_HOST: effective_option(entry, CONF_ROUTE_HOST, ""),
        CONF_ROUTE_USERNAME: effective_option(entry, CONF_ROUTE_USERNAME, ""),
    }


def update_route_settings(
    hass: HomeAssistant, entry: ConfigEntry, user_input: dict[str, Any]
) -> dict[str, str]:
    """Validate route changes and use the integration's existing credential storage."""
    settings = route_settings(entry)
    for key in settings:
        if key in user_input:
            settings[key] = user_input[key]
    settings[CONF_ROUTE_HOST] = settings[CONF_ROUTE_HOST].strip()
    username = settings.pop(CONF_ROUTE_USERNAME).strip()
    new_password = user_input.get(CONF_ROUTE_PASSWORD, "")
    clear_password = user_input.get(CLEAR_ROUTE_PASSWORD, False)
    if new_password and clear_password:
        return {CLEAR_ROUTE_PASSWORD: "replace_or_clear_password"}

    password = (
        ""
        if clear_password
        else (new_password or effective_option(entry, CONF_ROUTE_PASSWORD, ""))
    )
    if password and not username:
        return {CONF_ROUTE_USERNAME: "password_without_username"}

    options = dict(entry.options)
    options.pop(CONF_ROUTE_USERNAME, None)
    options.pop(CONF_ROUTE_PASSWORD, None)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_ROUTE_USERNAME: username,
            CONF_ROUTE_PASSWORD: password,
        },
        options={**options, **settings},
    )
    return {}
