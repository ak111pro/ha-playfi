"""Owned seek routing and HA feature/readiness guards, without speaker traffic."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi.coordinator import PlayFiError, pair_key  # noqa: E402
from custom_components.playfi.media_player import PairPlayer, SpeakerPlayer  # noqa: E402
from homeassistant.components.media_player import MediaPlayerEntityFeature  # noqa: E402

from .common import SOURCE, SPEAKER_A, SPEAKER_B  # noqa: E402
from .test_integration import fake_discovery as _fake_discovery  # noqa: E402, F401
from .test_integration import no_refresh_delay as _no_refresh_delay  # noqa: E402, F401
from .test_integration import no_status_listener as _no_status_listener  # noqa: E402, F401
from .test_localmedia_play import FakeSender, _flac, _setup  # noqa: E402


class SeekSender(FakeSender):
    """Model sender-owned seek timing; actual FLAC/network behavior has separate tests."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seek_calls = []

    async def seek(self, position):
        self.seek_calls.append(position)
        self.elapsed = position
        self.notify_progress()


@pytest.fixture(autouse=True)
def _playfi_env(_fake_discovery, _no_status_listener, _no_refresh_delay):  # noqa: F811
    """Keep discovery local and use generic example devices."""
    _fake_discovery.devices[SOURCE].fields["partnerid"] = "PhilipsTV"


@pytest.fixture
def senders():
    FakeSender.created = []
    FakeSender.hold = True
    with patch("custom_components.playfi.coordinator.LocalMediaSender", SeekSender):
        yield FakeSender.created
    FakeSender.hold = False


async def _start(hass, tmp_path, coordinator, deviceids, **kwargs):
    await coordinator.async_play_local_media(deviceids, _flac(tmp_path, 44100, 16), **kwargs)
    await hass.async_block_till_done()
    return next(
        sender
        for leader, sender in coordinator.local_media_sessions.items()
        if set(deviceids).intersection(coordinator._local_media_members[leader])
    )


