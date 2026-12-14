"""The Bull Charger Cloud integration.

Role: cloud/relay. Keeps the account token fresh and derives the AES key that the
ESPHome C3 node (next to the pile) needs to decrypt BLE data. All BLE I/O stays
on the C3; this integration only orchestrates and stores state.
"""

from __future__ import annotations

import asyncio
import logging

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    AuthenticationError,
    BullCloudApi,
    CloudError,
    NetworkError,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_DN,
    CONF_ESPHOME_NODE,
    CONF_IOT_ID,
    CONF_MOBILE,
    CONF_PID,
    CONF_REFRESH_TOKEN,
    DEFAULT_ESPHOME_NODE,
    DOMAIN,
    PLATFORMS,
    SERVICE_REFRESH_KEY,
)

_LOGGER = logging.getLogger(__name__)

# The integration is config-entry only; it has no YAML setup parameters.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ESPHOME_DOMAIN = "esphome"

# Service accepts an optional target selector so one HA instance can serve
# multiple piles, each bound to its own ESPHome C3 node.
REFRESH_KEY_SCHEMA = vol.Schema(
    {
        vol.Optional("esphome_node"): str,  # target C3 node slug; omit = all entries
        vol.Optional("dn"): str,            # target pile DN; omit = all entries
    }
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the integration component."""
    hass.data.setdefault(DOMAIN, {})

    async def _async_handle_refresh_key_all(call: ServiceCall) -> None:
        """Dispatch refresh_key to the matching pile entry/entries.

        With multiple piles each bound to its own C3 node, a service call can
        target by ``esphome_node`` and/or ``dn``. With neither given, all
        configured entries are refreshed (backwards compatible single-pile).
        """
        want_node = call.data.get("esphome_node")
        want_dn = call.data.get("dn")
        targets: list[ConfigEntry] = []
        for cfg in hass.config_entries.async_entries(DOMAIN):
            if want_node and cfg.data.get(CONF_ESPHOME_NODE, DEFAULT_ESPHOME_NODE) != want_node:
                continue
            if want_dn and cfg.data.get(CONF_DN) != want_dn:
                continue
            targets.append(cfg)
        if not targets:
            _LOGGER.warning(
                "refresh_key: no matching entry (node=%s dn=%s)", want_node, want_dn
            )
            return
        for cfg in targets:
            await async_refresh_key(hass, cfg, call)

    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH_KEY):
        hass.services.async_register(
            DOMAIN,
            SERVICE_REFRESH_KEY,
            _async_handle_refresh_key_all,
            schema=REFRESH_KEY_SCHEMA,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up from a config entry."""
    session = async_get_clientsession(hass)
    api = BullCloudApi(
        session,
        access_token=entry.data.get(CONF_ACCESS_TOKEN),
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
        pid=entry.data.get(CONF_PID, 354),
        dn=entry.data.get(CONF_DN, ""),
        iot_id=entry.data.get(CONF_IOT_ID, ""),
    )

    # Ensure we have a usable token up front.
    try:
        if not api.access_token or not await _ensure_token(api, entry, hass):
            raise ConfigEntryAuthFailed("no valid token; please reauthenticate")
    except NetworkError as err:
        raise ConfigEntryNotReady(str(err)) from err

    runtime = {
        "api": api,
        "key": None,
        "iv": None,
        "last_key_time": None,
        "last_error": None,
        "entry": entry,
    }
    hass.data[DOMAIN][entry.entry_id] = runtime

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _ensure_token(api: BullCloudApi, entry: ConfigEntry, hass: HomeAssistant) -> bool:
    """Return True if a valid token is available; try refresh once if needed."""
    if api.access_token:
        return True
    if await api.async_refresh_token():
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, **api.serialization()}
        )
        return True
    return False


