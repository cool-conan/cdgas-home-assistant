"""Set up or reauthenticate the Chengdu Gas account."""

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import DOMAIN, remember_verified_login
from .api import CardChanged, CdgasClient, CdgasError, InvalidAuth, NoCard

_LOGGER = logging.getLogger(__name__)


class CdgasConfigFlow(ConfigFlow, domain=DOMAIN):
    """Validate credentials and bind the configured entry to a default card."""

    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Set up the current default gas card."""
        return await self._credentials("user", user_input)

    async def async_step_reauth(self, entry_data: dict) -> ConfigFlowResult:
        """Ask for new credentials after the server rejects them."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Check the new credentials against the original card."""
        return await self._credentials("reauth_confirm", user_input)

    async def _credentials(
        self, step: str, user_input: dict | None
    ) -> ConfigFlowResult:
        errors = {}
        entry = self._get_reauth_entry() if step == "reauth_confirm" else None
        if user_input is not None:
            data = {
                CONF_USERNAME: user_input[CONF_USERNAME].strip(),
                CONF_PASSWORD: user_input[CONF_PASSWORD],
            }
            client = CdgasClient(async_get_clientsession(self.hass), **data)
            try:
                snapshot = await client.snapshot(
                    entry.data["card_key"] if entry else None
                )
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except NoCard:
                errors["base"] = "no_card"
            except CardChanged:
                errors["base"] = "card_changed"
            except CdgasError as err:
                _LOGGER.debug("Chengdu Gas setup failed: %s", err)
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(snapshot.card_key)
                if entry is not None:
                    self._abort_if_unique_id_mismatch()
                    remember_verified_login(self.hass, client, snapshot)
                    return self.async_update_reload_and_abort(entry, data_updates=data)
                self._abort_if_unique_id_configured()
                remember_verified_login(self.hass, client, snapshot)
                return self.async_create_entry(
                    title=f"Chengdu Gas ••••{snapshot.card_suffix}",
                    data=data | {"card_key": snapshot.card_key},
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.TEL, autocomplete="username"
                    )
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD, autocomplete="current-password"
                    )
                ),
            }
        )
        if entry is not None:
            schema = self.add_suggested_values_to_schema(
                schema, {CONF_USERNAME: entry.data[CONF_USERNAME]}
            )
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors)
