"""Config flow for Effektvakt.

Two things are configured here: the settings (which power sensor to measure,
which tariff step to steer at, how fast to regulate), and the shedding ladder
as one subentry per load. Loads sharing a priority are shed together, and
lower numbers are shed first.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ENABLED,
    CONF_INTERVAL,
    CONF_MIN_SHED,
    CONF_POWER_SOURCE,
    CONF_RESTORE_MARGIN,
    CONF_SETTLE,
    CONF_SMOOTHING,
    DEFAULT_INTERVAL,
    DEFAULT_MIN_SHED,
    DEFAULT_RESTORE_MARGIN,
    DEFAULT_SETTLE,
    DEFAULT_SMOOTHING,
    CONF_ENTITY,
    CONF_EXTERNAL_SETPOINT,
    CONF_MIN_TEMP,
    CONF_POWER_ENTITY,
    CONF_POWER_KW,
    CONF_PRIORITY,
    CONF_REDUCE_DEGREES,
    CONF_SETPOINT_ENTITY,
    CONF_TEMP_ENTITY,
    DEFAULT_MIN_TEMP,
    DEFAULT_POWER_KW,
    DEFAULT_PRIORITY,
    DEFAULT_REDUCE_DEGREES,
    DOMAIN,
    SUBENTRY_LOAD,
)


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    """Dropp tomme felter, så «ikke satt» betyr at nøkkelen mangler."""
    return {k: v for k, v in user_input.items() if v not in (None, "")}


def _is_climate(entity_id: str | None) -> bool:
    return bool(entity_id) and entity_id.startswith("climate.")


def _prefill(key: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """Forhåndsutfyll et entitetsfelt uten å gjøre None til en verdi.

    `default=None` på en entitetsvelger gjør at feltet må validere None, og
    velgeren svarer «Entity None is neither a valid entity ID nor a valid
    UUID». Et valgfritt felt blir da umulig å la stå tomt. suggested_value
    fyller ut uten å kreve noe; står feltet tomt, uteblir nøkkelen fra
    svaret, som er akkurat det «ikke satt» skal bety.

    Merk at verdien i skjemaet må være en naken Selector. Pakkes den inn i
    vol.Any for å tåle None, gjenkjenner ikke grensesnittet den lenger som
    entitetsvelger, og feltet rendres feil eller ikke i det hele tatt.
    """
    value = defaults.get(key)
    return {"suggested_value": value} if value is not None else {}


def _base_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Feltene som gjelder enhver last, uansett om den er bryter eller varme."""
    d = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_ENTITY, description=_prefill(CONF_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["switch", "climate"])
            ),
            vol.Required(
                CONF_PRIORITY, default=d.get(CONF_PRIORITY, DEFAULT_PRIORITY)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=99, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(CONF_ENABLED, default=d.get(CONF_ENABLED, True)): bool,
            vol.Required(
                CONF_POWER_KW, default=d.get(CONF_POWER_KW, DEFAULT_POWER_KW)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.1, max=25, step=0.1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_POWER_ENTITY, description=_prefill(CONF_POWER_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="power")
            ),
        }
    )


