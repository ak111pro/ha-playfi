"""Services for Play-Fi group, multichannel-zone and aux (headfi) zone operations.

Every service targets Play-Fi devices by name (device selector). A stereo pair is a
device of its own; picking it, or one of its speakers, as an aux-zone member always
adds the whole pair so left and right play together. Picking a stereo pair for local
media sends one stream to the pair leader, which feeds the other member.
"""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .coordinator import PlayFiCoordinator, PlayFiError

SERVICE_JOIN_GROUP = "join_group"
SERVICE_LEAVE_GROUP = "leave_group"
SERVICE_ADD_ZONE = "add_zone"
SERVICE_REMOVE_ZONE = "remove_zone"
SERVICE_OPEN_AUX_ZONE = "open_aux_zone"
SERVICE_CLOSE_AUX_ZONE = "close_aux_zone"
SERVICE_RESYNC_AUX_ZONE = "resync_aux_zone"
SERVICE_CREATE_PAIR = "create_stereo_pair"
SERVICE_DISBAND_PAIR = "disband_stereo_pair"
SERVICE_RENAME_PAIR = "rename_stereo_pair"
SERVICE_DELETE_GROUP = "delete_group"
SERVICE_RENAME_GROUP = "rename_group"
SERVICE_CREATE_SPOTIFY = "create_spotify_group"
SERVICE_RENAME_SPOTIFY = "rename_spotify_group"
SERVICE_DELETE_SPOTIFY = "delete_spotify_group"
SERVICE_ADD_TO_SPOTIFY = "add_to_spotify_group"
SERVICE_REMOVE_FROM_SPOTIFY = "remove_from_spotify_group"
SERVICE_PLAY_LOCAL_MEDIA = "play_local_media"
SERVICE_STOP_LOCAL_MEDIA = "stop_local_media"

_VOLUME = vol.All(vol.Coerce(int), vol.Range(min=0, max=100))
_DEVICES = vol.All(cv.ensure_list, [cv.string], vol.Length(min=1))

_AUX = {
    vol.Required("source"): cv.string,
    vol.Required("members"): vol.All(cv.ensure_list, [cv.string], vol.Length(min=1)),
    vol.Optional("input"): cv.string,
}

SCHEMAS = {
    SERVICE_JOIN_GROUP: vol.Schema(
        {
            vol.Required("device"): cv.string,
            vol.Required("group"): cv.string,
            vol.Optional("channel", default="s"): cv.string,
        }
    ),
    SERVICE_LEAVE_GROUP: vol.Schema({vol.Required("device"): cv.string}),
    SERVICE_ADD_ZONE: vol.Schema(
        {
            vol.Required("device"): cv.string,
            vol.Required("zone"): cv.string,
            vol.Required("channel"): cv.string,
        }
    ),
    SERVICE_REMOVE_ZONE: vol.Schema({vol.Required("device"): cv.string}),
    SERVICE_OPEN_AUX_ZONE: vol.Schema(_AUX),
    SERVICE_CLOSE_AUX_ZONE: vol.Schema({vol.Required("source"): cv.string}),
    SERVICE_CREATE_PAIR: vol.Schema(
        {
            vol.Required("left"): cv.string,
            vol.Required("right"): cv.string,
            vol.Required("name"): cv.string,
        }
    ),
    SERVICE_DISBAND_PAIR: vol.Schema({vol.Required("pair"): cv.string}),
    SERVICE_RENAME_PAIR: vol.Schema(
        {vol.Required("pair"): cv.string, vol.Required("name"): cv.string}
    ),
    SERVICE_DELETE_GROUP: vol.Schema({vol.Required("group"): cv.string}),
    SERVICE_RENAME_GROUP: vol.Schema(
        {vol.Required("group"): cv.string, vol.Required("name"): cv.string}
    ),
    SERVICE_CREATE_SPOTIFY: vol.Schema(
        {
            vol.Required("leader"): cv.string,
            vol.Optional("members", default=[]): vol.All(cv.ensure_list, [cv.string]),
            vol.Required("name"): cv.string,
            vol.Optional("volume"): _VOLUME,
        }
    ),
    SERVICE_RENAME_SPOTIFY: vol.Schema(
        {vol.Required("group"): cv.string, vol.Required("name"): cv.string}
    ),
    SERVICE_DELETE_SPOTIFY: vol.Schema({vol.Required("group"): cv.string}),
    SERVICE_ADD_TO_SPOTIFY: vol.Schema(
        {
            vol.Required("group"): cv.string,
            vol.Required("members"): _DEVICES,
            vol.Optional("volume"): _VOLUME,
        }
    ),
    SERVICE_REMOVE_FROM_SPOTIFY: vol.Schema(
        {vol.Required("group"): cv.string, vol.Required("members"): _DEVICES}
    ),
    SERVICE_RESYNC_AUX_ZONE: vol.Schema(
        {
            **_AUX,
            vol.Optional("delay", default=2): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        }
    ),
    SERVICE_PLAY_LOCAL_MEDIA: vol.Schema(
        {
            vol.Required("device"): cv.string,
            vol.Required("file"): cv.string,
            vol.Optional("artist", default=""): cv.string,
            vol.Optional("album", default=""): cv.string,
            vol.Optional("track", default=""): cv.string,
            vol.Optional("volume"): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
        }
    ),
    SERVICE_STOP_LOCAL_MEDIA: vol.Schema({vol.Required("device"): cv.string}),
}


