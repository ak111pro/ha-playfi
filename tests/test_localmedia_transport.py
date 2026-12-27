"""Owned local-stream transport routing and lifecycle safety; no live speakers."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, call, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi.coordinator import pair_key  # noqa: E402
from custom_components.playfi.protocol import TRANSPORT_PAUSE, TRANSPORT_PLAY  # noqa: E402
from homeassistant.components.media_player import (  # noqa: E402
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.components.media_player.const import DATA_COMPONENT  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from .common import SOURCE, SPEAKER_A, SPEAKER_B  # noqa: E402
from .test_integration import _broadcast, _player  # noqa: E402
from .test_integration import fake_discovery as _fake_discovery  # noqa: E402, F401
from .test_integration import no_refresh_delay as _no_refresh_delay  # noqa: E402, F401
from .test_integration import no_status_listener as _no_status_listener  # noqa: E402, F401
from .test_localmedia_play import FakeSender, _flac, _setup  # noqa: E402
from .test_localmedia_play import senders as _senders  # noqa: E402, F401


@pytest.fixture(autouse=True)
def _playfi_env(_fake_discovery, _no_status_listener, _no_refresh_delay):  # noqa: F811
    """Use fake discovery and disable production UDP/status traffic."""
    _fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"


@pytest.fixture
def senders(_senders):  # noqa: F811
    """Expose the shared fake sender fixture."""
    return _senders


@pytest.mark.parametrize("target", ["speaker", "pair", "tv"])
async def test_owned_transport_routes_once_without_optimistic_state(
    hass, tmp_path, senders, target
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    leader = SOURCE if target == "tv" else SPEAKER_A
    ident = leader
    if target == "pair":
        for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
            coordinator.devices[member].fields["multichannel"] = {
                "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
                "channel": channel,
            }
        ident = pair_key(coordinator.devices[SPEAKER_A])
        coordinator.async_set_updated_data(dict(coordinator.devices))
        await hass.async_block_till_done()
    player_id = _player(hass, ident)
    player = hass.data[DATA_COMPONENT].get_entity(player_id)
    assert player is not None
    if target == "tv":
        assert not player.supported_features & (
            MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.PAUSE
        )
    FakeSender.hold = True
    await coordinator.async_play_local_media([leader], _flac(tmp_path, 44100, 16))
    _broadcast(
        coordinator,
        leader,
        metadata={"msource": "local_media", "trackname": "Example Track"},
        pstate="1",
    )
    await hass.async_block_till_done()
    required = (
        MediaPlayerEntityFeature.PLAY
        | MediaPlayerEntityFeature.PAUSE
        | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.MEDIA_ENQUEUE
        | MediaPlayerEntityFeature.NEXT_TRACK
        | MediaPlayerEntityFeature.PREVIOUS_TRACK
        | MediaPlayerEntityFeature.SHUFFLE_SET
        | MediaPlayerEntityFeature.REPEAT_SET
    )
    assert player.supported_features & required == required
    assert not player.supported_features & MediaPlayerEntityFeature.SEEK
    senders[0].ready()
    transport = AsyncMock()
    try:
        with patch.object(coordinator, "async_transport", transport):
            await hass.services.async_call(
                "media_player", "media_pause", {"entity_id": player_id}, blocking=True
            )
            assert senders[0].paused and senders[0].pause_calls == 1
            assert player.state == MediaPlayerState.PLAYING
            _broadcast(coordinator, leader, pstate="2")
            await hass.async_block_till_done()
            assert player.state == MediaPlayerState.PAUSED
            await hass.services.async_call(
                "media_player", "media_play", {"entity_id": player_id}, blocking=True
            )
            assert not senders[0].paused and senders[0].resume_calls == 1
            assert player.state == MediaPlayerState.PAUSED
            _broadcast(coordinator, leader, pstate="1")
            await hass.async_block_till_done()
            assert player.state == MediaPlayerState.PLAYING
        transport.assert_not_awaited()
        if target == "pair":
            await coordinator.async_set_local_media_paused([SPEAKER_B, SPEAKER_A, SPEAKER_B], True)
            assert senders[0].pause_calls == 2
    finally:
        await coordinator.async_stop_local_media([leader])


@pytest.mark.parametrize("source", ["spotify_media", "dlna_media", "local_media"])
async def test_external_transport_keeps_query31(hass, tmp_path, senders, source):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = hass.data[DATA_COMPONENT].get_entity(_player(hass, SPEAKER_A))
    assert player is not None
    _broadcast(coordinator, SPEAKER_A, metadata={"msource": source, "trackname": "Other"})
    transport = AsyncMock()
    with patch.object(coordinator, "async_transport", transport):
        await player.async_media_pause()
        await player.async_media_play()
    assert transport.await_args_list == [
        call(SPEAKER_A, TRANSPORT_PAUSE, 1),
        call(SPEAKER_A, TRANSPORT_PLAY, 1),
    ]
    assert not senders


async def test_source_change_prevents_control_of_still_owned_sender(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    player = hass.data[DATA_COMPONENT].get_entity(_player(hass, SPEAKER_A))
    assert player is not None
    _broadcast(coordinator, SPEAKER_A, metadata={"msource": "spotify_media", "trackname": "Other"})
    transport = AsyncMock()
    try:
        await coordinator.async_set_local_media_paused([SPEAKER_A], True)
        with patch.object(coordinator, "async_transport", transport):
            await player.async_media_pause()
            await player.async_media_play()
        assert senders[0].pause_calls == senders[0].resume_calls == 0
        assert transport.await_args_list == [
            call(SPEAKER_A, TRANSPORT_PAUSE, 1),
            call(SPEAKER_A, TRANSPORT_PLAY, 1),
        ]
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("paused", [True, False])
@pytest.mark.parametrize("unhealthy", [True, False])
async def test_transport_error_is_sanitized_and_uncertain_session_is_cleaned(
    hass, tmp_path, senders, paused, unhealthy
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    await asyncio.sleep(0)
    sender = senders[0]
    source = coordinator._local_media_sources[SPEAKER_A]
    task = coordinator.local_media_tasks[SPEAKER_A]

    async def fail():
        sender.broken = unhealthy
        error = ConnectionError if unhealthy else ValueError
        raise error("private example details")

    try:
        with patch.object(sender, "pause" if paused else "resume", fail):
            with pytest.raises(HomeAssistantError) as raised:
                await coordinator.async_set_local_media_paused([SPEAKER_A], paused)
        action = "pause" if paused else "resume"
        error_name = "ConnectionError" if unhealthy else "ValueError"
        assert str(raised.value) == f"Unable to {action} local media ({error_name})"
        if unhealthy:
            assert task.done() and source.closed and sender.unpaired == 1
            assert not coordinator.local_media_sessions and not coordinator.local_media_tasks
            assert coordinator.active_local_media(SPEAKER_A) is None
        else:
            assert sender.healthy and not task.done() and not source.closed
            await coordinator.async_set_local_media_paused([SPEAKER_A], True)
            await coordinator.async_set_local_media_paused([SPEAKER_A], False)
            assert sender.pause_calls == sender.resume_calls == 1
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("operation", ["stop", "unload", "replace"])
async def test_pause_serializes_with_cleanup_and_replacement(hass, tmp_path, senders, operation):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    await coordinator.async_play_local_media([SPEAKER_A], path)
    await asyncio.sleep(0)
    sender = senders[0]
    source = coordinator._local_media_sources[SPEAKER_A]
    old_task = coordinator.local_media_tasks[SPEAKER_A]
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await release.wait()
        await FakeSender.pause(sender)

    control = cleanup = None
    try:
        with patch.object(sender, "pause", pause):
            control = asyncio.create_task(
                coordinator.async_set_local_media_paused([SPEAKER_A], True)
            )
            await asyncio.wait_for(entered.wait(), 1)
            if operation == "unload":
                cleanup = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
            elif operation == "replace":
                cleanup = asyncio.create_task(coordinator.async_play_local_media([SPEAKER_A], path))
            else:
                cleanup = asyncio.create_task(coordinator.async_stop_local_media([SPEAKER_A]))
            await asyncio.sleep(0)
            assert not cleanup.done() and not source.closed
            assert coordinator.local_media_tasks[SPEAKER_A] is old_task
            release.set()
            await asyncio.gather(control, cleanup)
        assert source.closed and old_task.done()
        if operation == "replace":
            assert len(senders) == 1 and sender.healthy and not sender.paused
            assert coordinator.local_media_tasks[SPEAKER_A] is not old_task
            assert coordinator.active_local_media(SPEAKER_A) is not None
        else:
            assert sender.unpaired == 1 and not coordinator.local_media_sessions
            assert not coordinator.local_media_tasks
            await coordinator.async_set_local_media_paused([SPEAKER_A], False)
            assert sender.resume_calls == 0
    finally:
        release.set()
        await asyncio.gather(*(task for task in (control, cleanup) if task), return_exceptions=True)
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_finished_track_cannot_be_paused_or_resumed(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    # Natural EOF finishes through a background task, including executor cleanup.
    playback = coordinator.local_media_tasks.get(SPEAKER_A)
    if playback is not None:
        await asyncio.wait_for(playback, 1)
    await coordinator.async_set_local_media_paused([SPEAKER_A], True)
    await coordinator.async_set_local_media_paused([SPEAKER_A], False)
    assert senders[0].pause_calls == senders[0].resume_calls == 0
    assert not coordinator.local_media_tasks and not coordinator.local_media_sessions


async def test_completed_task_does_not_expose_owned_transport(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    task = coordinator.local_media_tasks[SPEAKER_A]
    completed = asyncio.create_task(asyncio.sleep(0))
    await completed
    coordinator.local_media_tasks[SPEAKER_A] = completed
    try:
        assert coordinator.active_local_media(SPEAKER_A) is None
        await coordinator.async_set_local_media_paused([SPEAKER_A], True)
        await coordinator.async_set_local_media_paused([SPEAKER_A], False)
        assert senders[0].pause_calls == senders[0].resume_calls == 0
    finally:
        coordinator.local_media_tasks[SPEAKER_A] = task
        await coordinator.async_stop_local_media([SPEAKER_A])
