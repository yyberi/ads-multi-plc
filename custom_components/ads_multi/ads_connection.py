"""ADS-yhteyden ja route-lisäyksen apufunktiot."""

from __future__ import annotations

import logging
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from math import ceil, floor
from typing import Any

import pyads
from homeassistant.exceptions import ServiceValidationError

from .const import (
    CONF_ENABLE_ROUTE,
    CONF_ROUTE_HOST,
    CONF_ROUTE_NAME,
    CONF_ROUTE_PASSWORD,
    CONF_ROUTE_USERNAME,
    CONF_SENDER_AMS,
)
from .helpers import resolve_local_ip

_LOGGER = logging.getLogger(__name__)

INTEGER_BOUNDS = {
    "BYTE": (0, 255),
    "WORD": (0, 65535),
    "DWORD": (0, 4294967295),
    "INT": (-32768, 32767),
    "DINT": (-2147483648, 2147483647),
}
_REAL_MAX = float.fromhex("0x1.fffffep+127")
NUMERIC_BOUNDS = {
    **INTEGER_BOUNDS,
    "REAL": (-_REAL_MAX, _REAL_MAX),
    "LREAL": (-sys.float_info.max, sys.float_info.max),
}
ADS_TYPES = {
    "BOOL": pyads.PLCTYPE_BOOL,
    "BYTE": pyads.PLCTYPE_BYTE,
    "WORD": pyads.PLCTYPE_WORD,
    "DWORD": pyads.PLCTYPE_DWORD,
    "INT": pyads.PLCTYPE_INT,
    "DINT": pyads.PLCTYPE_DINT,
    "REAL": pyads.PLCTYPE_REAL,
    "LREAL": pyads.PLCTYPE_LREAL,
    "TIME": pyads.PLCTYPE_TIME,
    "STRING": pyads.PLCTYPE_STRING,
}


def integer_limits(minimum: float, maximum: float) -> tuple[int, int]:
    """Return the inclusive integer endpoints inside a configured PLC range."""
    low, high = ceil(minimum), floor(maximum)
    if low > high:
        msg = "The configured range must contain at least one integer."
        raise ValueError(msg)
    return low, high


def validate_numeric_range(var_type: str, minimum: float, maximum: float) -> None:
    """Validate configured limits against the PLC data type."""
    low, high = NUMERIC_BOUNDS[var_type]
    if not low <= minimum < maximum <= high:
        msg = f"{var_type}: range must be within {low} to {high}, with min < max"
        raise ValueError(msg)
    if var_type in INTEGER_BOUNDS:
        integer_limits(minimum, maximum)


def validate_ads_write(var_type: str, value: Any) -> Any:
    """Reject values that pyads would truncate, wrap, or overflow."""
    if var_type not in ADS_TYPES:
        msg = f"Unsupported ADS write type {var_type!r}"
        raise ServiceValidationError(msg)
    if var_type not in NUMERIC_BOUNDS:
        return value

    low, high = NUMERIC_BOUNDS[var_type]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not low <= value <= high
        or (var_type in INTEGER_BOUNDS and value != int(value))
    ):
        msg = f"{value!r} is outside the supported range or precision for {var_type}"
        raise ServiceValidationError(msg)
    if var_type in INTEGER_BOUNDS:
        return int(value)
    return float(value)


def get_pyads_version() -> str:
    """Palauta asennetun pyads-kirjaston versio."""
    module_version = getattr(pyads, "__version__", None)
    if module_version:
        return str(module_version)
    try:
        return package_version("pyads")
    except PackageNotFoundError:
        return "unknown"


def ads_type(type_str: str) -> type:
    """Muunna tyyppimerkkijono pyads-vakioksi."""
    return ADS_TYPES.get(type_str.upper(), pyads.PLCTYPE_REAL)


