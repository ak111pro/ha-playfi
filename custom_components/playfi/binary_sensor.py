"""Binary sensor: is this device part of an open aux zone (as source or as member)?

Live announce data: the source reports the shared input in `extin` ("off" when closed),
members report the source's IP in `paired` (the phone's IP there while the app streams
to the speaker does not count).
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import PlayFiCoordinator
from .entity import PlayFiEntity, async_add_per_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_per_device(entry, async_add_entities, AuxZoneSensor)
    async_add_per_device(entry, async_add_entities, UpdateRunningSensor)


class AuxZoneSensor(PlayFiEntity, BinarySensorEntity):
    """On while the device shares its input in an aux zone or plays one."""

    _attr_translation_key = "aux_zone"

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-aux_zone"

    @property
    def is_on(self) -> bool | None:
        device = self._device
        if device is None:
            return None
        return bool(device.aux_input or self.coordinator.aux_source_of(device))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        device = self._device
        if device is None:
            return None
        devices = self.coordinator.devices
        if device.aux_input:
            return {
                "role": "source",
                "input": device.aux_input,
                "members": [
                    devices[i].name for i in self.coordinator.aux_zone_members(self._deviceid)
                ],
            }
        source = self.coordinator.aux_source_of(device)
        if source is not None:
            return {"role": "member", "source": source.name}
        return None


class UpdateRunningSensor(PlayFiEntity, BinarySensorEntity):
    """On while the device installs a firmware update (announce field inupdate != 0)."""

    _attr_translation_key = "update_running"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-update_running"

    @property
    def is_on(self) -> bool | None:
        device = self._device
        if device is None or "inupdate" not in device.fields:
            return None
        return str(device.fields["inupdate"]).strip() not in ("", "0")
