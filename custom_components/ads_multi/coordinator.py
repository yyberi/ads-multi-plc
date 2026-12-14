"""DataUpdateCoordinator yhdelle Beckhoff PLC -yhteydelle."""

from __future__ import annotations

import ctypes
import logging
import struct
from asyncio import Lock
from math import isfinite
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, Any

import pyads
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ads_connection import ads_type, validate_ads_write
from .const import CONF_ASYNC_READ
from .entity_profiles import (
    climate_write_blocks,
    collect_profile_points,
    light_extras,
)
from .symbols import MAX_PREVIEW_SYMBOLS, SymbolCatalog, read_symbol_catalog

if TYPE_CHECKING:
    from datetime import timedelta

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_ADS_TIMEOUT = 1861
_SYMBOL_CACHE_SECONDS = 60


class AdsPlcCoordinator(DataUpdateCoordinator):
    """Koordinaattori yhdelle Beckhoff PLC:lle."""

    # Explicit PLC connection and read configuration are kept together.
    def __init__(  # noqa: PLR0913, PLR0917
        self,
        hass: HomeAssistant,
        plc: pyads.Connection,
        plc_name: str,
        ams_net_id: str,
        variables: list[dict[str, Any]],
        device_profiles: list[dict[str, Any]],
        update_interval: timedelta,
    ) -> None:
        """Alusta koordinaattori."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"ADS PLC {plc_name}",
            update_interval=update_interval,
        )
        self.plc = plc
        # All synchronous connection operations run in executor threads.
        # Notification callbacks only schedule updates and must not take this lock.
        self._plc_lock = RLock()
        self._write_lock = Lock()
        self._symbol_lock = Lock()
        self._symbol_cache: tuple[float, SymbolCatalog] | None = None
        self._closed = False
        self._needs_reconnect = False
        self._notifications_initialized = False
        self.plc_name = plc_name
        self.ams_net_id = ams_net_id
        self.variables = variables
        self.device_profiles = device_profiles
        self._write_blocks = climate_write_blocks(device_profiles, variables)
        self.read_points = self._build_read_points(variables, device_profiles)
        self._configured_poll_points, self._configured_async_read_points = (
            self._split_read_points(self.read_points)
        )
        self.poll_read_points = self._configured_poll_points.copy()
        self._read_point_type_by_name = {
            str(point["name"]): str(point["type"]).upper() for point in self.read_points
        }
        self._notification_handles: dict[str, tuple[int, int]] = {}
        self._notification_callbacks: dict[str, Any] = {}
        self._failed_async_subscriptions: set[str] = set()
        self._notification_generation = 0
        self._point_revisions: dict[str, int] = {}

    @property
    def configured_async_variable_count(self) -> int:
        """Palauta kuinka monta muuttujaa on asetettu async-luentaan."""
        return len(self._configured_async_read_points)

    @property
    def active_async_subscription_count(self) -> int:
        """Palauta aktiivisten ADS-notification tilausten määrä."""
        if self._needs_reconnect or self._closed:
            return 0
        return len(self._notification_handles)

    @property
    def failed_async_subscription_count(self) -> int:
        """Palauta epäonnistuneiden async-tilausten määrä."""
        return len(self._failed_async_subscriptions)

    def _setup_notifications(self) -> dict[str, Any]:
        """Luo ADS notificationit synkronisesti executor-säikeessä."""
        with self._plc_lock:
            samples: dict[str, Any] = {}
            self._failed_async_subscriptions.clear()
            self.poll_read_points = self._configured_poll_points.copy()
            if not self._configured_async_read_points:
                return samples

            if not hasattr(self.plc, "add_device_notification") or not hasattr(
                self.plc, "del_device_notification"
            ):
                _LOGGER.warning(
                    "PLC '%s': pyads notification API puuttuu, "
                    "käytetään polling-luentaa.",
                    self.plc_name,
                )
                for point in self._configured_async_read_points:
                    self._register_poll_fallback(point)
                    self._failed_async_subscriptions.add(point["name"])
                return samples

            if not hasattr(pyads, "NotificationAttrib") or not hasattr(
                self.plc, "notification"
            ):
                _LOGGER.warning(
                    "PLC '%s': pyads NotificationAttrib/decorator puuttuu, "
                    "käytetään polling-luentaa.",
                    self.plc_name,
                )
                for point in self._configured_async_read_points:
                    self._register_poll_fallback(point)
                    self._failed_async_subscriptions.add(point["name"])
                return samples

            for point in self._configured_async_read_points:
                var_name = point["name"]
                var_type = point["type"]
                plc_type = ads_type(var_type)
                try:
                    attr = pyads.NotificationAttrib(self._notification_size(plc_type))
                    decorator = self.plc.notification(plc_type)

                    @decorator
                    def _notification_callback(
                        _handle: int,
                        _name: str,
                        _timestamp: Any,
                        value: Any,
                        _var_name: str = var_name,
                        _generation: int = self._notification_generation,
                    ) -> None:
                        self._schedule_notification_update(
                            _var_name, value, _generation
                        )

                    handles = self.plc.add_device_notification(
                        var_name, attr, _notification_callback
                    )
                    if isinstance(handles, tuple):
                        notification_handle = int(handles[0])
                        user_handle = int(handles[1]) if len(handles) > 1 else 0
                    else:
                        notification_handle, user_handle = int(handles), 0

                    self._notification_handles[var_name] = (
                        notification_handle,
                        user_handle,
                    )
                    self._notification_callbacks[var_name] = _notification_callback

                    try:
                        samples[var_name] = self.plc.read_by_name(var_name, plc_type)
                    except Exception as read_err:  # noqa: BLE001 - Notifications may still deliver values.
                        samples[var_name] = None
                        _LOGGER.debug(
                            "PLC '%s': async-muuttujan '%s' "
                            "alkuarvon luku epäonnistui: %s",
                            self.plc_name,
                            var_name,
                            read_err,
                        )
                    _LOGGER.debug(
                        "PLC '%s': async-tilaus luotu muuttujalle '%s' (type=%s).",
                        self.plc_name,
                        var_name,
                        var_type,
                    )
                except Exception as err:  # noqa: BLE001 - Isolate subscription failures per variable.
                    self._failed_async_subscriptions.add(var_name)
                    self._register_poll_fallback(point)
                    _LOGGER.warning(
                        "PLC '%s': async-tilauksen luonti epäonnistui "
                        "muuttujalle '%s': %s. "
                        "Käytetään pollingia tälle muuttujalle.",
                        self.plc_name,
                        var_name,
                        err,
                    )
            return samples

    def _release_notifications(self) -> None:
        """Poista ADS notificationit synkronisesti executor-säikeessä."""
        with self._plc_lock:
            self._notification_generation += 1
            for var_name, handles in list(self._notification_handles.items()):
                try:
                    self.plc.del_device_notification(*handles)
                except Exception as err:  # noqa: BLE001, PERF203 - Isolate subscription failures per variable.
                    _LOGGER.warning(
                        "PLC '%s': async-tilauksen vapautus epäonnistui "
                        "muuttujalle '%s': %s",
                        self.plc_name,
                        var_name,
                        err,
                    )
                finally:
                    self._notification_handles.pop(var_name, None)
                    self._notification_callbacks.pop(var_name, None)

    def _register_poll_fallback(self, point: dict[str, str]) -> None:
        """Lisää muuttuja pollattavaksi, jos async-tilaus epäonnistui."""
        if point not in self.poll_read_points:
            self.poll_read_points.append(point)

    @staticmethod
    def _notification_size(plc_type: Any) -> int:
        """Laske ilmoituksen tavumäärä PLC-tyypille."""
        try:
            return ctypes.sizeof(plc_type)
        except Exception:  # noqa: BLE001 - Preserve fallback for unsupported ctypes types.
            return 4

    def _schedule_notification_update(
        self, var_name: str, value: Any, generation: int
    ) -> None:
        """Aja notification-päivitys säikeiturvallisesti HA event loopissa."""
        self.hass.loop.call_soon_threadsafe(
            self._handle_notification_update,
            var_name,
            value,
            generation,
        )

    @callback
    def _handle_notification_update(
        self, var_name: str, value: Any, generation: int
    ) -> None:
        """Päivitä koordinaattorin data notificationin saapuessa."""
        if (
            generation != self._notification_generation
            or var_name not in self._notification_handles
        ):
            return
        normalized_value = self._normalize_notification_value(var_name, value)
        self._publish_point(var_name, normalized_value)

    @callback
    def _publish_point(self, var_name: str, value: Any) -> None:
        """Publish a PLC update without postponing the next scheduled read."""
        self._point_revisions[var_name] = self._point_revisions.get(var_name, 0) + 1
        self.data = {**(self.data or {}), var_name: value}
        self.async_update_listeners()

    def _normalize_notification_value(self, var_name: str, value: Any) -> Any:
        """Normalisoi notification-arvo määritellyn ADS-tyypin mukaan."""
        var_type = self._read_point_type_by_name.get(var_name, "")
        if var_type == "BOOL":
            return self._normalize_bool_value(value)

        if hasattr(value, "value"):
            return value.value
        return value

    @staticmethod
    def _normalize_bool_value(value: Any) -> bool | None:
        """Normalisoi BOOL-arvo yleisimmistä pyads callback -muodoista."""
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (bytes, bytearray)):
            return bool(value and value[0])
        if isinstance(value, str):
            normalized = value.strip().lower()
            known_values = {
                "true": True,
                "1": True,
                "on": True,
                "false": False,
                "0": False,
                "off": False,
                "": False,
            }
            if normalized in known_values:
                return known_values[normalized]
        if hasattr(value, "value"):
            return AdsPlcCoordinator._normalize_bool_value(value.value)
        return bool(value)

    async def _async_update_data(self) -> dict[str, Any]:
        """Päivitä data pollingilla ja ADS-notificationeilla."""
        revisions = self._point_revisions.copy()
        try:
            samples = await self.hass.async_add_executor_job(self._refresh_plc)
        except pyads.ADSError as err:
            msg = f"PLC '{self.plc_name}' lukuvirhe: {err}"
            raise UpdateFailed(msg) from err

        data = dict(self.data or {})
        data.update(
            (name, value)
            for name, value in samples.items()
            if revisions.get(name) == self._point_revisions.get(name)
        )
        return data

    def _refresh_plc(self) -> dict[str, Any]:
        """Check PLC reachability, recover subscriptions, and read polled symbols."""
        with self._plc_lock:
            if self._closed:
                msg = f"PLC '{self.plc_name}' connection has been closed"
                raise UpdateFailed(msg)

            try:
                if self._needs_reconnect:
                    self._release_notifications()
                    self.plc.close()
                    self.plc.open()
                self._check_plc_state()

                samples = {}
                if not self._notifications_initialized:
                    samples = self._setup_notifications()
                    self._notifications_initialized = True
                polled = self._read_polled_variables()
                if polled and all(value is None for value in polled.values()):
                    self._check_plc_state()
                samples.update(polled)
            except (pyads.ADSError, UpdateFailed):
                self._needs_reconnect = True
                self._symbol_cache = None
                self._notifications_initialized = False
                # Mark the outage before attempting cleanup calls to an offline PLC.
                self._notification_generation += 1
                raise

            self._needs_reconnect = False
            return samples

    def _check_plc_state(self) -> None:
        if self.plc.read_state() is None:
            msg = f"PLC '{self.plc_name}' did not return its ADS state"
            raise UpdateFailed(msg)

    def _read_polled_variables(self) -> dict[str, Any]:
        """Synkroninen polling-luku executor-säikeessä."""
        with self._plc_lock:
            data: dict[str, Any] = {}
            for point in self.poll_read_points:
                var_name: str = point["name"]
                var_type: str = point["type"]
                try:
                    value = self.plc.read_by_name(var_name, ads_type(var_type))
                    data[var_name] = value
                except pyads.ADSError as err:
                    if getattr(err, "err_code", None) == _ADS_TIMEOUT:
                        self._check_plc_state()
                    _LOGGER.warning(
                        "PLC '%s': muuttujaa '%s' ei voitu lukea: %s",
                        self.plc_name,
                        var_name,
                        err,
                    )
                    data[var_name] = None
            return data

    async def async_get_symbol_catalog(self, *, refresh: bool = False) -> SymbolCatalog:
        """Share a recent symbol snapshot across selectors and browser requests."""
        requested = monotonic()
        async with self._symbol_lock:
            return await self.hass.async_add_executor_job(
                self._get_symbol_catalog, requested if refresh else None
            )

    @property
    def cached_symbol_catalog(self) -> SymbolCatalog | None:
        """Return the last discovery result without requiring a PLC connection."""
        cached = self._symbol_cache
        return cached[1] if cached is not None else None

    @property
    def cached_symbol_count(self) -> int | None:
        """Return the size of the most recently discovered symbol catalog."""
        catalog = self.cached_symbol_catalog
        return len(catalog.symbols) if catalog is not None else None

    def _get_symbol_catalog(self, refresh_requested: float | None) -> SymbolCatalog:
        with self._plc_lock:
            self._check_symbol_connection()
            if self._symbol_cache is not None:
                cached_at, catalog = self._symbol_cache
                if monotonic() - cached_at < _SYMBOL_CACHE_SECONDS and (
                    refresh_requested is None or cached_at >= refresh_requested
                ):
                    return catalog
            try:
                catalog = read_symbol_catalog(self.plc)
            except (pyads.ADSError, RuntimeError, struct.error, ValueError) as err:
                _LOGGER.debug(
                    "Symbol query failed for PLC '%s': %s", self.plc_name, err
                )
                msg = f"Unable to read symbols from PLC '{self.plc_name}'."
                raise HomeAssistantError(msg) from err
            self._symbol_cache = monotonic(), catalog
            return catalog

    def _check_symbol_connection(self) -> None:
        if self._closed or self._needs_reconnect:
            msg = f"PLC '{self.plc_name}' is unavailable."
            raise HomeAssistantError(msg)

    async def async_preview_symbols(self, names: list[str]) -> dict[str, Any]:
        """Read a small selection of published scalar values on demand."""
        catalog = await self.async_get_symbol_catalog()
        points = {
            name: symbol.supported_type
            for name in names[:MAX_PREVIEW_SYMBOLS]
            if (symbol := catalog.symbols.get(name)) and symbol.supported_type
        }
        return await self.hass.async_add_executor_job(self._preview_symbols, points)

    def _preview_symbols(self, points: dict[str, str]) -> dict[str, Any]:
        with self._plc_lock:
            self._check_symbol_connection()
            values = {}
            for name, kind in points.items():
                try:
                    value = self.plc.read_by_name(name, ads_type(kind))
                except (pyads.ADSError, RuntimeError, ValueError) as err:  # noqa: PERF203 - Keep independent preview results.
                    values[name] = None
                    if getattr(err, "err_code", None) == _ADS_TIMEOUT:
                        break
                else:
                    values[name] = (
                        None
                        if isinstance(value, float) and not isfinite(value)
                        else value
                    )
            return values

    @staticmethod
    def _build_read_points(
        variables: list[dict[str, Any]],
        device_profiles: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Yhdistä luettavat pointit ja merkkaa luentatapa."""
        points_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        sensors = [entity for _, entity in light_extras(device_profiles, "sensor")]
        for var in [*variables, *sensors]:
            name = str(var.get("name", ""))
            var_type = str(var.get("type", "")).upper()
            if not name or not var_type:
                continue
            key = (name, var_type)
            use_async = bool(var.get(CONF_ASYNC_READ, False))
            if key in points_by_key:
                points_by_key[key][CONF_ASYNC_READ] = (
                    points_by_key[key][CONF_ASYNC_READ] or use_async
                )
            else:
                points_by_key[key] = {
                    "name": name,
                    "type": var_type,
                    CONF_ASYNC_READ: use_async,
                }

        for point in collect_profile_points(device_profiles):
            key = (point["name"], point["type"])
            # Subscribe to profile feedback and room measurements.
            points_by_key[key] = {"name": key[0], "type": key[1], CONF_ASYNC_READ: True}

        return list(points_by_key.values())

    @staticmethod
    def _split_read_points(
        points: list[dict[str, Any]],
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        """Jaa luettavat pointit pollattaviin ja async-tilattaviin."""
        poll_points: list[dict[str, str]] = []
        async_points: list[dict[str, str]] = []
        for point in points:
            normalized = {
                "name": str(point["name"]),
                "type": str(point["type"]).upper(),
            }
            if bool(point.get(CONF_ASYNC_READ, False)):
                async_points.append(normalized)
            else:
                poll_points.append(normalized)
        return poll_points, async_points

    def check_writable(self, name: str, *, climate_role: str | None = None) -> None:
        """Reject conflicting symbols even when the entry predates validation."""
        rule = self._write_blocks.get(name.casefold())
        if rule and not rule.allows(climate_role):
            msg = (
                " ".join(rule.conflicts)
                or f"Cannot write to {name}: reserved for {rule.reason}."
            )
            raise ServiceValidationError(msg)

    async def async_write_variable(
        self,
        var_name: str,
        var_type: str,
        value: Any,
        *,
        climate_role: str | None = None,
    ) -> None:
        """Write and publish a value unless the PLC sent a newer notification."""
        async with self._write_lock:
            revision = self._point_revisions.get(var_name)
            value = await self.hass.async_add_executor_job(
                self.write_variable, var_name, var_type, value, climate_role
            )
            if revision == self._point_revisions.get(var_name):
                self._publish_point(var_name, value)

    def write_variable(
        self, var_name: str, var_type: str, value: Any, climate_role: str | None = None
    ) -> Any:
        """Kirjoita arvo PLC:lle executor-säikeessä."""
        self.check_writable(var_name, climate_role=climate_role)
        var_type = var_type.upper()
        value = validate_ads_write(var_type, value)
        with self._plc_lock:
            if self._closed or self._needs_reconnect:
                msg = f"PLC '{self.plc_name}' is unavailable"
                raise HomeAssistantError(msg)
            self.plc.write_by_name(var_name, value, ads_type(var_type))
        return value

    def close_connection(self) -> None:
        """Release subscriptions and close after pending ADS work finishes."""
        with self._plc_lock:
            self._closed = True
            self._symbol_cache = None
            self._release_notifications()
            self.plc.close()
