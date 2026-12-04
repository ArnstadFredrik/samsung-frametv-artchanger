"""Per-TV status sensor for the Samsung Frame TV Art Changer.

Exposes one sensor per configured TV with state ``off`` / ``on`` / ``art`` /
``unknown`` so automations and dashboards can react to whether the Frame is
currently showing artwork. Attributes carry the raw snapshot details.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one status sensor per configured TV."""
    stored = hass.data[DOMAIN][entry.entry_id]
    service = stored["service"]
    settings = stored["settings"]

    entities = [FrameTVStatusSensor(service, tv_ip, entry) for tv_ip in settings.tv_ips]
    async_add_entities(entities, update_before_add=True)


class FrameTVStatusSensor(SensorEntity):
    """Reports the current TV state: off / on / art / unknown."""

    _attr_should_poll = True
    _attr_icon = "mdi:television-classic"

    def __init__(self, service: Any, tv_ip: str, entry: ConfigEntry) -> None:
        self._service = service
        self._tv_ip = tv_ip
        self._entry = entry
        self._state: Optional[str] = None
        self._attrs: Dict[str, Any] = {}
        self._attr_unique_id = f"{entry.entry_id}_tv_status_{tv_ip}"
        self._attr_name = f"Frame TV {tv_ip} Status"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, f"tv-{tv_ip}")},
            "name": f"Samsung Frame TV ({tv_ip})",
            "manufacturer": "Samsung",
            "model": "The Frame",
        }

    @property
    def native_value(self) -> Optional[str]:
        return self._state

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return dict(self._attrs)

    async def async_update(self) -> None:
        try:
            result = await self.hass.async_add_executor_job(
                lambda: self._service.tv_status(tv_ips=[self._tv_ip])
            )
        except Exception as exc:  # noqa: BLE001 - keep the entity alive
            _LOGGER.warning("Frame TV status update failed for %s: %s", self._tv_ip, exc)
            self._state = "unknown"
            self._attrs = {"error": str(exc)[:200]}
            return

        tvs = result.get("tvs") or {}
        info = tvs.get(self._tv_ip) or {}
        self._state = info.get("state") or "unknown"
        attrs = {key: value for key, value in info.items() if key != "state"}
        attrs["tv_ip"] = self._tv_ip
        self._attrs = attrs
