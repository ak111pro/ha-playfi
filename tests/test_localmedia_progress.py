"""Owned local-media timing: coherent HA snapshots without additional polling."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi.coordinator import pair_key  # noqa: E402
from custom_components.playfi.media_player import PairPlayer, SpeakerPlayer  # noqa: E402
from homeassistant.components.media_player import MediaPlayerEntityFeature  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402

from .common import SOURCE, SPEAKER_A, SPEAKER_B  # noqa: E402
from .test_integration import fake_discovery as _fake_discovery  # noqa: E402, F401
from .test_integration import no_refresh_delay as _no_refresh_delay  # noqa: E402, F401
from .test_integration import no_status_listener as _no_status_listener  # noqa: E402, F401
from .test_localmedia_play import FakeSender, _flac, _setup  # noqa: E402
from .test_localmedia_play import senders as _senders  # noqa: E402, F401


@pytest.fixture(autouse=True)
def _playfi_env(_fake_discovery, _no_status_listener, _no_refresh_delay):  # noqa: F811
    """Use example discovery and no network listener."""
    _fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"


@pytest.fixture
def senders(_senders):  # noqa: F811
    return _senders


def _player_id(hass, deviceid):
    entity_id = er.async_get(hass).async_get_entity_id(
        "media_player", "playfi", f"playfi-{deviceid}-player"
    )
    assert entity_id
    return entity_id


async def _start(hass, tmp_path, coordinator, deviceids, **kwargs):
    FakeSender.hold = True
    await coordinator.async_play_local_media(deviceids, _flac(tmp_path, 44100, 16), **kwargs)
    await hass.async_block_till_done()
    return coordinator.local_media_sessions[deviceids[0]]


def _assert_no_progress(coordinator, player, deviceid):
    assert coordinator.local_media_progress(deviceid) is None
    assert player.media_duration is None
    assert player.media_position is None
    assert player.media_position_updated_at is None
    assert "media_position_estimated" not in (player.extra_state_attributes or {})


@pytest.mark.parametrize("target", ["speaker", "pair", "tv"])
async def test_progress_uses_one_cached_utc_snapshot_for_every_player(
    hass, tmp_path, senders, target
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    deviceids = [SOURCE] if target == "tv" else [SPEAKER_A]
    player_key = deviceids[0]
    if target == "pair":
        for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
            coordinator.devices[member].fields["multichannel"] = {
                "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
                "channel": channel,
            }
        coordinator.async_set_updated_data(dict(coordinator.devices))
        await hass.async_block_till_done()
        player_key = pair_key(coordinator.devices[SPEAKER_A])
        player = PairPlayer(coordinator, player_key)
    else:
        player = SpeakerPlayer(coordinator, player_key)
    player.hass = hass
    sender = await _start(hass, tmp_path, coordinator, deviceids, duration_ms=160966)
    coordinator.devices[deviceids[0]].fields.update(
        metadata={"msource": "Local_Media", "trackname": "Example track"}, pstate="1"
    )
    _assert_no_progress(coordinator, player, deviceids[0])
    # Connecting and metadata alone do not prove that audio has started.
    sender.advance(50)
    _assert_no_progress(coordinator, player, deviceids[0])
    sampled_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    with patch("custom_components.playfi.coordinator.dt_util.utcnow", return_value=sampled_at):
        sender.ready()
        sender.advance(12.75)
        coordinator.async_update_listeners()
    progress = coordinator.local_media_progress(deviceids[0])
    assert progress is not None
    assert (progress.duration, progress.position, progress.updated_at) == (161, 12, sampled_at)
    if target == "pair":
        assert coordinator.local_media_progress(SPEAKER_B) is progress
    reads = sender.position_reads
    sender.advance(9)
    for _ in range(3):
        assert (player.media_duration, player.media_position, player.media_position_updated_at) == (
            161,
            12,
            sampled_at,
        )
    assert sender.position_reads == reads
    assert player.extra_state_attributes["media_position_estimated"] is True
    assert player.supported_features & MediaPlayerEntityFeature.SEEK
    await hass.async_block_till_done()
    state = hass.states.get(_player_id(hass, player_key))
    assert state.attributes["media_duration"] == 161
    assert state.attributes["media_position"] == 12
    assert state.attributes["media_position_updated_at"] == sampled_at
    assert state.attributes["media_position_estimated"] is True
    assert sampled_at.utcoffset() == timedelta(0)
    await coordinator.async_stop_local_media(deviceids)
    _assert_no_progress(coordinator, player, deviceids[0])


@pytest.mark.parametrize("pstate", ["1", "2"])
async def test_stop_ignores_only_the_retired_report(hass, tmp_path, senders, pstate):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    player.hass = hass
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A], trackname="Example track")
    sender.ready()
    device = coordinator.devices[SPEAKER_A]
    device.fields.update(
        metadata={"msource": "Local_Media", "trackname": "Example track"}, pstate=pstate
    )
    coordinator.async_update_listeners()
    await player.async_media_stop()
    assert hass.states.get(_player_id(hass, SPEAKER_A)).state == "idle"
    assert player.source is None
    assert not player.supported_features & MediaPlayerEntityFeature.STOP
    assert coordinator.local_media_resync_status(SPEAKER_A) is None
    device.fields["volume"] = "12"
    coordinator.async_update_listeners()
    assert player.state == "idle"
    # Same title from another controller must become visible immediately.
    device.fields["paired"] = "192.0.2.231"
    coordinator.async_update_listeners()
    assert player.state == ("playing" if pstate == "1" else "paused")
    assert player.source == "Play-Fi app"


@pytest.mark.parametrize("change", ["expired", "missing_ip"])
async def test_stop_report_is_retired(hass, tmp_path, senders, change):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A], trackname="Example")
    sender.ready()
    coordinator.devices[SPEAKER_A].fields.update(
        metadata={"msource": "Local_Media", "trackname": "Example"}, pstate="1"
    )
    await coordinator.async_stop_local_media([SPEAKER_A])
    assert coordinator.local_stop_pending(SPEAKER_A)
    report, _ = coordinator._stopped_reports[SPEAKER_A]
    if change == "expired":
        coordinator._stopped_reports[SPEAKER_A] = (report, 0)
    else:
        coordinator.devices[SPEAKER_A].fields.pop("ipaddress")
    coordinator.async_update_listeners()
    assert not coordinator.local_stop_pending(SPEAKER_A)


async def test_stop_does_not_hide_unrelated_track(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A], trackname="First")
    sender.ready()
    coordinator.devices[SPEAKER_A].fields.update(
        metadata={"msource": "Local_Media", "trackname": "Other"}, pstate="1"
    )
    await coordinator.async_stop_local_media([SPEAKER_A])
    assert SpeakerPlayer(coordinator, SPEAKER_A).state == "playing"


async def test_pause_freezes_resume_advances_and_native_state_remains_authoritative(
    hass, tmp_path, senders
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    coordinator.devices[SPEAKER_A].fields.update(
        metadata={"msource": "Local_Media", "trackname": "Example track"}, pstate="1"
    )
    sender.ready()
    sender.advance(12.8)
    await coordinator.async_set_local_media_paused([SPEAKER_A], True)
    assert player.media_position == 12
    # Sender pause does not forge the speaker's announced state.
    assert player.state == "playing"
    coordinator.devices[SPEAKER_A].fields["pstate"] = "2"
    sample = datetime(2026, 1, 2, tzinfo=UTC)
    sender.advance(90)
    with patch("custom_components.playfi.coordinator.dt_util.utcnow", return_value=sample):
        coordinator.async_update_listeners()
    assert player.media_position == 12
    assert player.media_position_updated_at == sample
    assert player.state == "paused"
    await coordinator.async_set_local_media_paused([SPEAKER_A], False)
    sender.advance(5.2)
    coordinator.async_update_listeners()
    assert player.media_position == 18
    assert player.state == "paused"  # waits for the next native playing announce
    sender.advance(500)
    coordinator.async_update_listeners()
    assert player.media_position == player.media_duration == 100
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_replacement_reuses_sender_but_never_old_track_snapshot(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    sender.advance(40)
    coordinator.async_update_listeners()
    old_snapshot = coordinator._local_media_progress[SPEAKER_A]
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    await coordinator.async_play_local_media(
        [SPEAKER_A], _flac(tmp_path, 44100, 16), duration_ms=750, trackname="Replacement"
    )
    await hass.async_block_till_done()
    assert len(senders) == 1
    assert coordinator.local_media_sessions[SPEAKER_A] is sender
    _assert_no_progress(coordinator, player, SPEAKER_A)
    # Even an old cache retained across a handoff cannot attach to its new track.
    coordinator._local_media_progress[SPEAKER_A] = old_snapshot
    _assert_no_progress(coordinator, player, SPEAKER_A)
    sender.ready()
    assert player.media_position == 0
    assert player.media_duration == 1
    sender.advance(10)
    coordinator.async_update_listeners()
    assert player.media_position == 1
    # Replacing the source alone also invalidates the tuple without a broadcast.
    old_source = coordinator._local_media_sources[SPEAKER_A]
    coordinator._local_media_sources[SPEAKER_A] = object()
    _assert_no_progress(coordinator, player, SPEAKER_A)
    coordinator._local_media_sources[SPEAKER_A] = old_source
    await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("ending", ["stop", "eof", "failure", "unload", "cleanup_failure"])
async def test_every_ending_clears_progress(hass, tmp_path, senders, ending):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    sender.advance(3)
    coordinator.async_update_listeners()
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    assert player.media_position == 3
    if ending in ("eof", "failure"):
        if ending == "failure":
            sender.failure = ConnectionError("example transport failure")
        playback = coordinator.local_media_tasks[SPEAKER_A]
        sender.finish.set()
        # HA's general task drain excludes background playback. Its executor
        # file close and ownership cleanup must finish before these assertions.
        await asyncio.wait_for(playback, 1)
    elif ending == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    elif ending == "cleanup_failure":

        async def fail_unpair():
            raise OSError("example cleanup failure")

        with patch.object(sender, "unpair", fail_unpair):
            await coordinator.async_stop_local_media([SPEAKER_A])
    else:
        await coordinator.async_stop_local_media([SPEAKER_A])
    _assert_no_progress(coordinator, player, SPEAKER_A)
    assert coordinator._local_media_progress == {}
    assert sender.source.closed


@pytest.mark.parametrize("takeover", ["spotify", "aux_source", "aux_member", "unhealthy"])
async def test_external_takeover_hides_cached_timings_immediately(
    hass, tmp_path, senders, takeover
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    assert player.media_position == 0
    device = coordinator.devices[SPEAKER_A]
    if takeover == "spotify":
        device.fields["metadata"] = {"msource": "Spotify_Media"}
    elif takeover == "aux_source":
        device.fields["extin"] = "AndroidTV"
    elif takeover == "aux_member":
        coordinator.devices[SOURCE].fields["ipaddress"] = "192.0.2.20"
        device.fields["paired"] = "192.0.2.20"
    else:
        sender.broken = True
    _assert_no_progress(coordinator, player, SPEAKER_A)
    assert coordinator.active_local_media(SPEAKER_A) is None
    coordinator.async_update_listeners()
    assert coordinator._local_media_progress == {}
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_announced_local_app_metadata_has_no_invented_progress(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    device = coordinator.devices[SPEAKER_A]
    device.fields["metadata"] = {"msource": "Local_Media", "trackname": "App track"}
    device.fields["pstate"] = "1"
    coordinator.async_update_listeners()
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    _assert_no_progress(coordinator, player, SPEAKER_A)


async def test_estimate_attribute_merges_existing_zone_shares(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SOURCE])
    sender.ready()
    player = SpeakerPlayer(coordinator, SOURCE)
    with (
        patch.object(player, "_zone_open", return_value=True),
        patch.object(coordinator, "zone_shares", return_value={SOURCE: 75}),
    ):
        assert player.extra_state_attributes == {
            "media_position_estimated": True,
            "local_queue_length": 1,
            "local_queue_position": 1,
            "local_queue_remaining": 0,
            "zone_shares": {coordinator.unit_name(SOURCE): 75},
        }
    await coordinator.async_stop_local_media([SOURCE])


async def test_pair_ignores_stale_follower_metadata_but_hides_definite_aux_takeover(
    hass, tmp_path, senders
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    for deviceid, ip in [
        (SPEAKER_A, "192.0.2.10"),
        (SPEAKER_B, "192.0.2.11"),
        (SOURCE, "192.0.2.20"),
    ]:
        coordinator.devices[deviceid].fields["ipaddress"] = ip
    for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        coordinator.devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": channel,
        }
    coordinator.devices[SPEAKER_B].fields["metadata"] = {"msource": "Spotify_Media"}
    coordinator.devices[SPEAKER_B].fields["paired"] = "192.0.2.10"
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    player = PairPlayer(coordinator, pair_key(coordinator.devices[SPEAKER_A]))
    player.hass = hass
    assert player.media_position == 0
    assert coordinator.local_media_progress(SPEAKER_B) is not None
    assert coordinator.active_local_media(SPEAKER_B) is not None
    assert player.source == "Home Assistant"
    assert player.supported_features & MediaPlayerEntityFeature.STOP
    coordinator.devices[SPEAKER_B].fields["paired"] = "192.0.2.20"
    _assert_no_progress(coordinator, player, SPEAKER_A)
    _assert_no_progress(coordinator, player, SPEAKER_B)
    assert coordinator.active_local_media(SPEAKER_B) is None
    assert not player.supported_features & MediaPlayerEntityFeature.STOP
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_existing_broadcast_samples_all_clocks_with_one_timestamp(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    first = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    second = await _start(hass, tmp_path, coordinator, [SPEAKER_B])
    first.ready()
    second.ready()
    first.advance(2.7)
    second.advance(7.2)
    reads = (first.position_reads, second.position_reads)
    first_cached = coordinator.local_media_progress(SPEAKER_A)
    assert first_cached.position == 0
    assert reads == (first.position_reads, second.position_reads)
    sample = datetime(2026, 1, 2, tzinfo=UTC)
    with patch("custom_components.playfi.coordinator.dt_util.utcnow", return_value=sample) as clock:
        coordinator.async_update_listeners()
    clock.assert_called_once_with()
    assert (first.position_reads, second.position_reads) == (reads[0] + 1, reads[1] + 1)
    a = coordinator.local_media_progress(SPEAKER_A)
    b = coordinator.local_media_progress(SPEAKER_B)
    assert (a.position, b.position) == (2, 7)
    assert a.updated_at == b.updated_at == sample
    await coordinator.async_stop_local_media([SPEAKER_A, SPEAKER_B])
