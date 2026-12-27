"""Button entity: swap left and right of a stereo pair (on the pair's own device)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import PlayFiCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _add_new_pairs() -> None:
        new = [key for key in coordinator.stereo_pairs if key not in added]
        added.update(new)
        if new:
            async_add_entities(SwapChannelsButton(coordinator, key) for key in new)

    _add_new_pairs()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_pairs))


class SwapChannelsButton(CoordinatorEntity[PlayFiCoordinator], ButtonEntity):
    """Swap left and right; available only while both speakers are in the pair."""

    _attr_has_entity_name = True
    _attr_translation_key = "swap_channels"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlayFiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{DOMAIN}-{key}-swap_channels"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            name=coordinator.pair_name(key),
            manufacturer="DTS Play-Fi",
            model="Stereo pair",
        )

    @property
    def available(self) -> bool:
        return super().available and len(self.coordinator.stereo_pairs.get(self._key, [])) >= 2

    async def async_press(self) -> None:
        await self.coordinator.async_swap_pair(self._key)
