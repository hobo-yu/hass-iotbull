"""Button: re-derive the BLE key from the account (for account change / key expiry)."""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import async_refresh_key
from .const import CONF_DN, DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([RefreshKeyButton(hass, entry)])


class RefreshKeyButton(ButtonEntity):
    _attr_name = "重新获取 BLE 密钥"
    _attr_icon = "mdi:key-arrow-right"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry = entry
        dn = entry.data.get(CONF_DN, "")
        self._attr_unique_id = f"{dn}_refresh_key"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, dn)},
            "name": f"公牛充电桩 {dn}",
            "manufacturer": "BULL",
        }

    async def async_press(self) -> None:
        """Run the cloud key derivation and push to C3."""
        result = await async_refresh_key(self.hass, self._entry)
        if result:
            # Never log the key, IV or cipher (HACS review 2026-12-14).
            _LOGGER.info("BLE key refreshed")
        else:
            _LOGGER.error("BLE key refresh failed; see sensor 云端错误")
        # Notify sensors to refresh their state
        self.hass.bus.async_fire(f"{DOMAIN}_key_updated")
