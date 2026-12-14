"""Config flow for Bull Charger Cloud.

Two-step user flow:
  1. Enter mobile number  -> cloud sends SMS code
  2. Enter SMS code       -> login, fetch devices, choose the charger
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    AuthenticationError,
    BullCloudApi,
    CloudError,
    NetworkError,
    encrypt_sensitive_field,
)
from .const import (
    CONF_DN,
    CONF_IOT_ID,
    CONF_MOBILE,
    CONF_PID,
    CONF_REFRESH_TOKEN,
    CONF_SMS_CODE,
    CONF_ACCESS_TOKEN,
    CONF_OPENID,
    CONF_ESPHOME_NODE,
    DEFAULT_DN,
    DEFAULT_IOT_ID,
    DEFAULT_PID,
    DEFAULT_ESPHOME_NODE,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_MOBILE = vol.Schema({vol.Required(CONF_MOBILE): str})
STEP_CODE = vol.Schema({vol.Required(CONF_SMS_CODE): str})


class BullChargerCloudConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle config flow for Bull Charger Cloud."""

    VERSION = 1

    def __init__(self) -> None:
        self._mobile: str | None = None
        self._api: BullCloudApi | None = None
        self._token_result: dict | None = None
        self._devices: list[dict] = []
        self._reauth_entry_id: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: mobile number."""
        errors: dict[str, str] = {}
        if user_input is not None:
            mobile = user_input[CONF_MOBILE].strip()
            if not mobile.isdigit() or len(mobile) != 11:
                errors[CONF_MOBILE] = "invalid_mobile"
            else:
                session = async_get_clientsession(self.hass)
                api = BullCloudApi(session)
                try:
                    await api.async_send_sms(mobile)
                except (NetworkError, CloudError, AuthenticationError) as err:
                    _LOGGER.warning("send SMS failed: %s", err)
                    errors["base"] = "send_sms_failed"
                else:
                    self._mobile = mobile
                    self._api = api
                    return await self.async_step_code()
        return self.async_show_form(
            step_id="user", data_schema=STEP_MOBILE, errors=errors
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2: SMS verification code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            code = user_input[CONF_SMS_CODE].strip()
            assert self._api is not None and self._mobile is not None
            try:
                result = await self._api.async_login(self._mobile, code)
            except AuthenticationError as err:
                errors["base"] = "invalid_code"
            except (NetworkError, CloudError) as err:
                _LOGGER.warning("login failed: %s", err)
                errors["base"] = "login_failed"
            else:
                self._token_result = result
                try:
                    self._devices = await self._api.async_get_devices()
                except (NetworkError, CloudError, AuthenticationError) as err:
                    _LOGGER.warning("device discovery failed: %s", err)
                    self._devices = []
                return await self.async_step_select_device()
        return self.async_show_form(
            step_id="code", data_schema=STEP_CODE, errors=errors
        )

    async def async_step_select_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 3: choose which discovered device to bind."""
        assert self._api is not None
        errors: dict[str, str] = {}
        # Build options; include a fallback pile only if a default dn is
        # configured, so the flow works even if the device list is unavailable.
        options: dict[str, str] = {}
        for dev in self._devices:
            label = f"{dev['name']} (PID {dev['pid']} / {dev['dn']})"
            options[f"{dev['pid']}|{dev['dn']}|{dev['iot_id']}"] = label
        if DEFAULT_DN:
            default_key = f"{DEFAULT_PID}|{DEFAULT_DN}|{DEFAULT_IOT_ID}"
            options.setdefault(default_key, f"公牛充电桩 (PID {DEFAULT_PID} / {DEFAULT_DN})")

        if user_input is not None:
            chosen = user_input["device"]
            pid_s, dn, iot_id = chosen.split("|", 2)
            try:
                pid = int(pid_s)
            except ValueError:
                pid = DEFAULT_PID
            node = user_input.get(CONF_ESPHOME_NODE, DEFAULT_ESPHOME_NODE).strip()
            await self.async_set_unique_id(f"bull_{dn}_{node}")
            self._abort_if_unique_id_configured()
            data = {
                CONF_MOBILE: self._mobile,
                CONF_ACCESS_TOKEN: self._api.access_token,
                CONF_REFRESH_TOKEN: self._api.refresh_token,
                CONF_OPENID: self._api.openid,
                CONF_PID: pid,
                CONF_DN: dn,
                CONF_IOT_ID: iot_id,
                CONF_ESPHOME_NODE: node,
            }
            return self.async_create_entry(
                title=f"公牛充电桩 {dn} → {node}", data=data
            )

        # Offer the ESPHome nodes currently known to HA so the user can bind
        # each pile (account entry) to a specific C3 node. Free text allows a
        # node that HA has not discovered yet.
        node_options = []
        try:
            from homeassistant.helpers import device_registry as dr

            reg = dr.async_get(self.hass)
            for device in reg.devices.values():
                for cfg in device.config_entries:
                    entry = self.hass.config_entries.async_get_entry(cfg)
                    if entry and entry.domain == "esphome" and device.name:
                        slug = device.name.lower().replace(" ", "_").replace("-", "_")
                        if slug not in node_options:
                            node_options.append(slug)
        except Exception:  # pragma: no cover - registry may be unavailable
            pass
        node_schema = (
            vol.In(node_options) if node_options else str
        )
        return self.async_show_form(
            step_id="select_device",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(options),
                    vol.Optional(
                        CONF_ESPHOME_NODE, default=DEFAULT_ESPHOME_NODE
                    ): node_schema,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any] | None = None
    ) -> FlowResult:
        """Handle re-authentication triggered by ConfigEntryAuthFailed.

        The stored access/refresh token is no longer usable. Re-enter the
        mobile number, request a fresh SMS code and log in again, then write
        the new tokens back to the existing entry and reload it.
        """
        self._reauth_entry_id = self.context.get("entry_id")
        entry = (
            self.hass.config_entries.async_get_entry(self._reauth_entry_id)
            if self._reauth_entry_id
            else None
        )
        self._mobile = entry.data.get(CONF_MOBILE, "") if entry else ""
        return await self.async_step_reauth_user()

    async def async_step_reauth_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Reauth step 1: confirm the mobile number and send a new SMS code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            mobile = user_input[CONF_MOBILE].strip()
            if not mobile.isdigit() or len(mobile) != 11:
                errors[CONF_MOBILE] = "invalid_mobile"
            else:
                session = async_get_clientsession(self.hass)
                api = BullCloudApi(session)
                try:
                    await api.async_send_sms(mobile)
                except (NetworkError, CloudError, AuthenticationError) as err:
                    _LOGGER.warning("reauth: send SMS failed: %s", err)
                    errors["base"] = "send_sms_failed"
                else:
                    self._mobile = mobile
                    self._api = api
                    return await self.async_step_reauth_confirm()
        return self.async_show_form(
            step_id="reauth_user",
            data_schema=vol.Schema(
                {vol.Required(CONF_MOBILE, default=self._mobile or ""): str}
            ),
            errors=errors,
        )

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Reauth step 2: verify SMS code, update tokens and reload entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            code = user_input[CONF_SMS_CODE].strip()
            assert self._api is not None and self._mobile is not None
            try:
                await self._api.async_login(self._mobile, code)
            except AuthenticationError:
                errors["base"] = "invalid_code"
            except (NetworkError, CloudError) as err:
                _LOGGER.warning("reauth: login failed: %s", err)
                errors["base"] = "login_failed"
            else:
                entry = (
                    self.hass.config_entries.async_get_entry(self._reauth_entry_id)
                    if self._reauth_entry_id
                    else None
                )
                if entry is None:
                    return self.async_abort(reason="reauth_failed")
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        CONF_MOBILE: self._mobile,
                        CONF_ACCESS_TOKEN: self._api.access_token,
                        CONF_REFRESH_TOKEN: self._api.refresh_token,
                        CONF_OPENID: self._api.openid,
                    },
                )
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=STEP_CODE, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Options flow: allow switching account / device later."""
        return BullChargerCloudOptionsFlow(config_entry)


class BullChargerCloudOptionsFlow(config_entries.OptionsFlow):
    """Options flow (kept minimal; account changes go through reauth)."""

    def __init__(self, config_entry) -> None:
        self.config_entry = config_entry

    async def async_step_init(self, user_input=None) -> FlowResult:
        """Simple options menu."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(step_id="init", data_schema=vol.Schema({}))
