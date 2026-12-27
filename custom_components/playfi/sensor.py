"""Sensor entities: the stereo pair / multichannel zone a Play-Fi speaker belongs
to, device telemetry, and the local-media stream format last sent to a speaker."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfDataRate
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import LocalMediaTrack, PlayFiCoordinator, pair_key
from .entity import PlayFiEntity, async_add_per_device
from .localmedia import ResyncStatus
from .localmedia_prepare import AudioInput
from .protocol import PlayFiDevice

NONE = "None"

# Playback from verified signals only (live 2026-11-01): an aux-zone source shares its
# input (extin), a device that receives a stream has the source's IP in `paired` and a
# `remoteport`. The raw pstate is NOT reliable for "playing": an idle speaker reported 2.
PLAY_STATES = ("idle", "sharing", "playing", "paused")
# netif values: wired and wireless-5g seen live; wireless-2g assumed for 2.4 GHz.
CONNECTIONS = ("wired", "wireless-5g", "wireless-2g")


def _rssi(device: PlayFiDevice) -> int | None:
    """Wi-Fi signal level as announced (live 3-4 on 5 GHz); none for wired devices."""
    if _connection(device) == "wired":
        return None
    try:
        return int(device.fields.get("rssi", ""))
    except ValueError:
        return None


def _connection(device: PlayFiDevice) -> str | None:
    """netif without the network name: wired / wireless-5g / ... (live data)."""
    value = str(device.fields.get("netif", "")).split("$", 1)[0].strip()
    return value or None


def _play_state(device: PlayFiDevice) -> str:
    if device.aux_input:
        return "sharing"
    if device.paired_ip and str(device.fields.get("remoteport", "")).strip():
        # pstate 2 = paused, but only trusted while a track is announced (app streaming).
        if device.meta("trackname") and device.pstate == "2":
            return "paused"
        return "playing"
    return "idle"


@dataclass(frozen=True, kw_only=True)
class PlayFiSensorDescription(SensorEntityDescription):
    value_fn: Callable[[PlayFiDevice], Any]
    attributes_fn: Callable[[PlayFiDevice], dict[str, Any]] | None = None
    include_fn: Callable[[PlayFiDevice], bool] | None = None


TELEMETRY = (
    PlayFiSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        # A 0-5 style level, not dBm, so no signal_strength device class.
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_rssi,
        include_fn=lambda device: (_connection(device) or "wired") != "wired",
    ),
    PlayFiSensorDescription(
        key="connection",
        translation_key="connection",
        device_class=SensorDeviceClass.ENUM,
        options=list(CONNECTIONS),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_connection,
    ),
    PlayFiSensorDescription(
        key="play_state",
        translation_key="play_state",
        device_class=SensorDeviceClass.ENUM,
        options=list(PLAY_STATES),
        value_fn=_play_state,
        attributes_fn=lambda device: {"pstate": device.fields.get("pstate")},
    ),
)

# Channel codes seen in the multichannel announce field (l/r live-verified on a stereo pair).
CHANNELS = {"l": "left", "r": "right", "rl": "rear left", "rr": "rear right"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_per_device(entry, async_add_entities, StereoPairSensor)
    async_add_per_device(entry, async_add_entities, SpotifyGroupSensor)
    async_add_per_device(entry, async_add_entities, MediaFormatSensor)
    async_add_per_device(entry, async_add_entities, MediaBitrateSensor)
    async_add_per_device(entry, async_add_entities, MediaResyncSensor)
    async_add_per_device(
        entry,
        async_add_entities,
        lambda coordinator, deviceid: MediaFormatSensor(coordinator, deviceid, source=True),
    )
    async_add_per_device(
        entry,
        async_add_entities,
        lambda coordinator, deviceid: MediaBitrateSensor(coordinator, deviceid, source=True),
    )
    for description in TELEMETRY:
        async_add_per_device(
            entry,
            async_add_entities,
            lambda coordinator, deviceid, d=description: TelemetrySensor(coordinator, deviceid, d),
            description.include_fn,
        )

    # One device per stereo pair, so it can be picked as a whole (e.g. as aux-zone member).
    coordinator = entry.runtime_data
    added: set[str] = set()

    @callback
    def _add_new_pairs() -> None:
        new = [key for key in coordinator.stereo_pairs if key not in added]
        added.update(new)
        if new:
            async_add_entities(
                entity
                for key in new
                for entity in (
                    PairSpeakersSensor(coordinator, key),
                    PairMediaFormatSensor(coordinator, key),
                    PairMediaBitrateSensor(coordinator, key),
                    PairMediaResyncSensor(coordinator, key),
                    PairMediaFormatSensor(coordinator, key, source=True),
                    PairMediaBitrateSensor(coordinator, key, source=True),
                )
            )

    _add_new_pairs()
    entry.async_on_unload(coordinator.async_add_listener(_add_new_pairs))


class StereoPairSensor(PlayFiEntity, SensorEntity):
    """Name of the stereo pair (Play-Fi multichannel zone) this speaker is part of."""

    _attr_translation_key = "stereo_pair"

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-stereo_pair"

    @property
    def native_value(self) -> str | None:
        device = self._device
        if device is None:
            return None
        return device.zone_name or NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        device = self._device
        if device is None or not device.zone_name:
            return None
        devices = self.coordinator.devices
        members = self.coordinator.stereo_pairs.get(pair_key(device), [])
        return {
            "channel": CHANNELS.get(device.zone_channel, device.zone_channel),
            "members": [devices[i].name for i in members if i in devices],
        }


class SpotifyGroupSensor(PlayFiEntity, SensorEntity):
    """Name of the Spotify group this speaker is in (read from the announces)."""

    _attr_translation_key = "spotify_group"

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-spotify_group"

    def _group(self) -> tuple[str, dict] | None:
        for leader, group in self.coordinator.spotify_groups.items():
            if self._deviceid in group["members"]:
                return leader, group
        return None

    @property
    def native_value(self) -> str | None:
        if self._device is None:
            return None
        found = self._group()
        return (found[1]["name"] or NONE) if found else NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        found = self._group()
        if found is None:
            return None
        leader, group = found
        devices = self.coordinator.devices
        return {
            "leader": devices[leader].name if leader in devices else leader,
            "members": [devices[i].name for i in group["members"] if i in devices],
        }


class PairSpeakersSensor(CoordinatorEntity[PlayFiCoordinator], SensorEntity):
    """The speakers of a stereo pair and their channels; lives on the pair's own device."""

    _attr_has_entity_name = True
    _attr_translation_key = "pair_speakers"

    def __init__(self, coordinator: PlayFiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{DOMAIN}-{key}-speakers"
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
    def native_value(self) -> str | None:
        devices = self.coordinator.devices
        parts = []
        for deviceid in self.coordinator.stereo_pairs.get(self._key, []):
            device = devices.get(deviceid)
            if device is None:
                continue
            channel = CHANNELS.get(device.zone_channel, device.zone_channel)
            parts.append(f"{device.name} ({channel})" if channel else device.name)
        return ", ".join(parts) or None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Speakers the pair's name lists but that left it (app: "Missing 1 Speaker")."""
        missing = self.coordinator.pair_missing(self._key)
        if not missing:
            return None
        devices = self.coordinator.devices
        return {"missing": [devices[i].name if i in devices else i for i in missing]}


class TelemetrySensor(PlayFiEntity, SensorEntity):
    """A value read straight from the device's status broadcast."""

    entity_description: PlayFiSensorDescription

    def __init__(
        self, coordinator: PlayFiCoordinator, deviceid: str, description: PlayFiSensorDescription
    ) -> None:
        super().__init__(coordinator, deviceid)
        self.entity_description = description
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-{description.key}"

    @property
    def native_value(self) -> Any:
        device = self._device
        return self.entity_description.value_fn(device) if device else None

    @property
    def options(self) -> list[str] | None:
        """Enum options; a value the devices report but we have not seen yet is added."""
        options = self.entity_description.options
        if options is None:
            return None
        value = self.native_value
        return [*options, value] if value is not None and value not in options else list(options)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        device = self._device
        if device is None or self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(device)


class _MediaQualityValues:
    """Share source and stream measurements across device and pair sensors."""

    _is_bitrate = False
    _source: bool

    def _quality_key(self) -> str:
        prefix = "media_source" if self._source else "media"
        return f"{prefix}_{'bitrate' if self._is_bitrate else 'format'}"

    def _active_track(self) -> LocalMediaTrack | None:
        raise NotImplementedError

    @property
    def native_value(self) -> str | float | None:
        attrs = self.extra_state_attributes
        if attrs is None:
            return None
        if self._is_bitrate:
            bitrate = attrs["average_bitrate"]
            return round(bitrate / 1000, 1) if bitrate is not None else None
        fields = [attrs["codec"], f"{attrs['sample_rate'] / 1000:g} kHz"]
        if attrs["bit_depth"] is not None:
            fields.append(f"{attrs['bit_depth']} bits")
        fields.append(f"{attrs['channels']} channels")
        return " · ".join(fields)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        track = self._active_track()
        if track is None:
            return None
        info = track.source_info if self._source and track.source_info is not None else track.info
        if info is None:
            return None
        codec, container, depth = "FLAC", "FLAC", info.bitdepth
        if isinstance(info, AudioInput):
            codec = "PCM" if info.demuxer == "wav" else info.codec.upper()
            container = {"wav": "WAV", "mov": "M4A", "aac": "ADTS", "mp3": "MP3"}[info.demuxer]
            depth = info.source_bitdepth
        attrs = {
            "codec": codec,
            "sample_rate": info.samplerate,
            "bit_depth": depth,
            "channels": info.channels,
            "hi_res": info.hires,
            "average_bitrate": info.average_bitrate,
            "bitrate_type": "average_file",
            "includes_metadata": True,
        }
        if self._source:
            attrs["container"] = container
        return attrs


def _active_quality_track(coordinator: PlayFiCoordinator, deviceid: str) -> LocalMediaTrack | None:
    queue = coordinator.local_media_queue(deviceid)
    if queue is not None and queue.pending:
        return None
    return coordinator.active_local_media(deviceid)


class MediaFormatSensor(_MediaQualityValues, PlayFiEntity, SensorEntity):
    """Format of the active local file or the FLAC used by this speaker."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: PlayFiCoordinator, deviceid: str, *, source: bool = False
    ) -> None:
        super().__init__(coordinator, deviceid)
        self._source = source
        self._attr_translation_key = self._quality_key()
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-{self._attr_translation_key}"

    def _active_track(self) -> LocalMediaTrack | None:
        return _active_quality_track(self.coordinator, self._deviceid)


class _BitrateQuality:
    _is_bitrate = True
    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfDataRate.KILOBITS_PER_SECOND


class MediaBitrateSensor(_BitrateQuality, MediaFormatSensor):
    """Average file bitrate for this speaker's active local playback."""


class PairMediaFormatSensor(
    _MediaQualityValues, CoordinatorEntity[PlayFiCoordinator], SensorEntity
):
    """Format of the active local file or the FLAC used by a stereo pair."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: PlayFiCoordinator, key: str, *, source: bool = False) -> None:
        super().__init__(coordinator)
        self._key = key
        self._source = source
        self._attr_translation_key = self._quality_key()
        self._attr_unique_id = f"{DOMAIN}-{key}-{self._attr_translation_key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            name=coordinator.pair_name(key),
            manufacturer="DTS Play-Fi",
            model="Stereo pair",
        )

    @property
    def available(self) -> bool:
        return super().available and self._key in self.coordinator.stereo_pairs

    def _active_track(self) -> LocalMediaTrack | None:
        for deviceid in self.coordinator.stereo_pairs.get(self._key, []):
            if track := _active_quality_track(self.coordinator, deviceid):
                return track
        return None


class PairMediaBitrateSensor(_BitrateQuality, PairMediaFormatSensor):
    """Average file bitrate for this stereo pair's active local playback."""


class _MediaResyncValues:
    _attr_translation_key = "media_resync_events"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:sync-alert"

    def _resync_status(self) -> ResyncStatus | None:
        raise NotImplementedError

    @property
    def native_value(self) -> int | None:
        status = self._resync_status()
        return status.count if status is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        status = self._resync_status()
        if status is not None and status.last_reported_at is not None:
            return {"last_reported_at": status.last_reported_at.isoformat()}
        return None


class MediaResyncSensor(_MediaResyncValues, PlayFiEntity, SensorEntity):
    """Number of reports received by the active sender for this speaker."""

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-media_resync_events"

    def _resync_status(self) -> ResyncStatus | None:
        return self.coordinator.local_media_resync_status(self._deviceid)


class PairMediaResyncSensor(_MediaResyncValues, CoordinatorEntity[PlayFiCoordinator], SensorEntity):
    """The shared sender's resync reports, displayed once on the stereo pair."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PlayFiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{DOMAIN}-{key}-media_resync_events"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            name=coordinator.pair_name(key),
            manufacturer="DTS Play-Fi",
            model="Stereo pair",
        )

    @property
    def available(self) -> bool:
        return super().available and self._key in self.coordinator.stereo_pairs

    def _resync_status(self) -> ResyncStatus | None:
        for deviceid in self.coordinator.stereo_pairs.get(self._key, []):
            if (status := self.coordinator.local_media_resync_status(deviceid)) is not None:
                return status
        return None
