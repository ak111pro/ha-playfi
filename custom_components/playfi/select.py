"""Select entity: group membership per Play-Fi device."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import PlayFiCoordinator
from .entity import PlayFiEntity, async_add_per_device

NONE = "None"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_per_device(entry, async_add_entities, GroupSelect)


class GroupSelect(PlayFiEntity, SelectEntity):
    """Pick which Play-Fi group this speaker belongs to."""

    _attr_translation_key = "group"

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-group"

    @property
    def options(self) -> list[str]:
        return [NONE, *self.coordinator.known_groups]

    @property
    def current_option(self) -> str | None:
        device = self._device
        if device is None:
            return None
        return device.group.get("name") or NONE

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_change_group(
            self._deviceid, None if option == NONE else option
        )