@pytest.mark.parametrize("target", ["speaker", "pair", "tv"])
async def test_seek_is_ready_only_and_routes_once_through_the_owned_sender(
    hass, tmp_path, senders, target
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    leader = SOURCE if target == "tv" else SPEAKER_A
    if target == "pair":
        for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
            coordinator.devices[member].fields["multichannel"] = {
                "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
                "channel": channel,
            }
        player = PairPlayer(coordinator, pair_key(coordinator.devices[SPEAKER_A]))
    else:
        player = SpeakerPlayer(coordinator, leader)
    player.hass = hass
    sender = await _start(hass, tmp_path, coordinator, [leader], duration_ms=160966)
    coordinator.devices[leader].fields.update(
        metadata={"msource": "Local_Media", "trackname": "Example track"}, pstate="1"
    )
    assert not player.supported_features & MediaPlayerEntityFeature.SEEK
    with pytest.raises(PlayFiError, match="not ready"):
        await player.async_media_seek(10)
    assert sender.seek_calls == []
    sender.ready()
    assert player.supported_features & MediaPlayerEntityFeature.SEEK
    transport = AsyncMock()
    try:
        with patch.object(coordinator, "async_transport", transport):
            await player.async_media_seek(50.25)
            assert sender.seek_calls == [50.25]
            assert player.media_position == 50
            assert player.state == "playing"
            if target == "pair":
                await coordinator.async_seek_local_media([SPEAKER_B, SPEAKER_A, SPEAKER_B], 12)
                assert sender.seek_calls == [50.25, 12]
        transport.assert_not_awaited()
    finally:
        await coordinator.async_stop_local_media([leader])
    assert not player.supported_features & MediaPlayerEntityFeature.SEEK


@pytest.mark.parametrize("source", ["Spotify_Media", "DLNA_Media", "Local_Media"])
async def test_nonowned_playback_never_gets_a_seek_transport(hass, tmp_path, senders, source):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    coordinator.devices[SPEAKER_A].fields.update(
        metadata={"msource": source, "trackname": "External track"}, pstate="1"
    )
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    player.hass = hass
    assert not player.supported_features & MediaPlayerEntityFeature.SEEK
    transport = AsyncMock()
    with patch.object(coordinator, "async_transport", transport):
        with pytest.raises(PlayFiError, match="owned"):
            await player.async_media_seek(5)
        with pytest.raises(PlayFiError, match="No owned"):
            await coordinator.async_seek_local_media([SPEAKER_A], 5)
    transport.assert_not_awaited()
    assert not senders


@pytest.mark.parametrize("takeover", ["source", "aux_source", "aux_member", "unhealthy", "done"])
async def test_lost_ownership_rejects_seek_and_hides_feature(hass, tmp_path, senders, takeover):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    player.hass = hass
    task = coordinator.local_media_tasks[SPEAKER_A]
    completed = None
    if takeover == "source":
        coordinator.devices[SPEAKER_A].fields["metadata"] = {"msource": "Spotify_Media"}
    elif takeover == "aux_source":
        coordinator.devices[SPEAKER_A].fields["extin"] = "AndroidTV"
    elif takeover == "aux_member":
        coordinator.devices[SOURCE].fields["ipaddress"] = "192.0.2.20"
        coordinator.devices[SPEAKER_A].fields["paired"] = "192.0.2.20"
    elif takeover == "unhealthy":
        sender.broken = True
    else:
        completed = asyncio.create_task(asyncio.sleep(0))
        await completed
        coordinator.local_media_tasks[SPEAKER_A] = completed
    try:
        assert not player.supported_features & MediaPlayerEntityFeature.SEEK
        with pytest.raises(PlayFiError, match="No owned"):
            await coordinator.async_seek_local_media([SPEAKER_A], 5)
        assert sender.seek_calls == []
    finally:
        if completed is not None:
            coordinator.local_media_tasks[SPEAKER_A] = task
        await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize(
    "position",
    [True, False, "3", None, float("nan"), float("inf"), -float("inf"), -0.1, 162, 10**400],
)
async def test_invalid_seek_preserves_current_stream(hass, tmp_path, senders, position):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A], duration_ms=160966)
    sender.ready()
    sender.advance(40)
    task = coordinator.local_media_tasks[SPEAKER_A]
    source = coordinator._local_media_sources[SPEAKER_A]
    try:
        with pytest.raises(PlayFiError):
            await coordinator.async_seek_local_media([SPEAKER_A], position)
        assert coordinator.local_media_tasks[SPEAKER_A] is task and not task.done()
        assert not source.closed and sender.healthy
        assert sender.seek_calls == [] and sender.elapsed == 40
        assert sender.unpaired == 0
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_all_targets_are_validated_before_any_seek_or_end(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    first = await _start(hass, tmp_path, coordinator, [SPEAKER_A], duration_ms=50000)
    second = await _start(hass, tmp_path, coordinator, [SPEAKER_B], duration_ms=10000)
    first.ready()
    second.ready()
    try:
        with pytest.raises(PlayFiError, match="duration"):
            await coordinator.async_seek_local_media([SPEAKER_A, SPEAKER_B], 50)
        assert first.seek_calls == second.seek_calls == []
        assert first.healthy and second.healthy
        assert not first.source.closed and not second.source.closed
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A, SPEAKER_B])


@pytest.mark.parametrize("position", [160.966, 160.99, 161])
async def test_actual_and_displayed_end_stop_and_release_the_owned_stream(
    hass, tmp_path, senders, position
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A], duration_ms=160966)
    sender.ready()
    task = coordinator.local_media_tasks[SPEAKER_A]
    await coordinator.async_seek_local_media([SPEAKER_A], position)
    assert task.done() and sender.source.closed and sender.unpaired == 1
    assert sender.seek_calls == []
    assert not coordinator.local_media_sessions and not coordinator.local_media_tasks
    assert not coordinator._local_media_progress