def _climate_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Bare for klimaentiteter. En bryter har verken settpunkt eller grader."""
    d = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_SETPOINT_ENTITY, description=_prefill(CONF_SETPOINT_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Required(
                CONF_REDUCE_DEGREES, default=d.get(CONF_REDUCE_DEGREES, DEFAULT_REDUCE_DEGREES)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.5, max=10, step=0.5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_MIN_TEMP, default=d.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=5, max=25, step=0.5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_TEMP_ENTITY, description=_prefill(CONF_TEMP_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor", device_class="temperature"
                )
            ),
            vol.Required(
                CONF_EXTERNAL_SETPOINT,
                default=d.get(CONF_EXTERNAL_SETPOINT, False),
            ): selector.BooleanSelector(),
        }
    )


def _settings_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Måler og reguleringens tempo.

    Effekttrinn og margin er entiteter (select og number), ikke innstillinger
    her — de byttes med årstiden og hører hjemme på dashbordet.
    """
    d = defaults or {}
    return vol.Schema(
        {
            # Bevisst uten device_class-filter. Mange HAN-port-oppsett
            # eksponerer effekt i watt uten å sette device_class, og da faller
            # måleren ut av lista uten at det er åpenbart hvorfor. Feltet er
            # påkrevd, så det må alltid gå an å finne sensoren — søkefeltet i
            # velgeren gjør jobben filteret ellers ville gjort.
            vol.Required(
                CONF_POWER_SOURCE, description=_prefill(CONF_POWER_SOURCE, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Required(
                CONF_INTERVAL, default=d.get(CONF_INTERVAL, DEFAULT_INTERVAL)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=5, max=300, step=5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_SMOOTHING, default=d.get(CONF_SMOOTHING, DEFAULT_SMOOTHING)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=600, step=10, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_RESTORE_MARGIN, default=d.get(CONF_RESTORE_MARGIN, DEFAULT_RESTORE_MARGIN)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=3, step=0.1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_MIN_SHED, default=d.get(CONF_MIN_SHED, DEFAULT_MIN_SHED)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=1800, step=30, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_SETTLE, default=d.get(CONF_SETTLE, DEFAULT_SETTLE)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=600, step=10, mode=selector.NumberSelectorMode.BOX
                )
            ),
        }
    )


def _title_for(hass, data: dict[str, Any]) -> str:
    """Name the subentry after the entity, so the list reads well."""
    entity_id = data.get(CONF_ENTITY, "")
    state = hass.states.get(entity_id) if entity_id else None
    name = state.name if state else entity_id
    return f"{int(data.get(CONF_PRIORITY, DEFAULT_PRIORITY)):02d} · {name}"


class EffektvaktConfigFlow(ConfigFlow, domain=DOMAIN):
    """Only one entry — the ladder lives in its subentries."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_settings_schema())
        return self.async_create_entry(title="Effektvakt", data={}, options=user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EffektvaktOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_LOAD: LoadSubentryFlowHandler}


class EffektvaktOptionsFlow(OptionsFlow):
    """Endre måler, trinn og reguleringsparametre i ettertid."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="init", data_schema=_settings_schema(dict(self.config_entry.options))
            )
        return self.async_create_entry(data=user_input)


class LoadSubentryFlowHandler(ConfigSubentryFlow):
    """Legg til eller endre én last.

    To steg: entiteten velges først, og varmefeltene vises bare når det
    faktisk er en klimaentitet. En bryter har ikke settpunkt, og skal ikke
    bli spurt om ett.
    """

    def __init__(self) -> None:
        super().__init__()
        self._data: dict[str, Any] = {}
        self._reconfigure = False

    # -- opprett -------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_base_schema())
        self._data = _clean(user_input)
        if _is_climate(self._data.get(CONF_ENTITY)):
            return await self.async_step_climate()
        return self._finish()

    async def async_step_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="climate", data_schema=_climate_schema(self._data)
            )
        self._data.update(_clean(user_input))
        return self._finish()

    # -- endre ---------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        self._reconfigure = True
        current = dict(self._get_reconfigure_subentry().data)
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure", data_schema=_base_schema(current)
            )
        # Start fra det lagrede, så varmefelter ikke forsvinner underveis.
        self._data = {**current, **_clean(user_input)}
        if _is_climate(self._data.get(CONF_ENTITY)):
            return await self.async_step_reconfigure_climate()
        # Byttet fra varme til bryter: varmefeltene er ikke lenger relevante.
        for key in (
            CONF_SETPOINT_ENTITY,
            CONF_REDUCE_DEGREES,
            CONF_MIN_TEMP,
            CONF_TEMP_ENTITY,
            CONF_EXTERNAL_SETPOINT,
        ):
            self._data.pop(key, None)
        return self._finish()

    async def async_step_reconfigure_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure_climate", data_schema=_climate_schema(self._data)
            )
        # Et tømt settpunkt skal faktisk bli tomt, ikke falle tilbake på det
        # lagrede. Derfor fjernes det først, og settes bare hvis det kom med.
        self._data.pop(CONF_SETPOINT_ENTITY, None)
        self._data.pop(CONF_TEMP_ENTITY, None)
        self._data.update(_clean(user_input))
        return self._finish()

    # -- lagring -------------------------------------------------------

    def _finish(self) -> SubentryFlowResult:
        title = _title_for(self.hass, self._data)
        if self._reconfigure:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=title,
                data=self._data,
            )
        return self.async_create_entry(title=title, data=self._data)
