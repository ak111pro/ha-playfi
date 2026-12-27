"""Switches: aux zone volume-ratio follow, and per-device hi-res permission for local media."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import PlayFiCoordinator
from .entity import PlayFiEntity, async_add_per_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_per_device(entry, async_add_entities, KeepZoneRatio)  # every device can be a source
    async_add_per_device(entry, async_add_entities, HiResSwitch)


class KeepZoneRatio(PlayFiEntity, SwitchEntity, RestoreEntity):
    """On: after the source's volume changed outside HA (e.g. the TV remote), HA sets the
    members back to their Zone shares. Off: the source's own volume logic stays in charge.

    Only HA keeps the ratio; while HA is not running the source always uses its own logic.
    """

    _attr_translation_key = "keep_zone_ratio"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-keep_zone_ratio"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == STATE_OFF:
            self.coordinator.set_zone_follow(self._deviceid, False)

    @property
    def is_on(self) -> bool:
        return self.coordinator.zone_follow(self._deviceid)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_zone_follow(self._deviceid, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_zone_follow(self._deviceid, False)
        self.async_write_ha_state()


class HiResSwitch(PlayFiEntity, SwitchEntity):
    """Allow hi-res local media streams on this speaker (user decision).

    Not every Play-Fi speaker can consume a hi-res stream: in live tests one TV
    answered a 96 kHz/24 bit stream with continuous resync errors, while the same
    file at 44.1 kHz/16 bit played fine. The speaker never reports its
    capabilities on the wire, so the user records per speaker what it can take.
    play_local_media refuses hi-res files for devices whose switch is off; the switch
    state is persisted in the config entry options.
    """

    _attr_translation_key = "local_media_hi_res"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-local_media_hi_res"

    @property
    def is_on(self) -> bool:
        return self.coordinator.hires_enabled(self._deviceid)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_hires_enabled(self._deviceid, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_hires_enabled(self._deviceid, False)
        self.async_write_ha_state()
