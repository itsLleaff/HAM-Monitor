"""Config flow and options flow for HAM Monitor."""
from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    DOMAIN,
    CONF_HAM_URL,
    CONF_API_TOKEN,
    CONF_ENTITY_DOMAINS,
    CONF_ENTITY_IDS,
    CONF_ENTITY_EXCLUDE,
    CONF_SEND_LOGS,
    CONF_LOG_POLL_INTERVAL,
    CONF_HEARTBEAT_INTERVAL,
    DEFAULT_ENTITY_DOMAINS,
    DEFAULT_ENTITY_IDS,
    DEFAULT_ENTITY_EXCLUDE,
    DEFAULT_SEND_LOGS,
    DEFAULT_LOG_POLL_INTERVAL,
    DEFAULT_HEARTBEAT_INTERVAL,
    ENDPOINT_PING,
)

_LOGGER = logging.getLogger(__name__)

# All entity domains available for monitoring
ALL_ENTITY_DOMAINS = [
    "alarm_control_panel",
    "binary_sensor",
    "camera",
    "climate",
    "cover",
    "fan",
    "humidifier",
    "light",
    "lock",
    "media_player",
    "remote",
    "sensor",
    "siren",
    "switch",
    "vacuum",
    "water_heater",
]


async def _test_connection(ham_url: str, api_token: str) -> str | None:
    """
    Validate the HAM server is reachable and the token is accepted.

    Returns None on success, or an error key string on failure.
    """
    # The ping endpoint requires the per-instance ingest token, so a wrong
    # token fails here instead of appearing to work.
    url = f"{ham_url.rstrip('/')}{ENDPOINT_PING}"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 401 or resp.status == 403:
                    return "invalid_auth"
                if resp.status != 200:
                    return "cannot_connect"
    except aiohttp.ClientError:
        return "cannot_connect"
    except Exception:  # noqa: BLE001
        return "unknown"
    return None


class HAMMonitorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial configuration flow for HAM Monitor."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._ham_url: str | None = None
        self._api_token: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 1: Collect HAM server URL and API token."""
        errors: dict[str, str] = {}

        if user_input is not None:
            # Prevent duplicate entries
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()

            ham_url = user_input[CONF_HAM_URL].rstrip("/")
            api_token = user_input[CONF_API_TOKEN]

            error = await _test_connection(ham_url, api_token)
            if error:
                errors["base"] = error
            else:
                self._ham_url = ham_url
                self._api_token = api_token
                return await self.async_step_domains()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HAM_URL): str,
                    vol.Required(CONF_API_TOKEN): str,
                }
            ),
            errors=errors,
        )

    async def async_step_domains(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 2: Select entity domains to monitor."""
        if user_input is not None:
            return self.async_create_entry(
                title="HAM Monitor",
                data={
                    CONF_HAM_URL: self._ham_url,
                    CONF_API_TOKEN: self._api_token,
                },
                options={
                    CONF_ENTITY_DOMAINS: user_input.get(
                        CONF_ENTITY_DOMAINS, DEFAULT_ENTITY_DOMAINS
                    ),
                    CONF_SEND_LOGS: DEFAULT_SEND_LOGS,
                    CONF_LOG_POLL_INTERVAL: DEFAULT_LOG_POLL_INTERVAL,
                    CONF_HEARTBEAT_INTERVAL: DEFAULT_HEARTBEAT_INTERVAL,
                },
            )

        # Build multi-select options dict: {value: display_label}
        domain_options = {d: d.replace("_", " ").title() for d in ALL_ENTITY_DOMAINS}

        return self.async_show_form(
            step_id="domains",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ENTITY_DOMAINS,
                        default=DEFAULT_ENTITY_DOMAINS,
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=k, label=v)
                                for k, v in domain_options.items()
                            ],
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Reconfigure the HAM URL / ingest token without removing the entry.

        Needed when the HAM server moves or the ingest token is rotated.
        """
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors: dict[str, str] = {}

        if user_input is not None:
            ham_url = user_input[CONF_HAM_URL].rstrip("/")
            api_token = user_input[CONF_API_TOKEN]
            error = await _test_connection(ham_url, api_token)
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data={CONF_HAM_URL: ham_url, CONF_API_TOKEN: api_token},
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HAM_URL, default=entry.data.get(CONF_HAM_URL, "")): str,
                    vol.Required(CONF_API_TOKEN): str,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> HAMMonitorOptionsFlow:
        """Return the options flow handler."""
        return HAMMonitorOptionsFlow(config_entry)


class HAMMonitorOptionsFlow(config_entries.OptionsFlow):
    """Handle options for HAM Monitor (reconfigure without re-entering creds)."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Manage HAM Monitor options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self._config_entry.options
        domain_options = {d: d.replace("_", " ").title() for d in ALL_ENTITY_DOMAINS}

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ENTITY_DOMAINS,
                        default=current.get(
                            CONF_ENTITY_DOMAINS, DEFAULT_ENTITY_DOMAINS
                        ),
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=k, label=v)
                                for k, v in domain_options.items()
                            ],
                            multiple=True,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    ),
                    # Extra entities to monitor IN ADDITION to the selected
                    # domains — works even if the entity's domain isn't selected.
                    vol.Optional(
                        CONF_ENTITY_IDS,
                        default=current.get(CONF_ENTITY_IDS, DEFAULT_ENTITY_IDS),
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(multiple=True)
                    ),
                    # Entities to always exclude — overrides both the domain
                    # selection and the include list above.
                    vol.Optional(
                        CONF_ENTITY_EXCLUDE,
                        default=current.get(CONF_ENTITY_EXCLUDE, DEFAULT_ENTITY_EXCLUDE),
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(multiple=True)
                    ),
                    vol.Required(
                        CONF_SEND_LOGS,
                        default=current.get(CONF_SEND_LOGS, DEFAULT_SEND_LOGS),
                    ): bool,
                    vol.Required(
                        CONF_LOG_POLL_INTERVAL,
                        default=current.get(
                            CONF_LOG_POLL_INTERVAL, DEFAULT_LOG_POLL_INTERVAL
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=10,
                            max=600,
                            step=10,
                            unit_of_measurement="seconds",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_HEARTBEAT_INTERVAL,
                        default=current.get(
                            CONF_HEARTBEAT_INTERVAL, DEFAULT_HEARTBEAT_INTERVAL
                        ),
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=10,
                            max=300,
                            step=5,
                            unit_of_measurement="seconds",
                            mode=selector.NumberSelectorMode.BOX,
                        )
                    ),
                }
            ),
        )
