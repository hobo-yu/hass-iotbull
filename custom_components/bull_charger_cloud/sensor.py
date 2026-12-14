"""Sensors for Bull Charger Cloud: key state, last refresh, error."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DN, DOMAIN


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up sensors."""
    runtime = hass.data[DOMAIN][entry.entry_id]
    dn = entry.data.get(CONF_DN, "")
    async_add_entities(
        [
            KeyStateSensor(runtime, entry, dn),
            LastKeyRefreshSensor(runtime, entry, dn),
            CloudErrorSensor(runtime, entry, dn),
        ]
    )


class _BaseSensor(SensorEntity):
    _attr_should_poll = False

    def __init__(self, runtime, entry, dn) -> None:
        self._runtime = runtime
        self._attr_device_info = {
            "identifiers": {(DOMAIN, dn)},
            "name": f"公牛充电桩 {dn}",
            "manufacturer": "BULL",
        }

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self.hass.bus.async_listen(
                f"{DOMAIN}_key_updated", self._handle_update
            )
        )

    @callback
    def _handle_update(self, event) -> None:
        self.async_write_ha_state()


class KeyStateSensor(_BaseSensor):
    _attr_name = "BLE 密钥状态"
    _attr_icon = "mdi:key-change"

    def __init__(self, runtime, entry, dn) -> None:
        super().__init__(runtime, entry, dn)
        self._attr_unique_id = f"{dn}_ble_key_state"

    @property
    def state(self):
        # Do not expose any part of the key in entity state (HACS review
        # 2026-12-14); the timestamp is available on the sibling sensor.
        key = self._runtime.get("key")
        if key:
            return "已获取"
        if self._runtime.get("last_error"):
            return "获取失败"
        return "未获取（使用 C3 缓存密钥）"


class LastKeyRefreshSensor(_BaseSensor):
    _attr_name = "上次获取密钥时间"
    _attr_icon = "mdi:clock-outline"

    def __init__(self, runtime, entry, dn) -> None:
        super().__init__(runtime, entry, dn)
        self._attr_unique_id = f"{dn}_last_key_time"

    @property
    def state(self):
        return self._runtime.get("last_key_time") or "从未"


class CloudErrorSensor(_BaseSensor):
    _attr_name = "云端错误"
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, runtime, entry, dn) -> None:
        super().__init__(runtime, entry, dn)
        self._attr_unique_id = f"{dn}_cloud_error"

    @property
    def state(self):
        return self._runtime.get("last_error") or "无"
