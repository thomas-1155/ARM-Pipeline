"""Add the integration: the app's local address and its read-only token."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .api import PipelineAuthError, PipelineClient, PipelineError, normalise_url
from .const import CONF_TOKEN, CONF_URL, DOMAIN

TOKEN_SEL = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class PipelineConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _check(self, url: str, token: str) -> tuple[str | None, str | None]:
        try:
            url = normalise_url(url)
        except ValueError as e:
            return None, str(e) if str(e) in ("bad_url", "not_local") else "bad_url"
        token = token.strip()
        if not (20 <= len(token) <= 100) or not all(c.isalnum() or c in "-_" for c in token):
            return None, "invalid_auth"
        try:
            await PipelineClient(async_get_clientsession(self.hass), url, token).fetch()
        except PipelineAuthError:
            return None, "invalid_auth"
        except PipelineError:
            return None, "cannot_connect"
        return url, None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url, err = await self._check(user_input[CONF_URL], user_input[CONF_TOKEN])
            if err:
                errors["base"] = err
            else:
                await self.async_set_unique_id(url)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="ARM Pipeline", data={CONF_URL: url, CONF_TOKEN: user_input[CONF_TOKEN].strip()})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required(CONF_URL, default=(user_input or {}).get(CONF_URL, "http://10.10.1.77:8090")): str,
                vol.Required(CONF_TOKEN): TOKEN_SEL,
            }),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url, err = await self._check(entry.data[CONF_URL], user_input[CONF_TOKEN])
            if err:
                errors["base"] = err
            else:
                return self.async_update_reload_and_abort(entry, data={**entry.data, CONF_TOKEN: user_input[CONF_TOKEN].strip()})
        return self.async_show_form(step_id="reauth_confirm", data_schema=vol.Schema({vol.Required(CONF_TOKEN): TOKEN_SEL}), errors=errors)
