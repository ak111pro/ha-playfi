"""Event entity: an aux zone was opened or closed on a source device (any speaker or the TV).

Fires from the announced state (`extin` on the source), whoever made the change. The
`initiator` attribute tells HA's own open/close/re-sync apart from changes made elsewhere
(the Play-Fi app, the TV itself), so an automation can react only to the latter.
"""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import PlayFiCoordinator
from .entity import PlayFiEntity, async_add_per_device

EVENT_OPENED = "opened"
EVENT_CLOSED = "closed"
INITIATOR_HA = "home_assistant"
INITIATOR_EXTERNAL = "external"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    # Every device can be a source (TV or any speaker's own input), so every device gets the
    # event right away. A filter on "shares an input right now" left speakers without it
    # after a restart while they were not sharing (registry entries stayed unavailable).
    async_add_per_device(entry, async_add_entities, AuxZoneEvent)


class AuxZoneEvent(PlayFiEntity, EventEntity):
    """`opened` / `closed` each time the source starts or stops sharing its input."""

    _attr_translation_key = "aux_zone_event"
    _attr_event_types = [EVENT_OPENED, EVENT_CLOSED]

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-aux_zone_event"
        device = self._device
        self._input = device.aux_input if device else ""
        self._members = self._member_names()

    def _member_names(self) -> list[str]:
        devices = self.coordinator.devices
        return [devices[i].name for i in self.coordinator.aux_zone_members(self._deviceid)]

    @callback
    def _handle_coordinator_update(self) -> None:
        device = self._device
        if device is None:
            # Not in this update (missed a poll): keep the last state, fire nothing.
            super()._handle_coordinator_update()
            return
        new_input = device.aux_input
        members = self._member_names()
        if new_input and self._input:
            # While open, remember every member seen: on a close the members usually
            # announce leaving one by one before the source stops sharing.
            self._members = list(dict.fromkeys([*self._members, *members]))
        if bool(new_input) != bool(self._input):
            initiator = (
                INITIATOR_HA
                if self.coordinator.aux_changed_by_ha(self._deviceid)
                else INITIATOR_EXTERNAL
            )
            self._trigger_event(
                EVENT_OPENED if new_input else EVENT_CLOSED,
                {
                    "initiator": initiator,
                    "input": new_input or self._input,
                    # On close: the members the zone had (they may already have left).
                    "members": members if new_input else self._members,
                },
            )
            self._members = members if new_input else []
        self._input = new_input
        super()._handle_coordinator_update()