async def test_paused_seek_updates_the_cached_position_without_resuming(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    await coordinator.async_set_local_media_paused([SPEAKER_A], True)
    coordinator.devices[SPEAKER_A].fields.update(
        metadata={"msource": "Local_Media", "trackname": "Example track"}, pstate="2"
    )
    player = SpeakerPlayer(coordinator, SPEAKER_A)
    await player.async_media_seek(25.75)
    assert sender.paused and sender.resume_calls == 0
    assert player.media_position == 25 and player.state == "paused"
    sender.advance(100)
    coordinator.async_update_listeners()
    assert player.media_position == 25
    await player.async_media_play()
    sender.advance(2)
    coordinator.async_update_listeners()
    assert player.media_position == 27 and sender.resume_calls == 1
    await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("unhealthy", [True, False])
@pytest.mark.parametrize("cancelled", [True, False])
async def test_seek_error_and_cancellation_release_only_uncertain_sessions(
    hass, tmp_path, senders, unhealthy, cancelled
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    task = coordinator.local_media_tasks[SPEAKER_A]
    entered = asyncio.Event()

    async def fail(position):
        sender.broken = unhealthy
        if cancelled:
            entered.set()
            await asyncio.Event().wait()
        error = ConnectionError if unhealthy else ValueError
        raise error("private example details")

    try:
        with patch.object(sender, "seek", fail):
            if cancelled:
                control = asyncio.create_task(coordinator.async_seek_local_media([SPEAKER_A], 10))
                await asyncio.wait_for(entered.wait(), 1)
                control.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await control
            else:
                with pytest.raises(PlayFiError) as raised:
                    await coordinator.async_seek_local_media([SPEAKER_A], 10)
                error_name = "ConnectionError" if unhealthy else "ValueError"
                assert str(raised.value) == f"Unable to seek local media ({error_name})"
        if unhealthy:
            assert task.done() and sender.source.closed and sender.unpaired == 1
            assert not coordinator.local_media_tasks and not coordinator.local_media_sessions
        else:
            assert not task.done() and not sender.source.closed and sender.healthy
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("operation", ["stop", "unload", "replace", "pause"])
async def test_seek_serializes_with_other_owned_operations(hass, tmp_path, senders, operation):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    path = _flac(tmp_path, 44100, 16)
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    source = sender.source
    task = coordinator.local_media_tasks[SPEAKER_A]
    entered, release = asyncio.Event(), asyncio.Event()

    async def seek(position):
        entered.set()
        await release.wait()
        await SeekSender.seek(sender, position)

    control = other = None
    try:
        with patch.object(sender, "seek", seek):
            control = asyncio.create_task(coordinator.async_seek_local_media([SPEAKER_A], 12))
            await asyncio.wait_for(entered.wait(), 1)
            if operation == "unload":
                pending = hass.config_entries.async_unload(entry.entry_id)
            elif operation == "replace":
                pending = coordinator.async_play_local_media([SPEAKER_A], path)
            elif operation == "pause":
                pending = coordinator.async_set_local_media_paused([SPEAKER_A], True)
            else:
                pending = coordinator.async_stop_local_media([SPEAKER_A])
            other = asyncio.create_task(pending)
            await asyncio.sleep(0)
            assert not other.done() and not source.closed
            assert coordinator.local_media_tasks[SPEAKER_A] is task
            assert sender.pause_calls == 0
            release.set()
            await asyncio.gather(control, other)
        assert sender.seek_calls == [12]
        if operation == "pause":
            assert sender.paused and not source.closed and not task.done()
        elif operation == "replace":
            assert source.closed and task.done() and sender.healthy
            assert coordinator.local_media_tasks[SPEAKER_A] is not task
        else:
            assert source.closed and task.done() and sender.unpaired == 1
    finally:
        release.set()
        await asyncio.gather(*(t for t in (control, other) if t), return_exceptions=True)
        await coordinator.async_stop_local_media([SPEAKER_A])


async def test_repeated_seek_cancellation_keeps_cleanup_locked_until_source_is_released(
    hass, tmp_path, senders
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sender = await _start(hass, tmp_path, coordinator, [SPEAKER_A])
    sender.ready()
    entered, cleanup_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def seek(position):
        sender.broken = True
        entered.set()
        await asyncio.Event().wait()

    async def unpair(**kwargs):
        cleanup_entered.set()
        await release.wait()
        await FakeSender.unpair(sender, **kwargs)

    control = other = None
    try:
        with patch.object(sender, "seek", seek), patch.object(sender, "unpair", unpair):
            control = asyncio.create_task(coordinator.async_seek_local_media([SPEAKER_A], 12))
            await asyncio.wait_for(entered.wait(), 1)
            control.cancel()
            await asyncio.wait_for(cleanup_entered.wait(), 1)
            control.cancel()
            other = asyncio.create_task(coordinator.async_stop_local_media([SPEAKER_A]))
            await asyncio.sleep(0)
            assert not control.done() and not other.done() and not sender.source.closed
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await control
            await other
        assert sender.source.closed and sender.unpaired == 1
        assert not coordinator.local_media_sessions and not coordinator.local_media_tasks
    finally:
        release.set()
        await asyncio.gather(*(t for t in (control, other) if t), return_exceptions=True)
        await coordinator.async_stop_local_media([SPEAKER_A])