async def async_refresh_key(hass: HomeAssistant, entry: ConfigEntry, call: ServiceCall | None = None) -> dict | None:
    """Derive a fresh (random, key) and push it to the C3 node.

    Flow:
      1. ensure token (refresh if needed)
      2. cloud confirmRandom -> random (IV)
      3. ESPHome service: C3 does BLE handshake with that random, publishes cipher
      4. read cipher from the C3 text_sensor
      5. cloud confirmDevice -> key
      6. ESPHome service: push (key, iv) into C3 runtime
    Returns a dict with key/iv on success, None on failure (error stored in runtime).
    """
    runtime = hass.data[DOMAIN][entry.entry_id]
    api: BullCloudApi = runtime["api"]
    # Node bound to this pile entry; a service call may explicitly override it.
    bound_node = entry.data.get(CONF_ESPHOME_NODE, DEFAULT_ESPHOME_NODE)
    node = (call.data.get("esphome_node") if call else None) or bound_node
    try:
        # 1. token
        if not await _ensure_token(api, entry, hass):
            raise AuthenticationError("token unavailable, re-login required")

        # 2. random / IV
        random_value = await api.async_confirm_random()
        _LOGGER.debug("confirmRandom ok, len=%d", len(random_value))

        # 3. ask C3 to do the BLE handshake with this random
        svc_cipher = f"{node}_bull_get_cipher"
        if not hass.services.has_service(ESPHOME_DOMAIN, svc_cipher):
            raise CloudError(
                "ble_handshake",
                {"message": f"ESPHome service {ESPHOME_DOMAIN}.{svc_cipher} not found", "code": -1},
            )
        await hass.services.async_call(
            ESPHOME_DOMAIN,
            svc_cipher,
            {"random": random_value},
            blocking=True,
        )

        # 4. read the cipher text_sensor the C3 published.
        # ESPHome text_sensor entities are exposed under HA's `sensor.` domain
        # (e.g. sensor.bull_c3_auth_cipher); try both to stay compatible.
        candidates = (
            f"sensor.{node}_auth_cipher",
            f"text_sensor.{node}_bull_auth_cipher",
            f"sensor.{node}_bull_auth_cipher",
        )

        def _read_cipher() -> tuple[str | None, str | None]:
            for cand in candidates:
                s = hass.states.get(cand)
                if s is not None and s.state and len(s.state.replace(":", "").replace(" ", "")) >= 32:
                    return cand, s.state.replace(":", "").replace(" ", "")
            return None, None

        # The C3 does the BLE handshake asynchronously *after* the service call
        # returns and publishes a NEW cipher for this random. A stale cipher from
        # a previous refresh would make confirmDevice return an empty key, so we
        # capture the old value first and wait until it actually changes.
        old_cipher_eid, old_cipher = _read_cipher()
        for _ in range(60):
            eid, value = _read_cipher()
            if eid is not None and value and value != old_cipher:
                cipher_entity, cipher_hex = eid, value
                break
            await asyncio.sleep(0.5)
        else:
            raise CloudError(
                "ble_handshake",
                {
                    "message": f"no fresh cipher from {node} (entity={old_cipher_eid})",
                    "code": -1,
                },
            )
        _LOGGER.debug("fresh cipher received from %s", cipher_entity)
        cipher = bytes.fromhex(cipher_hex)

        # 5. cloud -> key
        key_hex = await api.async_confirm_device(random_value, cipher)
        _LOGGER.debug("confirmDevice ok")

        # 6. push key + IV into C3 runtime
        svc_set_key = f"{node}_bull_set_key"
        if hass.services.has_service(ESPHOME_DOMAIN, svc_set_key):
            await hass.services.async_call(
                ESPHOME_DOMAIN,
                svc_set_key,
                {"key_hex": key_hex, "iv": random_value},
                blocking=True,
            )
        else:
            _LOGGER.warning("ESPHome service %s not found; key not pushed", svc_set_key)

        runtime["key"] = key_hex
        runtime["iv"] = random_value
        runtime["last_error"] = None
        from datetime import datetime

        runtime["last_key_time"] = datetime.now().isoformat()
        hass.bus.async_fire(f"{DOMAIN}_key_updated")
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: api.access_token,
                CONF_REFRESH_TOKEN: api.refresh_token,
            },
        )
        return {"key": key_hex, "iv": random_value}
    except AuthenticationError as err:
        runtime["last_error"] = str(err)
        _LOGGER.error("refresh_key failed: %s", err)
        # The access token is expired and could not be refreshed: surface a
        # reauth form so the user can log in again (HACS review 2026-12-14).
        if err.needs_reauth:
            _LOGGER.warning("token expired; starting reauth flow for %s", entry.entry_id)
            entry.async_start_reauth(hass)
        return None
    except (CloudError, NetworkError, ValueError) as err:
        runtime["last_error"] = str(err)
        _LOGGER.error("refresh_key failed: %s", err)
        return None


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, SERVICE_REFRESH_KEY)
    return unloaded
