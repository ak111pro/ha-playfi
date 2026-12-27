"""Media players: one per single speaker / source device and one per stereo pair.

A speaker that is part of a stereo pair has no player of its own (the pair's player stands
for both); its player is removed when it joins a pair and added again when it leaves.

Join / Unjoin manage a source device's shared input or a standalone speaker's local playback zone.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime
import ipaddress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.components.media_player.const import RepeatMode
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import PlayFiConfigEntry
from .const import DOMAIN
from .coordinator import (
    KNOWN_AUX_INPUTS,
    LocalMediaProgress,
    LocalMediaQueueSnapshot,
    PlayFiCoordinator,
    PlayFiError,
    pair_key,
)
from .dlna_media import DLNA_DOMAIN, DlnaTrack, loaded_dlna_servers, supported_dlna_audio
from .entity import PlayFiEntity, pair_device_info
from .localmedia_prepare import LOCAL_AUDIO_MIME_TYPES
from .localplaylist import PLAYLIST_SUFFIXES
from .protocol import (
    TRANSPORT_NEXT,
    TRANSPORT_PAUSE,
    TRANSPORT_PLAY,
    TRANSPORT_PREVIOUS,
    TRANSPORT_REPEAT_CYCLE,
    TRANSPORT_REPEAT_OFF,
    TRANSPORT_REPEAT_ON,
    TRANSPORT_SHUFFLE_OFF,
    TRANSPORT_SHUFFLE_ON,
    TRANSPORT_SHUFFLE_TOGGLE,
    PlayFiDevice,
)

_SPEAKER_FEATURES = (
    MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.GROUPING
)
_SOURCE_FEATURES = MediaPlayerEntityFeature.GROUPING
# Shuffle/repeat, offered for the sources they were verified with (live 2026-11-04):
# Spotify follows the absolute codes 0-3 (repeat on = all, no repeat-one code); the app's local
# player and DLNA playback ignore 0-3 and only follow the toggle 8 and the repeat cycle 9
# (off -> all -> one).
_TRACK_FEATURES = MediaPlayerEntityFeature.SHUFFLE_SET | MediaPlayerEntityFeature.REPEAT_SET
_ABSOLUTE_SOURCES = {"spotify_media"}
_CYCLE_SOURCES = {"local_media", "dlna_media"}  # DLNA verified 2026-11-04 (8 / 9 cycle)
_REPEAT_CYCLE = [RepeatMode.OFF, RepeatMode.ALL, RepeatMode.ONE]
_LOCAL_MEDIA_ROOT = media_source.generate_media_source_id(media_source.DOMAIN, "")
_DLNA_MEDIA_ROOT = media_source.generate_media_source_id(DLNA_DOMAIN, "")
_PLAYLIST_MIME_TYPES = {
    "application/mpegurl",
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
}

_IMAGE_MAGIC = {
    b"\x89PNG": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF8": "image/gif",
}


def _local_media_mime_types(identifier: str | None) -> Collection[str]:
    suffix = Path(identifier or "").suffix.lower()
    if suffix in PLAYLIST_SUFFIXES:
        return _PLAYLIST_MIME_TYPES
    return LOCAL_AUDIO_MIME_TYPES.get(suffix, ())


def _is_private(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def _image_type(content: bytes) -> str | None:
    """Image type from the first bytes (the app's server labels covers application/json)."""
    for magic, content_type in _IMAGE_MAGIC.items():
        if content.startswith(magic):
            return content_type
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


_SKIP = {
    "NEXT": MediaPlayerEntityFeature.NEXT_TRACK,
    "PREVIOUS": MediaPlayerEntityFeature.PREVIOUS_TRACK,
}

AIRPLAY_SENDER_NAME = "cliairplay"

# Port of the speaker's own web server (serves e.g. AirPlay cover art for relative image paths).
SPEAKER_HTTP_PORT = 8081

# msource values -> readable source names; unknown "foo_bar_media" -> "Foo Bar".
_SOURCE_NAMES = {
    "local_media": "Play-Fi app",
    "spotify_media": "Spotify",
    "airplay_media": "AirPlay",
    "dlna_media": "DLNA",
}


def source_name(msource: str) -> str | None:
    key = msource.strip().lower()
    if not key or key in ("none", "idle"):
        return None
    if key in _SOURCE_NAMES:
        return _SOURCE_NAMES[key]
    return key.removesuffix("_media").replace("_", " ").title() or None


def _is_source(device: PlayFiDevice) -> bool:
    return bool(device.aux_input) or str(device.fields.get("partnerid", "")) in KNOWN_AUX_INPUTS


def _state(device: PlayFiDevice | None, in_aux_zone: bool) -> MediaPlayerState | None:
    """Aux zone = playing; else playing/paused from pstate (1/2) while a track is announced.

    A raw pstate alone is not trusted: idle speakers report 2 or nothing at times.
    """
    if device is None:
        return None
    if in_aux_zone:
        return MediaPlayerState.PLAYING
    if device.meta("trackname"):
        if device.pstate == "1":
            return MediaPlayerState.PLAYING
        if device.pstate == "2":
            return MediaPlayerState.PAUSED
    return MediaPlayerState.IDLE


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlayFiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    speakers: dict[str, SpeakerPlayer] = {}
    pairs: set[str] = set()

    @callback
    def _sync() -> None:
        new: list[MediaPlayerEntity] = []
        for deviceid, device in coordinator.devices.items():
            paired = bool(device.zone_name)
            if not paired and deviceid not in speakers:
                speakers[deviceid] = SpeakerPlayer(coordinator, deviceid)
                new.append(speakers[deviceid])
            elif paired and deviceid in speakers:
                player = speakers.pop(deviceid)
                if player.entity_id:
                    er.async_get(hass).async_remove(player.entity_id)
        for key in coordinator.stereo_pairs:
            if key not in pairs:
                pairs.add(key)
                new.append(PairPlayer(coordinator, key))
        if new:
            async_add_entities(new)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class _PlayFiPlayer(MediaPlayerEntity):
    """Shared player behaviour; subclasses say which device(s) they stand for."""

    _attr_translation_key = "player"
    _attr_media_content_type = MediaType.MUSIC
    _attr_media_image_remotely_accessible = False
    _base_features = _SPEAKER_FEATURES
    _shuffle: bool | None = None
    _repeat: RepeatMode | None = None
    _shuffle_track: str | None = None
    coordinator: PlayFiCoordinator

    @property
    def _main(self) -> PlayFiDevice | None:
        """The device whose announce describes what this player plays."""
        raise NotImplementedError

    @property
    def state(self) -> MediaPlayerState | None:
        main = self._main
        if self.coordinator.local_media_buffering(self._volume_ids()):
            return MediaPlayerState.BUFFERING
        queue = self._local_queue()
        if queue is not None:
            if queue.pending:
                return MediaPlayerState.PAUSED
            if main is not None and self.coordinator.local_media_zone(main.deviceid):
                # Linked receivers may never announce their own track or play state.
                if queue.paused:
                    return MediaPlayerState.PAUSED
                if self._local_progress() is not None:
                    return MediaPlayerState.PLAYING
                return MediaPlayerState.IDLE
        in_aux_zone = self._aux_source_id() is not None
        if (
            queue is None
            and main
            and not in_aux_zone
            and self.coordinator.local_stop_pending(main.deviceid)
        ):
            return MediaPlayerState.IDLE
        announced = _state(main, in_aux_zone)
        if queue is not None and self._local_progress() is not None:
            if announced == MediaPlayerState.IDLE:
                # The first audio can arrive before the first track announcement.
                return MediaPlayerState.PAUSED if queue.paused else MediaPlayerState.PLAYING
            if (
                queue.gapless_seek_restarting
                and not queue.paused
                and announced == MediaPlayerState.PAUSED
            ):
                # The gapless seek paused the old stream. Its announcement can
                # outlive the audio restart, so use confirmed sender progress.
                return MediaPlayerState.PLAYING
        return announced

    def _local_queue(self) -> LocalMediaQueueSnapshot | None:
        return next(
            (
                queue
                for deviceid in self._volume_ids()
                if (queue := self.coordinator.local_media_queue(deviceid)) is not None
            ),
            None,
        )

    def _local_progress(self) -> LocalMediaProgress | None:
        return next(
            (
                progress
                for deviceid in self._volume_ids()
                if (progress := self.coordinator.local_media_progress(deviceid)) is not None
            ),
            None,
        )

    @property
    def media_duration(self) -> int | None:
        progress = self._local_progress()
        return progress.duration if progress is not None else None

    @property
    def media_position(self) -> int | None:
        progress = self._local_progress()
        return progress.position if progress is not None else None

    @property
    def media_position_updated_at(self) -> datetime | None:
        progress = self._local_progress()
        return progress.updated_at if progress is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes: dict[str, Any] = {}
        if self._local_progress() is not None:
            attributes["media_position_estimated"] = True
        if queue := self._local_queue():
            attributes.update(
                local_queue_length=queue.length,
                local_queue_position=queue.position,
                local_queue_remaining=queue.remaining,
            )
        return attributes or None

    @property
    def media_title(self) -> str | None:
        if queue := self._local_queue():
            return queue.selected.title
        device = self._main
        title = device.meta("trackname") if device else ""
        # Music Assistant's AirPlay sender announces its own name as the track (live 2026-11-04).
        return None if not title or title.lower() == AIRPLAY_SENDER_NAME else title

    @property
    def media_artist(self) -> str | None:
        if queue := self._local_queue():
            return queue.selected.artist or None
        device = self._main
        return (device.meta("artist") or None) if device else None

    @property
    def media_album_name(self) -> str | None:
        if queue := self._local_queue():
            return queue.selected.album or None
        device = self._main
        return (device.meta("album") or None) if device else None

    @property
    def media_playlist(self) -> str | None:
        if self._local_queue() is not None:
            return None
        device = self._main
        return (device.meta("station") or None) if device else None

    @property
    def media_image_url(self) -> str | None:
        """Cover URL; relative paths point at the speaker's web server.

        Home Assistant fetches it server-side. The filters allow known Play-Fi and
        paired addresses, private addresses for DLNA covers, public IPs, and hostnames.
        """
        if self._local_queue() is not None:
            return None
        device = self._main
        url = device.meta("imageurl") if device else ""
        if not url or device is None:
            return None
        if "://" not in url:
            url = f"http://{device.ip}:{SPEAKER_HTTP_PORT}/{url.lstrip('/')}"
        try:
            parts = urlsplit(url)
            host = parts.hostname
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or not host:
            return None
        allowed = {d.ip for d in self.coordinator.devices.values() if d.ip}
        if device.paired_ip:
            allowed.add(device.paired_ip)
        if host in allowed:
            return url
        if self._track_key() == "dlna_media" and _is_private(host):
            # DLNA covers come from the media server on the LAN (e.g. a Plex host). Status
            # broadcasts only count from the speakers' own addresses (discovery sender check).
            return url
        try:
            return url if ipaddress.ip_address(host).is_global else None
        except ValueError:
            return url  # a host name (e.g. a streaming service's image CDN)

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = (
            self._base_features
            | MediaPlayerEntityFeature.PLAY_MEDIA
            | MediaPlayerEntityFeature.MEDIA_ENQUEUE
        )
        if media_source.DOMAIN in self.hass.config.top_level_components:
            features |= MediaPlayerEntityFeature.BROWSE_MEDIA
        if self._has_local_stream():
            # Local transport uses the owned sender, including on TV source players.
            # A queue can also have a paused selection before a sender exists.
            features |= (
                MediaPlayerEntityFeature.PLAY
                | MediaPlayerEntityFeature.PAUSE
                | MediaPlayerEntityFeature.STOP
                | MediaPlayerEntityFeature.NEXT_TRACK
                | MediaPlayerEntityFeature.PREVIOUS_TRACK
            )
            if self._local_queue() is not None:
                features |= _TRACK_FEATURES
            if any(
                self.coordinator.local_media_seekable(deviceid) for deviceid in self._volume_ids()
            ):
                features |= MediaPlayerEntityFeature.SEEK
            return features
        device = self._main
        if features & MediaPlayerEntityFeature.PLAY and device and device.meta("trackname"):
            if self._track_key() in _ABSOLUTE_SOURCES | _CYCLE_SOURCES:
                features |= _TRACK_FEATURES
            controls = device.transport_controls
            for name, feature in _SKIP.items():
                # Without a button list (local files from the app) offer them; the speaker
                # ignores what the source cannot do.
                if controls is None or controls.get(name):
                    features |= feature
        return features

    def _has_local_stream(self) -> bool:
        return self._local_queue() is not None or any(
            self.coordinator.active_local_media(i) for i in self._volume_ids()
        )

    def _playable_media_item(self, media_id: str) -> media_source.MediaSourceItem:
        """Parse one of the supported HA media providers."""
        item = media_source.MediaSourceItem.from_uri(self.hass, media_id, self.entity_id)
        if item.domain not in (media_source.DOMAIN, DLNA_DOMAIN):
            raise ValueError("Select Home Assistant local media or a DLNA server")
        return item

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse supported local media and DLNA through HA's Media browser."""
        media_id = media_content_id or _LOCAL_MEDIA_ROOT
        try:
            source = self._playable_media_item(media_id)
        except ValueError as err:
            raise BrowseError("Browse a Home Assistant local folder or DLNA server") from err

        def supported(child: BrowseMedia) -> bool:
            if source.domain == DLNA_DOMAIN:
                return supported_dlna_audio(
                    child.media_content_type, is_music=child.media_class == MediaClass.MUSIC
                )
            return child.media_content_type in _local_media_mime_types(child.media_content_id)

        item = await media_source.async_browse_media(
            self.hass,
            media_id,
            content_filter=supported,
        )
        if item.can_play and not supported(item):
            raise BrowseError("Select a supported audio file")
        if (
            not source.identifier
            and source.domain == media_source.DOMAIN
            and loaded_dlna_servers(self.hass)
        ):
            item.children = [
                *(item.children or []),
                BrowseMedia(
                    media_class=MediaClass.DIRECTORY,
                    media_content_id=_DLNA_MEDIA_ROOT,
                    media_content_type="directory",
                    title="DLNA Servers",
                    can_play=False,
                    can_expand=True,
                ),
            ]
        return item

    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        enqueue: MediaPlayerEnqueue | None = None,
        announce: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """Select local media using HA's play/replace/add/next queue semantics."""
        if enqueue not in (
            None,
            MediaPlayerEnqueue.PLAY,
            MediaPlayerEnqueue.REPLACE,
            MediaPlayerEnqueue.ADD,
            MediaPlayerEnqueue.NEXT,
        ):
            raise PlayFiError("Unsupported local-media enqueue mode")
        if announce:
            raise PlayFiError("Local media announcements are not supported")
        extra = kwargs.get("extra")
        if extra is None:
            extra = {}
        if not isinstance(extra, Mapping) or any(
            not isinstance(extra.get(key, ""), str) for key in ("title", "artist", "album")
        ):
            raise PlayFiError("Local media title, artist and album must be text")
        gapless = extra.get("gapless", False)
        if not isinstance(gapless, bool):
            raise PlayFiError("Local media gapless must be true or false")
        deviceids = self._volume_ids()
        if not deviceids:
            raise PlayFiError("The playback target is not available right now")
        if media_source.is_media_source_id(media_id):
            try:
                item = self._playable_media_item(media_id)
            except ValueError as err:
                raise PlayFiError(
                    "Select audio from HA's local media folders or a DLNA server"
                ) from err
            if item.domain == DLNA_DOMAIN:
                await self.coordinator.async_play_local_media(
                    deviceids,
                    DlnaTrack(media_id, self.entity_id, media_type),
                    trackname=extra.get("title", ""),
                    artist=extra.get("artist", ""),
                    album=extra.get("album", ""),
                    enqueue=enqueue,
                    gapless=gapless,
                )
                return
            source_mime_types = _local_media_mime_types(item.identifier)
            if not source_mime_types:
                raise PlayFiError("Select a supported local audio file or playlist")
            resolved = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            if resolved.path is None or resolved.mime_type not in source_mime_types:
                raise PlayFiError(
                    "The selected media is not a supported local audio file or playlist"
                )
            path = resolved.path
        else:
            path = Path(media_id)
        if path.suffix.lower() in PLAYLIST_SUFFIXES:
            if not path.is_absolute():
                raise PlayFiError(
                    "Use a local playlist media-source ID or an absolute allowed path"
                )
            if media_type not in {
                MediaType.MUSIC,
                MediaType.PLAYLIST,
                "audio",
                *_PLAYLIST_MIME_TYPES,
            }:
                raise PlayFiError("Media type does not match the local playlist")
            await self.coordinator.async_play_local_playlist(
                deviceids, str(path), enqueue=enqueue, gapless=gapless
            )
            return
        if gapless:
            raise PlayFiError("Enable gapless with a local playlist or a DLNA track")
        mime_types = LOCAL_AUDIO_MIME_TYPES.get(path.suffix.lower())
        if not path.is_absolute() or not mime_types:
            raise PlayFiError("Use a local audio media-source ID or an absolute allowed audio path")
        if media_type not in {MediaType.MUSIC, "audio", *mime_types}:
            raise PlayFiError("Media type does not match the supported local audio file")
        # The coordinator resolves symlinks, checks HA's path allowlist, validates
        # the file/hi-res permissions and prepares it before disturbing playback.
        # Use the local path only; never fetch the resolver's (possibly signed) URL.
        await self.coordinator.async_play_local_media(
            deviceids,
            str(path),
            trackname=extra.get("title") or path.stem,
            artist=extra.get("artist", ""),
            album=extra.get("album", ""),
            enqueue=enqueue,
        )

    async def async_media_stop(self) -> None:
        """Stop only a local stream owned by this integration."""
        if self._has_local_stream():
            await self.coordinator.async_stop_local_media(self._volume_ids())

    @property
    def shuffle(self) -> bool | None:
        """HA queue setting or last shuffle setting sent to an external source."""
        if (queue := self._local_queue()) is not None:
            return queue.shuffle
        return self._shuffle if self._shuffle_track == self._track_key() else None

    @property
    def repeat(self) -> RepeatMode | None:
        """HA queue setting or last repeat setting sent to an external source."""
        if (queue := self._local_queue()) is not None:
            return queue.repeat
        return self._repeat if self._shuffle_track == self._track_key() else None

    def _track_key(self) -> str:
        """The playing source; HA's shuffle/repeat memory is reset when it changes."""
        device = self._main
        return device.meta("msource").lower() if device else ""

    def _remember(self, shuffle: bool | None, repeat: RepeatMode | None) -> None:
        self._shuffle, self._repeat, self._shuffle_track = shuffle, repeat, self._track_key()

    def _transport_target(self) -> str:
        raise NotImplementedError

    async def _transport(self, code: int, times: int = 1) -> None:
        await self.coordinator.async_transport(self._transport_target(), code, times)

    async def async_media_play(self) -> None:
        if self._has_local_stream():
            await self.coordinator.async_set_local_media_paused(self._volume_ids(), False)
        else:
            await self._transport(TRANSPORT_PLAY)

    async def async_media_pause(self) -> None:
        if self._has_local_stream():
            await self.coordinator.async_set_local_media_paused(self._volume_ids(), True)
        else:
            await self._transport(TRANSPORT_PAUSE)

    async def async_media_seek(self, position: float) -> None:
        if not self._has_local_stream():
            raise PlayFiError("Seeking requires an owned local-media stream")
        await self.coordinator.async_seek_local_media(self._volume_ids(), position)

    async def async_media_next_track(self) -> None:
        if self._has_local_stream():
            await self.coordinator.async_navigate_local_media(self._volume_ids(), 1)
        else:
            await self._transport(TRANSPORT_NEXT)

    async def async_media_previous_track(self) -> None:
        if self._has_local_stream():
            await self.coordinator.async_navigate_local_media(self._volume_ids(), -1)
        else:
            await self._transport(TRANSPORT_PREVIOUS)

    async def async_set_shuffle(self, shuffle: bool) -> None:
        if self._has_local_stream():
            await self.coordinator.async_set_local_media_modes(self._volume_ids(), shuffle=shuffle)
            return
        repeat = self.repeat
        if self._track_key() in _CYCLE_SOURCES:
            # Toggle only: assume "off" until HA has changed it (the app may differ).
            if bool(self.shuffle) != shuffle:
                await self._transport(TRANSPORT_SHUFFLE_TOGGLE)
        else:
            await self._transport(TRANSPORT_SHUFFLE_ON if shuffle else TRANSPORT_SHUFFLE_OFF)
        self._remember(shuffle, repeat)
        self.async_write_ha_state()

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        if self._has_local_stream():
            await self.coordinator.async_set_local_media_modes(
                self._volume_ids(), repeat=RepeatMode(repeat)
            )
            return
        shuffle = self.shuffle
        if self._track_key() in _CYCLE_SOURCES:
            # Cycle off -> all -> one; assume "off" until HA has changed it.
            current = _REPEAT_CYCLE.index(self.repeat or RepeatMode.OFF)
            steps = (_REPEAT_CYCLE.index(RepeatMode(repeat)) - current) % len(_REPEAT_CYCLE)
            if steps:
                await self._transport(TRANSPORT_REPEAT_CYCLE, steps)
        else:
            # Spotify has no repeat-one code: "one" is sent as on and shows as "all".
            on = repeat != RepeatMode.OFF
            await self._transport(TRANSPORT_REPEAT_ON if on else TRANSPORT_REPEAT_OFF)
            repeat = RepeatMode.ALL if on else RepeatMode.OFF
        self._remember(shuffle, repeat)
        self.async_write_ha_state()

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        content, content_type = await super().async_get_media_image()
        if content and not (content_type or "").startswith("image/"):
            content_type = _image_type(content) or content_type
        return content, content_type

    def _volume_ids(self) -> list[str]:
        """The device(s) a mute goes to."""
        raise NotImplementedError

    @property
    def is_volume_muted(self) -> bool | None:
        ids = [i for i in self._volume_ids() if i in self.coordinator.devices]
        return any(self.coordinator.is_muted(i) for i in ids) if ids else None

    async def async_mute_volume(self, mute: bool) -> None:
        await self.coordinator.async_set_mute(self._volume_ids(), mute)

    @property
    def source(self) -> str | None:
        """What feeds the player: a shared input, the source it plays, or the app's source."""
        device = self._main
        if device is None:
            return None
        if device.aux_input:
            return device.aux_input
        if self._has_local_stream():
            return "Home Assistant"
        source = self.coordinator.aux_source_of(device)
        if source is not None:
            return source.name
        if self.coordinator.local_stop_pending(device.deviceid):
            return None
        return source_name(device.meta("msource"))

    def _player_entity_id(self, deviceid: str) -> str | None:
        """Entity id of the player that stands for a device (the pair's if it is paired)."""
        device = self.coordinator.devices.get(deviceid)
        reg = er.async_get(self.hass)
        if device is not None and device.zone_name:
            return reg.async_get_entity_id(
                "media_player", DOMAIN, f"{DOMAIN}-{pair_key(device)}-player"
            )
        return reg.async_get_entity_id("media_player", DOMAIN, f"{DOMAIN}-{deviceid}-player")

    def _aux_source_id(self) -> str | None:
        """The aux source this player's speaker(s) currently play, if any."""
        device = self._main
        if device is None:
            return None
        if device.aux_input:
            return device.deviceid
        source = self.coordinator.aux_source_of(device)
        if (
            source is not None
            and not source.aux_input
            and self.coordinator.active_local_media(source.deviceid) is not None
        ):
            return None
        return source.deviceid if source else None

    @property
    def group_members(self) -> list[str] | None:
        """The current zone's players in leader-first order."""
        source_id = self._aux_source_id()
        if source_id is not None:
            ids = (source_id, *self.coordinator.aux_zone_members(source_id))
        elif (main := self._main) is not None:
            ids = self.coordinator.local_media_zone(main.deviceid)
        else:
            return None
        if ids is None:
            return None
        members = [self._player_entity_id(i) for i in ids]
        return list(dict.fromkeys(m for m in members if m))

    def _speaker_ids_for(self, entity_ids: list[str]) -> list[str]:
        """Player entity ids -> Play-Fi device ids (a pair player gives both speakers)."""
        reg = er.async_get(self.hass)
        result: list[str] = []
        for entity_id in entity_ids:
            entry = reg.async_get(entity_id)
            if entry is None or entry.platform != DOMAIN:
                raise PlayFiError(f"{entity_id} is not a Play-Fi player")
            ident = entry.unique_id.removeprefix(f"{DOMAIN}-").removesuffix("-player")
            members = self.coordinator.stereo_pairs.get(ident)
            if ident.startswith("pair-"):
                if not members:
                    raise PlayFiError(f"{entity_id} is not announced by the speakers right now")
                result += members
            else:
                result.append(ident)
        return result

    async def async_join_players(self, group_members: list[str]) -> None:
        """Share this source's input or add speakers to a local playback zone."""
        main = self._main
        if main is None:
            raise PlayFiError("The Play-Fi player is not available right now")
        source_id = main.deviceid
        if not _is_source(main):
            current_zone = self.coordinator.local_media_zone(source_id)
            mine = self._volume_ids()
            requested = [i for i in self._speaker_ids_for(group_members) if i not in mine]
            if current_zone is not None and all(i in current_zone for i in requested):
                # The join dialog also sends the players that stay while unjoining others.
                return
            if (len(mine) != 1 or main.zone_name) and (
                current_zone is None or current_zone[0] != source_id
            ):
                raise PlayFiError("Only a standalone speaker can lead a local playback zone")
            await self.coordinator.async_join_local_media_zone(source_id, requested)
            return
        current = self.coordinator.aux_zone_members(source_id)
        requested = [i for i in self._speaker_ids_for(group_members) if i != source_id]
        if not [i for i in requested if i not in current]:
            # Nothing new (the join dialog also calls join with the players that stay):
            # re-opening would bring back a member that is being unjoined.
            return
        wanted = list(dict.fromkeys([*current, *requested]))
        input_name = self.coordinator.aux_input_for(source_id, None)
        if main.aux_input:
            # A zone is open: re-open it with the widened member list (verified re-sync path).
            await self.coordinator.async_resync_aux_zone(source_id, wanted, input_name, 2)
        else:
            await self.coordinator.async_open_aux_zone(source_id, wanted, input_name)

    async def async_unjoin_player(self) -> None:
        """Leave a local playback or shared-input zone."""
        source_id = self._aux_source_id()
        main = self._main
        if source_id is None:
            if main is not None and self.coordinator.local_media_zone(main.deviceid) is not None:
                await self.coordinator.async_leave_local_media_zone(self._volume_ids())
            return
        if main is not None and main.deviceid == source_id:
            await self.coordinator.async_close_aux_zone(source_id)
            return
        mine = set(self._speaker_ids_for([self.entity_id]))
        rest = [i for i in self.coordinator.aux_zone_members(source_id) if i not in mine]
        if not rest:
            await self.coordinator.async_close_aux_zone(source_id)
            return
        await self.coordinator.async_resync_aux_zone(
            source_id, rest, self.coordinator.aux_input_for(source_id, None), 2
        )


class SpeakerPlayer(PlayFiEntity, _PlayFiPlayer):
    """A single speaker, or a source device such as the TV."""

    def __init__(self, coordinator: PlayFiCoordinator, deviceid: str) -> None:
        super().__init__(coordinator, deviceid)
        self._attr_unique_id = f"{DOMAIN}-{deviceid}-player"
        device = coordinator.devices[deviceid]
        self._base_features = _SOURCE_FEATURES if _is_source(device) else _SPEAKER_FEATURES

    @property
    def _main(self) -> PlayFiDevice | None:
        return self._device

    def _zone_open(self) -> bool:
        """A source sharing its input with at least one speaker (its slider = zone volume)."""
        return (
            self._base_features == _SOURCE_FEATURES
            and len(self.coordinator.zone_units(self._deviceid)) > 1
        )

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = super().supported_features
        if self._zone_open():
            features |= MediaPlayerEntityFeature.VOLUME_SET | MediaPlayerEntityFeature.VOLUME_STEP
        return features

    @property
    def volume_level(self) -> float | None:
        if self._zone_open():
            volume = self.coordinator.zone_volume(self._deviceid)
        else:
            volume = self.coordinator.volume_of(self._deviceid) if self._device else None
        return volume / 100 if volume is not None else None

    async def async_set_volume_level(self, volume: float) -> None:
        if self._zone_open():
            await self.coordinator.async_set_zone_volume(self._deviceid, round(volume * 100))
            return
        await self.coordinator.async_set_volume(self._deviceid, round(volume * 100))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The open zone's units with their zone shares (%, set via the Zone share numbers)."""
        attributes = dict(super().extra_state_attributes or {})
        if self._zone_open():
            shares = self.coordinator.zone_shares(self._deviceid)
            attributes["zone_shares"] = {
                self.coordinator.unit_name(key): share for key, share in shares.items()
            }
        return attributes or None

    def _transport_target(self) -> str:
        return self._deviceid

    def _volume_ids(self) -> list[str]:
        return [self._deviceid]


class PairPlayer(CoordinatorEntity[PlayFiCoordinator], _PlayFiPlayer):
    """A stereo pair as one player; reads and sends through its left speaker."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PlayFiCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{DOMAIN}-{key}-player"
        self._attr_device_info = pair_device_info(coordinator, key)

    @property
    def available(self) -> bool:
        return super().available and self._key in self.coordinator.stereo_pairs

    @property
    def _main(self) -> PlayFiDevice | None:
        leader = self.coordinator.pair_leader(self._key)
        return self.coordinator.devices.get(leader) if leader else None

    @property
    def volume_level(self) -> float | None:
        volume = self.coordinator.pair_volume(self._key)
        return volume / 100 if volume is not None else None

    async def async_set_volume_level(self, volume: float) -> None:
        await self.coordinator.async_set_pair_volume(self._key, round(volume * 100))

    def _transport_target(self) -> str:
        leader = self.coordinator.pair_leader(self._key)
        if leader is None:
            raise PlayFiError("The stereo pair is not available right now")
        return leader

    def _volume_ids(self) -> list[str]:
        return self.coordinator.stereo_pairs.get(self._key, [])
