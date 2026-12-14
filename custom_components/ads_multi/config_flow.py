"""Config flow - lisää uusi PLC Home Assistantin käyttöliittymästä."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import translation
from homeassistant.helpers.selector import (
    ObjectSelector,
    ObjectSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .ads_connection import (
    ADS_TYPES,
    NUMERIC_BOUNDS,
    test_connection,
    validate_numeric_range,
)
from .climate_profiles import CLIMATE_KEYS, validate_climate_profile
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
    CONF_SENDER_AMS,
    CONF_VARIABLES,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DEFAULT_PORT,
    DEFAULT_SETTINGS_FILE,
    DOMAIN,
    LIGHT_ENTITIES,
    LIGHT_KEY_FEEDBACK,
    LIGHT_KEY_ON_OFF,
    LIGHT_POINT_KEYS,
    PROFILE_KEY_ID,
    PROFILE_KEY_MAX,
    PROFILE_KEY_MIN,
    PROFILE_KEY_NAME,
    PROFILE_KEY_TYPE,
    PROFILE_TYPE_CLIMATE,
    PROFILE_TYPE_LIGHT,
    SERVICE_EXPORT_SETTINGS,
    SERVICE_FIELD_FILE_PATH,
    SERVICE_FIELD_OVERWRITE_EXISTING,
    SERVICE_IMPORT_SETTINGS,
)
from .entity_profiles import (
    ClimateSymbolConflictError,
    ProfileIdConflictError,
    SymbolTypeConflictError,
    apply_profiles,
    available_profile_id,
    ensure_profile_ids,
    get_profiles_by_type,
    profile_name_key,
    validate_controller_symbols,
    validate_symbol_types,
)
from .helpers import (
    effective_option,
    is_ams_net_id,
    normalize_variables,
    resolve_sender_ams,
)
from .light_profiles import (
    LIGHT_RANGES,
    InvalidRGBError,
    validate_light_profile,
)
from .route_settings import route_settings, update_route_settings
from .symbols import SymbolCatalog, index_symbols
from .variable_metadata import VARIABLE_DEVICE_CLASSES

if TYPE_CHECKING:
    from homeassistant.data_entry_flow import FlowResult

    from .symbols import PlcSymbol

ROUTE_PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD)
)

PLC_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PLC_NAME): str,
        vol.Required(CONF_AMS_NET_ID): str,
        vol.Required(CONF_IP_ADDRESS): str,
        vol.Optional(CONF_IP_PORT, default=DEFAULT_PORT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=65535)
        ),
        vol.Optional(CONF_ENABLE_ROUTE, default=False): bool,
        vol.Optional(CONF_ROUTE_USERNAME, default=""): str,
        vol.Optional(CONF_ROUTE_PASSWORD): ROUTE_PASSWORD_SELECTOR,
        vol.Optional(CONF_ROUTE_NAME, default=""): str,
        vol.Optional(CONF_ROUTE_HOST, default=""): str,
    }
)

VARIABLE_TYPES = tuple(ADS_TYPES)
_MAX_SELECTOR_OPTIONS = 3000
VARIABLE_SCHEMA = vol.Schema(
    {
        vol.Required("name"): str,
        vol.Required("type"): vol.In(VARIABLE_TYPES),
        vol.Optional("friendly_name", default=""): str,
        vol.Optional("writable", default=False): bool,
        vol.Optional(CONF_ASYNC_READ, default=False): bool,
    }
)

LIGHT_NUMERIC_TYPES = list(NUMERIC_BOUNDS)


class AdsMultiConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Multi-vaiheinen config flow PLC:n lisäykselle."""

    VERSION = CONFIG_ENTRY_VERSION
    MINOR_VERSION = CONFIG_ENTRY_MINOR_VERSION

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Vaihe 1: PLC:n yhteystiedot."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Validointi: salasana ilman käyttäjänimeä
            password = user_input.get(CONF_ROUTE_PASSWORD, "")
            username = user_input.get(CONF_ROUTE_USERNAME, "").strip()
            if password and not username:
                errors[CONF_ROUTE_USERNAME] = "password_without_username"
            # Validoi AMS Net ID -formaatti
            elif not is_ams_net_id(user_input[CONF_AMS_NET_ID]):
                errors[CONF_AMS_NET_ID] = "invalid_ams_net_id"
            else:
                sender_ams = await self.hass.async_add_executor_job(
                    resolve_sender_ams, user_input[CONF_IP_ADDRESS]
                )
                # Testaa yhteys (route-parametrit välitetään testille)
                can_connect = await self.hass.async_add_executor_job(
                    test_connection,
                    user_input[CONF_AMS_NET_ID],
                    user_input[CONF_IP_ADDRESS],
                    user_input.get(CONF_IP_PORT, DEFAULT_PORT),
                    {
                        CONF_ENABLE_ROUTE: user_input.get(CONF_ENABLE_ROUTE, False),
                        CONF_SENDER_AMS: sender_ams,
                        CONF_ROUTE_NAME: user_input.get(CONF_ROUTE_NAME, ""),
                        CONF_ROUTE_HOST: user_input.get(CONF_ROUTE_HOST, "").strip(),
                        CONF_ROUTE_USERNAME: username,
                        CONF_ROUTE_PASSWORD: password,
                    },
                )
                if not can_connect:
                    errors["base"] = "cannot_connect"
                else:
                    # Tarkista ettei samaa PLC:tä ole jo lisätty
                    await self.async_set_unique_id(user_input[CONF_AMS_NET_ID])
                    self._abort_if_unique_id_configured()

                    # Luo entry heti ilman pakollista muuttujan lisäystä.
                    plc_data = dict(user_input)
                    plc_data[CONF_SENDER_AMS] = sender_ams
                    plc_data[CONF_ROUTE_USERNAME] = username
                    plc_data[CONF_ROUTE_PASSWORD] = password
                    plc_data[CONF_ROUTE_HOST] = user_input.get(
                        CONF_ROUTE_HOST, ""
                    ).strip()
                    return self.async_create_entry(
                        title=plc_data[CONF_PLC_NAME],
                        data={
                            **plc_data,
                            CONF_VARIABLES: [],
                            CONF_DEVICE_PROFILES: [],
                        },
                    )

        return self.async_show_form(
            step_id="user",
            data_schema=PLC_SCHEMA,
            errors=errors,
            description_placeholders={
                "example_ams": "192.168.1.100.1.1",
                "example_ip": "192.168.1.100",
            },
        )

    async def async_step_import(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Luo config entry YAML-importista."""
        if user_input is None:
            return self.async_abort(
                reason="invalid_import", description_placeholders={"detail": ""}
            )

        ams_net_id = str(user_input.get(CONF_AMS_NET_ID, "")).strip()
        plc_name = str(user_input.get(CONF_PLC_NAME, "")).strip()
        ip_address = str(user_input.get(CONF_IP_ADDRESS, "")).strip()
        if not ams_net_id or not plc_name or not ip_address:
            return self.async_abort(
                reason="invalid_import", description_placeholders={"detail": ""}
            )

        variables = normalize_variables(user_input.get(CONF_VARIABLES, []))
        try:
            profiles = ensure_profile_ids(
                user_input.get(CONF_DEVICE_PROFILES, []), strict=True
            )
            validate_controller_symbols(profiles, variables)
        except ValueError as err:
            return self.async_abort(
                reason="invalid_import", description_placeholders={"detail": str(err)}
            )

        await self.async_set_unique_id(ams_net_id)
        self._abort_if_unique_id_configured()

        sender_ams = user_input.get(
            CONF_SENDER_AMS
        ) or await self.hass.async_add_executor_job(resolve_sender_ams, ip_address)
        data = {
            CONF_PLC_NAME: plc_name,
            CONF_AMS_NET_ID: ams_net_id,
            CONF_IP_ADDRESS: ip_address,
            CONF_IP_PORT: int(user_input.get(CONF_IP_PORT, DEFAULT_PORT)),
            CONF_VARIABLES: variables,
            CONF_DEVICE_PROFILES: profiles,
            CONF_CLIMATE_TEMPLATES: user_input.get(CONF_CLIMATE_TEMPLATES, []),
            CONF_LIGHT_TEMPLATES: user_input.get(CONF_LIGHT_TEMPLATES, []),
            CONF_ENABLE_ROUTE: bool(user_input.get(CONF_ENABLE_ROUTE, False)),
            CONF_ROUTE_NAME: str(user_input.get(CONF_ROUTE_NAME, "")),
            CONF_ROUTE_HOST: str(user_input.get(CONF_ROUTE_HOST, "")).strip(),
            CONF_ROUTE_USERNAME: str(user_input.get(CONF_ROUTE_USERNAME, "")).strip(),
            CONF_ROUTE_PASSWORD: str(user_input.get(CONF_ROUTE_PASSWORD, "")),
            CONF_SENDER_AMS: str(sender_ams),
        }
        return self.async_create_entry(
            title=plc_name,
            data=data,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,  # noqa: ARG004 - HA callback signature.
    ) -> AdsMultiOptionsFlow:
        """Palauta options flow muuttujien hallintaan."""
        return AdsMultiOptionsFlow()


class AdsMultiOptionsFlow(config_entries.OptionsFlow):
    """Options flow: hallinnoi muuttujia jälkikäteen."""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA flow callback.
    ) -> FlowResult:
        """Päävalikko: valitse toiminto."""
        # Alustetaan tässä koska __init__ ei ole käytössä uusissa HA-versioissa
        self._variables = normalize_variables(
            effective_option(self.config_entry, CONF_VARIABLES, []) or []
        )
        self._device_profiles = ensure_profile_ids(
            effective_option(self.config_entry, CONF_DEVICE_PROFILES, []) or []
        )
        self._initial_variables = list(self._variables)
        self._initial_profiles = list(self._device_profiles)

        names = ", ".join(v["name"] for v in self._variables) or "-"
        lights = (
            ", ".join(
                p.get(PROFILE_KEY_NAME, "")
                for p in self._device_profiles
                if p.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
            )
            or "-"
        )
        return self.async_show_menu(
            step_id="init",
            menu_options={
                "add_variable": "Lisää muuttuja",
                "remove_variable": "Poista muuttuja",
                "manage_climate": "Huonetermostaatit",
                "add_light": "Lisää valo",
                "edit_light_select": "Muokkaa valoa",
                "remove_light": "Poista valo",
                "manage_route": "Muokkaa route-konfiguraatiota",
                "export_settings": "Vie asetukset YAML-tiedostoon",
                "import_settings": "Palauta asetukset YAML-tiedostosta",
                "finish": "Tallenna ja sulje",
            },
            description_placeholders={"variables": names, "lights": lights},
        )

    async def async_step_finish(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002 - HA flow callback.
    ) -> FlowResult:
        """Tallenna asetukset ja sulje options flow."""
        return await self._save_and_finish()

    async def async_step_manage_route(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Hallinnoi route-konfiguraatiota."""
        entry = self.config_entry
        settings = route_settings(entry)
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = update_route_settings(self.hass, entry, user_input)
            if not errors:
                return self.async_abort(reason="route_settings_saved")
            for key in settings:
                if key in user_input:
                    settings[key] = user_input[key]

        return self.async_show_form(
            step_id="manage_route",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_ENABLE_ROUTE, default=settings[CONF_ENABLE_ROUTE]
                    ): bool,
                    vol.Optional(
                        CONF_ROUTE_NAME, default=settings[CONF_ROUTE_NAME]
                    ): str,
                    vol.Optional(
                        CONF_ROUTE_HOST, default=settings[CONF_ROUTE_HOST]
                    ): str,
                    vol.Optional(
                        CONF_ROUTE_USERNAME, default=settings[CONF_ROUTE_USERNAME]
                    ): str,
                    vol.Optional(CONF_ROUTE_PASSWORD): ROUTE_PASSWORD_SELECTOR,
                    vol.Optional(CLEAR_ROUTE_PASSWORD, default=False): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_export_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Vie integraation asetukset YAML-tiedostoon."""
        errors: dict[str, str] = {}
        if user_input is not None:
            file_path = str(user_input.get(SERVICE_FIELD_FILE_PATH, "")).strip()
            service_data: dict[str, Any] = {}
            if file_path:
                service_data[SERVICE_FIELD_FILE_PATH] = file_path
            try:
                await self.hass.services.async_call(
                    DOMAIN,
                    SERVICE_EXPORT_SETTINGS,
                    service_data,
                    blocking=True,
                )
                return await self.async_step_init()
            except HomeAssistantError:
                errors["base"] = "export_failed"

        return self.async_show_form(
            step_id="export_settings",
            data_schema=vol.Schema(
                {
                    vol.Optional(SERVICE_FIELD_FILE_PATH, default=""): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "default_path": f"/config/{DEFAULT_SETTINGS_FILE}"
            },
        )

    async def async_step_import_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Palauta integraation asetukset YAML-tiedostosta."""
        errors: dict[str, str] = {}
        conflict = ""
        if user_input is not None:
            file_path = str(user_input.get(SERVICE_FIELD_FILE_PATH, "")).strip()
            overwrite_existing = bool(
                user_input.get(SERVICE_FIELD_OVERWRITE_EXISTING, True)
            )
            service_data: dict[str, Any] = {
                SERVICE_FIELD_OVERWRITE_EXISTING: overwrite_existing,
            }
            if file_path:
                service_data[SERVICE_FIELD_FILE_PATH] = file_path
            try:
                await self.hass.services.async_call(
                    DOMAIN,
                    SERVICE_IMPORT_SETTINGS,
                    service_data,
                    blocking=True,
                )
                return await self.async_step_init()
            except HomeAssistantError as err:
                errors["base"] = "import_failed"
                if isinstance(
                    err.__cause__, (ClimateSymbolConflictError, ProfileIdConflictError)
                ):
                    conflict = str(err.__cause__)

        return self.async_show_form(
            step_id="import_settings",
            data_schema=vol.Schema(
                {
                    vol.Optional(SERVICE_FIELD_FILE_PATH, default=""): str,
                    vol.Optional(SERVICE_FIELD_OVERWRITE_EXISTING, default=True): bool,
                }
            ),
            errors=errors,
            description_placeholders={
                "conflict": conflict,
                "default_path": f"/config/{DEFAULT_SETTINGS_FILE}",
            },
        )

    async def async_step_add_variable(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Lisää uusi muuttuja."""
        errors: dict[str, str] = {}
        conflict = ""
        symbols = await self._async_form_symbols()

        if user_input is not None:
            user_input = dict(user_input)
            self._apply_catalog_type(
                user_input,
                index_symbols(symbols),
                ("name", "type"),
                VARIABLE_TYPES,
                errors,
            )
            existing_names = {v["name"] for v in self._variables}
            if user_input["name"] in existing_names:
                errors["name"] = "variable_exists"
            if not errors:
                try:
                    validate_controller_symbols(
                        self._device_profiles, [*self._variables, user_input]
                    )
                except ClimateSymbolConflictError as err:
                    conflict = str(err)
                    errors["name"] = "climate_symbol_conflict"
                except SymbolTypeConflictError:
                    errors["type"] = "symbol_type_conflict"
            if not errors:
                self._draft_variable = user_input
                return await self.async_step_variable_device_class()

        return self.async_show_form(
            step_id="add_variable",
            description_placeholders={"conflict": conflict},
            data_schema=self._variable_form_schema(symbols),
            errors=errors,
        )

    def _variable_class_group(self) -> str:
        var_type = self._draft_variable["type"]
        if var_type == "BOOL":
            return "switch" if self._draft_variable.get("writable") else "binary_sensor"
        if var_type in {"STRING", "TIME"}:
            return var_type.lower()
        return "sensor"

    async def async_step_variable_device_class(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose a device class for the resolved variable type."""
        group = self._variable_class_group()
        classes = VARIABLE_DEVICE_CLASSES.get(group, {})
        if user_input is not None or not classes:
            self._draft_variable["device_class"] = (user_input or {}).get(
                "device_class", ""
            )
            return await self.async_step_variable_unit()

        platform = "sensor" if group == "time" else group
        translations = await translation.async_get_translations(
            self.hass, self.hass.config.language, "entity_component", {platform}
        )
        options = [
            {
                "value": key,
                "label": translations.get(
                    f"component.{platform}.entity_component.{key}.name",
                    key.replace("_", " "),
                ),
            }
            for key in classes
        ]
        options.sort(key=lambda option: option["label"].casefold())
        return self.async_show_form(
            step_id="variable_device_class",
            data_schema=vol.Schema(
                {
                    vol.Optional("device_class"): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.DROPDOWN
                        )
                    )
                }
            ),
        )

    async def async_step_variable_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Choose a native unit for the selected device class."""
        draft = self._draft_variable
        classes = VARIABLE_DEVICE_CLASSES.get(self._variable_class_group(), {})
        units = classes.get(draft["device_class"], [])
        if user_input is not None or len(units) == 1 or draft["type"] == "BOOL":
            draft["unit"] = (user_input or {}).get("unit", units[0] if units else "")
            self._variables.append(draft)
            return await self._save_and_finish(CONF_VARIABLES)

        schema = {vol.Optional("unit"): str}
        if units:
            marker = vol.Optional if "" in units else vol.Required
            schema = {
                marker("unit"): SelectSelector(
                    SelectSelectorConfig(
                        options=[unit for unit in units if unit],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            }
        return self.async_show_form(
            step_id="variable_unit", data_schema=vol.Schema(schema)
        )

    async def async_step_remove_variable(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Poista muuttuja."""
        if user_input is not None:
            name_to_remove = user_input.get("variable_name")
            self._variables = [
                v for v in self._variables if v["name"] != name_to_remove
            ]
            return await self._save_and_finish(CONF_VARIABLES)

        names = [v["name"] for v in self._variables]
        if not names:
            return await self._save_and_finish()

        return self.async_show_form(
            step_id="remove_variable",
            data_schema=vol.Schema({vol.Required("variable_name"): vol.In(names)}),
        )

    async def async_step_manage_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Offer room management when the custom panel is unavailable."""
        rooms = get_profiles_by_type(self._device_profiles, PROFILE_TYPE_CLIMATE)
        if user_input is not None:
            self._room = next(
                (room for room in rooms if room["id"] == user_input["room"]), None
            )
            return await self.async_step_climate()
        choices = {
            "-": "Lisää huonetermostaatti",
            **{r["id"]: r["name"] for r in rooms},
        }
        return self.async_show_form(
            step_id="manage_climate",
            data_schema=vol.Schema({vol.Required("room"): vol.In(choices)}),
        )

    async def async_step_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Use the same validated mapping as the Manager and YAML import."""
        errors = {}
        conflict = ""
        room = self._room or {}
        if user_input is not None:
            if room and user_input.get("remove"):
                self._device_profiles = [
                    p for p in self._device_profiles if p is not room
                ]
                return await self._save_and_finish(CONF_DEVICE_PROFILES)
            try:
                mapping = vol.Schema({key: vol.Any(str, dict) for key in CLIMATE_KEYS})(
                    user_input["mapping"]
                )
                update = {"name": user_input["name"], **mapping}
                if room:
                    update["id"] = room["id"]
                profiles, saved = apply_profiles(
                    PROFILE_TYPE_CLIMATE,
                    validate_climate_profile,
                    self._device_profiles,
                    [update],
                    self._variables,
                )
                symbols = await self._async_form_symbols()
                validate_symbol_types(saved, catalog=SymbolCatalog(symbols))
            except ClimateSymbolConflictError as err:
                conflict = str(err)
                errors["mapping"] = "climate_symbol_conflict"
            except SymbolTypeConflictError:
                errors["mapping"] = "symbol_type_conflict"
            except (ValueError, TypeError, OverflowError, vol.Invalid):
                errors["mapping"] = "invalid_climate"
            else:
                self._device_profiles = profiles
                return await self._save_and_finish(CONF_DEVICE_PROFILES)
        defaults = user_input or {
            "name": room.get("name", ""),
            "mapping": {key: room[key] for key in CLIMATE_KEYS if key in room}
            if room
            else {"wall": {"name": ""}, "target": {"name": ""}},
        }
        fields = {
            vol.Required("name", default=defaults["name"]): str,
            vol.Required("mapping", default=defaults["mapping"]): ObjectSelector(),
        }
        if room:
            fields[vol.Optional("remove", default=False)] = bool
        return self.async_show_form(
            step_id="climate",
            description_placeholders={"conflict": conflict},
            data_schema=vol.Schema(fields),
            errors=errors,
        )

    async def async_step_add_light(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Lisää uusi light-profiili."""
        errors: dict[str, str] = {}
        placeholders = {"conflict": ""}
        symbols = await self._async_form_symbols()

        if user_input is not None:
            user_input = self._light_catalog_values(user_input, symbols, errors)
            profile_errors, profile = self._validate_and_build_light_profile(
                user_input, placeholders=placeholders
            )
            errors.update(profile_errors)
            if not errors and profile is not None:
                self._device_profiles.append(profile)
                return await self._save_and_finish(CONF_DEVICE_PROFILES)

        return self.async_show_form(
            step_id="add_light",
            description_placeholders=placeholders,
            data_schema=self._light_form_schema(symbols),
            errors=errors,
        )

    async def async_step_edit_light_select(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Valitse muokattava light-profiili."""
        light_names = [
            str(p.get(PROFILE_KEY_NAME))
            for p in self._device_profiles
            if p.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
            and p.get(PROFILE_KEY_NAME)
        ]
        if not light_names:
            return await self.async_step_init()

        if user_input is not None:
            self._edit_light_original_name = user_input.get("light_name")
            return await self.async_step_edit_light()

        return self.async_show_form(
            step_id="edit_light_select",
            data_schema=vol.Schema({vol.Required("light_name"): vol.In(light_names)}),
        )

    async def async_step_edit_light(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Muokkaa olemassa olevaa light-profiilia."""
        original_name = getattr(self, "_edit_light_original_name", None)
        if not original_name:
            return await self.async_step_init()

        profile = self._find_light_profile(original_name)
        if profile is None:
            return await self.async_step_init()

        errors: dict[str, str] = {}
        placeholders = {"conflict": ""}
        symbols = await self._async_form_symbols()
        if user_input is not None:
            user_input = self._light_catalog_values(user_input, symbols, errors)
            profile_errors, updated_profile = self._validate_and_build_light_profile(
                user_input,
                current_name=original_name,
                placeholders=placeholders,
            )
            errors.update(profile_errors)
            if not errors and updated_profile is not None:
                for idx, current in enumerate(self._device_profiles):
                    if (
                        current.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
                        and current.get(PROFILE_KEY_NAME) == original_name
                    ):
                        self._device_profiles[idx] = updated_profile
                        break
                return await self._save_and_finish(CONF_DEVICE_PROFILES)

        defaults = self._light_form_defaults(profile)
        return self.async_show_form(
            step_id="edit_light",
            description_placeholders=placeholders,
            data_schema=self._light_form_schema(symbols, defaults),
            errors=errors,
        )

    async def async_step_remove_light(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Poista light-profiili."""
        light_names = [
            str(p.get(PROFILE_KEY_NAME))
            for p in self._device_profiles
            if p.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
            and p.get(PROFILE_KEY_NAME)
        ]
        if not light_names:
            return await self._save_and_finish()

        if user_input is not None:
            profile_name = user_input.get("light_name")
            self._device_profiles = [
                p
                for p in self._device_profiles
                if not (
                    p.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
                    and p.get(PROFILE_KEY_NAME) == profile_name
                )
            ]
            return await self._save_and_finish(CONF_DEVICE_PROFILES)

        return self.async_show_form(
            step_id="remove_light",
            data_schema=vol.Schema({vol.Required("light_name"): vol.In(light_names)}),
        )

    async def _save_and_finish(self, changed: str | None = None) -> FlowResult:
        """Save the affected collection against the original flow state."""
        options = dict(self.config_entry.options)
        if changed == CONF_VARIABLES:
            current = normalize_variables(
                effective_option(self.config_entry, changed, []) or []
            )
            if current != self._initial_variables:
                return self.async_abort(reason="configuration_changed")
            options[changed] = self._variables
        elif changed == CONF_DEVICE_PROFILES:
            current = ensure_profile_ids(
                effective_option(self.config_entry, changed, []) or []
            )
            if current != self._initial_profiles:
                return self.async_abort(reason="configuration_changed")
            options[changed] = self._device_profiles
        if changed in (CONF_DEVICE_PROFILES, CONF_VARIABLES):
            # Recheck if the other collection changed while the form was open.
            combined = {**self.config_entry.data, **options}
            profiles = combined.get(CONF_DEVICE_PROFILES) or []
            variables = combined.get(CONF_VARIABLES) or []
            if profiles != self._device_profiles or variables != self._variables:
                try:
                    validate_controller_symbols(profiles, variables)
                except (SymbolTypeConflictError, ClimateSymbolConflictError):
                    return self.async_abort(reason="configuration_changed")
        return self.async_create_entry(title="", data=options)

    async def _async_form_symbols(self) -> dict[str, PlcSymbol]:
        runtime = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if runtime is not None:
            try:
                return (await runtime["coordinator"].async_get_symbol_catalog()).symbols
            except HomeAssistantError:
                pass
        return {}

    @staticmethod
    def _symbol_field(
        symbols: dict[str, PlcSymbol], types: tuple[str, ...], current: str = ""
    ) -> Any:
        matches = sorted(
            (symbol for symbol in symbols.values() if symbol.supported_type in types),
            key=lambda symbol: symbol.name.casefold(),
        )
        if not matches or len(matches) > _MAX_SELECTOR_OPTIONS:
            return str
        options = [
            {"value": symbol.name, "label": f"{symbol.name} ({symbol.type})"}
            for symbol in matches
        ]
        if current and all(option["value"] != current for option in options):
            options.insert(0, {"value": current, "label": current})
        return SelectSelector(SelectSelectorConfig(options=options, custom_value=True))

    @classmethod
    def _variable_form_schema(cls, symbols: dict[str, PlcSymbol]) -> vol.Schema:
        selector = cls._symbol_field(symbols, VARIABLE_TYPES)
        if selector is str:
            return VARIABLE_SCHEMA
        return vol.Schema(
            {
                **VARIABLE_SCHEMA.schema,
                vol.Required("name"): selector,
                vol.Required("type", default="BOOL"): vol.In(VARIABLE_TYPES),
            }
        )

    @staticmethod
    def _apply_catalog_type(
        values: dict[str, Any],
        symbols: dict[str, PlcSymbol],
        fields: tuple[str, str],
        allowed_types: tuple[str, ...],
        errors: dict[str, str],
    ) -> None:
        path_key, type_key = fields
        path = values.get(path_key, "").strip()
        if path_key in values:
            values[path_key] = path
        if symbol := symbols.get(path) or symbols.get(path.casefold()):
            if symbol.supported_type in allowed_types:
                values[type_key] = symbol.supported_type
            else:
                errors[path_key] = "unsupported_symbol_type"

    @classmethod
    def _light_catalog_values(
        cls,
        values: dict[str, Any],
        symbols: dict[str, PlcSymbol],
        errors: dict[str, str],
    ) -> dict[str, Any]:
        values = dict(values)
        symbols = index_symbols(symbols)
        for key in LIGHT_POINT_KEYS:
            types = ("BOOL",) if key == LIGHT_KEY_ON_OFF else tuple(LIGHT_NUMERIC_TYPES)
            for field in (key, f"{key}_feedback"):
                cls._apply_catalog_type(
                    values, symbols, (f"{field}_symbol", f"{field}_type"), types, errors
                )
        extras = values.get(LIGHT_ENTITIES)
        if isinstance(extras, list):
            normalized = []
            for item in extras:
                if not isinstance(item, dict):
                    errors[LIGHT_ENTITIES] = "invalid_light_entities"
                    return values
                entity = dict(item)
                path = str(entity.get("name", "")).strip()
                if symbol := symbols.get(path.casefold()):
                    entity["type"] = symbol.supported_type
                if entity.get("kind") == "button":
                    for field in ("async_read", "unit", "state_class"):
                        if not entity.get(field):
                            entity.pop(field, None)
                normalized.append(entity)
            values[LIGHT_ENTITIES] = normalized
        return values

    @classmethod
    def _light_form_schema(
        cls, symbols: dict[str, PlcSymbol], defaults: dict[str, Any] | None = None
    ) -> vol.Schema:
        defaults = defaults or {}
        name = vol.Required(
            "profile_name",
            **({"default": defaults["profile_name"]} if defaults else {}),
        )
        fields = {name: str}
        for key in LIGHT_POINT_KEYS:
            types = ("BOOL",) if key == LIGHT_KEY_ON_OFF else tuple(LIGHT_NUMERIC_TYPES)
            for field in (key, f"{key}_feedback"):
                symbol_key, type_key = f"{field}_symbol", f"{field}_type"
                value = defaults.get(symbol_key, "")
                marker = (
                    vol.Required(symbol_key, **({"default": value} if defaults else {}))
                    if field == LIGHT_KEY_ON_OFF
                    else vol.Optional(symbol_key, default=value)
                )
                fields[marker] = cls._symbol_field(symbols, types, value)
                fields[
                    vol.Optional(
                        type_key,
                        default=defaults.get(
                            type_key, "BOOL" if field.startswith("on_off") else "INT"
                        ),
                    )
                ] = vol.In(types)
            if key in LIGHT_RANGES:
                for field, value in zip(("min", "max"), LIGHT_RANGES[key], strict=True):
                    field_name = f"{key}_{field}"
                    fields[
                        vol.Optional(
                            field_name, default=defaults.get(field_name, value)
                        )
                    ] = vol.Coerce(float)
        fields[
            vol.Optional(LIGHT_ENTITIES, default=defaults.get(LIGHT_ENTITIES, []))
        ] = cls._light_entities_selector(symbols)
        return vol.Schema(fields)

    @classmethod
    def _light_entities_selector(cls, symbols: dict[str, PlcSymbol]) -> ObjectSelector:
        """Offer repeatable mappings on HA versions with structured selectors."""
        if "fields" not in ObjectSelectorConfig.__annotations__:
            return ObjectSelector()
        types = ("BOOL", *LIGHT_NUMERIC_TYPES)
        path = cls._symbol_field(symbols, types)
        return ObjectSelector(
            ObjectSelectorConfig(
                multiple=True,
                label_field="friendly_name",
                description_field="name",
                fields={
                    "kind": {
                        "label": "Entiteetti",
                        "required": True,
                        "selector": {"select": {"options": ["sensor", "button"]}},
                    },
                    "friendly_name": {
                        "label": "Nimi",
                        "required": True,
                        "selector": {"text": {}},
                    },
                    "name": {
                        "label": "ADS-symboli",
                        "required": True,
                        "selector": {"text": {}}
                        if path is str
                        else path.serialize()["selector"],
                    },
                    "type": {
                        "label": "PLC-tyyppi",
                        "required": True,
                        "selector": {"select": {"options": list(types)}},
                    },
                    "unit": {
                        "label": "Sensorin yksikkö (esim. s)",
                        "selector": {"text": {}},
                    },
                    "state_class": {
                        "label": "Laskurin tilastointi",
                        "selector": {
                            "select": {"options": ["total", "total_increasing"]}
                        },
                    },
                    "async_read": {
                        "label": "Lue sensori ADS-ilmoituksilla",
                        "selector": {"boolean": {}},
                    },
                },
            )
        )

    def _find_light_profile(self, name: str) -> dict[str, Any] | None:
        """Hae light-profiili nimen perusteella."""
        for profile in self._device_profiles:
            if (
                profile.get(CONF_PROFILE_TYPE) == PROFILE_TYPE_LIGHT
                and profile.get(PROFILE_KEY_NAME) == name
            ):
                return profile
        return None

    @staticmethod
    def _light_form_defaults(profile: dict[str, Any]) -> dict[str, Any]:
        """Muodosta oletusarvot light-lomakkeelle profiilista."""
        defaults = {
            "profile_name": profile.get(PROFILE_KEY_NAME, ""),
            LIGHT_ENTITIES: profile.get(LIGHT_ENTITIES, []),
        }
        for key in LIGHT_POINT_KEYS:
            point = profile.get(key, {})
            feedback = point.get(LIGHT_KEY_FEEDBACK, {})
            default_type = "BOOL" if key == LIGHT_KEY_ON_OFF else "INT"
            defaults[f"{key}_symbol"] = point.get(PROFILE_KEY_NAME, "")
            defaults[f"{key}_type"] = point.get(PROFILE_KEY_TYPE, default_type)
            defaults[f"{key}_feedback_symbol"] = feedback.get(PROFILE_KEY_NAME, "")
            defaults[f"{key}_feedback_type"] = feedback.get(
                PROFILE_KEY_TYPE, defaults[f"{key}_type"]
            )
            if key in LIGHT_RANGES:
                minimum, maximum = LIGHT_RANGES[key]
                defaults[f"{key}_min"] = point.get(PROFILE_KEY_MIN, minimum)
                defaults[f"{key}_max"] = point.get(PROFILE_KEY_MAX, maximum)
        return defaults

    def _validate_and_build_light_profile(
        self,
        user_input: dict[str, Any],
        current_name: str | None = None,
        *,
        placeholders: dict[str, str] | None = None,
    ) -> tuple[dict[str, str], dict[str, Any] | None]:
        """Validoi light-lomake ja rakenna profiili."""
        errors: dict[str, str] = {}

        profile_name = user_input["profile_name"].strip()
        on_off_symbol = user_input["on_off_symbol"].strip()
        if not profile_name:
            errors["profile_name"] = "light_name_required"
            return errors, None
        if not on_off_symbol:
            errors["on_off_symbol"] = "light_on_off_required"
            return errors, None

        current_profile = (
            self._find_light_profile(current_name) if current_name else None
        )
        others = [p for p in self._device_profiles if p is not current_profile]
        existing = {
            profile_name_key(PROFILE_TYPE_LIGHT, p.get(PROFILE_KEY_NAME, ""))
            for p in get_profiles_by_type(others, PROFILE_TYPE_LIGHT)
        }
        if profile_name_key(PROFILE_TYPE_LIGHT, profile_name) in existing:
            errors["profile_name"] = "light_exists"
            return errors, None

        profile_id = str((current_profile or {}).get(PROFILE_KEY_ID, "")).strip()
        if not profile_id:
            profile_id = available_profile_id(
                profile_name,
                {
                    profile[PROFILE_KEY_ID]
                    for profile in get_profiles_by_type(
                        self._device_profiles, PROFILE_TYPE_LIGHT
                    )
                },
            )

        profile = {
            CONF_PROFILE_TYPE: PROFILE_TYPE_LIGHT,
            PROFILE_KEY_ID: profile_id,
            PROFILE_KEY_NAME: profile_name,
        }
        self._add_light_points(profile, user_input, errors)
        if errors:
            return errors, None
        if extras := user_input.get(
            LIGHT_ENTITIES, (current_profile or {}).get(LIGHT_ENTITIES)
        ):
            profile[LIGHT_ENTITIES] = extras
        try:
            validated = validate_light_profile(profile)
            validate_controller_symbols([*others, validated], self._variables)
        except ClimateSymbolConflictError as err:
            if placeholders is not None:
                placeholders["conflict"] = str(err)
            errors["base"] = "climate_symbol_conflict"
        except SymbolTypeConflictError:
            errors["base"] = "symbol_type_conflict"
        except InvalidRGBError:
            errors["red_symbol"] = "invalid_rgb"
        except (ValueError, vol.Invalid):
            errors[LIGHT_ENTITIES] = "invalid_light_entities"
        else:
            return {}, validated
        return errors, None

    @staticmethod
    def _add_light_points(
        profile: dict[str, Any], user_input: dict[str, Any], errors: dict[str, str]
    ) -> None:
        """Map command and feedback symbols and report invalid fields."""
        for key in LIGHT_POINT_KEYS:
            symbol = user_input.get(f"{key}_symbol", "").strip()
            feedback = user_input.get(f"{key}_feedback_symbol", "").strip()
            if not symbol:
                if feedback:
                    errors[f"{key}_symbol"] = "command_required"
                continue
            kind = user_input.get(
                f"{key}_type", "BOOL" if key == LIGHT_KEY_ON_OFF else "INT"
            )
            point = {PROFILE_KEY_NAME: symbol, PROFILE_KEY_TYPE: kind}
            if feedback:
                point[LIGHT_KEY_FEEDBACK] = {
                    PROFILE_KEY_NAME: feedback,
                    PROFILE_KEY_TYPE: user_input.get(f"{key}_feedback_type", kind),
                }
            if key in LIGHT_RANGES:
                default_min, default_max = LIGHT_RANGES[key]
                minimum = float(user_input.get(f"{key}_min", default_min))
                maximum = float(user_input.get(f"{key}_max", default_max))
                try:
                    validate_numeric_range(kind, minimum, maximum)
                    if feedback:
                        validate_numeric_range(
                            point[LIGHT_KEY_FEEDBACK][PROFILE_KEY_TYPE],
                            minimum,
                            maximum,
                        )
                except ValueError:
                    errors[f"{key}_max"] = "invalid_range"
                point.update({PROFILE_KEY_MIN: minimum, PROFILE_KEY_MAX: maximum})
            profile[key] = point
