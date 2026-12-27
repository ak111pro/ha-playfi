"""Number entities: volume of a Play-Fi speaker or stereo pair, and each device's sync delay."""

from __future__ import annotations

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import PlayFiCoordinator
from .entity import PlayFiEntity, async_add_per_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_per_device(entry, async_add_entities, SpeakerVolume)
    async_add_per_device(entry, async_add_entities, SyncDelay)

    # One volume per stereo pair (on the pair's own device), like PairSpeakersSensor.
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _add_new_pairs() -> None:
        new = [key for key in coordinator.stereo_pairs if key not in added]
        added.update(new)
        if new:
            async_add_entities(PairVolume(coordinator, key) for key in new)

    _add_new_pairs()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_pairs))

    # Zone share: one per single device / source and one per stereo pair (a pair's speakers
    # have none of their own; one is added when a speaker leaves its pair).
    shares: set[str] = set()

    @callback
    def _add_zone_shares() -> None:
        new: list[NumberEntity] = []
        for deviceid, device in coordinator.devices.items():
            if not device.zone_name and deviceid not in shares:
                shares.add(deviceid)
                new.append(DeviceZoneShare(coordinator, deviceid))
        for key in coordinator.stereo_pairs:
            if key not in shares:
                shares.add(key)
                new.append(PairZoneShare(coordinator, key))
        if new:
            async_add_entities(new)

    _add_zone_shares()
    entry.async_on_unload(coordinator.async_add_listener(_add_zone_shares))


class _VolumeNumber(NumberEntity):
    """Shared volume-number shape: absolute 0-100, shown as a slider."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1


class SpeakerVolume(PlayFiEntity, _VolumeNumber):
    """Set this speaker's volume; state follows what the speaker announces."""

    _attr_translation_key = "volume"

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-volume"

    @property
    def native_value(self) -> float | None:
        device = self._device
        return self.coordinator.volume_of(self._deviceid) if device else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_volume(self._deviceid, int(value))


class PairVolume(CoordinatorEntity[PlayFiCoordinator], _VolumeNumber):
    """A stereo pair's volume (one frame per member); lives on the pair's own device."""

    _attr_has_entity_name = True
    _attr_translation_key = "volume"

    def __init__(self, coordinator: PlayFiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{DOMAIN}-{key}-volume"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            name=coordinator.pair_name(key),
            manufacturer="DTS Play-Fi",
            model="Stereo pair",
        )

    @property
    def available(self) -> bool:
        return super().available and self._key in self.coordinator.stereo_pairs

    @property
    def native_value(self) -> float | None:
        return self.coordinator.pair_volume(self._key)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_pair_volume(self._key, int(value))


class SyncDelay(PlayFiEntity, NumberEntity):
    """Extra audio delay of this device (the app's Sync Helper); follows the announce."""

    _attr_translation_key = "sync_delay"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS
    _attr_native_min_value = 0
    # Observed in the app: 140 and 270 ms. 1000 ms leaves room without allowing absurd values.
    _attr_native_max_value = 1000
    _attr_native_step = 10
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-sync_delay"

    @property
    def native_value(self) -> float | None:
        device = self._device
        return device.dsp_delay if device else None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_dsp_delay(self._deviceid, int(value))


class _ZoneShare(RestoreNumber):
    """Share (%) of an aux zone's level this unit plays at (zone slider on the source's player).

    Kept by HA (the speakers know nothing of it), restored after a restart.
    """

    _attr_translation_key = "zone_share"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_mode = NumberMode.SLIDER
    _key: str
    coordinator: PlayFiCoordinator

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self.coordinator.restore_unit_share(self._key, int(last.native_value))

    @property
    def native_value(self) -> float | None:
        return self.coordinator.unit_share(self._key)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_unit_share(self._key, int(value))


class DeviceZoneShare(PlayFiEntity, _ZoneShare):
    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._key = deviceid
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-zone_share"

    @property
    def available(self) -> bool:
        device = self._device
        return super().available and device is not None and not device.zone_name


class PairZoneShare(CoordinatorEntity[PlayFiCoordinator], _ZoneShare):
    _attr_has_entity_name = True

    def __init__(self, coordinator: PlayFiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{DOMAIN}-{key}-zone_share"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            name=coordinator.pair_name(key),
            manufacturer="DTS Play-Fi",
            model="Stereo pair",
        )

    @property
    def available(self) -> bool:
        return super().available and self._key in self.coordinator.stereo_pairs