def add_ads_route(
    ams_net_id: str,
    ip_address: str,
    route_config: dict[str, Any],
) -> None:
    """Lisää ADS-route PLC:lle synkronisesti."""
    sender_ams = route_config[CONF_SENDER_AMS]
    route_name = route_config.get(CONF_ROUTE_NAME) or f"HA-{ams_net_id}"
    username = route_config.get(CONF_ROUTE_USERNAME) or ""
    password = route_config.get(CONF_ROUTE_PASSWORD) or ""
    route_host = route_config.get(CONF_ROUTE_HOST) or resolve_local_ip(
        ip_address, fallback_to_target=False
    )

    _LOGGER.debug(
        "Route parametrit: sender_ams=%s, target_ams=%s, route_name=%s, username=%s",
        sender_ams,
        ams_net_id,
        route_name,
        username,
    )
    pyads.open_port()
    try:
        pyads.set_local_address(sender_ams)
        _LOGGER.info(
            "Lisätään route: sender=%s, target=%s, ip=%s",
            sender_ams,
            ams_net_id,
            ip_address,
        )
        pyads.add_route_to_plc(
            sender_ams,
            route_host,
            ip_address,
            username,
            password,
            route_name=route_name,
        )
        _LOGGER.info(
            "Reitti '%s' lisätty onnistuneesti: %s -> %s",
            route_name,
            sender_ams,
            ams_net_id,
        )
    finally:
        pyads.close_port()


def create_plc_connection(
    ams_net_id: str,
    ip_address: str,
    ip_port: int,
    route_config: dict[str, Any] | None = None,
) -> pyads.Connection:
    """Luo ja avaa ADS-yhteys, optionaalisesti lisäämällä reitin."""
    _LOGGER.debug(
        "create_plc_connection aloitettu: ams_net_id=%s, ip=%s:%s",
        ams_net_id,
        ip_address,
        ip_port,
    )

    if route_config and route_config.get(CONF_ENABLE_ROUTE):
        _LOGGER.info("Route-lisääminen aktivoitu")
        try:
            add_ads_route(ams_net_id, ip_address, route_config)
        except pyads.ADSError as err:
            _LOGGER.warning(
                "Route-lisääminen epäonnistui (%s): %s. "
                "Yritetään muodostaa yhteys silti.",
                ams_net_id,
                err,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception(
                "Route-lisääminen epäonnistui odottamattomalla virheellä (%s)",
                ams_net_id,
            )
    else:
        _LOGGER.debug(
            "Route-lisääminen ei aktivoitu (enable_route=%s)",
            route_config.get(CONF_ENABLE_ROUTE) if route_config else None,
        )

    _LOGGER.debug("Avataan PLC-yhteys: %s (%s:%s)", ams_net_id, ip_address, ip_port)
    plc = pyads.Connection(ams_net_id, ip_port, ip_address)
    plc.open()
    _LOGGER.info("PLC-yhteys avattu onnistuneesti: %s", ams_net_id)
    return plc


# Connection probe, not a pytest test.
def test_connection(
    ams_net_id: str,
    ip_address: str,
    ip_port: int,
    route_config: dict[str, Any] | None = None,  # noqa: PT028 - Runtime connection probe.
) -> bool:
    """Testaa ADS-yhteys synkronisesti ja lisää reitin tarvittaessa."""
    _LOGGER.debug(
        "test_connection aloitettu: ams_net_id=%s, ip=%s:%s",
        ams_net_id,
        ip_address,
        ip_port,
    )

    if route_config and route_config.get(CONF_ENABLE_ROUTE):
        _LOGGER.info("Route-lisääminen aktivoitu testissä")
        try:
            add_ads_route(ams_net_id, ip_address, route_config)
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.exception(
                "Route-lisääminen epäonnistui testissä",
            )
            return False

    plc: pyads.Connection | None = None
    try:
        _LOGGER.debug("Avataan yhteys testille: %s", ams_net_id)
        plc = pyads.Connection(ams_net_id, ip_port, ip_address)
        plc.open()
        plc.read_state()
        _LOGGER.info("Yhteyden testaus onnistui: %s", ams_net_id)
    except Exception:  # pylint: disable=broad-exception-caught
        _LOGGER.exception(
            "ADS-yhteystesti epäonnistui (%s / %s)",
            ams_net_id,
            ip_address,
        )
        return False
    else:
        return True
    finally:
        if plc is not None:
            try:
                plc.close()
            except Exception:
                # Cleanup must not hide the probe result.
                _LOGGER.debug("Testiyhteyden sulkeminen epäonnistui", exc_info=True)