def _resolve(hass: HomeAssistant, device_id: str) -> tuple[PlayFiCoordinator, list[str], bool]:
    """Device registry id -> (coordinator, Play-Fi device ids, is_stereo_pair)."""
    device = dr.async_get(hass).async_get(device_id)
    ident = next((i for d, i in device.identifiers if d == DOMAIN), None) if device else None
    if device is None or ident is None:
        raise PlayFiError(f"{device_id} is not a Play-Fi device")
    coordinator = None
    # HA 2026.x: a device belongs to one entry (config_entry_id); older cores only have the set.
    entry_ids = (
        [device.config_entry_id]
        if hasattr(device, "config_entry_id")
        else list(device.config_entries)
    )
    for entry_id in entry_ids:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry and entry.domain == DOMAIN and entry.state is ConfigEntryState.LOADED:
            coordinator = entry.runtime_data
    if coordinator is None:
        raise PlayFiError(f"The Play-Fi integration for {device.name} is not loaded")
    if ident.startswith("pair-"):
        members = coordinator.stereo_pairs.get(ident)
        if not members:
            raise PlayFiError(f"{device.name} is not announced by the speakers right now")
        return coordinator, members, True
    return coordinator, [ident], False


def _single(hass: HomeAssistant, device_id: str) -> tuple[PlayFiCoordinator, str]:
    coordinator, ids, is_pair = _resolve(hass, device_id)
    if is_pair:
        raise PlayFiError("Pick a single speaker or source here, not a stereo pair")
    return coordinator, ids[0]


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    def _aux_targets(call: ServiceCall) -> tuple[PlayFiCoordinator, str, list[str]]:
        coordinator, source_id = _single(hass, call.data["source"])
        member_ids: list[str] = []
        for device_id in call.data["members"]:
            member_coordinator, ids, _ = _resolve(hass, device_id)
            if member_coordinator is not coordinator:
                raise PlayFiError("All devices must belong to the same Play-Fi setup")
            member_ids += ids
        return coordinator, source_id, [i for i in member_ids if i != source_id]

    async def handle_join(call: ServiceCall) -> None:
        coordinator, deviceid = _single(hass, call.data["device"])
        await coordinator.async_join_group(deviceid, call.data["group"], call.data["channel"])

    async def handle_leave(call: ServiceCall) -> None:
        coordinator, deviceid = _single(hass, call.data["device"])
        await coordinator.async_leave_group(deviceid)

    async def handle_add_zone(call: ServiceCall) -> None:
        coordinator, deviceid = _single(hass, call.data["device"])
        await coordinator.async_add_zone(deviceid, call.data["zone"], call.data["channel"])

    async def handle_remove_zone(call: ServiceCall) -> None:
        coordinator, deviceid = _single(hass, call.data["device"])
        await coordinator.async_remove_zone(deviceid)

    async def handle_open_aux_zone(call: ServiceCall) -> None:
        coordinator, source_id, member_ids = _aux_targets(call)
        await coordinator.async_open_aux_zone(
            source_id, member_ids, coordinator.aux_input_for(source_id, call.data.get("input"))
        )

    async def handle_resync_aux_zone(call: ServiceCall) -> None:
        coordinator, source_id, member_ids = _aux_targets(call)
        await coordinator.async_resync_aux_zone(
            source_id,
            member_ids,
            coordinator.aux_input_for(source_id, call.data.get("input")),
            call.data["delay"],
        )

    async def handle_close_aux_zone(call: ServiceCall) -> None:
        coordinator, source_id = _single(hass, call.data["source"])
        await coordinator.async_close_aux_zone(source_id)

    async def handle_create_pair(call: ServiceCall) -> None:
        coordinator, left_id = _single(hass, call.data["left"])
        right_coordinator, right_id = _single(hass, call.data["right"])
        if right_coordinator is not coordinator:
            raise PlayFiError("Both speakers must belong to the same Play-Fi setup")
        await coordinator.async_create_pair(left_id, right_id, call.data["name"])

    async def handle_disband_pair(call: ServiceCall) -> None:
        coordinator, _, is_pair = _resolve(hass, call.data["pair"])
        device = dr.async_get(hass).async_get(call.data["pair"])
        if not is_pair or device is None:
            raise PlayFiError("Pick a stereo pair device")
        key = next(i for d, i in device.identifiers if d == DOMAIN)
        await coordinator.async_disband_pair(key)

    async def handle_rename_pair(call: ServiceCall) -> None:
        coordinator, _, is_pair = _resolve(hass, call.data["pair"])
        registry = dr.async_get(hass)
        device = registry.async_get(call.data["pair"])
        if not is_pair or device is None:
            raise PlayFiError("Pick a stereo pair device")
        key = next(i for d, i in device.identifiers if d == DOMAIN)
        await coordinator.async_rename_pair(key, call.data["name"])
        # The device name follows the speakers; a name set by the user in HA stays.
        registry.async_update_device(device.id, name=call.data["name"].strip())

    def _group_owner(name: str) -> PlayFiCoordinator:
        coordinators = [
            entry.runtime_data
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED and name in entry.runtime_data.known_groups
        ]
        if not coordinators:
            raise PlayFiError(f"No speaker announces the group {name} right now")
        return coordinators[0]

    async def handle_delete_group(call: ServiceCall) -> None:
        name = call.data["group"].strip()
        await _group_owner(name).async_delete_group(name)

    async def handle_rename_group(call: ServiceCall) -> None:
        name = call.data["group"].strip()
        await _group_owner(name).async_rename_group(name, call.data["name"])

    def _unit(device_id: str, coordinator: PlayFiCoordinator | None = None):
        """Device -> (coordinator, ids); a stereo pair is led by its left speaker."""
        unit_coordinator, ids, is_pair = _resolve(hass, device_id)
        if coordinator is not None and unit_coordinator is not coordinator:
            raise PlayFiError("All devices must belong to the same Play-Fi setup")
        if is_pair:
            device = dr.async_get(hass).async_get(device_id)
            key = next(i for d, i in device.identifiers if d == DOMAIN)
            leader = unit_coordinator.pair_leader(key)
            ids = [leader, *[i for i in ids if i != leader]] if leader else ids
        return unit_coordinator, ids

    def _members(coordinator: PlayFiCoordinator, device_ids: list[str]) -> list[str]:
        result: list[str] = []
        for device_id in device_ids:
            result += _unit(device_id, coordinator)[1]
        return list(dict.fromkeys(result))

    def _group(device_id: str) -> tuple[PlayFiCoordinator, str]:
        coordinator, ids = _unit(device_id)
        return coordinator, coordinator.spotify_group_leader(ids)

    async def handle_create_spotify(call: ServiceCall) -> None:
        coordinator, leader_ids = _unit(call.data["leader"])
        others = [i for i in _members(coordinator, call.data["members"]) if i not in leader_ids]
        await coordinator.async_create_spotify_group(
            leader_ids[0], leader_ids[1:] + others, call.data["name"], call.data.get("volume")
        )

    async def handle_rename_spotify(call: ServiceCall) -> None:
        coordinator, leader = _group(call.data["group"])
        await coordinator.async_rename_spotify_group(leader, call.data["name"])

    async def handle_delete_spotify(call: ServiceCall) -> None:
        coordinator, leader = _group(call.data["group"])
        await coordinator.async_delete_spotify_group(leader)

    async def handle_add_to_spotify(call: ServiceCall) -> None:
        coordinator, leader = _group(call.data["group"])
        current = coordinator.spotify_groups[leader]["members"]
        added = _members(coordinator, call.data["members"])
        await coordinator.async_set_spotify_group_members(
            leader, [*current, *added], call.data.get("volume")
        )

    async def handle_remove_from_spotify(call: ServiceCall) -> None:
        coordinator, leader = _group(call.data["group"])
        removed = set(coordinator.with_pair_partners(_members(coordinator, call.data["members"])))
        if leader in removed:
            raise PlayFiError("The leader cannot leave its group; delete the group instead")
        current = coordinator.spotify_groups[leader]["members"]
        await coordinator.async_set_spotify_group_members(
            leader, [m for m in current if m not in removed]
        )

    async def handle_play_local_media(call: ServiceCall) -> None:
        coordinator, deviceids, _ = _resolve(hass, call.data["device"])
        await coordinator.async_play_local_media(
            deviceids,
            call.data["file"],
            artist=call.data["artist"],
            album=call.data["album"],
            trackname=call.data["track"],
            volume=call.data.get("volume"),
        )

    async def handle_stop_local_media(call: ServiceCall) -> None:
        coordinator, deviceids, _ = _resolve(hass, call.data["device"])
        await coordinator.async_stop_local_media(deviceids)

    handlers = {
        SERVICE_JOIN_GROUP: handle_join,
        SERVICE_LEAVE_GROUP: handle_leave,
        SERVICE_ADD_ZONE: handle_add_zone,
        SERVICE_REMOVE_ZONE: handle_remove_zone,
        SERVICE_OPEN_AUX_ZONE: handle_open_aux_zone,
        SERVICE_CLOSE_AUX_ZONE: handle_close_aux_zone,
        SERVICE_RESYNC_AUX_ZONE: handle_resync_aux_zone,
        SERVICE_CREATE_PAIR: handle_create_pair,
        SERVICE_DISBAND_PAIR: handle_disband_pair,
        SERVICE_RENAME_PAIR: handle_rename_pair,
        SERVICE_DELETE_GROUP: handle_delete_group,
        SERVICE_RENAME_GROUP: handle_rename_group,
        SERVICE_CREATE_SPOTIFY: handle_create_spotify,
        SERVICE_RENAME_SPOTIFY: handle_rename_spotify,
        SERVICE_DELETE_SPOTIFY: handle_delete_spotify,
        SERVICE_ADD_TO_SPOTIFY: handle_add_to_spotify,
        SERVICE_REMOVE_FROM_SPOTIFY: handle_remove_from_spotify,
        SERVICE_PLAY_LOCAL_MEDIA: handle_play_local_media,
        SERVICE_STOP_LOCAL_MEDIA: handle_stop_local_media,
    }
    for name, handler in handlers.items():
        hass.services.async_register(DOMAIN, name, handler, schema=SCHEMAS[name])
