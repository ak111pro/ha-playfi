"""Native HA queue actions and selected-vs-loaded presentation, without speaker traffic."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi import localqueue  # noqa: E402
from custom_components.playfi.coordinator import pair_key  # noqa: E402
from custom_components.playfi.localmedia import PlayResult  # noqa: E402
from custom_components.playfi.sensor import (  # noqa: E402
    MediaBitrateSensor,
    MediaFormatSensor,
    PairMediaFormatSensor,
)
from homeassistant.components.media_player import (  # noqa: E402
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.components.media_player.const import DATA_COMPONENT  # noqa: E402

from .common import SOURCE, SPEAKER_A, SPEAKER_B  # noqa: E402
from .test_integration import _broadcast, _player  # noqa: E402
from .test_integration import fake_discovery as _fake_discovery  # noqa: E402, F401
from .test_integration import no_refresh_delay as _no_refresh_delay  # noqa: E402, F401
from .test_integration import no_status_listener as _no_status_listener  # noqa: E402, F401
from .test_localmedia_play import FakeSender, _flac, _setup  # noqa: E402
from .test_localmedia_play import senders as _senders  # noqa: E402, F401
from .test_media_browser import _play, _setup_media_source  # noqa: E402


@pytest.fixture(autouse=True)
def _playfi_env(_fake_discovery, _no_status_listener, _no_refresh_delay):  # noqa: F811
    """Keep all discovery and receiver IO in the existing example fixtures."""
    _fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"


@pytest.fixture
def senders(_senders):  # noqa: F811
    FakeSender.hold = True
    yield _senders
    FakeSender.hold = False


def _track(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir()
    return _flac(directory, 44100, 16)


def _entity(hass, deviceid):
    return hass.data[DATA_COMPONENT].get_entity(_player(hass, deviceid))


async def _action(hass, player, action, **data):
    await hass.services.async_call(
        "media_player", action, {"entity_id": player.entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize("target", [SPEAKER_A, SOURCE])
async def test_idle_add_selects_paused_without_a_sender_and_native_stop_clears(
    hass, tmp_path, senders, target
):
    entry = await _setup(hass, tmp_path)
    player = _entity(hass, target)
    await _play(
        hass,
        player.entity_id,
        _track(tmp_path, "A"),
        enqueue="add",
        extra={"title": "Selected A", "artist": "Example Artist"},
    )
    await hass.async_block_till_done()
    try:
        assert player.state == MediaPlayerState.PAUSED
        assert player.media_title == "Selected A"
        assert player.media_artist == "Example Artist"
        assert player.media_position == 0
        assert player.source == "Home Assistant"
        attributes = player.extra_state_attributes
        assert attributes["local_queue_length"] == 1
        assert attributes["local_queue_position"] == 1
        assert attributes["local_queue_remaining"] == 0
        assert "media_content_id" not in attributes
        assert not player.supported_features & MediaPlayerEntityFeature.SEEK
        assert player.supported_features & MediaPlayerEntityFeature.MEDIA_ENQUEUE
        assert MediaFormatSensor(entry.runtime_data, target).native_value is None
        assert senders == []
        await _action(hass, player, "media_stop")
        assert entry.runtime_data.local_media_queue(target) is None
        assert "local_queue_length" not in (player.extra_state_attributes or {})
        assert senders == []
    finally:
        await entry.runtime_data.async_stop_local_media([target])


async def test_native_enqueue_modes_preserve_or_replace_future_without_native_skips(
    hass, tmp_path, senders
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _entity(hass, SPEAKER_A)
    tracks = {name: _track(tmp_path, name) for name in "ABCDE"}
    try:
        await _play(hass, player.entity_id, tracks["A"], extra={"title": "A"})
        await hass.async_block_till_done()
        sender = senders[0]
        source = sender.source
        for name, mode in (("B", "add"), ("C", "next")):
            await _play(hass, player.entity_id, tracks[name], enqueue=mode, extra={"title": name})
            assert sender.source is source
            assert player.media_title == "A"
        assert player.extra_state_attributes["local_queue_length"] == 3
        transport = AsyncMock()
        with patch.object(coordinator, "async_transport", transport):
            await _action(hass, player, "media_next_track")
            assert player.media_title == "C"
            assert sender.kwargs["trackname"] == "C"
            await _action(hass, player, "media_previous_track")
            assert player.media_title == "A"
        transport.assert_not_awaited()
        await _play(hass, player.entity_id, tracks["D"], enqueue="play", extra={"title": "D"})
        assert player.media_title == "D"
        assert player.extra_state_attributes["local_queue_length"] == 4
        await _play(hass, player.entity_id, tracks["E"], enqueue="replace", extra={"title": "E"})
        assert player.media_title == "E"
        assert player.extra_state_attributes["local_queue_length"] == 1
        assert sender.unpaired == 0
        assert sender.volumes == []
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_native_shuffle_and_repeat_on_quiet_queue(hass, tmp_path, senders, monkeypatch):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _entity(hass, SPEAKER_A)
    tracks = {name: _track(tmp_path, name) for name in "ABCD"}
    transport = AsyncMock()
    monkeypatch.setattr(coordinator, "async_transport", transport)
    monkeypatch.setattr(localqueue, "shuffle_items", list.reverse)
    try:
        for name in "ABC":
            await _play(hass, player.entity_id, tracks[name], enqueue="add", extra={"title": name})
        state = hass.states.get(player.entity_id)
        features = state.attributes["supported_features"]
        assert features & MediaPlayerEntityFeature.SHUFFLE_SET
        assert features & MediaPlayerEntityFeature.REPEAT_SET
        assert state.attributes["shuffle"] is False
        assert state.attributes["repeat"] == "off"

        await _action(hass, player, "shuffle_set", shuffle=True)
        await _action(hass, player, "repeat_set", repeat="one")
        state = hass.states.get(player.entity_id)
        assert state.state == MediaPlayerState.PAUSED
        assert state.attributes["media_title"] == "A"
        assert state.attributes["media_position"] == 0
        assert state.attributes["shuffle"] is True
        assert state.attributes["repeat"] == "one"

        await _action(hass, player, "media_next_track")
        assert player.media_title == "C"
        await _action(hass, player, "media_previous_track")
        assert player.media_title == "A"
        await _action(hass, player, "shuffle_set", shuffle=False)
        await _action(hass, player, "media_next_track")
        assert player.media_title == "B"
        assert player.state == MediaPlayerState.PAUSED
        assert senders == []

        await _action(hass, player, "shuffle_set", shuffle=True)
        await _play(hass, player.entity_id, tracks["D"], enqueue="replace", extra={"title": "D"})
        state = hass.states.get(player.entity_id)
        assert state.attributes["media_title"] == "D"
        assert state.attributes["shuffle"] is False
        assert state.attributes["repeat"] == "off"
        transport.assert_not_awaited()
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_native_repeat_one_restarts_tail_and_repeat_all_wraps(
    hass, tmp_path, senders, monkeypatch
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _entity(hass, SPEAKER_A)
    play_flac = FakeSender.play_flac

    async def complete_with_elapsed_tail(sender, source, **kwargs):
        await play_flac(sender, source, **kwargs)
        return PlayResult.TAIL_ELAPSED

    monkeypatch.setattr(FakeSender, "play_flac", complete_with_elapsed_tail)

    async def finish_track(sender):
        runner = coordinator.local_media_tasks[SPEAKER_A]
        sender.finish.set()
        await asyncio.wait_for(asyncio.shield(runner), 1)
        await asyncio.gather(*coordinator._queue_transitions)
        await hass.async_block_till_done()

    try:
        await _play(hass, player.entity_id, _track(tmp_path, "A"), extra={"title": "A"})
        await _play(
            hass, player.entity_id, _track(tmp_path, "B"), enqueue="add", extra={"title": "B"}
        )
        await hass.async_block_till_done()
        sender = senders[0]
        source = sender.source
        sender.ready()
        sender.advance(12)
        sender.notify_progress()
        await _action(hass, player, "repeat_set", repeat="one")
        assert sender.source is source and player.media_position == 12

        await finish_track(sender)
        assert senders == [sender]
        assert sender.source is not source and source.closed
        assert sender.kwargs["trackname"] == player.media_title == "A"
        sender.ready()
        assert player.media_position == 0

        await _action(hass, player, "media_next_track")
        assert sender.kwargs["trackname"] == player.media_title == "B"
        await _action(hass, player, "repeat_set", repeat="all")
        await finish_track(sender)
        assert sender.kwargs["trackname"] == player.media_title == "A"
        assert player.extra_state_attributes["local_queue_position"] == 1
        assert player.extra_state_attributes["local_queue_length"] == 2
        assert hass.states.get(player.entity_id).attributes["repeat"] == "all"
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_native_navigation_restarts_duplicate_file_and_title(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _entity(hass, SPEAKER_A)
    media_id = _track(tmp_path, "duplicate")
    extra = {"title": "Same Track"}
    try:
        await _play(hass, player.entity_id, media_id, extra=extra)
        await hass.async_block_till_done()
        sender = senders[0]
        source = sender.source
        generation = sender.finish
        await _play(hass, player.entity_id, media_id, enqueue="add", extra=extra)
        assert player.extra_state_attributes["local_queue_length"] == 2
        assert player.extra_state_attributes["local_queue_position"] == 1
        assert sender.source is source and sender.finish is generation

        for action, position in (("media_next_track", 2), ("media_previous_track", 1)):
            sender.ready()
            sender.advance(12)
            sender.notify_progress()
            assert player.media_position == 12
            await _action(hass, player, action)
            assert senders == [sender]
            assert sender.finish is not generation
            assert sender.source is not source and source.closed
            assert sender.kwargs["trackname"] == player.media_title == extra["title"]
            assert player.extra_state_attributes["local_queue_position"] == position
            assert player.extra_state_attributes["local_queue_remaining"] == 2 - position
            sender.ready()
            assert player.media_position == 0
            source, generation = sender.source, sender.finish
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_paused_navigation_keeps_actual_a_but_displays_selected_b_until_play(
    hass, tmp_path, senders
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _entity(hass, SPEAKER_A)
    try:
        await _play(hass, player.entity_id, _track(tmp_path, "A"), extra={"title": "A"})
        await hass.async_block_till_done()
        sender = senders[0]
        sender.ready()
        _broadcast(
            coordinator,
            SPEAKER_A,
            metadata={"msource": "local_media", "trackname": "A", "artist": "Old Artist"},
        )
        await _play(
            hass,
            player.entity_id,
            _track(tmp_path, "B"),
            enqueue="add",
            extra={"title": "B", "artist": "New Artist", "album": "New Album"},
        )
        await _action(hass, player, "media_pause")
        old_source = sender.source
        await _action(hass, player, "media_next_track")
        assert player.state == MediaPlayerState.PAUSED
        assert player.media_title == "B"
        assert player.media_artist == "New Artist"
        assert player.media_album_name == "New Album"
        assert player.media_position == 0
        assert sender.source is old_source
        assert sender.kwargs["trackname"] == "A"
        assert sender.unpaired == 0
        assert sender.resume_calls == 0
        assert not player.supported_features & MediaPlayerEntityFeature.SEEK
        assert MediaFormatSensor(coordinator, SPEAKER_A).native_value is None
        assert MediaBitrateSensor(coordinator, SPEAKER_A).native_value is None
        # Old receiver/clock updates cannot change the selected item.
        sender.elapsed = 12
        sender.notify_progress()
        await hass.async_block_till_done()
        assert player.media_title == "B" and player.media_position == 0
        await _action(hass, player, "media_play")
        assert sender.kwargs["trackname"] == "B"
        assert sender.source is not old_source
        assert sender.resume_calls == 0
        assert old_source.closed
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_paused_a_b_a_navigation_restarts_instead_of_resuming_old_a(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _entity(hass, SPEAKER_A)
    try:
        await _play(hass, player.entity_id, _track(tmp_path, "A"), extra={"title": "A"})
        await hass.async_block_till_done()
        sender = senders[0]
        sender.ready()
        await _play(
            hass, player.entity_id, _track(tmp_path, "B"), enqueue="add", extra={"title": "B"}
        )
        await _action(hass, player, "media_pause")
        old_source = sender.source
        await _action(hass, player, "media_next_track")
        await _action(hass, player, "media_previous_track")
        assert player.media_title == "A" and player.media_position == 0
        await _action(hass, player, "media_play")
        assert old_source.closed
        assert sender.source is not old_source
        assert sender.resume_calls == 0
        assert sender.kwargs["trackname"] == "A"
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_idle_media_source_next_selects_quietly_then_native_play_starts_at_zero(
    hass, tmp_path, senders
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    await _setup_media_source(hass, tmp_path)
    _flac(tmp_path, 44100, 16)
    player = _entity(hass, SPEAKER_A)
    try:
        await _play(
            hass,
            player.entity_id,
            "media-source://media_source/local/example.flac",
            enqueue="next",
            extra={"title": "Selected local file"},
        )
        assert player.media_title == "Selected local file"
        assert player.state == MediaPlayerState.PAUSED
        assert player.media_position == 0
        assert player.extra_state_attributes["local_queue_position"] == 1
        assert coordinator.active_local_media(SPEAKER_A) is None
        assert senders == []
        await _action(hass, player, "media_play")
        assert len(senders) == 1
        sender = senders[0]
        assert sender_path(sender).endswith("example.flac")
        assert sender.playback_active and sender.resume_calls == 0
        queue = coordinator.local_media_queue(SPEAKER_A)
        assert queue is not None and not queue.pending and not queue.paused
        assert coordinator.active_local_media(SPEAKER_A) is queue.selected
        sender.ready()
        assert player.media_position == 0
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


def sender_path(sender):
    return str(sender.source.name)


async def test_pair_paused_selection_has_no_stale_quality(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    name = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    for member, channel in ((SPEAKER_A, "l"), (SPEAKER_B, "r")):
        coordinator.devices[member].fields["multichannel"] = {"name": name, "channel": channel}
    coordinator.async_set_updated_data(dict(coordinator.devices))
    await hass.async_block_till_done()
    key = pair_key(coordinator.devices[SPEAKER_A])
    player = _entity(hass, key)
    try:
        await _play(hass, player.entity_id, _track(tmp_path, "A"), extra={"title": "A"})
        await hass.async_block_till_done()
        await _play(
            hass, player.entity_id, _track(tmp_path, "B"), enqueue="add", extra={"title": "B"}
        )
        await _action(hass, player, "media_pause")
        await _action(hass, player, "media_next_track")
        assert player.media_title == "B" and player.state == MediaPlayerState.PAUSED
        assert len(senders) == 1
        assert PairMediaFormatSensor(coordinator, key).native_value is None
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])
