"""Coordinator: announce polling for state, control-channel ops with a delayed refresh."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
import logging
import os
from pathlib import Path
import stat
from threading import Event
import time
from typing import BinaryIO

from homeassistant.components.media_player.const import RepeatMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    AUX_OWN_CHANGE_WINDOW,
    CLEANUP_RETRY_INTERVAL,
    CLEANUP_RETRY_TIMEOUT,
    CONF_VENDOR_CERT,
    CONF_VENDOR_KEY,
    CONNECT_TIMEOUT,
    DEFAULT_UNMUTE_VOLUME,
    DOMAIN,
    METADATA_HOLD,
    OPTION_HIRES,
    POLL_WINDOW,
    POST_OP_REFRESH_DELAY,
    REPLY_TIMEOUT,
    SPOTIFY_GUARD_RESEND,
    SPOTIFY_GUARD_TIME,
    TRANSPORT_RETRY_DELAY,
    UPDATE_INTERVAL,
    ZONE_FOLLOW_DELAY,
    ZONE_OPEN_DELAY,
)
from .discovery import AnnounceDiscovery, StatusListener
from .dlna_media import (
    DlnaMediaError,
    DlnaResource,
    DlnaTrack,
    async_download_dlna,
    async_resolve_dlna,
)
from .flacgapless import FlacGaplessRun
from .localmedia import (
    FlacInfo,
    GaplessTrack,
    LocalMediaSender,
    PairingError,
    PlayResult,
    ResyncStatus,
    valid_seek_position,
)
from .localmedia_prepare import (
    LOCAL_AUDIO_MIME_TYPES,
    MAX_GAPLESS_PREPARE_SECONDS,
    MAX_PREPARE_BYTES,
    PLAYFI_FLAC_BLOCK_SIZE,
    AudioInput,
    FlacPreparationError,
    prepare_gapless_run,
    read_audio,
    reblock_flac,
)
from .localplaylist import PLAYLIST_SUFFIXES, load_playlist
from .localqueue import LocalQueue
from .protocol import (
    CONTROL_PORT,
    GRANTED,
    MUTED_VOLUME,
    QUERY_GROUP_ADD,
    QUERY_GROUP_DELETE,
    QUERY_GROUP_REMOVE,
    QUERY_GROUP_RENAME,
    QUERY_HEADFI_INPUT,
    QUERY_HEADFI_NEGOTIATE,
    QUERY_SERVICE_GROUP_ADD,
    QUERY_SERVICE_GROUP_REMOVE,
    QUERY_SERVICE_GROUP_RENAME,
    QUERY_ZONE_ADD,
    QUERY_ZONE_REMOVE,
    QUERY_ZONE_RENAME,
    QUERY_ZONE_SWAP,
    PlayFiDevice,
    decrypt_frame,
    dsp_delay_frame,
    encrypt_frame,
    group_frame,
    headfi_frame,
    mute_frame,
    parse_reply,
    remote_close_frame,
    remote_volumes_frame,
    service_group_frame,
    transport_frame,
    volume_frame,
    zone_frame,
)

_LOGGER = logging.getLogger(__name__)


# Input name per source type (announce field partnerid), live-verified only for Philips TVs.
KNOWN_AUX_INPUTS = {"PhilipsTV": "AndroidTV"}


# Fields that change on (almost) every status broadcast without meaning anything to HA.
_VOLATILE_FIELDS = {"rssi", "redist"}

# Allow three status announcements (~2.5 seconds apart) after a gapless seek or Stop.
_LOCAL_REPORT_GRACE = 8.0


def _comparable(device: PlayFiDevice) -> dict:
    return {k: v for k, v in device.fields.items() if k not in _VOLATILE_FIELDS}


def pair_key(device: PlayFiDevice) -> str:
    """Stable id of the stereo pair / multichannel zone a device belongs to.

    The ids are sorted: a channel swap reverses their order in the zone name (live 2026-11-03),
    and the pair must stay the same device in HA.
    """
    return "pair-" + ("-".join(sorted(device.zone_member_ids)) or device.zone_name)


# Pair names: the speakers keep "<name>$<left id>$<right id>"; "$" separates the parts.
PAIR_NAME_SEPARATOR = "$"


class PlayFiError(HomeAssistantError):
    """A Play-Fi control operation failed (shown to the user as a service error)."""


class PlayFiRefused(PlayFiError):
    """The device answered, but did not grant the request (status e.g. denied-cleanup)."""

    def __init__(self, message: str, status: str | None) -> None:
        super().__init__(message)
        self.status = status or ""


@dataclass(frozen=True)
class LocalMediaTrack:
    """Sender-side information for one active track, never speaker measurements."""

    info: FlacInfo | AudioInput | None
    title: str
    artist: str
    album: str
    duration_ms: int
    source_info: AudioInput | None = None


@dataclass(frozen=True, eq=False)
class _QueueEntry:
    """Object identity distinguishes repeat requests for the same file."""

    path: str | DlnaTrack
    identity: tuple[int, int, int, int] | None
    track: LocalMediaTrack


@dataclass(frozen=True)
class _GaplessLeg:
    entry: _QueueEntry
    track: LocalMediaTrack
    source: BinaryIO
    identity: tuple[int, int, int, int]


@dataclass(frozen=True)
class _TVAuxHandoff:
    source: str
    leader: str
    ordered: tuple[str, ...]
    announced: frozenset[str]
    input_name: str
    previous_zone: tuple[str, ...] | None


@dataclass
class _OwnedQueue:
    playlist: LocalQueue[_QueueEntry]
    signature: tuple[tuple[str, str, str], ...]
    selected_at: datetime
    repeat: RepeatMode = RepeatMode.OFF
    pending: bool = True
    awaiting_audio: bool = False
    loaded: _QueueEntry | None = None
    loaded_track: LocalMediaTrack | None = None
    attempt: object | None = None
    invalid: bool = False
    gapless: bool = False
    gapless_running: bool = False
    gapless_legs: tuple[_GaplessLeg, ...] = ()
    buffered_next: _QueueEntry | None = None
    gapless_seek_sample: int | None = None
    gapless_seek_report_until: float | None = None
    tv_handoff: _TVAuxHandoff | None = None
    # Explicit replacement may start while the last announcement still describes
    # the previous source. Forget that allowance on the first different report.
    previous_sources: dict[str, tuple] = field(default_factory=dict)
    idle_reports: dict[str, tuple] = field(default_factory=dict)
    observed_peer: str = ""


@dataclass(frozen=True)
class LocalMediaQueueSnapshot:
    length: int
    position: int
    remaining: int
    selected: LocalMediaTrack
    pending: bool
    paused: bool
    shuffle: bool
    repeat: RepeatMode
    gapless_seek_restarting: bool


@dataclass(frozen=True)
class LocalMediaProgress:
    """One coherent sender estimate, in seconds, sampled for a state broadcast."""

    duration: int
    position: int
    updated_at: datetime


@dataclass(frozen=True)
class _LocalMediaProgressSnapshot:
    sender: LocalMediaSender
    source: BinaryIO
    track: LocalMediaTrack
    progress: LocalMediaProgress


class PlayFiCoordinator(DataUpdateCoordinator[dict[str, PlayFiDevice]]):
    """Holds the last announced state of every Play-Fi device on the LAN."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry | None,
        discovery: AnnounceDiscovery,
        control_port: int | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.discovery = discovery
        self._control_port = control_port or CONTROL_PORT
        self._op_lock = asyncio.Lock()
        self._cancel_delayed_refresh: CALLBACK_TYPE | None = None
        self.status_listener = StatusListener(self.async_handle_status)
        # device id -> monotonic time its status last carried track info
        self._metadata_seen: dict[str, float] = {}
        # source device id -> monotonic time until which an aux zone change counts as HA's own
        self._ha_aux_until: dict[str, float] = {}
        # device id -> last volume announced in 0-100 (a muted device announces 255)
        self._last_volume: dict[str, int] = {}
        # devices HA muted -> True once they announced 255 (255 alone does not mean muted)
        self._ha_muted: dict[str, bool] = {}
        # volume unit (device id or pair key) -> its zone share in % (set by the Zone share numbers)
        self._unit_share: dict[str, int] = {}
        # aux source -> zone level (the zone slider): set by HA or derived from the source
        self._zone_level: dict[str, int] = {}
        # aux source -> source volume HA expects (its own last zone set) / last one seen
        self._zone_expected: dict[str, int] = {}
        self._zone_source_seen: dict[str, int] = {}
        self._cancel_zone_follow: dict[str, CALLBACK_TYPE] = {}
        # aux source -> zone units seen in the last status (to notice an opened / grown zone)
        self._zone_units_seen: dict[str, set[str]] = {}
        # aux sources whose "Keep zone ratio" switch is off
        self._zone_follow_off: set[str] = set()
        # new Spotify group member -> (volume to hold, monotonic end of the guard)
        self._join_guard: dict[str, tuple[int, float]] = {}
        self._join_guard_sent: dict[str, float] = {}
        self._hires: dict[str, bool] = dict(entry.options.get(OPTION_HIRES, {})) if entry else {}
        self._local_media_tracks: dict[str, LocalMediaTrack] = {}
        self.local_media_sessions: dict[str, LocalMediaSender] = {}
        self.local_media_tasks: dict[str, asyncio.Task] = {}
        self._local_media_members: dict[str, set[str]] = {}
        # Runtime-only fixed selections, with the standalone leader first.
        self._local_media_zones: dict[str, tuple[str, ...]] = {}
        self._local_media_sources: dict[str, BinaryIO] = {}
        self._local_media_progress: dict[str, _LocalMediaProgressSnapshot] = {}
        self._local_media_lock = asyncio.Lock()
        self._local_media_preparation: tuple[set[str], Event] | None = None
        self._queues: dict[str, _OwnedQueue] = {}
        self._stopped_reports: dict[str, tuple[tuple, float]] = {}
        self._queue_watches: dict[object, tuple[str, _OwnedQueue]] = {}
        self._queue_transitions: dict[asyncio.Task, str] = {}
        self._local_media_shutdown = False

    @property
    def devices(self) -> dict[str, PlayFiDevice]:
        return self.data or {}

    async def _async_update_data(self) -> dict[str, PlayFiDevice]:
        devices = await self.discovery.poll(POLL_WINDOW)
        if not devices:
            raise UpdateFailed("no Play-Fi device answered the announce pulse")
        for deviceid, device in devices.items():
            self._carry_metadata((self.data or {}).get(deviceid), device)
            self._remember_volume(device)
        return devices

    def _remember_volume(self, device: PlayFiDevice) -> None:
        if device.volume is not None:
            self._last_volume[device.deviceid] = device.volume
        if device.deviceid not in self._ha_muted:
            return
        if device.raw_volume == MUTED_VOLUME:
            self._ha_muted[device.deviceid] = True
        elif self._ha_muted[device.deviceid]:
            # Was muted and now announces a volume again: unmuted elsewhere (app, buttons).
            del self._ha_muted[device.deviceid]

    def is_muted(self, deviceid: str) -> bool:
        """Muted by HA and still announcing the mute value."""
        device = self.devices.get(deviceid)
        return (
            deviceid in self._ha_muted and device is not None and device.raw_volume == MUTED_VOLUME
        )

    def volume_of(self, deviceid: str) -> int | None:
        """A device's volume; while muted, the volume it had before (what unmute returns to)."""
        device = self.devices.get(deviceid)
        if device is not None and device.volume is not None:
            return device.volume
        return self._last_volume.get(deviceid)

    def _carry_metadata(self, old: PlayFiDevice | None, new: PlayFiDevice) -> None:
        """Keep the last track info through a status without it, for up to METADATA_HOLD."""
        now = time.monotonic()
        if "metadata" in new.fields:
            self._metadata_seen[new.deviceid] = now
        elif (
            old is not None
            and "metadata" in old.fields
            and now - self._metadata_seen.get(new.deviceid, 0.0) < METADATA_HOLD
        ):
            new.fields["metadata"] = old.fields["metadata"]

    @callback
    def async_handle_status(self, devices: dict[str, PlayFiDevice]) -> None:
        """Merge a device's own status broadcast; tell entities only when something changed.

        Does not reset the poll timer (the 60-s announce poll still finds devices that went
        away). Fields that change on every broadcast are ignored for the comparison.
        """
        if self.data is None:
            return
        changed = False
        data = dict(self.data)
        for deviceid, device in devices.items():
            old = data.get(deviceid)
            self._carry_metadata(old, device)
            self._remember_volume(device)
            if old is None or _comparable(old) != _comparable(device):
                data[deviceid] = device
                changed = True
        self._check_join_guard(devices)
        if changed:
            previous = self.data
            self.data = data
            self._check_zone_follow(previous)
            self.async_update_listeners()

    async def async_shutdown(self) -> None:
        self.status_listener.stop()
        await self.async_quiesce_local_media()
        if self._cancel_delayed_refresh:
            self._cancel_delayed_refresh()
            self._cancel_delayed_refresh = None
        for cancel in self._cancel_zone_follow.values():
            cancel()
        self._cancel_zone_follow.clear()
        await super().async_shutdown()
        await self.discovery.stop()

    @property
    def stereo_pairs(self) -> dict[str, list[str]]:
        """Pair key -> ids of the devices that announce themselves in that pair right now.

        Only real members: after one speaker left, the other stays alone in the zone ("Missing
        1 Speaker" in the app, live 2026-11-03) and the name still lists both ids.
        """
        pairs: dict[str, list[str]] = {}
        for device in self.devices.values():
            if device.zone_name:
                pairs.setdefault(pair_key(device), []).append(device.deviceid)
        return {key: sorted(members) for key, members in pairs.items()}

    def pair_missing(self, key: str) -> list[str]:
        """Ids the pair's name lists that are not announced in the pair (half pair)."""
        members = self.stereo_pairs.get(key, [])
        for device in self.devices.values():
            if device.zone_name and pair_key(device) == key:
                return [i for i in device.zone_member_ids if i not in members]
        return []

    def pair_name(self, key: str) -> str:
        for device in self.devices.values():
            if device.zone_name and pair_key(device) == key:
                return device.zone_name
        return key

    def with_pair_partners(self, deviceids: list[str]) -> list[str]:
        """Add the other speaker(s) of every stereo pair a selected speaker belongs to."""
        result = list(deviceids)
        for deviceid in deviceids:
            device = self.devices.get(deviceid)
            if device and device.zone_name:
                result += self.stereo_pairs.get(pair_key(device), [])
        return list(dict.fromkeys(result))

    def aux_zone_members(self, source_id: str) -> list[str]:
        """Devices currently playing the source's aux input (they announce its IP as paired)."""
        source = self.devices.get(source_id)
        if source is None or not source.ip:
            return []
        return [d.deviceid for d in self.devices.values() if d.paired_ip == source.ip]

    def aux_input_for(self, source_id: str, requested: str | None) -> str:
        """The input to share: the requested one, else the one shared right now, else the
        known input for this kind of source (PHILIPS_TV_INPUT for partnerid PhilipsTV).
        """
        if requested and requested.strip():
            return requested.strip()
        source = self._device(source_id)
        if source.aux_input:
            return source.aux_input
        known = KNOWN_AUX_INPUTS.get(str(source.fields.get("partnerid", "")))
        if known:
            return known
        raise PlayFiError(f"Enter the input {source.name or source.ip} should share")

    def _mark_aux_change(self, source_id: str) -> None:
        """Note that HA itself is opening/closing the source's aux zone right now."""
        self._ha_aux_until[source_id] = time.monotonic() + AUX_OWN_CHANGE_WINDOW

    def aux_changed_by_ha(self, source_id: str) -> bool:
        """True if HA opened/closed this source's aux zone within AUX_OWN_CHANGE_WINDOW."""
        return time.monotonic() < self._ha_aux_until.get(source_id, 0.0)

    def aux_source_of(self, device: PlayFiDevice) -> PlayFiDevice | None:
        """The Play-Fi source whose aux zone this device plays, if any.

        `paired` also holds the phone's IP while the app streams to the speaker (live
        2026-11-03), so only a known Play-Fi device counts as an aux source.
        """
        if not device.paired_ip:
            return None
        source = self.device_by_ip(device.paired_ip)
        return source if source is not None and source.deviceid != device.deviceid else None

    def device_by_ip(self, ip: str) -> PlayFiDevice | None:
        return next((d for d in self.devices.values() if d.ip == ip), None)

    @property
    def known_groups(self) -> list[str]:
        return sorted({d.group.get("name") for d in self.devices.values() if d.group.get("name")})

    def _device(self, deviceid: str) -> PlayFiDevice:
        device = self.devices.get(deviceid)
        if device is None or not device.ip:
            raise PlayFiError(f"Play-Fi device {deviceid[:4]}… is not reachable right now")
        return device

    @staticmethod
    async def _read_reply(reader: asyncio.StreamReader) -> bytes:
        """Read one reply frame: ciphertext + b"\\n".

        A 0x0a byte can also occur inside the ciphertext, so a newline that does not end
        whole 8-byte blocks only ends the reply if nothing more arrives shortly after.
        """
        raw = b""
        while len(raw) < 4096:
            if raw.endswith(b"\n"):
                if (len(raw) - 1) % 8 == 0:
                    break
                try:
                    chunk = await asyncio.wait_for(reader.read(1024), 0.5)
                except TimeoutError:
                    break
            else:
                chunk = await asyncio.wait_for(reader.read(1024), REPLY_TIMEOUT)
            if not chunk:
                break
            raw += chunk
        return raw

    async def async_control(self, deviceid: str, plaintext: str) -> str:
        """Send one control frame to the device's control port; return the reply tag."""
        device = self._device(deviceid)
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(device.ip, self._control_port), CONNECT_TIMEOUT
            )
        except (OSError, TimeoutError) as err:
            raise PlayFiError(f"Could not connect to {device.name or device.ip}: {err}") from err
        try:
            writer.write(encrypt_frame(plaintext))
            await writer.drain()
            raw = await self._read_reply(reader)
        except (OSError, TimeoutError) as err:
            raise PlayFiError(f"{device.name or device.ip} did not answer: {err}") from err
        finally:
            writer.close()
        if not raw:
            raise PlayFiError(f"{device.name or device.ip} did not answer")
        tag, status = parse_reply(decrypt_frame(raw))
        _LOGGER.debug("%s reply: %s %s", device.name, tag, status)
        if status != GRANTED:
            name = device.name or device.ip
            if status == "denied-pairing-not-allowed":
                # Live 2026-11-04: the TV answers this to an aux zone open while it is off.
                raise PlayFiRefused(
                    f"{name} does not share its sound right now (is it switched off?)", status
                )
            raise PlayFiRefused(f"{name} refused the request ({tag}={status})", status)
        return tag or ""

    @callback
    def _schedule_post_op_refresh(self) -> None:
        """Refresh once the speakers have announced their new state (in the background)."""
        if self._cancel_delayed_refresh:
            self._cancel_delayed_refresh()

        @callback
        def _refresh(_now) -> None:
            self._cancel_delayed_refresh = None
            self.hass.async_create_task(self.async_request_refresh())

        self._cancel_delayed_refresh = async_call_later(self.hass, POST_OP_REFRESH_DELAY, _refresh)

    async def _async_ops(
        self, ops: list[tuple[str, str]], on_error: Callable | None = None
    ) -> None:
        """Run control frames in order under one lock, then schedule a refresh.

        on_error (e.g. a rollback) only runs when at least one frame was already granted.
        """
        async with self._op_lock:
            done = 0
            try:
                for target, frame in ops:
                    await self.async_control(target, frame)
                    done += 1
            except PlayFiError:
                if on_error and done:
                    await on_error()
                raise
            finally:
                self._schedule_post_op_refresh()

    async def async_join_group(self, deviceid: str, group_name: str, channel: str = "s") -> None:
        leader = ""
        for dev in self.devices.values():
            if dev.group.get("name") == group_name and dev.group.get("leader"):
                leader = dev.group["leader"]
                break
        await self._async_ops(
            [
                (
                    deviceid,
                    group_frame(
                        QUERY_GROUP_ADD, deviceid, group_name, channel=channel, leader=leader
                    ),
                )
            ]
        )

    async def async_leave_group(self, deviceid: str) -> None:
        name = self._device(deviceid).group.get("name", "")
        await self._async_ops([(deviceid, group_frame(QUERY_GROUP_REMOVE, deviceid, name))])

    def _group_target(self, group_name: str) -> tuple[str, str]:
        """(device to address, announced leader) for a Play-Fi group."""
        members = [d for d in self.devices.values() if d.group.get("name") == group_name]
        if not members:
            raise PlayFiError(f"No speaker announces the group {group_name} right now")
        leader = next((m.group.get("leader") for m in members if m.group.get("leader")), "")
        return (leader if leader in self.devices else members[0].deviceid), leader

    async def async_delete_group(self, group_name: str) -> None:
        """Delete a Play-Fi group: query 12 to the group's leader (live-verified 2026-11-08).

        Falls back to the first member when no leader is announced.
        """
        target, leader = self._group_target(group_name)
        await self._async_ops(
            [(target, group_frame(QUERY_GROUP_DELETE, target, group_name, leader=leader))]
        )

    async def async_rename_group(self, group_name: str, new_name: str) -> None:
        """Rename a Play-Fi group: one query 11 to one member, the speakers pass it on.

        Frame as the app sends it (captures 2026-11-08, one- and two-member group): new name,
        old name, empty channel and leader; reply group_rename granted.
        """
        new_name = new_name.strip()
        if not new_name:
            raise PlayFiError("The new group name must not be empty")
        if new_name == group_name:
            return
        target, _ = self._group_target(group_name)
        await self._async_ops(
            [(target, group_frame(QUERY_GROUP_RENAME, target, new_name, oldname=group_name))]
        )

    async def async_change_group(self, deviceid: str, group_name: str | None) -> None:
        """Leave the current group (if any), then join group_name (if given)."""
        current = self._device(deviceid).group.get("name")
        if current == group_name:
            return
        if current:
            await self.async_leave_group(deviceid)
        if group_name:
            await self.async_join_group(deviceid, group_name)

    async def async_add_zone(self, deviceid: str, name: str, channel: str) -> None:
        await self._async_ops(
            [(deviceid, zone_frame(QUERY_ZONE_ADD, deviceid, name, channel=channel))]
        )

    async def async_remove_zone(self, deviceid: str) -> None:
        mc = self._device(deviceid).multichannel
        await self._async_ops(
            [
                (
                    deviceid,
                    zone_frame(
                        QUERY_ZONE_REMOVE,
                        deviceid,
                        mc.get("name", ""),
                        channel=mc.get("channel", ""),
                    ),
                )
            ]
        )

    def _pair_members_left_first(self, key: str) -> list[str]:
        members = self.stereo_pairs.get(key)
        if not members:
            raise PlayFiError(f"Stereo pair {key} is not available right now")
        return sorted(
            members, key=lambda i: self._PAIR_CHANNEL_ORDER.get(self._device(i).zone_channel, 2)
        )

    async def async_create_pair(self, left_id: str, right_id: str, name: str) -> None:
        """Pair two speakers: query 13 to each with "<name>$<left>$<right>" (live-verified).

        A speaker that is already in a pair must leave it first (disband), like in the app.
        If the second speaker refuses, the first one is taken out again.
        """
        name = name.strip()
        if not name or PAIR_NAME_SEPARATOR in name:
            raise PlayFiError(f"Enter a pair name without '{PAIR_NAME_SEPARATOR}'")
        if left_id == right_id:
            raise PlayFiError("Pick two different speakers for left and right")
        for deviceid in (left_id, right_id):
            device = self._device(deviceid)
            if device.zone_name:
                raise PlayFiError(
                    f"{device.name} is already in the stereo pair {device.zone_name}; "
                    "disband that pair first"
                )
        full = PAIR_NAME_SEPARATOR.join((name, left_id, right_id))

        async def _rollback() -> None:
            try:
                await self.async_control(
                    left_id, zone_frame(QUERY_ZONE_REMOVE, left_id, full, channel="l")
                )
            except PlayFiError as err:
                _LOGGER.warning("Taking the left speaker out again failed: %s", err)

        await self._async_ops(
            [
                (left_id, zone_frame(QUERY_ZONE_ADD, left_id, full, channel="l")),
                (right_id, zone_frame(QUERY_ZONE_ADD, right_id, full, channel="r")),
            ],
            on_error=_rollback,
        )

    async def async_disband_pair(self, key: str) -> None:
        """Query 14 to every member, left first (one 14 only removes that one speaker)."""
        ops = []
        for deviceid in self._pair_members_left_first(key):
            mc = self._device(deviceid).multichannel
            ops.append(
                (
                    deviceid,
                    zone_frame(
                        QUERY_ZONE_REMOVE,
                        deviceid,
                        mc.get("name", ""),
                        channel=mc.get("channel", ""),
                    ),
                )
            )
        await self._async_ops(ops)

    async def async_rename_pair(self, key: str, name: str) -> None:
        """Rename a stereo pair: one query 15 to the left speaker (as the app does).

        name = "<new>$<idL>$<idR>", oldname = the current full name (pf.pcap 2026-11-03:
        one frame to the left speaker, `rename_multichannel granted`, both members renamed).
        """
        name = name.strip()
        if not name or PAIR_NAME_SEPARATOR in name:
            raise PlayFiError(f"Enter a pair name without '{PAIR_NAME_SEPARATOR}'")
        first = self._pair_members_left_first(key)[0]
        mc = self._device(first).multichannel
        old_full = mc.get("name", "")
        ids = old_full.split(PAIR_NAME_SEPARATOR)[1:]
        new_full = PAIR_NAME_SEPARATOR.join((name, *ids))
        if new_full == old_full:
            return
        await self._async_ops(
            [
                (
                    first,
                    zone_frame(
                        QUERY_ZONE_RENAME,
                        first,
                        new_full,
                        oldname=old_full,
                        channel=mc.get("channel", ""),
                    ),
                )
            ]
        )

    async def async_swap_pair(self, key: str) -> None:
        """Swap left and right: query 40 (empty fields) to each member, left first.

        Live-verified 2026-11-03: channels flip and the audio path moves to the new left
        speaker. If the second member refuses, the first is swapped back.
        """
        members = self._pair_members_left_first(key)
        if len(members) < 2:
            raise PlayFiError("The stereo pair is missing a speaker; nothing to swap")
        first = members[0]

        async def _rollback() -> None:
            try:
                await self.async_control(first, zone_frame(QUERY_ZONE_SWAP, first, ""))
            except PlayFiError as err:
                _LOGGER.warning("Swapping back after a failed swap failed: %s", err)

        await self._async_ops(
            [(deviceid, zone_frame(QUERY_ZONE_SWAP, deviceid, "")) for deviceid in members],
            on_error=_rollback,
        )

    async def async_open_aux_zone(
        self, source_id: str, member_ids: list[str], input_name: str
    ) -> None:
        """Route the source device's aux/external audio to the members (live-verified flow).

        39 (input switch) on the source, then 34 (negotiate) for every member and the source.
        All frames go to the source device's control port (verified against the app capture);
        the <deviceid> element selects the member. Existing speaker groups stay untouched.
        If a step fails, the half-open zone is closed again (best effort).
        Right after a close the source answers "denied-cleanup" for ~5-6 s (live-observed);
        the open is retried every CLEANUP_RETRY_INTERVAL until CLEANUP_RETRY_TIMEOUT.
        """
        member_ids = self.with_pair_partners(member_ids)
        for deviceid in member_ids:
            self._device(deviceid)
        ops = [(source_id, headfi_frame(QUERY_HEADFI_INPUT, source_id, input_name))]
        ops += [
            (source_id, headfi_frame(QUERY_HEADFI_NEGOTIATE, deviceid))
            for deviceid in dict.fromkeys([*member_ids, source_id])
        ]

        async def _rollback() -> None:
            try:
                await self.async_control(source_id, remote_close_frame())
            except PlayFiError as err:
                _LOGGER.warning("Closing the half-open aux zone failed: %s", err)

        waited = 0.0
        while True:
            self._mark_aux_change(source_id)
            try:
                await self._async_ops(ops, on_error=_rollback)
                self._mark_aux_change(source_id)
                return
            except PlayFiRefused as err:
                if not err.status.startswith("denied-cleanup") or waited >= CLEANUP_RETRY_TIMEOUT:
                    raise
                _LOGGER.debug("%s is still cleaning up the last zone, retrying", source_id)
            await asyncio.sleep(CLEANUP_RETRY_INTERVAL)
            waited += CLEANUP_RETRY_INTERVAL

    async def async_resync_aux_zone(
        self, source_id: str, member_ids: list[str], input_name: str, delay: float
    ) -> None:
        """Close the aux zone, wait, open it again (fixes speakers drifting out of sync).

        A refused close (e.g. no zone was open) does not stop the re-open.
        """
        try:
            await self.async_close_aux_zone(source_id)
        except PlayFiError as err:
            _LOGGER.info("Re-sync: closing the aux zone failed (%s), opening it anyway", err)
        await asyncio.sleep(delay)
        await self.async_open_aux_zone(source_id, member_ids, input_name)

    async def async_close_aux_zone(self, source_id: str) -> None:
        """Tear the aux zone down (verified close frame: query 3 + remoteclose)."""
        self._mark_aux_change(source_id)
        await self._async_ops([(source_id, remote_close_frame())])
        self._mark_aux_change(source_id)

    async def async_set_volume(self, deviceid: str, volume: int) -> None:
        """Set one speaker's volume (query 17). Live-verified: it affects only the device
        the frame is sent to — even when that device is one half of a stereo pair."""
        await self._async_ops([(deviceid, volume_frame(volume))])

    async def async_transport(self, deviceid: str, code: int, times: int = 1) -> None:
        """Send a query-31 code (protocol.TRANSPORT_*); for a pair, to the left speaker.

        A speaker answers `denied` while it is still busy with the previous command (live
        2026-11-04: a second skip 0.7 s after the first), so a denied code is retried once.
        """
        for _ in range(times):
            try:
                await self._async_ops([(deviceid, transport_frame(code))])
            except PlayFiRefused as err:
                if err.status != "denied":
                    raise
                await asyncio.sleep(TRANSPORT_RETRY_DELAY)
                await self._async_ops([(deviceid, transport_frame(code))])

    def zone_units(self, source_id: str) -> dict[str, list[str]]:
        """Volume units of the source's open aux zone: the source, each stereo pair (both
        speakers move together) and each single speaker. Only the source while closed."""
        units: dict[str, list[str]] = {source_id: [source_id]}
        for member in self.aux_zone_members(source_id):
            device = self.devices.get(member)
            if device is None or member == source_id:
                continue
            units.setdefault(pair_key(device) if device.zone_name else member, []).append(member)
        return units

    def unit_name(self, key: str) -> str:
        """Readable name of a zone volume unit (device name or the stereo pair's name)."""
        if key in self.devices:
            return self.devices[key].name or key
        return self.pair_name(key)

    def _unit_volume(self, ids: list[str]) -> int | None:
        volumes = [v for i in ids if (v := self.volume_of(i)) is not None]
        return max(volumes) if volumes else None

    def zone_volume(self, source_id: str) -> int | None:
        """The zone slider's level: set by HA or followed from the source; at first the
        source's volume / its share, else the loudest unit right now."""
        if source_id in self._zone_level:
            return self._zone_level[source_id]
        source = self.devices.get(source_id)
        share = self.unit_share(source_id)
        if source is not None and source.volume is not None and share > 0:
            return max(0, min(100, round(source.volume * 100 / share)))
        volumes = [self._unit_volume(ids) for ids in self.zone_units(source_id).values()]
        return max((v for v in volumes if v is not None), default=None)

    def unit_share(self, key: str) -> int:
        return self._unit_share.get(key, 100)

    def zone_shares(self, source_id: str) -> dict[str, int]:
        """Each unit of the source's zone with its share in % (default 100)."""
        return {key: self.unit_share(key) for key in self.zone_units(source_id)}

    def _zone_targets(self, source_id: str, level: int) -> dict[str, int]:
        return {
            key: max(0, min(100, round(level * share / 100)))
            for key, share in self.zone_shares(source_id).items()
        }

    def _zone_ops(self, source_id: str, targets: dict[str, int]) -> list[tuple[str, str]]:
        """Source via query 17, members via one query 56 sent to the source (live 2026-11-04);
        both speakers of a pair get the same value."""
        units = self.zone_units(source_id)
        ops = []
        if source_id in targets:
            ops.append((source_id, volume_frame(targets[source_id])))
        members = {
            member: targets[key]
            for key, ids in units.items()
            if key != source_id and key in targets
            for member in ids
        }
        if members:
            ops.append((source_id, remote_volumes_frame(members)))
        return ops

    async def async_set_zone_volume(self, source_id: str, volume: int) -> None:
        """Set an open aux zone's level: every unit gets level x its zone share."""
        if len(self.zone_units(source_id)) < 2:
            raise PlayFiError("No aux zone is open on this device")
        self._zone_level[source_id] = volume
        targets = self._zone_targets(source_id, volume)
        self._zone_expected[source_id] = targets[source_id]
        await self._async_ops(self._zone_ops(source_id, targets))
        self.async_update_listeners()

    def zone_follow(self, source_id: str) -> bool:
        return source_id not in self._zone_follow_off

    def set_zone_follow(self, source_id: str, follow: bool) -> None:
        """The "Keep zone ratio" switch: off leaves outside changes to the source's own logic."""
        if follow:
            self._zone_follow_off.discard(source_id)
        else:
            self._zone_follow_off.add(source_id)
            if cancel := self._cancel_zone_follow.pop(source_id, None):
                cancel()

    @callback
    def _check_zone_follow(self, previous: dict[str, PlayFiDevice]) -> None:
        """Apply the zone shares when the source's zone changes outside HA.

        - The source's volume changed (TV remote, app): live 2026-11-04 the remote changes the
          TV and pushes its own member volumes (TV 30, pair 32), ignoring the shares. HA takes
          the level from the source (volume / its share) and sets the members to their shares
          ~1 s after the last change.
        - The zone opened or got a new member: the TV pushes its own member volumes when the
          zone opens, so HA applies the shares ZONE_OPEN_DELAY later.
        """
        for source in self.devices.values():
            source_id = source.deviceid
            volume = source.volume
            units = set(self.zone_units(source_id))
            if not source.aux_input or volume is None or len(units) < 2:
                self._zone_source_seen.pop(source_id, None)
                self._zone_units_seen.pop(source_id, None)
                continue
            known_units = self._zone_units_seen.get(source_id)
            self._zone_units_seen[source_id] = units
            seen = self._zone_source_seen.get(source_id)
            if seen is None and (before := previous.get(source_id)) is not None:
                seen = before.volume  # first status since setup: compare with the poll's
            self._zone_source_seen[source_id] = volume
            grown = known_units is None or bool(units - known_units)
            moved = (
                seen is not None and volume != seen and volume != self._zone_expected.get(source_id)
            )
            if not grown and not moved:
                continue
            if not self.zone_follow(source_id):
                # Own logic: the zone slider starts from the source's new volume next time.
                self._zone_level.pop(source_id, None)
                continue
            self._schedule_zone_follow(source_id, ZONE_OPEN_DELAY if grown else ZONE_FOLLOW_DELAY)

    @callback
    def _schedule_zone_follow(self, source_id: str, delay: float) -> None:
        if cancel := self._cancel_zone_follow.pop(source_id, None):
            cancel()

        @callback
        def _follow(_now) -> None:
            self._cancel_zone_follow.pop(source_id, None)
            self.hass.async_create_task(self._async_follow_source(source_id))

        self._cancel_zone_follow[source_id] = async_call_later(self.hass, delay, _follow)

    async def _async_follow_source(self, source_id: str) -> None:
        source = self.devices.get(source_id)
        share = self.unit_share(source_id)
        if source is None or source.volume is None or share <= 0:
            return
        level = max(0, min(100, round(source.volume * 100 / share)))
        self._zone_level[source_id] = level
        self._zone_expected[source_id] = source.volume
        targets = self._zone_targets(source_id, level)
        targets.pop(source_id)  # the source keeps what the remote set
        try:
            await self._async_ops(self._zone_ops(source_id, targets))
        except PlayFiError as err:
            _LOGGER.warning("Following the zone volume of %s failed: %s", source.name, err)
        self.async_update_listeners()

    def restore_unit_share(self, key: str, share: int) -> None:
        """A Zone share number restored its value at startup (nothing is sent)."""
        self._unit_share[key] = share

    async def async_set_unit_share(self, key: str, share: int) -> None:
        """Store a unit's zone share; in an open zone apply it now.

        The zone level is taken before the new share counts (HA's own level, else the source's
        volume / its share), so changing the source's own share moves only the source.
        """
        levels = {
            source.deviceid: self.zone_volume(source.deviceid)
            for source in self.devices.values()
            if source.aux_input
        }
        self._unit_share[key] = share
        for source_id, level in levels.items():
            units = self.zone_units(source_id)
            if key not in units or len(units) < 2 or level is None:
                continue
            self._zone_level[source_id] = level
            target = self._zone_targets(source_id, level)[key]
            if key == source_id:
                self._zone_expected[source_id] = target
            await self._async_ops(self._zone_ops(source_id, {key: target}))
        self.async_update_listeners()

    async def async_set_mute(self, deviceids: list[str], mute: bool) -> None:
        """Mute (query 56 with 255, per device) or unmute (query 17 with the volume before)."""
        ops = []
        for deviceid in deviceids:
            if mute:
                ops.append((deviceid, mute_frame(deviceid)))
            else:
                volume = self.volume_of(deviceid)
                if volume is None:
                    volume = DEFAULT_UNMUTE_VOLUME
                ops.append((deviceid, volume_frame(volume)))
        await self._async_ops(ops)
        for deviceid in deviceids:
            if mute:
                self._ha_muted[deviceid] = False  # until the speaker announces 255
            else:
                self._ha_muted.pop(deviceid, None)

    def pair_leader(self, key: str) -> str | None:
        """The left speaker of a pair (the other one connects to it, live 2026-11-03)."""
        try:
            return self._pair_members_left_first(key)[0]
        except PlayFiError:
            return None

    async def async_set_dsp_delay(self, deviceid: str, delay_ms: int) -> None:
        """Set one device's extra audio delay (query 36, the app's Sync Helper)."""
        await self._async_ops([(deviceid, dsp_delay_frame(delay_ms))])

    # -- local media playback (10109/10110 sender, see localmedia.py) -----------------

    def hires_enabled(self, deviceid: str) -> bool:
        """May local media be streamed to this device in hi-res? Default off: not
        every speaker can consume hi-res (live29: a TV flooded with resync errors)."""
        return self._hires.get(deviceid, False)

    def set_hires_enabled(self, deviceid: str, enabled: bool) -> None:
        self._hires[deviceid] = enabled
        if self.config_entry is not None:
            # Persist so the per-device decision survives a restart.
            options = {
                **self.config_entry.options,
                OPTION_HIRES: {**self._hires},
            }
            self.hass.config_entries.async_update_entry(self.config_entry, options=options)
        self.async_update_listeners()

    @callback
    def async_update_listeners(self) -> None:
        """Sample clocks once per existing broadcast; property reads never advance them."""
        updated_at = dt_util.utcnow()
        snapshots: dict[str, _LocalMediaProgressSnapshot] = {}
        for leader, sender in self.local_media_sessions.items():
            track = self.active_local_media(leader)
            source = self._local_media_sources.get(leader)
            if track is None or source is None:
                continue
            position = sender.playback_position
            if position is None:
                continue
            queue = self._queues[leader]
            if queue.gapless_seek_report_until is not None:
                if sender.paused:
                    queue.gapless_seek_report_until = None
                elif queue.awaiting_audio:
                    queue.gapless_seek_report_until = time.monotonic() + _LOCAL_REPORT_GRACE
            queue.awaiting_audio = False
            queue.tv_handoff = None
            duration = (track.duration_ms + 999) // 1000
            snapshots[leader] = _LocalMediaProgressSnapshot(
                sender,
                source,
                track,
                LocalMediaProgress(duration, max(0, min(int(position), duration)), updated_at),
            )
        for leader, queue in (*self._queues.items(), *self._queue_watches.values()):
            members = {member for member, _, _ in queue.signature}
            for member in tuple(queue.previous_sources):
                if (
                    member not in self.devices
                    or not self.devices[member].ip
                    or (self._external_source(member, members) != queue.previous_sources[member])
                ):
                    del queue.previous_sources[member]
            active = self._queues.get(leader) is queue
            device = self.devices.get(leader)
            if (
                active
                and queue.loaded
                and not queue.observed_peer
                and device is not None
                and device.meta("msource").lower() == "local_media"
                and device.meta("trackname") == queue.loaded.track.title
                and device.paired_ip
                and self.device_by_ip(device.paired_ip) is None
            ):
                queue.observed_peer = device.paired_ip
            if not queue.invalid and not (
                self._queue_valid(leader, queue)
                if active
                else self._queue_ownership_valid(leader, queue)
            ):
                queue.invalid = True
                if active:
                    self._schedule_queue_task(leader, self._discard_invalid_queue(leader, queue))
        for member, (report, until) in tuple(self._stopped_reports.items()):
            if (
                member not in self.devices
                or not self.devices[member].ip
                or time.monotonic() >= until
                or self._local_source_report(member) != report
                or self._owned_leaders([member])
                or self.devices[member].aux_input
            ):
                del self._stopped_reports[member]
        self._local_media_progress = snapshots
        super().async_update_listeners()

    def _schedule_queue_task(self, leader: str, coroutine: Coroutine) -> None:
        # Register ownership before execution. Eager transitions can cancel the
        # still-running sender that scheduled them during its terminal cleanup.
        task = self.hass.async_create_background_task(
            coroutine, "Play-Fi queue transition", eager_start=False
        )
        self._queue_transitions[task] = leader
        task.add_done_callback(lambda done: self._queue_transitions.pop(done, None))

    async def _discard_invalid_queue(self, leader: str, queue: _OwnedQueue) -> None:
        async with self._local_media_lock:
            if self._queues.get(leader) is queue:
                await self._stop_local_media_locked([leader])

    def _queue_signature(self, members: set[str]) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            (member, self._device(member).ip, self._device(member).zone_channel)
            for member in sorted(members)
        )

    def _local_source_report(self, member: str) -> tuple:
        device = self._device(member)
        return (
            device.meta("msource").lower(),
            device.meta("trackname"),
            device.pstate,
            device.paired_ip,
        )

    def _external_source(self, member: str, members: set[str]) -> tuple | None:
        device = self._device(member)
        aux = self.aux_source_of(device)
        source = device.meta("msource").lower()
        if (
            device.aux_input
            or (aux and aux.deviceid not in members)
            or source not in ("", "local_media")
        ):
            return source, device.meta("trackname"), device.aux_input, aux.deviceid if aux else None
        return None

    @contextmanager
    def _watch_queue(self, leader: str, queue: _OwnedQueue):
        """Keep observing even a detached queue until its last cleanup decision."""
        token = object()
        self._queue_watches[token] = (leader, queue)
        try:
            yield
        finally:
            del self._queue_watches[token]

    async def _release_local_sender(
        self,
        leader: str,
        queue: _OwnedQueue | None,
        sender: LocalMediaSender,
    ) -> None:
        if queue is None:
            await sender.unpair()
        elif self._queue_ownership_valid(leader, queue):
            await sender.unpair(can_notify=lambda: self._queue_ownership_valid(leader, queue))
        else:
            await sender.abandon()

    def _queue_valid(self, leader: str, queue: _OwnedQueue) -> bool:
        sender = self.local_media_sessions.get(leader)
        return (sender is None or sender.healthy) and self._queue_ownership_valid(leader, queue)

    def _queue_ownership_valid(self, leader: str, queue: _OwnedQueue) -> bool:
        if queue.invalid:
            return False
        try:
            members = self._local_media_targets([leader]).get(leader, set())
            if self._queue_signature(members) != queue.signature:
                return False
            for member in members:
                source = self._external_source(member, members)
                if source != queue.previous_sources.get(member) and source is not None:
                    return False
                device = self._device(member)
                if queue.loaded is None and member in queue.idle_reports:
                    report = self._local_source_report(member)
                    if report != queue.idle_reports[member] and (
                        (device.meta("trackname") and device.pstate in ("1", "2"))
                        or (
                            report[0] == "local_media"
                            and (
                                device.pstate == "1" or device.meta("trackname") or device.paired_ip
                            )
                        )
                    ):
                        return False
                if (
                    member == leader
                    and queue.loaded
                    and queue.observed_peer
                    and device.meta("msource").lower() == "local_media"
                    and device.paired_ip
                    and device.paired_ip != queue.observed_peer
                    and device.meta("trackname")
                    and device.meta("trackname") != queue.loaded.track.title
                ):
                    # A different title and a different announced peer revoke
                    # ownership. The paired field alone cannot identify a sender.
                    return False
            return True
        except (KeyError, PlayFiError):
            return False

    def _owned_leaders(self, deviceids: list[str]) -> list[str]:
        selected = set(deviceids)
        return [
            leader
            for leader, queue in self._queues.items()
            if any(member in selected for member, _, _ in queue.signature)
        ]

    def local_media_busy(self, deviceid: str) -> bool:
        """Refuse an optional credential probe while local ownership may be active."""
        return (
            self._local_media_lock.locked()
            or self.local_media_queue(deviceid) is not None
            or any(
                deviceid == leader
                or any(member == deviceid for member, _channel in sender.linked_devices)
                for leader, sender in self.local_media_sessions.items()
            )
        )

    def local_media_queue(self, deviceid: str) -> LocalMediaQueueSnapshot | None:
        for leader in self._owned_leaders([deviceid]):
            queue = self._queues[leader]
            if self._queue_valid(leader, queue):
                playlist = queue.playlist
                sender = self.local_media_sessions.get(leader)
                return LocalMediaQueueSnapshot(
                    len(playlist.entries),
                    playlist.cursor + 1,
                    len(playlist.entries) - playlist.cursor - 1,
                    playlist.selected.track,
                    queue.pending,
                    queue.pending or bool(sender and sender.paused),
                    playlist.shuffle,
                    queue.repeat,
                    queue.gapless_seek_report_until is not None
                    and time.monotonic() < queue.gapless_seek_report_until,
                )
        return None

    def local_media_buffering(self, deviceids: list[str]) -> bool:
        """Report preparation and sender startup without mistaking EOF for buffering."""
        preparation = self._local_media_preparation
        if preparation is not None and not preparation[0].isdisjoint(deviceids):
            return True
        for leader in self._owned_leaders(deviceids):
            queue = self._queues[leader]
            sender = self.local_media_sessions.get(leader)
            if (
                not queue.pending
                and sender is not None
                and (sender.seeking or (queue.awaiting_audio and not sender.paused))
                and self.active_local_media(leader) is not None
            ):
                return True
        return False

    async def async_set_local_media_modes(
        self,
        deviceids: list[str],
        *,
        shuffle: bool | None = None,
        repeat: RepeatMode | None = None,
    ) -> None:
        """Change the owned queue without restarting, resuming or moving its selection."""
        targets = [(leader, self._queues[leader]) for leader in self._owned_leaders(deviceids)]
        async with self._local_media_lock:
            if self._local_media_shutdown:
                return
            changed = False
            for leader, queue in targets:
                if self._queues.get(leader) is not queue or not self._queue_valid(leader, queue):
                    continue
                if shuffle is not None and shuffle != queue.playlist.shuffle:
                    playlist = queue.playlist
                    if queue.buffered_next is not None:
                        # The receiver already owns the next track. Shuffle
                        # only the entries after that track.
                        successor = playlist.navigate(1)
                        assert successor is not None and successor.selected is queue.buffered_next
                        playlist = replace(successor.set_shuffle(shuffle), cursor=playlist.cursor)
                    else:
                        playlist = playlist.set_shuffle(shuffle)
                    queue.playlist = playlist
                    changed = True
                if repeat is not None and repeat != queue.repeat:
                    queue.repeat = repeat
                    changed = True
            if changed:
                self.async_update_listeners()

    def local_media_seekable(self, deviceid: str) -> bool:
        snapshot = self.local_media_queue(deviceid)
        return bool(snapshot and not snapshot.pending and self.local_media_progress(deviceid))

    def local_media_progress(self, deviceid: str) -> LocalMediaProgress | None:
        """Return the cached tuple only while its exact track and source remain owned."""
        for leader in self._owned_leaders([deviceid]):
            queue = self._queues[leader]
            if queue.pending and self._queue_valid(leader, queue):
                duration = (queue.playlist.selected.track.duration_ms + 999) // 1000
                return LocalMediaProgress(duration, 0, queue.selected_at) if duration else None
            if queue.gapless_seek_sample is not None and self.active_local_media(leader):
                track = self._local_media_tracks[leader]
                assert isinstance(track.info, FlacInfo)
                return LocalMediaProgress(
                    (track.duration_ms + 999) // 1000,
                    queue.gapless_seek_sample // track.info.samplerate,
                    queue.selected_at,
                )
        track = self.active_local_media(deviceid)
        if track is None:
            return None
        for leader, members in self._local_media_members.items():
            if deviceid not in members:
                continue
            snapshot = self._local_media_progress.get(leader)
            if (
                snapshot is not None
                and snapshot.track is track
                and snapshot.sender is self.local_media_sessions.get(leader)
                and snapshot.source is self._local_media_sources.get(leader)
            ):
                return snapshot.progress
        return None

    def _active_local_leader(self, deviceid: str) -> str | None:
        for leader, members in self._local_media_members.items():
            if deviceid in members and leader in self.local_media_sessions:
                queue = self._queues.get(leader)
                if queue is None or not self._queue_valid(leader, queue):
                    return None
                task = self.local_media_tasks.get(leader)
                if task is None or task.done():
                    return None
                return leader if leader in self._local_media_tracks else None
        return None

    def active_local_media(self, deviceid: str) -> LocalMediaTrack | None:
        """Information owned by the active local sender for a speaker or pair member."""
        leader = self._active_local_leader(deviceid)
        return self._local_media_tracks[leader] if leader is not None else None

    def local_media_resync_status(self, deviceid: str) -> ResyncStatus | None:
        """Return the owning sender's report count for a receiver in its playback zone."""
        leader = self._active_local_leader(deviceid)
        return self.local_media_sessions[leader].resync_status if leader is not None else None

    async def _cancel_local_media_tasks(self, tasks: list[asyncio.Task]) -> list[object]:
        """Cancel once, then finish cleanup even if the operation is cancelled.

        A second cancellation must not interrupt the sender while it finishes an
        executor read. Files may only be closed after their playback task exits.
        """
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        return await self._wait_local_media_cleanup(asyncio.gather(*tasks, return_exceptions=True))

    async def _wait_local_media_cleanup(self, pending: asyncio.Future) -> list[object]:
        """Defer caller cancellation until an owned cleanup operation finishes."""
        cancelled = False
        while True:
            try:
                results = await asyncio.shield(pending)
                break
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return results

    async def _take_local_media_session(self, deviceid: str, sender: LocalMediaSender) -> bool:
        """Detach ownership before cancelling a track; retain its control session."""
        task = self.local_media_tasks.pop(deviceid, None)
        source = self._local_media_sources.pop(deviceid, None)
        self.local_media_sessions.pop(deviceid, None)
        self._local_media_members.pop(deviceid, None)
        self._local_media_tracks.pop(deviceid, None)
        self._local_media_progress.pop(deviceid, None)
        try:
            if task is not None:
                results = await self._cancel_local_media_tasks([task])
                for result in results:
                    if isinstance(result, BaseException) and not isinstance(
                        result, asyncio.CancelledError
                    ):
                        raise ConnectionError("unable to replace local track") from result
            await sender.stop_track()
            return sender.healthy
        finally:
            # Also covers a task cancelled before its first instruction.
            if source is not None:
                await self.hass.async_add_executor_job(source.close)

    def _local_media_units(self, deviceids: list[str]) -> dict[str, set[str]]:
        """Route each pair through its left leader, never through two senders."""
        targets: dict[str, set[str]] = {}
        for deviceid in deviceids:
            device = self._device(deviceid)
            if not device.zone_name:
                targets[deviceid] = {deviceid}
                continue
            key = pair_key(device)
            members = self.stereo_pairs[key]
            if self.pair_missing(key) or len(members) != 2:
                raise PlayFiError("Local media needs a complete stereo pair")
            left = [m for m in members if self._device(m).zone_channel == "l"]
            right = [m for m in members if self._device(m).zone_channel == "r"]
            if len(left) != 1 or len(right) != 1:
                raise PlayFiError("Stereo pair channels have not settled yet")
            targets[left[0]] = set(members)
        return targets

    def local_media_zone(self, deviceid: str) -> tuple[str, ...] | None:
        """Return the fixed selection containing this receiver, leader first."""
        return next(
            (members for members in self._local_media_zones.values() if deviceid in members), None
        )

    def _local_media_targets(self, deviceids: list[str]) -> dict[str, set[str]]:
        """Route each selected local zone through its single sender and queue."""
        targets: dict[str, set[str]] = {}
        for leader, members in self._local_media_units(deviceids).items():
            zones = {zone for member in members if (zone := self.local_media_zone(member))}
            if not zones:
                targets[leader] = members
                continue
            if len(zones) != 1:
                raise PlayFiError("Play-Fi local zone membership changed; select it again")
            (zone,) = zones
            zone_leader = zone[0]
            units = self._local_media_units(list(zone))
            if (
                zone_leader not in units
                or set().union(*units.values()) != set(zone)
                or not members.issubset(zone)
            ):
                raise PlayFiError("Play-Fi local zone membership changed; select it again")
            targets[zone_leader] = set(zone)
        return targets

    def _plan_tv_aux_handoff(
        self, deviceids: list[str], targets: dict[str, set[str]]
    ) -> _TVAuxHandoff | None:
        """Only an explicit request to the TV can switch its active speaker group."""
        selected = set(deviceids)
        for member in set().union(*targets.values()):
            source = self.aux_source_of(self._device(member))
            if (
                source is not None
                and source.aux_input
                and source.fields.get("partnerid") == "PhilipsTV"
                and source.deviceid not in selected
            ):
                raise PlayFiError("Select the TV player to switch its active speaker group")

        for leader in deviceids:
            source = self._device(leader)
            if source.fields.get("partnerid") != "PhilipsTV" or not source.aux_input:
                continue
            announced = frozenset(self.aux_zone_members(leader)) - {leader}
            if not announced:
                continue
            if len(targets) != 1:
                raise PlayFiError("Select only the TV player to switch its active speaker group")
            units = self._local_media_units([leader, *sorted(announced)])
            if units.get(leader) != {leader}:
                raise PlayFiError("The TV must lead its active speaker group")
            ordered = tuple(
                member
                for unit, members in units.items()
                for member in (unit, *sorted(members - {unit}))
            )
            group = set(ordered)
            addresses = {"", *(self._device(member).ip for member in group)}
            if any(
                self._external_source(member, group)
                or self._device(member).paired_ip not in addresses
                for member in group - announced - {leader}
            ):
                raise PlayFiError("A stereo partner is already playing a different source")
            previous = self.local_media_zone(leader)
            if (previous is not None and set(previous) != group) or any(
                self.local_media_zone(member) not in (None, previous) for member in ordered
            ):
                raise PlayFiError("The TV speaker group overlaps a different HA music zone")
            if self._owned_leaders(list(ordered)) or any(
                group.intersection(members) for members in self._local_media_members.values()
            ):
                raise PlayFiError("An existing HA music session still owns a TV group speaker")
            # The TV accepts link grants as a music leader, but the linked
            # speakers received no audible audio in live tests.
            music_leader = next(unit for unit in units if unit != leader)
            leading_members = units[music_leader]
            return _TVAuxHandoff(
                leader,
                music_leader,
                (
                    music_leader,
                    *sorted(leading_members - {music_leader}),
                    *(member for member in ordered if member not in leading_members),
                ),
                announced,
                source.aux_input,
                previous,
            )
        return None

    async def _wait_tv_aux_release(
        self,
        handoff: _TVAuxHandoff,
        signature: tuple[tuple[str, str, str], ...],
        cancelled: Event,
    ) -> None:
        """Wait for a fresh announcement from every speaker after the granted close."""
        members = set(handoff.ordered)
        try:
            async with asyncio.timeout(CLEANUP_RETRY_TIMEOUT):
                while True:
                    reports = await self.discovery.poll(CLEANUP_RETRY_INTERVAL)
                    if cancelled.is_set() or self._local_media_shutdown:
                        raise PlayFiError("TV audio handoff was cancelled")
                    if not members.issubset(reports):
                        continue
                    self.async_handle_status(reports)
                    if self._queue_signature(members) != signature:
                        raise PlayFiError("The TV speaker group changed during the handoff")
                    active_input = self._device(handoff.source).aux_input
                    remaining = set(self.aux_zone_members(handoff.source)) - {handoff.source}
                    if active_input not in ("", handoff.input_name) or not remaining.issubset(
                        handoff.announced
                    ):
                        raise PlayFiError("The TV speaker group changed during the handoff")
                    if not active_input and not remaining:
                        return
        except TimeoutError:
            raise PlayFiError("The TV did not confirm that its speaker group closed") from None

    async def _restore_tv_aux(
        self, handoff: _TVAuxHandoff, signature: tuple[tuple[str, str, str], ...]
    ) -> None:
        """Undo an unsuccessful handoff only while the same speakers are idle."""
        leader = handoff.leader
        members = set(handoff.ordered)
        if self._owned_leaders(list(members)):
            return
        if self._local_media_zones.get(leader) is handoff.ordered:
            self._local_media_zones.pop(leader)
            if handoff.previous_zone is not None:
                self._local_media_zones[handoff.previous_zone[0]] = handoff.previous_zone
            self.async_update_listeners()
        group_addresses = {"", *(ip for _, ip, _ in signature)}
        if (
            self._local_media_shutdown
            or not members.issubset(self.devices)
            or self._queue_signature(members) != signature
            or self.aux_zone_members(handoff.source)
            or any(
                self._external_source(member, members)
                or self._device(member).paired_ip not in group_addresses
                or self._device(member).meta("trackname")
                and self._device(member).pstate in ("1", "2")
                for member in members
            )
        ):
            return
        try:
            await self.async_open_aux_zone(
                handoff.source,
                [member for member in handoff.ordered if member != handoff.source],
                handoff.input_name,
            )
        except (OSError, PlayFiError) as err:
            _LOGGER.warning(
                "Unable to restore the previous TV speaker group (%s)", type(err).__name__
            )

    async def _restore_tv_aux_after_start_failure(
        self, handoff: _TVAuxHandoff, signature: tuple[tuple[str, str, str], ...]
    ) -> None:
        async with self._local_media_lock:
            await self._restore_tv_aux(handoff, signature)

    async def async_join_local_media_zone(self, leader: str, deviceids: list[str]) -> None:
        """Add playback units to a standalone leader's local zone."""
        async with self._local_media_lock:
            if self._local_media_shutdown:
                raise PlayFiError("The Play-Fi integration is shutting down")
            existing = self.local_media_zone(leader)
            if existing is not None and existing[0] != leader:
                raise PlayFiError("Select the local zone's leader to change its members")
            requested = list(dict.fromkeys([leader, *(existing or ()), *deviceids]))
            units = self._local_media_units(requested)
            if leader not in units or (existing is None and units[leader] != {leader}):
                raise PlayFiError("A fixed local zone needs a standalone leader")
            ordered = tuple(
                member
                for unit, members in units.items()
                for member in (unit, *sorted(members - {unit}))
            )
            if len(ordered) < 2 or ordered == existing:
                return
            if any(
                other != leader and set(members).intersection(ordered)
                for other, members in self._local_media_zones.items()
            ):
                raise PlayFiError("A speaker already belongs to another fixed local zone")
            if any(owner != leader for owner in self._owned_leaders(list(ordered))):
                raise PlayFiError("A speaker already has its own local playback queue")
            await self._change_local_media_zone(leader, ordered)

    async def async_leave_local_media_zone(self, deviceids: list[str]) -> None:
        """Remove a playback unit or dissolve an idle selection."""
        async with self._local_media_lock:
            if self._local_media_shutdown:
                raise PlayFiError("The Play-Fi integration is shutting down")
            leaving = set(self.with_pair_partners(deviceids))
            affected = {
                leader: members
                for leader, members in self._local_media_zones.items()
                if leaving.intersection(members)
            }
            if any(leader in leaving and leader in self._queues for leader in affected):
                raise PlayFiError("Stop local playback before removing the zone leader")
            for leader, members in affected.items():
                retained = tuple(member for member in members if member not in leaving)
                await self._change_local_media_zone(
                    leader, retained if leader in retained else (leader,)
                )

    async def _change_local_media_zone(self, leader: str, ordered: tuple[str, ...]) -> None:
        """With the coordinator lock held, commit membership after the sender grants it."""
        queue = self._queues.get(leader)
        if queue is not None:
            await self._change_active_local_media_zone(leader, ordered, queue)
        elif leader in self.local_media_sessions:
            raise PlayFiError(
                "Wait for local playback to finish closing before changing zone members"
            )
        if len(ordered) > 1:
            self._local_media_zones[leader] = ordered
        else:
            self._local_media_zones.pop(leader, None)
        self.async_update_listeners()

    async def _change_active_local_media_zone(
        self, leader: str, ordered: tuple[str, ...], queue: _OwnedQueue
    ) -> None:
        """Preserve the leading stream and its queue while joining or removing followers."""
        sender = self.local_media_sessions.get(leader)
        track = self.active_local_media(leader)
        if queue.pending or sender is None or track is None or sender.paused:
            raise PlayFiError("Resume local playback before changing zone members")
        if sender.playback_position is None:
            raise PlayFiError("Wait for local playback to start before changing zone members")

        current = self._local_media_members[leader]
        members = set(ordered)
        added = members - current
        signature = self._queue_signature(members)
        for member in added:
            device = self._device(member)
            if self._external_source(member, members) or (
                device.meta("trackname") and device.pstate in ("1", "2")
            ):
                raise PlayFiError("Stop playback on the speaker before adding it to this zone")
            if track.info and track.info.hires and not self.hires_enabled(member):
                raise PlayFiError("A target speaker's hi-res switch is off")

        volumes = dict(sender.linked_devices)
        for member in added:
            volumes[member] = 0 if self.is_muted(member) else (self.volume_of(member) or 0)
        requested = tuple((member, volumes[member]) for member in ordered if member != leader)
        try:
            await sender.change_linked_devices(requested)
            units = self._local_media_units(list(ordered))
            if (
                self._local_media_shutdown
                or self._queues.get(leader) is not queue
                or self.local_media_sessions.get(leader) is not sender
                or not self._queue_valid(leader, queue)
                or self._queue_signature(members) != signature
                or leader not in units
                or set().union(*units.values()) != members
                or any(self._external_source(member, members) for member in added)
                or (track.info and track.info.hires and not all(map(self.hires_enabled, added)))
            ):
                raise PlayFiError("Play-Fi zone membership changed during the operation")
        except (PairingError, OSError, TimeoutError) as err:
            if not sender.healthy and self.local_media_sessions.get(leader) is sender:
                await self._stop_local_media_locked([leader])
            raise PlayFiError("The speaker did not confirm the local zone change") from err
        except (PlayFiError, asyncio.CancelledError):
            if self.local_media_sessions.get(leader) is sender:
                await self._stop_local_media_locked([leader])
            raise

        # Publish together, without yielding to discovery or a queue transition.
        self._local_media_members[leader] = members
        queue.signature = signature
        queue.previous_sources = {
            member: source for member, source in queue.previous_sources.items() if member in members
        }
        queue.idle_reports = {
            member: report for member, report in queue.idle_reports.items() if member in members
        }

    def _open_local_media(
        self, path: str
    ) -> tuple[BinaryIO, FlacInfo | AudioInput, tuple[int, int, int, int]]:
        """Validate and open once in an executor, before touching playback."""
        resolved = Path(path).resolve(strict=True)
        if not self.hass.config.is_allowed_path(str(resolved)):
            raise ValueError("Audio file must be in an allowed media directory")
        if not stat.S_ISREG(resolved.stat().st_mode):
            raise ValueError("Audio source must be a regular file")
        source = resolved.open("rb")
        try:
            identity = self._file_identity(source)
            info = read_audio(source, Path(path).suffix.lower())
            if self._file_identity(source) != identity:
                raise PlayFiError("Local audio file changed during inspection")
            return source, info, identity
        except BaseException:
            source.close()
            raise

    @staticmethod
    def _file_identity(source: BinaryIO) -> tuple[int, int, int, int]:
        info = os.fstat(source.fileno())
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def _inspect_queue_file(
        self, path: str
    ) -> tuple[FlacInfo | AudioInput, tuple[int, int, int, int]]:
        """Describe a future item in the executor without retaining an open file."""
        source, info, identity = self._open_local_media(path)
        with source:
            return info, identity

    def _inspect_local_playlist(self, path: str, cancelled: Event) -> tuple[_QueueEntry, ...]:
        """Read a local playlist and validate every referenced track before queue changes."""
        playlist = Path(path)
        if not playlist.is_absolute() or playlist.suffix.lower() not in PLAYLIST_SUFFIXES:
            raise PlayFiError("Select an absolute path to a local M3U or M3U8 playlist")
        try:
            resolved = playlist.resolve(strict=True)
            if not self.hass.config.is_allowed_path(str(resolved)):
                raise PlayFiError("Playlist must be in an allowed media directory")
            paths = load_playlist(resolved)
        except ValueError as err:
            raise PlayFiError(str(err)) from None
        except (OSError, RuntimeError):
            raise PlayFiError("Unable to read the local playlist") from None
        entries = []
        for index, file in enumerate(paths, start=1):
            if cancelled.is_set():
                raise PlayFiError("Local-media preparation was cancelled")
            if file.suffix.lower() not in LOCAL_AUDIO_MIME_TYPES:
                raise PlayFiError(f"Playlist track {index} has an unsupported audio format")
            try:
                info, identity = self._inspect_queue_file(str(file))
            except (OSError, ValueError, PlayFiError, RuntimeError):
                raise PlayFiError(
                    f"Playlist track {index} must be readable audio in an allowed media directory"
                ) from None
            track = LocalMediaTrack(info, file.stem, "", "", info.duration_ms)
            entries.append(_QueueEntry(str(file), identity, track))
        return tuple(entries)

    async def _prepare_local_media(
        self,
        path: str,
    ) -> tuple[BinaryIO, FlacInfo | AudioInput, tuple[int, int, int, int]]:
        future = self.hass.async_add_executor_job(self._open_local_media, path)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # An executor cannot cancel an in-flight open. Keep the cleanup
            # alive through repeated cancellation until it owns and closes it.
            async def finish_open() -> None:
                source, _, _ = await future
                await self.hass.async_add_executor_job(source.close)

            await self._wait_local_media_cleanup(
                asyncio.gather(finish_open(), return_exceptions=True)
            )
            raise

    async def async_play_local_media(
        self,
        deviceids: list[str],
        path: str | DlnaTrack,
        *,
        artist: str = "",
        album: str = "",
        trackname: str = "",
        duration_ms: int = 0,
        volume: int | None = None,
        enqueue: str | None = None,
        gapless: bool = False,
    ) -> None:
        """Validate all targets before replacing or extending their queues."""
        mode = "replace" if enqueue is None else enqueue
        if mode not in ("replace", "play", "add", "next"):
            raise PlayFiError("Unsupported local-media enqueue mode")
        async with self._local_media_lock:
            await self._play_local_media_locked(
                deviceids,
                path,
                artist,
                album,
                trackname,
                duration_ms,
                volume,
                mode,
                gapless=gapless,
            )

    async def async_play_local_playlist(
        self,
        deviceids: list[str],
        path: str,
        *,
        enqueue: str | None = None,
        gapless: bool = False,
    ) -> None:
        """Apply one queue operation to all entries of a local playlist."""
        mode = "replace" if enqueue is None else enqueue
        if mode not in ("replace", "play", "add", "next"):
            raise PlayFiError("Unsupported local-media enqueue mode")
        if gapless and mode in ("add", "next"):
            raise PlayFiError("Start a local playlist to enable gapless playback")
        async with self._local_media_lock:
            await self._play_local_media_locked(
                deviceids, path, "", "", "", 0, None, mode, read_playlist=True, gapless=gapless
            )

    def _inspect_dlna_file(
        self, source: BinaryIO, suffix: str, copies: int
    ) -> tuple[list[BinaryIO], FlacInfo | AudioInput, tuple[int, int, int, int]]:
        """Inspect one anonymous download and hand each target an independent reader."""
        readers: list[BinaryIO] = []
        try:
            with source:
                identity = self._file_identity(source)
                info = read_audio(source, suffix)
                for _ in range(copies):
                    readers.append(open(f"/proc/self/fd/{source.fileno()}", "rb"))
            return readers, info, identity
        except BaseException:
            for reader in readers:
                reader.close()
            raise

    async def _prepare_dlna_media(
        self,
        resource: DlnaResource,
        cancelled: Event,
        copies: int,
        *,
        byte_limit: int | None = None,
    ) -> tuple[list[BinaryIO], FlacInfo | AudioInput, tuple[int, int, int, int]]:
        async def prepare():
            source = await async_download_dlna(
                self.hass, resource, cancelled, byte_limit=byte_limit
            )
            return await self.hass.async_add_executor_job(
                self._inspect_dlna_file, source, resource.suffix, copies
            )

        task = self.hass.async_create_task(prepare())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()

            async def finish():
                readers, _, _ = await task
                for reader in readers:
                    await self.hass.async_add_executor_job(reader.close)

            await self._wait_local_media_cleanup(asyncio.gather(finish(), return_exceptions=True))
            raise

    async def _prepare_reblocked_flac(
        self, source: BinaryIO, info: FlacInfo | AudioInput, cancelled: Event, copies: int
    ) -> tuple[list[BinaryIO], FlacInfo]:
        try:
            future = self.hass.async_add_executor_job(
                partial(
                    reblock_flac,
                    source,
                    info,
                    directory=self.hass.config.config_dir,
                    cancelled=cancelled,
                    copies=copies,
                )
            )
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                cancelled.set()

                async def finish() -> None:
                    readers, _ = await future
                    for reader in readers:
                        await self.hass.async_add_executor_job(reader.close)

                await self._wait_local_media_cleanup(
                    asyncio.gather(finish(), return_exceptions=True)
                )
                raise
        except FlacPreparationError as err:
            raise PlayFiError(str(err)) from None
        except (OSError, ValueError):
            raise PlayFiError("Unable to prepare the local audio file") from None

    def _propose_queue(
        self,
        leader: str,
        members: set[str],
        items: tuple[_QueueEntry, ...],
        mode: str,
        dispatch: _OwnedQueue | None,
    ) -> tuple[_OwnedQueue, LocalQueue[_QueueEntry]]:
        existing = self._queues.get(leader)
        if dispatch is not None:
            (item,) = items
            if existing is not dispatch or not self._queue_valid(leader, dispatch):
                raise PlayFiError("Local-media ownership changed")
            if dispatch.playlist.selected.identity != item.identity:
                raise PlayFiError("Queued local-media file changed")
            if isinstance(item.path, DlnaTrack):
                return dispatch, dispatch.playlist.replace_selected(item)
            return dispatch, dispatch.playlist
        quiet = mode in ("add", "next")
        if existing and not self._queue_valid(leader, existing):
            if quiet:
                raise PlayFiError("Local-media ownership changed")
            existing = None
        if existing is not None and mode != "replace":
            try:
                if mode == "next" and existing.buffered_next is not None:
                    playlist = existing.playlist
                    successor = playlist.navigate(1)
                    assert successor is not None and successor.selected is existing.buffered_next
                    return existing, replace(
                        successor.insert_many(items, mode), cursor=playlist.cursor
                    )
                return existing, existing.playlist.insert_many(items, mode)
            except ValueError as err:
                raise PlayFiError(str(err)) from err
        playlist = LocalQueue(items)
        queue = _OwnedQueue(playlist, self._queue_signature(members), dt_util.utcnow())
        if quiet:
            if self._owned_leaders(list(members)):
                raise PlayFiError("Local-media target changed")
            queue.idle_reports = {member: self._local_source_report(member) for member in members}
            if not self._queue_valid(leader, queue) or any(
                (title and state in ("1", "2")) or (source == "local_media" and state == "1")
                for source, title, state, _ in queue.idle_reports.values()
            ):
                raise PlayFiError("Another source owns playback")
        else:
            queue.previous_sources = {
                member: observed
                for member in members
                if (observed := self._external_source(member, members)) is not None
            }
        return queue, playlist

    async def _play_local_media_locked(
        self,
        deviceids: list[str],
        path: str | DlnaTrack,
        artist: str,
        album: str,
        trackname: str,
        duration_ms: int,
        volume: int | None,
        mode: str,
        dispatch: _OwnedQueue | None = None,
        *,
        read_playlist: bool = False,
        gapless: bool = False,
    ) -> None:
        if self._local_media_shutdown:
            raise PlayFiError("The Play-Fi integration is shutting down")
        if self.config_entry is None:
            raise PlayFiError("Local media needs a configured Play-Fi entry")
        base_targets = self._local_media_targets(deviceids)
        handoff = self._plan_tv_aux_handoff(deviceids, base_targets) if dispatch is None else None
        quiet = mode in ("add", "next")
        if handoff is not None and quiet:
            raise PlayFiError("Start playback on the TV to switch its active speaker group")
        targets = {handoff.leader: set(handoff.ordered)} if handoff is not None else base_targets

        def targets_unchanged() -> bool:
            current = self._local_media_targets(deviceids)
            return current == base_targets and (
                dispatch is not None or self._plan_tv_aux_handoff(deviceids, current) == handoff
            )

        signatures = {leader: self._queue_signature(members) for leader, members in targets.items()}
        credentials = {
            **self.config_entry.data,
            **self.config_entry.options,
        }
        cert = credentials.get(CONF_VENDOR_CERT, "")
        key = credentials.get(CONF_VENDOR_KEY, "")
        if bool(cert) != bool(key):
            raise PlayFiError("Set both client certificate and private-key file paths")
        # Paths only. The sender loads user-supplied files directly in an executor.
        client_cert = (cert, key) if cert and key else None
        sources: list[tuple[str, BinaryIO, FlacInfo | AudioInput]] = []
        reblocked: list[tuple[str, BinaryIO, FlacInfo]] = []
        prepared: list[tuple[str, LocalMediaSender, BinaryIO, FlacInfo]] = []
        owned: dict[LocalMediaSender, tuple[str, _OwnedQueue]] = {}
        watches = ExitStack()
        proposals = {}
        disturbed = set()
        aux_released = False
        handoff_volumes: dict[str, int] = {}
        cancelled = Event()
        if not quiet:
            self._local_media_preparation = (set().union(*targets.values()), cancelled)
        try:
            if not quiet:
                self.async_update_listeners()
            imported: tuple[_QueueEntry, ...] = ()
            if read_playlist:
                assert isinstance(path, str)
                inspect = self.hass.async_add_executor_job(
                    self._inspect_local_playlist, path, cancelled
                )
                try:
                    imported = await asyncio.shield(inspect)
                except asyncio.CancelledError:
                    cancelled.set()
                    await self._wait_local_media_cleanup(
                        asyncio.gather(inspect, return_exceptions=True)
                    )
                    raise
                path = imported[0].path
                trackname = imported[0].track.title
            if isinstance(path, DlnaTrack):
                previous_sources = {
                    member: self._external_source(member, members)
                    for members in targets.values()
                    for member in members
                }
                resource = await async_resolve_dlna(self.hass, path)
                trackname = trackname or resource.title
                if quiet:
                    descriptions = dict.fromkeys(targets, (None, None))
                else:
                    readers, info, identity = await self._prepare_dlna_media(
                        resource, cancelled, len(targets)
                    )
                    sources.extend(
                        (leader, reader, info)
                        for leader, reader in zip(targets, readers, strict=True)
                    )
                    descriptions = dict.fromkeys(targets, (info, identity))
                    if any(
                        (current := self._external_source(member, members)) is not None
                        and current != previous_sources[member]
                        for members in targets.values()
                        for member in members
                    ):
                        raise PlayFiError("Local-media ownership changed")
            elif quiet:
                if imported:
                    first = imported[0]
                    description = first.track.info, first.identity
                else:
                    future = self.hass.async_add_executor_job(self._inspect_queue_file, path)
                    try:
                        description = await asyncio.shield(future)
                    except asyncio.CancelledError:
                        await self._wait_local_media_cleanup(
                            asyncio.gather(future, return_exceptions=True)
                        )
                        raise
                descriptions = dict.fromkeys(targets, description)
            else:
                descriptions = {}
                for deviceid in targets:
                    source, info, identity = await self._prepare_local_media(path)
                    sources.append((deviceid, source, info))
                    descriptions[deviceid] = (info, identity)
            if self._local_media_shutdown:
                raise PlayFiError("The Play-Fi integration is shutting down")
            if not targets_unchanged():
                raise PlayFiError("Local-media target changed")
            for deviceid, (info, identity) in descriptions.items():
                members = targets[deviceid]
                if self._queue_signature(members) != signatures[deviceid]:
                    raise PlayFiError("Local-media target changed")
                track = LocalMediaTrack(
                    info,
                    trackname or (Path(path).name if isinstance(path, str) else "DLNA audio"),
                    artist,
                    album,
                    duration_ms or (info.duration_ms if info is not None else 0),
                )
                item = _QueueEntry(path, None if isinstance(path, DlnaTrack) else identity, track)
                if imported and item.identity != imported[0].identity:
                    raise PlayFiError("First playlist track changed during inspection")
                items = (item, *imported[1:])
                if any(
                    entry.track.info is not None and entry.track.info.hires for entry in items
                ) and any(not self.hires_enabled(m) for m in members):
                    raise PlayFiError("A target speaker's hi-res switch is off")
                proposals[deviceid] = self._propose_queue(deviceid, members, items, mode, dispatch)
            if quiet:
                for deviceid, (queue, playlist) in proposals.items():
                    queue.playlist = playlist
                    if gapless:
                        queue.gapless = True
                    self._queues[deviceid] = queue
                self.async_update_listeners()
                return
            if cancelled.is_set():
                raise PlayFiError("Local-media preparation was cancelled")
            if handoff is None:
                for deviceid, (queue, _) in proposals.items():
                    watches.enter_context(self._watch_queue(deviceid, queue))
            if sources and any(
                isinstance(info, AudioInput)
                or info.blocksize != PLAYFI_FLAC_BLOCK_SIZE
                or info.min_blocksize != PLAYFI_FLAC_BLOCK_SIZE
                for _, _, info in sources
            ):
                if len({identity for _, identity in descriptions.values()}) != 1:
                    raise PlayFiError("Local audio source changed during preparation")
                _, first_source, first_info = sources[0]
                copies, prepared_info = await self._prepare_reblocked_flac(
                    first_source, first_info, cancelled, len(sources)
                )
                reblocked = [
                    (leader, copy, prepared_info)
                    for (leader, _, _), copy in zip(sources, copies, strict=True)
                ]
                await self._wait_local_media_cleanup(
                    asyncio.gather(
                        *(
                            self.hass.async_add_executor_job(source.close)
                            for _, source, _ in sources
                        )
                    )
                )
                for deviceid, (queue, _) in proposals.items():
                    if handoff is None and not self._queue_ownership_valid(deviceid, queue):
                        raise PlayFiError("Local-media ownership changed")
                    if prepared_info.hires and any(
                        not self.hires_enabled(member) for member in targets[deviceid]
                    ):
                        raise PlayFiError("A target speaker's hi-res switch is off")
            if cancelled.is_set() or self._local_media_shutdown:
                raise PlayFiError("Local-media preparation was cancelled")
            if not targets_unchanged() or any(
                self._queue_signature(members) != signatures[leader]
                for leader, members in targets.items()
            ):
                raise PlayFiError("Local-media target changed")
            if handoff is not None:
                leader = handoff.leader
                queue, _ = proposals[leader]
                handoff_volumes = {
                    member: 0
                    if self._device(member).raw_volume == MUTED_VOLUME
                    else self.volume_of(member) or 0
                    for member in targets[leader]
                }
                await self.async_close_aux_zone(handoff.source)
                await self._wait_tv_aux_release(handoff, signatures[leader], cancelled)
                aux_released = True
                if cancelled.is_set() or self._local_media_shutdown:
                    raise PlayFiError("TV audio handoff was cancelled")
                for member in targets[leader]:
                    paired = self._device(member).paired_ip
                    if paired and self.device_by_ip(paired) is None:
                        raise PlayFiError("Another source took over a TV group speaker")
                    previous = queue.previous_sources.get(member)
                    reported = self._external_source(member, targets[leader])
                    if reported is None:
                        queue.previous_sources.pop(member, None)
                    elif (
                        previous is not None
                        and reported[0] == previous[0]
                        and not any(reported[2:])
                    ):
                        queue.previous_sources[member] = reported
                    else:
                        raise PlayFiError("Another source took over a TV group speaker")
                if handoff.previous_zone is not None:
                    self._local_media_zones.pop(handoff.previous_zone[0])
                self._local_media_zones[leader] = handoff.ordered
                queue.tv_handoff = handoff
                watches.enter_context(self._watch_queue(leader, queue))
            for deviceid, source, info in reblocked or sources:
                assert isinstance(info, FlacInfo)
                members = targets[deviceid]
                device = self._device(deviceid)
                sender = self.local_media_sessions.get(deviceid)
                previous = self._queues.get(deviceid)
                disturbed.add(deviceid)
                reusable = (
                    previous is not None
                    and self._queue_valid(deviceid, previous)
                    and previous.signature == self._queue_signature(members)
                    and sender is not None
                    and sender.healthy
                    and sender.host == device.ip
                    and sender.client_cert == client_cert
                    and self._local_media_members.get(deviceid) == members
                )
                if reusable:
                    # The detached sender belongs to this operation even if cancellation
                    # or a control disconnect occurs during the handoff.
                    owned[sender] = (deviceid, previous)
                    watches.enter_context(self._watch_queue(deviceid, previous))
                    if not await self._take_local_media_session(deviceid, sender):
                        if dispatch is not None:
                            raise PlayFiError("Local-media session closed during handoff")
                        await self._release_local_sender(deviceid, previous, sender)
                        del owned[sender]
                        sender = None
                else:
                    sender = None
                    if dispatch is None:
                        await self._stop_local_media_locked(list(members))
                    elif old_sender := self.local_media_sessions.get(deviceid):
                        # Configuration changed. Keep queue identity through the
                        # transport change so announcements can still revoke it.
                        owned[old_sender] = (deviceid, dispatch)
                        await self._take_local_media_session(deviceid, old_sender)
                        await self._release_local_sender(deviceid, dispatch, old_sender)
                        del owned[old_sender]
                if cancelled.is_set() or self._local_media_shutdown:
                    raise PlayFiError("Local-media preparation was cancelled")
                if sender is None:
                    sender = LocalMediaSender(
                        device.ip,
                        volume=volume
                        if volume is not None
                        else handoff_volumes.get(deviceid, self.volume_of(deviceid) or 0),
                        client_cert=client_cert,
                        on_progress=self.async_update_listeners,
                        linked_devices=tuple(
                            (
                                member,
                                volume
                                if volume is not None
                                else handoff_volumes.get(member, self.volume_of(member) or 0),
                            )
                            for member in self.local_media_zone(deviceid) or sorted(members)
                            if member != deviceid
                        ),
                    )
                    owned[sender] = (deviceid, proposals[deviceid][0])
                    await sender.connect()
                elif volume is not None:
                    for member in sorted(members):
                        await sender.set_volume(member, volume)
                prepared.append((deviceid, sender, source, info))
            if cancelled.is_set() or self._local_media_shutdown:
                raise PlayFiError("Local-media preparation was cancelled")
            for deviceid, sender, _, info in prepared:
                queue, _ = proposals[deviceid]
                if not sender.healthy or not self._queue_valid(deviceid, queue):
                    raise PlayFiError("Local-media ownership changed")
                if info.hires and any(not self.hires_enabled(m) for m in targets[deviceid]):
                    raise PlayFiError("A target speaker's hi-res switch is off")
        except BaseException as err:
            if not quiet:
                self._local_media_preparation = None
            for deviceid in disturbed:
                self._queues.pop(deviceid, None)
            try:
                results = await self._wait_local_media_cleanup(
                    asyncio.gather(
                        *(
                            self._release_local_sender(leader, owner, sender)
                            for sender, (leader, owner) in owned.items()
                        ),
                        return_exceptions=True,
                    )
                )
                for result in results:
                    if isinstance(result, BaseException):
                        _LOGGER.warning(
                            "Play-Fi local-media cleanup failed (%s)", type(result).__name__
                        )
                if aux_released and handoff is not None:
                    await self._wait_local_media_cleanup(
                        asyncio.gather(
                            self._restore_tv_aux(handoff, signatures[handoff.leader]),
                            return_exceptions=True,
                        )
                    )
            finally:
                await self._wait_local_media_cleanup(
                    asyncio.gather(
                        *(
                            self.hass.async_add_executor_job(source.close)
                            for _, source, _ in sources + reblocked
                        ),
                        return_exceptions=True,
                    )
                )
                self.async_update_listeners()
            if isinstance(err, (DlnaMediaError, FlacPreparationError)):
                raise PlayFiError(str(err)) from None
            if isinstance(err, (OSError, ValueError, TimeoutError, PairingError)):
                raise PlayFiError(
                    f"Unable to start local media ({type(err).__name__}); check the audio file, "
                    "allowed media directory and client certificate settings"
                ) from err
            raise
        finally:
            if not quiet:
                self._local_media_preparation = None
            watches.close()
        for deviceid, sender, source, info in prepared:
            self.local_media_sessions[deviceid] = sender
            self._local_media_members[deviceid] = targets[deviceid]
            self._local_media_sources[deviceid] = source
            queue, playlist = proposals[deviceid]
            source_info, identity = descriptions[deviceid]
            if isinstance(source_info, AudioInput):
                assert identity is not None
                selected = playlist.selected
                track = self._decoded_track(selected.track, source_info, info, identity[2])
                playlist = playlist.replace_selected(replace(selected, track=track))
            queue.playlist = playlist
            if read_playlist or gapless:
                queue.gapless = gapless
            queue.buffered_next = None
            queue.gapless_seek_sample = None
            queue.gapless_seek_report_until = None
            queue.pending = False
            queue.awaiting_audio = True
            queue.loaded = playlist.selected
            queue.loaded_track = playlist.selected.track
            queue.observed_peer = ""
            queue.idle_reports.clear()
            queue.attempt = object()
            self._queues[deviceid] = queue
            self._local_media_tracks[deviceid] = playlist.selected.track
            duration = playlist.selected.track.duration_ms
            task = self.hass.async_create_background_task(
                self._run_local_media(
                    deviceid, sender, source, info, artist, album, trackname, duration
                ),
                "Play-Fi local media",
            )
            if not task.done():
                self.local_media_tasks[deviceid] = task
        self.async_update_listeners()

    async def _run_local_media(
        self,
        deviceid: str,
        sender: LocalMediaSender,
        source: BinaryIO,
        info: FlacInfo,
        artist: str,
        album: str,
        trackname: str,
        duration_ms: int,
        restart: tuple[FlacGaplessRun, tuple[_GaplessLeg, ...], float] | None = None,
    ) -> None:
        queue = self._queues[deviceid]
        attempt = queue.attempt
        transferred = False
        failed_handoff = None
        try:
            result = None
            if restart is not None:
                stream, legs, position = restart
                result = await self._send_gapless_queue(
                    deviceid, queue, sender, stream, legs, position
                )
            elif queue.gapless:
                result = await self._play_gapless_queue(deviceid, queue, sender, source, info)
            if result is None:
                result = await sender.play_flac(
                    source,
                    info=info,
                    artist=artist,
                    album=album,
                    trackname=trackname,
                    duration_ms=duration_ms,
                )
            if (
                result is PlayResult.TAIL_ELAPSED
                and self._queues.get(deviceid) is queue
                and self._local_media_sources.get(deviceid) is source
            ):
                # The transition owns cleanup from here, including this completed task's file.
                transferred = True
                if (
                    not queue.pending
                    and queue.attempt is attempt
                    and queue.loaded is queue.playlist.selected
                ):
                    self._schedule_queue_task(
                        deviceid, self._finish_local_media(deviceid, queue, attempt)
                    )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Play-Fi local-media stream failed (%s)", type(err).__name__)
            if self._local_media_sources.get(deviceid) is source:
                failed_handoff = queue.tv_handoff
        finally:
            if transferred and restart is not None:
                await self._close_gapless_readers([leg.source for leg in restart[1]])
            elif not transferred:
                try:
                    if self._local_media_sources.get(deviceid) is source:
                        with self._watch_queue(deviceid, queue):
                            if self._queues.get(deviceid) is queue:
                                self._queues.pop(deviceid, None)
                            await self._release_local_sender(deviceid, queue, sender)
                    else:
                        # Replacement transferred control ownership before cancelling us.
                        await sender.stop_track()
                finally:
                    readers = [source]
                    if restart is not None:
                        readers.extend(leg.source for leg in restart[1])
                    await self._close_gapless_readers(readers)
                    if self._local_media_sources.get(deviceid) is source:
                        self.local_media_sessions.pop(deviceid, None)
                        self.local_media_tasks.pop(deviceid, None)
                        self._local_media_members.pop(deviceid, None)
                        self._local_media_sources.pop(deviceid, None)
                        self._local_media_tracks.pop(deviceid, None)
                        self.async_update_listeners()
                        if failed_handoff is not None:
                            self._schedule_queue_task(
                                deviceid,
                                self._restore_tv_aux_after_start_failure(
                                    failed_handoff, queue.signature
                                ),
                            )

    async def _play_gapless_queue(
        self,
        leader: str,
        queue: _OwnedQueue,
        sender: LocalMediaSender,
        first: BinaryIO,
        info: FlacInfo,
    ) -> PlayResult | None:
        """Prepare the compatible queue prefix, retaining the existing queue as authority."""
        selected = queue.playlist.selected
        if (
            queue.playlist.navigate(1) is None
            or queue.repeat == RepeatMode.ONE
            or selected.track.duration_ms != info.duration_ms
            or info.hires
            or info.total_samples is None
            or info.total_samples < PLAYFI_FLAC_BLOCK_SIZE
        ):
            return None

        attempt = queue.attempt

        def owns_track() -> bool:
            return self._owns_gapless_track(leader, queue, sender, attempt, selected)

        readers: list[BinaryIO] = []
        try:
            identity = await self.hass.async_add_executor_job(self._file_identity, first)
            first_leg = _GaplessLeg(selected, selected.track, first, identity)
            try:
                async with asyncio.timeout(MAX_GAPLESS_PREPARE_SECONDS):
                    legs = await self._open_gapless_successors(
                        queue, first_leg, info, readers, owns_track
                    )
                    if len(legs) < 2 or not owns_track():
                        return None if owns_track() else PlayResult.CLOSED
                    stream, encoded = await self._prepare_gapless_sources(
                        tuple(leg.source for leg in legs)
                    )
            except (OSError, ValueError, PlayFiError, TimeoutError):
                return None if owns_track() else PlayResult.CLOSED
            if encoded is not None:
                readers.append(encoded)
            if not owns_track():
                return PlayResult.CLOSED
            return await self._send_gapless_queue(leader, queue, sender, stream, legs)
        finally:
            await self._close_gapless_readers(readers)

    def _owns_gapless_track(
        self,
        leader: str,
        queue: _OwnedQueue,
        sender: LocalMediaSender,
        attempt: object | None,
        entry: _QueueEntry,
    ) -> bool:
        return (
            not self._local_media_shutdown
            and self._queues.get(leader) is queue
            and self.local_media_sessions.get(leader) is sender
            and queue.attempt is attempt
            and not queue.pending
            and queue.playlist.selected is entry
            and self._queue_valid(leader, queue)
        )

    @staticmethod
    def _decoded_track(
        track: LocalMediaTrack, source_info: AudioInput, info: FlacInfo, source_size: int
    ) -> LocalMediaTrack:
        # Decoded samples give a more accurate duration and bitrate than probing raw AAC.
        bitrate = (
            source_size * 8 * info.samplerate // info.total_samples
            if info.total_samples
            else source_info.average_bitrate
        )
        return replace(
            track,
            info=info,
            duration_ms=info.duration_ms,
            source_info=replace(source_info, average_bitrate=bitrate),
        )

    async def _open_gapless_successors(
        self,
        queue: _OwnedQueue,
        first: _GaplessLeg,
        info: FlacInfo,
        readers: list[BinaryIO],
        owns_track: Callable[[], bool],
    ) -> tuple[_GaplessLeg, ...]:
        """Prepare the compatible prefix without changing the queue or wrapping."""
        legs = [first]
        total_size = first.identity[2]
        upcoming = queue.playlist.navigate(1)
        while upcoming is not None and owns_track() and total_size < MAX_PREPARE_BYTES:
            try:
                leg = await self._prepare_gapless_leg(
                    upcoming.selected, info, MAX_PREPARE_BYTES - total_size, readers
                )
            except (OSError, ValueError, PlayFiError):
                break
            if leg is None:
                break
            legs.append(leg)
            total_size += leg.identity[2]
            upcoming = upcoming.navigate(1)
        return tuple(legs)

    async def _prepare_gapless_leg(
        self, entry: _QueueEntry, first: FlacInfo, byte_limit: int, readers: list[BinaryIO]
    ) -> _GaplessLeg | None:
        cancelled = Event()
        if isinstance(entry.path, DlnaTrack):
            resource = await async_resolve_dlna(self.hass, entry.path)
            copies, info, identity = await self._prepare_dlna_media(
                resource, cancelled, 1, byte_limit=byte_limit
            )
            (source,) = copies
        else:
            source, info, identity = await self._prepare_local_media(entry.path)
        readers.append(source)
        reader = source
        retained = False
        try:
            if (
                (isinstance(entry.path, str) and identity != entry.identity)
                or (
                    isinstance(info, FlacInfo)
                    and entry.track.duration_ms not in (0, info.duration_ms)
                )
                or identity[2] >= byte_limit
                or (info.samplerate, info.channels, info.bitdepth)
                != (first.samplerate, first.channels, first.bitdepth)
            ):
                return None
            track = replace(entry.track, info=info, duration_ms=info.duration_ms, source_info=None)
            if isinstance(info, AudioInput):
                copies, prepared = await self._prepare_reblocked_flac(source, info, cancelled, 1)
                (reader,) = copies
                readers.append(reader)
                track = self._decoded_track(track, info, prepared, identity[2])
                info = prepared
            if reader is not source:
                identity = await self.hass.async_add_executor_job(self._file_identity, reader)
            if identity[2] >= byte_limit or (info.total_samples or 0) < PLAYFI_FLAC_BLOCK_SIZE:
                return None
            retained = True
            return _GaplessLeg(entry, track, reader, identity)
        finally:
            closing = [] if retained else [reader]
            if reader is not source:
                closing.append(source)
            await self._close_gapless_readers(closing)
            for file in closing:
                readers.remove(file)

    async def _close_gapless_readers(self, readers: list[BinaryIO]) -> None:
        if readers:
            await self._wait_local_media_cleanup(
                asyncio.gather(
                    *(self.hass.async_add_executor_job(reader.close) for reader in readers)
                )
            )

    async def _send_gapless_queue(
        self,
        leader: str,
        queue: _OwnedQueue,
        sender: LocalMediaSender,
        stream: FlacGaplessRun,
        legs: tuple[_GaplessLeg, ...],
        first_position: float = 0.0,
    ) -> PlayResult:
        """Reserve and advance prepared entries only for the current transport."""
        attempt = queue.attempt
        current = legs[0].entry

        def owns_track() -> bool:
            return self._owns_gapless_track(leader, queue, sender, attempt, current)

        def commit(index: int) -> bool:
            upcoming = queue.playlist.navigate(1)
            if (
                not owns_track()
                or (queue.repeat == RepeatMode.ONE and queue.buffered_next is not legs[index].entry)
                or upcoming is None
                or upcoming.selected is not legs[index].entry
            ):
                return False
            queue.buffered_next = upcoming.selected
            return True

        def advance(index: int) -> None:
            nonlocal current
            if not owns_track():
                return
            upcoming = queue.playlist.navigate(1)
            if upcoming is None or upcoming.selected is not legs[index].entry:
                raise ConnectionError("The buffered gapless track no longer matches the queue")
            current = upcoming.selected
            queue.playlist = upcoming
            queue.loaded = current
            queue.loaded_track = legs[index].track
            queue.buffered_next = None
            queue.gapless_seek_sample = None
            queue.gapless_seek_report_until = None
            queue.selected_at = dt_util.utcnow()
            self._local_media_tracks[leader] = legs[index].track

        if not owns_track():
            return PlayResult.CLOSED
        queue.gapless_legs = legs
        queue.gapless_running = True
        try:
            return await sender.play_gapless_run(
                stream,
                tuple(
                    GaplessTrack(leg.track.title, leg.track.artist, leg.track.album) for leg in legs
                ),
                commit=commit,
                on_track=advance,
                first_position=first_position,
            )
        finally:
            if queue.gapless_legs is legs:
                queue.gapless_legs = ()
            if queue.attempt is attempt:
                queue.gapless_running = False
                queue.buffered_next = None

    async def _prepare_gapless_sources(
        self,
        sources: tuple[BinaryIO, ...],
        *,
        cancelled: Event | None = None,
        start_sample: int | None = None,
    ) -> tuple[FlacGaplessRun, BinaryIO | None]:
        if cancelled is None:
            cancelled = Event()
        future = self.hass.async_add_executor_job(
            partial(
                prepare_gapless_run,
                sources,
                directory=self.hass.config.config_dir,
                cancelled=cancelled,
                start_sample=start_sample,
            )
        )
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            cancelled.set()

            async def close_output() -> None:
                _stream, output = await future
                if output is not None:
                    await self.hass.async_add_executor_job(output.close)

            await self._wait_local_media_cleanup(
                asyncio.gather(close_output(), return_exceptions=True)
            )
            raise

    async def _finish_local_media(self, leader: str, queue: _OwnedQueue, attempt: object) -> None:
        async with self._local_media_lock:
            if (
                self._local_media_shutdown
                or self._queues.get(leader) is not queue
                or queue.attempt is not attempt
            ):
                return
            try:
                await self._navigate_locked(leader, queue, 1, natural_end=True)
            except PlayFiError as err:
                _LOGGER.error("Play-Fi local-media queue ended (%s)", type(err).__name__)

    async def _dispatch_selection(self, leader: str, queue: _OwnedQueue) -> None:
        entry = queue.playlist.selected
        track = entry.track
        try:
            await self._play_local_media_locked(
                [leader],
                entry.path,
                track.artist,
                track.album,
                track.title,
                0 if isinstance(entry.path, DlnaTrack) else track.duration_ms,
                None,
                "play",
                dispatch=queue,
            )
        except BaseException:
            await self._stop_local_media_locked([leader])
            raise

    async def _navigate_locked(
        self, leader: str, queue: _OwnedQueue, direction: int, *, natural_end: bool = False
    ) -> None:
        if self._local_media_shutdown:
            return
        if not self._queue_valid(leader, queue):
            queue.invalid = True
            await self._stop_local_media_locked([leader])
            return
        playlist = (
            queue.playlist
            if natural_end and queue.repeat == RepeatMode.ONE
            else queue.playlist.navigate(direction, wrap=queue.repeat == RepeatMode.ALL)
        )
        if playlist is None:
            await self._stop_local_media_locked([leader])
            return
        sender = self.local_media_sessions.get(leader)
        paused = queue.pending or bool(sender and sender.paused)
        queue.playlist = playlist
        queue.buffered_next = None
        queue.gapless_seek_sample = None
        queue.attempt = None
        queue.pending = True
        queue.selected_at = dt_util.utcnow()
        if paused:
            self.async_update_listeners()
        else:
            await self._dispatch_selection(leader, queue)

    async def async_navigate_local_media(self, deviceids: list[str], direction: int) -> None:
        if direction not in (-1, 1):
            raise PlayFiError("Invalid local-media navigation direction")
        targets = [
            (
                leader,
                self._queues[leader],
                self._queues[leader].attempt,
                self._queues[leader].playlist.selected,
            )
            for leader in self._owned_leaders(deviceids)
        ]
        async with self._local_media_lock:
            for leader, queue, attempt, entry in targets:
                if (
                    self._queues.get(leader) is queue
                    and queue.attempt is attempt
                    and queue.playlist.selected is entry
                ):
                    await self._navigate_locked(leader, queue, direction)

    async def _stop_local_media_locked(self, deviceids: list[str]) -> None:
        retired = {}
        watches = ExitStack()
        for leader in self._owned_leaders(deviceids):
            queue = self._queues[leader]
            queue.invalid = not self._queue_ownership_valid(leader, queue)
            retired[leader] = queue
            watches.enter_context(self._watch_queue(leader, queue))
            self._queues.pop(leader)
        selected = set(deviceids)
        selected_ids = [
            deviceid
            for deviceid in self.local_media_sessions
            if selected.intersection(self._local_media_members.get(deviceid, {deviceid}))
        ]
        # A runner may already be closing after a non-tail result. Retain its
        # original source authority if Stop interrupts that bounded cleanup.
        for leader, queue in tuple(self._queue_watches.values()):
            if (
                leader in selected_ids
                and leader not in retired
                and queue.loaded_track is not None
                and queue.loaded_track is self._local_media_tracks.get(leader)
            ):
                retired[leader] = queue
                watches.enter_context(self._watch_queue(leader, queue))
        tasks = [self.local_media_tasks[i] for i in selected_ids if i in self.local_media_tasks]
        # Keep ownership independent of the maps: a task cancelled during its
        # natural EOF unpair can remove the maps without finishing socket cleanup.
        captured = [
            (deviceid, self.local_media_sessions[deviceid], self._local_media_sources.get(deviceid))
            for deviceid in selected_ids
        ]
        tasks.extend(
            task
            for task, leader in self._queue_transitions.items()
            if leader in retired and task is not asyncio.current_task()
        )
        try:
            await self._cancel_local_media_tasks(tasks)
        finally:

            async def release(
                leader: str, sender: LocalMediaSender, source: BinaryIO | None
            ) -> None:
                try:
                    # Idempotently retry even when the old task removed its maps.
                    # Also handles cancellation before its first instruction.
                    await self._release_local_sender(leader, retired.get(leader), sender)
                finally:
                    if source is not None:
                        await self.hass.async_add_executor_job(source.close)

            for deviceid, _, _ in captured:
                self.local_media_sessions.pop(deviceid, None)
                self._local_media_sources.pop(deviceid, None)
                self.local_media_tasks.pop(deviceid, None)
                self._local_media_members.pop(deviceid, None)
                self._local_media_tracks.pop(deviceid, None)
            try:
                results = await self._wait_local_media_cleanup(
                    asyncio.gather(
                        *(release(leader, sender, source) for leader, sender, source in captured),
                        return_exceptions=True,
                    )
                )
                for result in results:
                    if isinstance(result, BaseException):
                        _LOGGER.warning(
                            "Play-Fi local-media cleanup failed (%s)", type(result).__name__
                        )
            finally:
                watches.close()
                if selected_ids or retired:
                    self.async_update_listeners()

    async def async_set_local_media_paused(self, deviceids: list[str], paused: bool) -> None:
        """Control only current owned streams, once per sender, before any replacement."""
        async with self._local_media_lock:
            pending = set()
            for leader in self._owned_leaders(deviceids):
                queue = self._queues[leader]
                if queue.pending:
                    pending.add(leader)
                    if not paused:
                        await self._dispatch_selection(leader, queue)
            selected = set(deviceids)
            leaders = [
                leader
                for leader, members in self._local_media_members.items()
                if leader not in pending
                and any(
                    self.active_local_media(member) is not None
                    for member in selected.intersection(members)
                )
            ]
            for leader in leaders:
                sender = self.local_media_sessions.get(leader)
                task = self.local_media_tasks.get(leader)
                # Natural EOF cleanup can finish while another sender is awaited.
                if (
                    sender is None
                    or task is None
                    or task.done()
                    or self.active_local_media(leader) is None
                ):
                    continue
                try:
                    queue = self._queues[leader]
                    if not paused and queue.gapless_seek_sample is not None:
                        await self._restart_gapless_seek(
                            leader, queue, sender, queue.gapless_seek_sample
                        )
                    else:
                        await (sender.pause() if paused else sender.resume())
                except BaseException as err:
                    if not sender.healthy:
                        await self._stop_local_media_locked([leader])
                    if isinstance(err, (OSError, ValueError, TimeoutError, PairingError)):
                        action = "pause" if paused else "resume"
                        raise PlayFiError(
                            f"Unable to {action} local media ({type(err).__name__})"
                        ) from err
                    raise

    @staticmethod
    def _duplicate_gapless_legs(legs: tuple[_GaplessLeg, ...]) -> tuple[_GaplessLeg, ...]:
        """Retain the exact audio already prepared, with independent file offsets."""
        copies: list[_GaplessLeg] = []
        try:
            for leg in legs:
                source = open(f"/proc/self/fd/{leg.source.fileno()}", "rb")
                copies.append(replace(leg, source=source))
                if PlayFiCoordinator._file_identity(source) != leg.identity:
                    raise PlayFiError("Prepared gapless audio changed during playback")
        except BaseException:
            for leg in copies:
                leg.source.close()
            raise
        return tuple(copies)

    async def _retain_gapless_suffix(self, queue: _OwnedQueue) -> tuple[_GaplessLeg, ...]:
        by_entry = {leg.entry: leg for leg in queue.gapless_legs}
        selection = queue.playlist
        legs = []
        while selection is not None and (leg := by_entry.get(selection.selected)) is not None:
            legs.append(leg)
            if queue.repeat == RepeatMode.ONE and (len(legs) > 1 or queue.buffered_next is None):
                break
            selection = selection.navigate(1)

        successor = queue.buffered_next
        if not legs or (
            successor is not None and (len(legs) < 2 or legs[1].entry is not successor)
        ):
            raise PlayFiError("Unable to retain the buffered gapless tracks")

        future = self.hass.async_add_executor_job(self._duplicate_gapless_legs, tuple(legs))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:

            async def close_copies() -> None:
                copies = await future
                await self._close_gapless_readers([leg.source for leg in copies])

            await self._wait_local_media_cleanup(
                asyncio.gather(close_copies(), return_exceptions=True)
            )
            raise

    async def _restart_gapless_seek(
        self, leader: str, queue: _OwnedQueue, sender: LocalMediaSender, sample: int
    ) -> None:
        """Replace only the audio stream after the exact suffix is ready."""
        selected = queue.playlist.selected
        track = self._local_media_tracks[leader]
        info = track.info
        assert isinstance(info, FlacInfo)
        attempt = queue.attempt
        members = self._local_media_members[leader]
        cancelled = Event()
        self._local_media_preparation = (set(members), cancelled)
        legs: tuple[_GaplessLeg, ...] = ()
        encoded = None
        detached = False
        was_paused = sender.paused

        def owns_track() -> bool:
            return self._owns_gapless_track(leader, queue, sender, attempt, selected)

        try:
            # Freeze an audible track while preparing the replacement. This
            # keeps the receiver from advancing across the buffered boundary.
            self.async_update_listeners()
            if not was_paused:
                await sender.pause()
            if cancelled.is_set() or not owns_track():
                raise PlayFiError("Local-media seek was cancelled or the track changed")
            legs = await self._retain_gapless_suffix(queue)
            stream, encoded = await self._prepare_gapless_sources(
                tuple(leg.source for leg in legs), cancelled=cancelled, start_sample=sample
            )
            if cancelled.is_set() or not owns_track():
                raise PlayFiError("Local-media seek was cancelled or the track changed")
            assert encoded is not None
            # Fence old callbacks before cancellation, including receiver
            # announcements delivered while the old audio socket closes.
            queue.attempt = object()
            queue.gapless_running = False
            queue.gapless_seek_sample = None
            queue.awaiting_audio = True
            detached = True
            with self._watch_queue(leader, queue):
                if not await self._take_local_media_session(leader, sender):
                    raise PlayFiError("Local-media session closed during seek")
                if cancelled.is_set() or self._local_media_shutdown:
                    raise PlayFiError("Local-media seek was cancelled")
                if not self._queue_ownership_valid(leader, queue):
                    raise PlayFiError("Local-media ownership changed")
                self.local_media_sessions[leader] = sender
                self._local_media_members[leader] = members
                self._local_media_sources[leader] = encoded
                self._local_media_tracks[leader] = track
                # Start the grace period when the sender first reports new audio.
                queue.gapless_seek_report_until = 0.0
                # Enter the runner's cleanup scope before transferring the open readers.
                task = self.hass.async_create_background_task(
                    self._run_local_media(
                        leader,
                        sender,
                        encoded,
                        info,
                        track.artist,
                        track.album,
                        track.title,
                        track.duration_ms,
                        (stream, legs, sample / info.samplerate),
                    ),
                    "Play-Fi gapless seek",
                    eager_start=True,
                )
                encoded = None
                legs = ()
                if not task.done():
                    self.local_media_tasks[leader] = task
        except BaseException:
            if detached:
                if self._queues.get(leader) is queue:
                    self._queues.pop(leader)
                await self._wait_local_media_cleanup(
                    asyncio.gather(
                        self._release_local_sender(leader, queue, sender), return_exceptions=True
                    )
                )
                self.async_update_listeners()
            elif self.local_media_sessions.get(leader) is sender:
                if cancelled.is_set() or not sender.healthy:
                    await self._stop_local_media_locked([leader])
                elif not was_paused and sender.paused and self._queue_valid(leader, queue):
                    try:
                        await sender.resume()
                    except (OSError, TimeoutError, PairingError):
                        await self._stop_local_media_locked([leader])
            raise
        finally:
            self._local_media_preparation = None
            self.async_update_listeners()
            readers = [leg.source for leg in legs]
            if encoded is not None:
                readers.append(encoded)
            await self._close_gapless_readers(readers)

    async def async_seek_local_media(self, deviceids: list[str], position: float) -> None:
        """Seek current owned streams once per leader, serialized with their teardown."""
        if not valid_seek_position(position):
            raise PlayFiError("Local-media seek position must be a finite non-negative number")
        attempts = {
            leader: (self._queues[leader].attempt, self._queues[leader].playlist.selected)
            for leader in self._owned_leaders(deviceids)
        }
        async with self._local_media_lock:
            if any(self._queues[k].pending for k in self._owned_leaders(deviceids)):
                raise PlayFiError("Local media is not ready to seek")
            selected = set(deviceids)
            targets = []
            for leader, members in self._local_media_members.items():
                if not selected.intersection(members):
                    continue
                if leader not in attempts or self._queues.get(leader) is None:
                    continue
                queue = self._queues[leader]
                if (queue.attempt, queue.playlist.selected) != attempts[leader]:
                    continue
                track = self.active_local_media(leader)
                if track is None:
                    continue
                # Validate every selected stream before changing any of them.
                if position > (track.duration_ms + 999) // 1000:
                    raise PlayFiError("Local-media seek position exceeds the track duration")
                if self.local_media_progress(leader) is None:
                    raise PlayFiError("Local media is not ready to seek")
                targets.append((leader, queue, track))
            if not targets:
                raise PlayFiError("No owned local-media stream to seek")
            for leader, queue, track in targets:
                sender = self.local_media_sessions.get(leader)
                task = self.local_media_tasks.get(leader)
                # Another stream can finish naturally while an earlier seek is awaited.
                if (
                    sender is None
                    or task is None
                    or task.done()
                    or self._queues.get(leader) is not queue
                    or (queue.attempt, queue.playlist.selected) != attempts[leader]
                    or self.active_local_media(leader) is not track
                ):
                    continue
                if position >= track.duration_ms / 1000:
                    await self._navigate_locked(leader, queue, 1)
                    continue
                try:
                    if queue.gapless_running:
                        info = track.info
                        assert isinstance(info, FlacInfo) and info.total_samples is not None
                        sample = min(
                            int(position * info.samplerate),
                            info.total_samples - PLAYFI_FLAC_BLOCK_SIZE,
                        )
                        if sender.paused:
                            queue.gapless_seek_sample = sample
                            queue.selected_at = dt_util.utcnow()
                            self.async_update_listeners()
                        else:
                            await self._restart_gapless_seek(leader, queue, sender, sample)
                    else:
                        await sender.seek(position)
                except BaseException as err:
                    if not sender.healthy:
                        await self._stop_local_media_locked([leader])
                    if isinstance(err, (OSError, ValueError, TimeoutError, PairingError)):
                        raise PlayFiError(
                            f"Unable to seek local media ({type(err).__name__})"
                        ) from err
                    raise

    def local_stop_pending(self, deviceid: str) -> bool:
        """The receiver still announces the local track HA just stopped."""
        stopped = self._stopped_reports.get(deviceid)
        return stopped is not None and time.monotonic() < stopped[1]

    async def async_stop_local_media(self, deviceids: list[str]) -> None:
        """Wait for the old stream's complete cleanup before allowing replacement."""
        if preparation := self._local_media_preparation:
            members, cancelled = preparation
            if members.intersection(deviceids):
                cancelled.set()
        async with self._local_media_lock:
            targets = self.with_pair_partners(deviceids)
            # Stop retires the queue before the receiver broadcasts idle. Suppress
            # only its unchanged report, never a new source or an idle selection.
            for leader in self._owned_leaders(targets):
                queue = self._queues[leader]
                if queue.loaded is None or not self._queue_valid(leader, queue):
                    continue
                for member, _, _ in queue.signature:
                    report = self._local_source_report(member)
                    source, title, state, _ = report
                    if (
                        source == "local_media"
                        and title == queue.loaded.track.title
                        and state in ("1", "2")
                    ):
                        self._stopped_reports[member] = (
                            report,
                            time.monotonic() + _LOCAL_REPORT_GRACE,
                        )
            await self._stop_local_media_locked(targets)

    async def async_quiesce_local_media(self) -> None:
        """Block new playback immediately and finish draining even if unload is cancelled."""
        self._local_media_shutdown = True
        if preparation := self._local_media_preparation:
            preparation[1].set()
        results = await self._wait_local_media_cleanup(
            asyncio.gather(self._drain_local_media(), return_exceptions=True)
        )
        if isinstance(results[0], BaseException):
            raise results[0]

    def allow_local_media_requests(self) -> None:
        """A failed unload can accept fresh requests once its queues have been cleared."""
        self._local_media_shutdown = False

    async def _drain_local_media(self) -> None:
        async with self._local_media_lock:
            await self._stop_local_media_locked(
                list(self._queues.keys() | self.local_media_sessions.keys())
            )
            await self._cancel_local_media_tasks(list(self._queue_transitions))
            self._queue_transitions.clear()

    # Order for sending and reading a pair: left channel first (live pair: left first).
    _PAIR_CHANNEL_ORDER = {"l": 0, "r": 1}

    async def async_set_pair_volume(self, key: str, volume: int) -> None:
        """Set a stereo pair's volume with one query-17 frame per member, left first.

        Live-verified 2026-11-02 on a bare pair: 17 to one member changed only that member,
        so both members must be addressed; one lock, both frames, same value.
        Aux zones use the separate source-routed group volume path.
        """
        members = self.stereo_pairs.get(key)
        if not members:
            raise PlayFiError(f"Stereo pair {key} is not available right now")
        # Each member's own old volume: a pair can be unbalanced, so never restore one shared value.
        old = {
            member: old_volume
            for member in members
            if (old_volume := self.volume_of(member)) is not None
        }

        def order(deviceid: str) -> int:
            return self._PAIR_CHANNEL_ORDER.get(self._device(deviceid).zone_channel, 2)

        async def _rollback() -> None:
            """A half-set pair (left changed, right refused) is a broken state: restore."""
            for member in sorted(old, key=order):
                try:
                    await self.async_control(member, volume_frame(old[member]))
                except PlayFiError as err:
                    _LOGGER.warning(
                        "Restoring the pair volume after a failed change failed: %s", err
                    )

        await self._async_ops(
            [(member, volume_frame(volume)) for member in sorted(members, key=order)],
            on_error=_rollback,
        )

    def pair_volume(self, key: str) -> int | None:
        """The pair's volume as announced by its left member (the app shows one value)."""
        devices = [
            device
            for device in (self.devices.get(member) for member in self.stereo_pairs.get(key, []))
            if device is not None
        ]
        if not devices:
            return None
        devices.sort(key=lambda device: self._PAIR_CHANNEL_ORDER.get(device.zone_channel, 2))
        return self.volume_of(devices[0].deviceid)

    # ---- Spotify groups (queries 18 / 19 / 21) ----

    @property
    def spotify_groups(self) -> dict[str, dict]:
        """Leader id -> {"name", "members"} of every Spotify group the devices announce.

        Members are the leader first, then every device announcing the same leaderid, plus the
        partners of a stereo pair in the group (the right speaker of a pair may not announce the
        group itself, live 2026-11-05).
        """
        groups: dict[str, dict] = {}
        for device in self.devices.values():
            leader = device.service_group.get("leaderid")
            if not leader:
                continue
            group = groups.setdefault(leader, {"name": "", "members": []})
            if device.deviceid == leader or not group["name"]:
                group["name"] = device.service_group.get("name", "")
            group["members"].append(device.deviceid)
        for leader, group in groups.items():
            members = self.with_pair_partners([leader, *sorted(group["members"])])
            group["members"] = [m for m in members if m in self.devices or m == leader]
        return groups

    def spotify_group_leader(self, deviceids: list[str]) -> str:
        """Leader of the Spotify group one of these devices is in (error if none)."""
        for leader, group in self.spotify_groups.items():
            if any(deviceid in group["members"] for deviceid in deviceids):
                return leader
        raise PlayFiError("The selected device is not in a Spotify group right now")

    def _spotify_group(self, leader: str) -> dict:
        group = self.spotify_groups.get(leader)
        if group is None:
            raise PlayFiError("That Spotify group is not announced by the speakers right now")
        return group

    def _start_join_guard(self, deviceids: list[str], volume: int | None) -> None:
        """Hold new members at `volume` (or their volume before the join) for SPOTIFY_GUARD_TIME."""
        until = time.monotonic() + SPOTIFY_GUARD_TIME
        for deviceid in deviceids:
            target = volume if volume is not None else self.volume_of(deviceid)
            if target is None:
                _LOGGER.warning(
                    "No volume known for %s; it may play loud while joining the Spotify group",
                    self.devices[deviceid].name if deviceid in self.devices else deviceid,
                )
                continue
            self._join_guard[deviceid] = (target, until)
            self._join_guard_sent.pop(deviceid, None)

    @callback
    def _check_join_guard(self, devices: dict[str, PlayFiDevice]) -> None:
        """On every status: put a guarded new member back to its volume if it announces another."""
        now = time.monotonic()
        for deviceid, device in devices.items():
            guard = self._join_guard.get(deviceid)
            if guard is None:
                continue
            target, until = guard
            if now > until:
                del self._join_guard[deviceid]
                continue
            if device.raw_volume == target:
                continue
            if now - self._join_guard_sent.get(deviceid, 0.0) < SPOTIFY_GUARD_RESEND:
                continue
            self._join_guard_sent[deviceid] = now
            _LOGGER.info(
                "%s announces volume %s while joining a Spotify group; setting it back to %s",
                device.name,
                device.raw_volume,
                target,
            )
            self.hass.async_create_task(self._async_guard_volume(deviceid, target))

    async def _async_guard_volume(self, deviceid: str, volume: int) -> None:
        try:
            await self.async_control(deviceid, volume_frame(volume))
        except PlayFiError as err:
            _LOGGER.debug("Volume guard write failed (retrying on the next status): %s", err)

    async def async_create_spotify_group(
        self, leader: str, others: list[str], name: str, volume: int | None = None
    ) -> None:
        """Create a Spotify group: query 18 to every member, leader first (app frame shape).

        The member list holds the leader first, then the others; a stereo pair is listed with
        both speakers (as the app does). If a member refuses, the group is removed again.
        """
        name = name.strip()
        if not name:
            raise PlayFiError("Enter a name for the Spotify group")
        members = self.with_pair_partners([leader, *others])
        for deviceid in members:
            device = self._device(deviceid)
            if device.service_group:
                raise PlayFiError(
                    f"{device.name} is already in the Spotify group "
                    f"{device.service_group.get('name')}; remove it from that group first"
                )

        async def _rollback() -> None:
            for deviceid in members:
                try:
                    await self.async_control(
                        deviceid,
                        service_group_frame(
                            QUERY_SERVICE_GROUP_REMOVE, deviceid, name, leader, members
                        ),
                    )
                except PlayFiError as err:
                    _LOGGER.warning("Removing the half-created Spotify group failed: %s", err)

        self._start_join_guard([m for m in members if m != leader], volume)
        await self._async_ops(
            [
                (m, service_group_frame(QUERY_SERVICE_GROUP_ADD, m, name, leader, members))
                for m in members
            ],
            on_error=_rollback,
        )

    async def async_rename_spotify_group(self, leader: str, name: str) -> None:
        """Rename: query 21 with the new name and the old one as oldname, to every member."""
        name = name.strip()
        if not name:
            raise PlayFiError("Enter a name for the Spotify group")
        group = self._spotify_group(leader)
        members = group["members"]
        await self._async_ops(
            [
                (
                    m,
                    service_group_frame(
                        QUERY_SERVICE_GROUP_RENAME, m, name, leader, members, oldname=group["name"]
                    ),
                )
                for m in members
            ]
        )

    async def async_delete_spotify_group(self, leader: str) -> None:
        """Delete for good: query 19 to every member (the app's delete, live 2026-11-05)."""
        group = self._spotify_group(leader)
        members = group["members"]
        await self._async_ops(
            [
                (
                    m,
                    service_group_frame(
                        QUERY_SERVICE_GROUP_REMOVE, m, group["name"], leader, members
                    ),
                )
                for m in members
            ]
        )

    async def async_set_spotify_group_members(
        self, leader: str, others: list[str], volume: int | None = None
    ) -> None:
        """Change who is in the group the way the app does: 19 to the old members, 18 to the new.

        New members are held at their volume while they join (the full-volume blast).
        """
        group = self._spotify_group(leader)
        old = group["members"]
        new = self.with_pair_partners([leader, *[o for o in others if o != leader]])
        if new == old:
            return
        if len(new) < 2:
            raise PlayFiError("A Spotify group needs at least one speaker besides the leader")
        name = group["name"]
        self._start_join_guard([m for m in new if m not in old], volume)
        ops = [
            (m, service_group_frame(QUERY_SERVICE_GROUP_REMOVE, m, name, leader, old)) for m in old
        ]
        ops += [
            (m, service_group_frame(QUERY_SERVICE_GROUP_ADD, m, name, leader, new)) for m in new
        ]
        await self._async_ops(ops)
