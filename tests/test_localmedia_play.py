"""Local media service tests: play/stop, hi-res switch, format sensor.

A fake sender stands in for the 10109/10110 network; example data only.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.playfi.const import (  # noqa: E402
    CONF_VENDOR_CERT,
    CONF_VENDOR_KEY,
    DOMAIN,
    OPTION_HIRES,
)
from custom_components.playfi.localmedia import PairingError, ResyncStatus, read_flac  # noqa: E402
from custom_components.playfi.localmedia_prepare import FlacPreparationError  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402

from .common import SOURCE, SPEAKER_A, SPEAKER_B  # noqa: E402
from .test_integration import (  # noqa: E402
    ENTRY_DATA,
    _dev,
    _player,
)
from .test_integration import (
    fake_discovery as _fake_discovery,  # noqa: F401  (fixtures, wired via _playfi_env)
)
from .test_integration import (
    no_refresh_delay as _no_refresh_delay,  # noqa: F401
)
from .test_integration import (
    no_status_listener as _no_status_listener,  # noqa: F401
)
from .test_localmedia import _flac_with_streaminfo  # noqa: E402


@pytest.fixture(autouse=True)
def _playfi_env(_fake_discovery, _no_status_listener, _no_refresh_delay):  # noqa: F401,F811
    """Reuse the integration-test env: fake discovery, no UDP listener, no refresh delay."""


class FakeSender:
    """Stands in for LocalMediaSender: records what the coordinator does with it."""

    created: list["FakeSender"] = []
    hold = False  # True: play_flac runs on until the coordinator cancels it

    def __init__(self, host, *, volume, client_cert, linked_devices=(), on_progress=None):
        self.host = host
        self.volume = volume
        self.client_cert = client_cert
        self.linked_devices = linked_devices
        self.on_progress = on_progress
        self.resync_status = ResyncStatus()
        self.paired = False
        self.unpaired = 0
        self.peer_unpairs = 0
        self.abandon_calls = 0
        self.unpair_calls = 0
        self.closed = False
        self.stopped_tracks = 0
        self.paused = False
        self.seeking = False
        self.pause_calls = 0
        self.resume_calls = 0
        self.volumes = []
        self.membership_changes = []
        self.membership_error: Exception | None = None
        self.broken = False
        self.audio_ready = False
        self.playback_active = False
        self.elapsed = 0.0
        self.position_reads = 0
        self.finish = asyncio.Event()
        self.failure: Exception | None = None
        self.kwargs: dict = {}
        FakeSender.created.append(self)

    async def connect(self) -> None:
        self.paired = True

    @property
    def healthy(self):
        return self.paired and not self.broken

    @property
    def playback_position(self):
        self.position_reads += 1
        if not self.healthy or not self.playback_active or not self.audio_ready:
            return None
        return self.elapsed

    def notify_progress(self):
        if self.on_progress is not None:
            self.on_progress()

    def advance(self, seconds):
        if self.playback_active and self.audio_ready and not self.paused:
            self.elapsed += seconds

    def ready(self):
        self.audio_ready = True
        self.notify_progress()

    async def stop_track(self):
        self.stopped_tracks += 1
        self.paused = False
        self.audio_ready = False
        self.playback_active = False
        self.notify_progress()

    async def pause(self):
        self.pause_calls += 1
        self.paused = True
        self.notify_progress()

    async def resume(self):
        self.resume_calls += 1
        self.paused = False
        self.notify_progress()

    async def set_volume(self, deviceid, volume):
        self.volumes.append((deviceid, volume))

    async def change_linked_devices(self, devices):
        self.membership_changes.append(devices)
        if self.membership_error is not None:
            raise self.membership_error
        self.linked_devices = devices

    async def play_flac(self, source, **kwargs) -> None:
        self.source = source
        self.kwargs = kwargs
        self.elapsed = 0.0
        self.audio_ready = False
        self.playback_active = True
        self.finish = asyncio.Event()
        try:
            if FakeSender.hold:
                await self.finish.wait()
            if self.failure is not None:
                self.broken = True
                raise self.failure
        finally:
            self.audio_ready = False
            self.playback_active = False
            self.notify_progress()

    async def abandon(self):
        self.abandon_calls += 1
        await self.unpair(can_notify=lambda: False)

    async def unpair(self, *, can_notify=None) -> None:
        if self.paired and (can_notify is None or can_notify()):
            self.peer_unpairs += 1
        self.unpair_calls += 1
        self.paired = False
        self.audio_ready = False
        self.playback_active = False
        self.notify_progress()
        if not self.closed:
            self.closed = True
            self.unpaired += 1


@pytest.fixture
def senders():
    FakeSender.created = []
    FakeSender.hold = False
    with patch("custom_components.playfi.coordinator.LocalMediaSender", FakeSender):
        yield FakeSender.created


async def _setup(hass: HomeAssistant, tmp_path) -> MockConfigEntry:
    hass.config.allowlist_external_dirs.add(str(tmp_path))
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_bytes(b"example cert")
    key.write_bytes(b"example key")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={**ENTRY_DATA, CONF_VENDOR_CERT: str(cert), CONF_VENDOR_KEY: str(key)},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _flac(tmp_path, samplerate: int, bitdepth: int) -> str:
    path = tmp_path / "example.flac"
    path.write_bytes(_flac_with_streaminfo(512, 512, samplerate, 2, bitdepth, samplerate * 100))
    return str(path)


def _sensor(hass: HomeAssistant, deviceid: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{deviceid}-media_format"
    )
    assert entity_id
    return entity_id


def _switch(hass: HomeAssistant, deviceid: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{DOMAIN}-{deviceid}-local_media_hi_res"
    )
    assert entity_id
    return entity_id


async def test_hi_res_switch_and_format_sensor_created(hass: HomeAssistant, tmp_path) -> None:
    await _setup(hass, tmp_path)
    assert hass.states.get(_switch(hass, SPEAKER_A)).state == "off"
    # Nothing played yet: the format sensor has no value.
    assert hass.states.get(_sensor(hass, SPEAKER_A)).state == "unknown"


async def test_play_streams_and_cleans_up(hass: HomeAssistant, tmp_path, senders) -> None:
    entry = await _setup(hass, tmp_path)
    await hass.services.async_call(
        DOMAIN,
        "play_local_media",
        {
            "device": _dev(hass, SPEAKER_A),
            "file": _flac(tmp_path, 44100, 16),
            "track": "Example Track",
        },
        blocking=True,
    )
    coordinator = entry.runtime_data
    playback = coordinator.local_media_tasks.get(SPEAKER_A)
    if playback is not None:
        await asyncio.wait_for(playback, 1)
    await hass.async_block_till_done()
    assert len(senders) == 1
    sender = senders[0]
    assert (sender.host, sender.volume) == ("127.0.0.1", 30)  # keeps the device's own volume
    assert sender.client_cert == (str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    assert sender.kwargs["trackname"] == "Example Track"
    assert sender.unpaired == 1  # the stream ended -> the cleanup unpairs
    assert not coordinator.local_media_tasks and not coordinator.local_media_sessions
    assert hass.states.get(_sensor(hass, SPEAKER_A)).state == "unknown"
    assert coordinator.active_local_media(SPEAKER_A) is None


async def test_hires_file_refused_when_switch_off(hass: HomeAssistant, tmp_path, senders) -> None:
    await _setup(hass, tmp_path)
    with pytest.raises(HomeAssistantError, match="hi-res switch is off"):
        await hass.services.async_call(
            DOMAIN,
            "play_local_media",
            {"device": _dev(hass, SPEAKER_A), "file": _flac(tmp_path, 96000, 24)},
            blocking=True,
        )
    assert senders == []
    assert hass.states.get(_player(hass, SPEAKER_A)).state == "idle"


async def test_hires_switch_on_allows_stream_and_persists(
    hass: HomeAssistant, tmp_path, senders
) -> None:
    entry = await _setup(hass, tmp_path)
    switch = _switch(hass, SPEAKER_A)
    assert hass.states.get(switch).state == "off"  # default: not every speaker takes hi-res
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert hass.states.get(switch).state == "on"
    FakeSender.hold = True
    await hass.services.async_call(
        DOMAIN,
        "play_local_media",
        {"device": _dev(hass, SPEAKER_A), "file": _flac(tmp_path, 96000, 24), "volume": 40},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert senders[0].volume == 40  # explicit volume overrides the device's own
    assert hass.states.get(_sensor(hass, SPEAKER_A)).state == "FLAC · 96 kHz · 24 bits · 2 channels"
    assert entry.options[OPTION_HIRES] == {SPEAKER_A: True}  # survives a restart
    await entry.runtime_data.async_stop_local_media([SPEAKER_A])


async def test_stop_local_media_cancels_and_unpairs(hass: HomeAssistant, tmp_path, senders) -> None:
    entry = await _setup(hass, tmp_path)
    FakeSender.hold = True  # the stream runs until stopped
    await hass.services.async_call(
        DOMAIN,
        "play_local_media",
        {"device": _dev(hass, SPEAKER_A), "file": _flac(tmp_path, 44100, 16)},
        blocking=True,
    )
    assert senders[0].paired
    coordinator = entry.runtime_data
    assert SPEAKER_A in coordinator.local_media_tasks
    player = _player(hass, SPEAKER_A)
    assert hass.states.get(player).state == "buffering"
    await hass.async_block_till_done()
    senders[0].ready()
    assert hass.states.get(player).state == "playing"
    await hass.services.async_call(
        DOMAIN, "stop_local_media", {"device": _dev(hass, SPEAKER_A)}, blocking=True
    )
    await hass.async_block_till_done()
    assert not senders[0].paired and senders[0].unpaired == 1
    assert senders[0].source.closed
    assert not coordinator.local_media_tasks and not coordinator.local_media_sessions
    assert hass.states.get(player).state == "idle"


async def test_stop_clears_buffering_during_pairing(hass, tmp_path, senders, monkeypatch):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    entity_id = _player(hass, SPEAKER_A)
    entered, release, stopping = asyncio.Event(), asyncio.Event(), asyncio.Event()
    connect = FakeSender.connect

    async def delayed_connect(sender):
        entered.set()
        await release.wait()
        await connect(sender)

    async def stop_playback():
        stopping.set()
        await coordinator.async_stop_local_media([SPEAKER_A])

    monkeypatch.setattr(FakeSender, "connect", delayed_connect)
    start = asyncio.create_task(
        coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    )
    stop = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert hass.states.get(entity_id).state == "buffering"
        stop = asyncio.create_task(stop_playback())
        await asyncio.wait_for(stopping.wait(), 2)
        assert coordinator._local_media_preparation[1].is_set()
        release.set()
        with pytest.raises(HomeAssistantError, match="preparation was cancelled"):
            await start
        await stop
        assert hass.states.get(entity_id).state == "idle"
        assert len(senders) == 1 and senders[0].unpaired == 1
        assert not coordinator.local_media_sessions
    finally:
        release.set()
        await asyncio.gather(start, *(task for task in (stop,) if task), return_exceptions=True)


async def test_play_without_credentials_attempts_certificate_free_pairing(
    hass: HomeAssistant, tmp_path, senders
) -> None:
    entry = await _setup(hass, tmp_path)
    hass.config_entries.async_update_entry(entry, data=ENTRY_DATA)
    await hass.services.async_call(
        DOMAIN,
        "play_local_media",
        {"device": _dev(hass, SPEAKER_A), "file": _flac(tmp_path, 44100, 16)},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert senders[0].client_cert is None


async def test_pair_streams_once_and_stops_from_other_member(hass, tmp_path, senders):
    from custom_components.playfi.coordinator import pair_key

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    devices = coordinator.devices
    for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": channel,
        }
    coordinator.async_set_updated_data(dict(devices))
    await hass.async_block_till_done()
    FakeSender.hold = True
    await hass.services.async_call(
        DOMAIN,
        "play_local_media",
        {"device": _dev(hass, pair_key(devices[SPEAKER_A])), "file": _flac(tmp_path, 44100, 16)},
        blocking=True,
    )
    assert len(senders) == 1
    assert list(coordinator.local_media_sessions) == [SPEAKER_A]
    assert senders[0].linked_devices == ((SPEAKER_B, coordinator.volume_of(SPEAKER_B) or 0),)
    await coordinator.async_stop_local_media([SPEAKER_B])
    assert senders[0].unpaired == 1
    assert not coordinator.local_media_sessions


async def test_fixed_local_zone_shares_sender_queue_and_transport(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        coordinator.devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": channel,
        }
    coordinator.async_set_updated_data(dict(coordinator.devices))
    await hass.async_block_till_done()
    await coordinator.async_join_local_media_zone(SOURCE, [SPEAKER_B])
    assert coordinator.local_media_zone(SPEAKER_A) == (SOURCE, SPEAKER_A, SPEAKER_B)
    pair = next(iter(coordinator.stereo_pairs))
    registry = er.async_get(hass)
    sensors = [
        registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{key}-media_resync_events")
        for key in (SOURCE, SPEAKER_B, pair)
    ]
    assert all(hass.states.get(entity).state == "unknown" for entity in sensors)
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    try:
        await coordinator.async_play_local_media([SOURCE], path, volume=10)
        await hass.async_block_till_done()
        (sender,) = senders
        assert sender.linked_devices == ((SPEAKER_A, 10), (SPEAKER_B, 10))
        assert list(coordinator.local_media_sessions) == [SOURCE]
        assert coordinator.local_media_queue(SOURCE) == coordinator.local_media_queue(SPEAKER_B)
        leader_player = _player(hass, SOURCE)
        pair_player = _player(hass, pair)
        assert hass.states.get(pair_player).state == "buffering"
        sender.ready()
        await hass.async_block_till_done()
        assert (
            hass.states.get(leader_player).state == hass.states.get(pair_player).state == "playing"
        )
        assert all(hass.states.get(entity).state == "0" for entity in sensors)
        assert all(
            "last_reported_at" not in hass.states.get(entity).attributes for entity in sensors
        )
        reported_at = datetime.now(UTC)
        sender.resync_status = ResyncStatus(1, reported_at)
        sender.notify_progress()
        for entity in sensors:
            state = hass.states.get(entity)
            assert state.state == "1"
            assert state.attributes["last_reported_at"] == reported_at.isoformat()
        await coordinator.async_set_local_media_paused([SPEAKER_B], True)
        assert sender.pause_calls == 1
        assert (
            hass.states.get(leader_player).state == hass.states.get(pair_player).state == "paused"
        )
        with pytest.raises(HomeAssistantError, match="Resume local playback"):
            await coordinator.async_leave_local_media_zone([SPEAKER_B])
    finally:
        await coordinator.async_stop_local_media([SPEAKER_B])
    assert sender.source.closed and sender.unpaired == 1
    assert not coordinator.local_media_sessions
    for entity in sensors:
        state = hass.states.get(entity)
        assert state.state == "unknown"
        assert "last_reported_at" not in state.attributes
    await coordinator.async_leave_local_media_zone([SPEAKER_B])
    assert coordinator.local_media_zone(SOURCE) is None


async def test_change_local_zone_members_keeps_leader_track_and_queue(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    coordinator.devices[SOURCE].fields["ipaddress"] = "127.0.0.3"
    for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        coordinator.devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": channel,
        }
    coordinator.async_set_updated_data(dict(coordinator.devices))
    await hass.async_block_till_done()
    leader_player = _player(hass, SOURCE)
    pair_player = _player(hass, next(iter(coordinator.stereo_pairs)))
    path = _flac(tmp_path, 44100, 16)
    FakeSender.hold = True
    await coordinator.async_play_local_media([SOURCE], path, trackname="Example A")
    await hass.async_block_till_done()
    (sender,) = senders
    sender.ready()
    sender.advance(25)
    await coordinator.async_play_local_media([SOURCE], path, trackname="Example B", enqueue="add")
    task = coordinator.local_media_tasks[SOURCE]
    try:
        sender.membership_error = PairingError("refused")
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await coordinator.async_join_local_media_zone(SOURCE, [SPEAKER_B])
        assert coordinator.local_media_zone(SOURCE) is None
        assert coordinator.local_media_tasks[SOURCE] is task
        assert coordinator.local_media_queue(SOURCE).length == 2
        sender.membership_error = None
        await hass.services.async_call(
            "media_player",
            "join",
            {"entity_id": leader_player, "group_members": [pair_player]},
            blocking=True,
        )
        assert coordinator.local_media_tasks[SOURCE] is task
        assert len(sender.membership_changes) == 2
        assert [member for member, _ in sender.linked_devices] == [SPEAKER_A, SPEAKER_B]
        assert coordinator.local_media_queue(SPEAKER_B).length == 2
        assert coordinator.local_media_progress(SPEAKER_B).position == 25
        assert hass.states.get(pair_player).state == "playing"

        with pytest.raises(HomeAssistantError, match="Stop local playback"):
            await coordinator.async_leave_local_media_zone([SOURCE])
        assert coordinator.local_media_tasks[SOURCE] is task
        assert coordinator.local_media_queue(SPEAKER_B).length == 2

        # The paired-IP field can name the HA playback leader, too.
        coordinator.devices[SPEAKER_A].fields["paired"] = coordinator.devices[SOURCE].ip
        coordinator.async_set_updated_data(dict(coordinator.devices))
        await hass.services.async_call(
            "media_player", "unjoin", {"entity_id": pair_player}, blocking=True
        )
        assert sender.membership_changes[-1] == ()
        assert coordinator.local_media_tasks[SOURCE] is task
        assert coordinator.local_media_queue(SPEAKER_B) is None
        assert coordinator.local_media_queue(SOURCE).length == 2
        assert coordinator.local_media_progress(SOURCE).position == 25
        assert coordinator.local_media_zone(SOURCE) is None
        assert hass.states.get(pair_player).state == "idle"
        assert sender.source.closed is False
    finally:
        await coordinator.async_stop_local_media([SOURCE])


async def test_replacement_waits_for_old_stream_cleanup(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    await coordinator.async_play_local_media([SPEAKER_A], path)
    first_task = coordinator.local_media_tasks[SPEAKER_A]
    await asyncio.sleep(0)
    first_source = senders[0].source
    await coordinator.async_play_local_media([SPEAKER_A], path)
    assert first_task.done()
    assert first_source.closed and senders[0].unpaired == 0
    assert len(senders) == 1 and senders[0].stopped_tracks > 0
    assert coordinator.local_media_sessions[SPEAKER_A] is senders[0]
    assert senders[0].paired
    await coordinator.async_stop_local_media([SPEAKER_A])
    assert not coordinator.local_media_sessions and not coordinator.local_media_tasks


@pytest.mark.parametrize("cancel_final_cleanup", [False, True])
async def test_stop_retries_unpair_interrupted_during_natural_eof(
    hass, tmp_path, senders, cancel_final_cleanup
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    entered = asyncio.Event()
    retrying = asyncio.Event()
    release = asyncio.Event()
    attempts = 0
    original = FakeSender.unpair

    async def unpair(sender, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # Real unpair marks paired=False before awaiting its RX task exit.
            sender.paired = False
            entered.set()
            await release.wait()
        else:
            retrying.set()
            await release.wait()
        await original(sender, **kwargs)

    with patch.object(FakeSender, "unpair", unpair):
        stopping = None
        try:
            await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
            await asyncio.wait_for(entered.wait(), 1)
            source = coordinator._local_media_sources[SPEAKER_A]
            old_task = coordinator.local_media_tasks[SPEAKER_A]
            stopping = asyncio.create_task(coordinator.async_stop_local_media([SPEAKER_A]))
            await asyncio.wait_for(retrying.wait(), 1)
            if cancel_final_cleanup:
                stopping.cancel()
                for _ in range(5):
                    await asyncio.sleep(0)
                assert not stopping.done() and not senders[0].closed
            release.set()
            if cancel_final_cleanup:
                with pytest.raises(asyncio.CancelledError):
                    await stopping
            else:
                await stopping
            assert attempts == 2 and senders[0].unpaired == 1
            assert senders[0].closed and source.closed and old_task.done()
            assert not coordinator.local_media_sessions and not coordinator.local_media_tasks
        finally:
            release.set()
            if stopping is not None:
                await asyncio.gather(stopping, return_exceptions=True)
            await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("operation", ["replace", "stop"])
async def test_operation_cancellation_waits_for_old_track_cleanup(
    hass, tmp_path, senders, operation
):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    started = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()
    cancellations = 0
    opened = []
    original_prepare = coordinator._prepare_local_media

    async def prepare(path):
        prepared = await original_prepare(path)
        opened.append(prepared[0])
        return prepared

    async def play(sender, source, **kwargs):
        nonlocal cancellations
        sender.source = source
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellations += 1
            cleaning.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellations += 1
                raise
            assert not source.closed
            raise

    with (
        patch.object(FakeSender, "play_flac", play),
        patch.object(coordinator, "_prepare_local_media", prepare),
    ):
        path = _flac(tmp_path, 44100, 16)
        await coordinator.async_play_local_media([SPEAKER_A], path)
        await asyncio.wait_for(started.wait(), 1)
        old_task = coordinator.local_media_tasks[SPEAKER_A]
        pending = asyncio.create_task(
            coordinator.async_play_local_media([SPEAKER_A], path)
            if operation == "replace"
            else coordinator.async_stop_local_media([SPEAKER_A])
        )
        try:
            await asyncio.wait_for(cleaning.wait(), 1)
            pending.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            assert not pending.done() and not old_task.done()
            assert cancellations == 1 and all(not source.closed for source in opened)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert old_task.done() and cancellations == 1
            assert all(source.closed for source in opened)
            assert senders[0].closed and senders[0].unpaired == 1
            assert not coordinator.local_media_sessions and not coordinator.local_media_tasks
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            await coordinator.async_stop_local_media([SPEAKER_A])


async def test_active_quality_and_bitrate_clear_on_stop(hass, tmp_path, senders):
    from pathlib import Path

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = _flac(tmp_path, 48000, 16)
    with Path(path).open("ab") as source:
        source.write(bytes(100000))
    await coordinator.async_play_local_media([SPEAKER_A], path, trackname="Example Track")
    await hass.async_block_till_done()
    state = hass.states.get(_sensor(hass, SPEAKER_A))
    assert state.state == "FLAC · 48 kHz · 16 bits · 2 channels"
    assert state.attributes["codec"] == "FLAC"
    assert state.attributes["sample_rate"] == 48000
    assert state.attributes["bit_depth"] == 16
    assert state.attributes["channels"] == 2
    assert state.attributes["hi_res"] is False
    expected_bitrate = Path(path).stat().st_size * 8 // 100
    assert state.attributes["average_bitrate"] == expected_bitrate
    bitrate = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-media_bitrate"
    )
    assert bitrate
    value = hass.states.get(bitrate)
    assert float(value.state) == round(expected_bitrate / 1000, 1)
    assert value.attributes["device_class"] == "data_rate"
    assert value.attributes["unit_of_measurement"] == "kbit/s"
    assert value.attributes["bitrate_type"] == "average_file"
    assert value.attributes["includes_metadata"] is True
    registry = er.async_get(hass)
    source_format = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-media_source_format"
    )
    source_bitrate = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}-{SPEAKER_A}-media_source_bitrate"
    )
    assert source_format and source_bitrate
    assert hass.states.get(source_format).state == "FLAC · 48 kHz · 16 bits · 2 channels"
    value = hass.states.get(source_bitrate)
    assert float(value.state) == round(expected_bitrate / 1000, 1)
    assert value.attributes["device_class"] == "data_rate"
    assert value.attributes["unit_of_measurement"] == "kbit/s"
    await coordinator.async_stop_local_media([SPEAKER_A])
    await hass.async_block_till_done()
    assert hass.states.get(_sensor(hass, SPEAKER_A)).state == "unknown"
    assert hass.states.get(bitrate).state == "unknown"
    assert hass.states.get(source_format).state == "unknown"
    assert hass.states.get(source_bitrate).state == "unknown"


async def test_repeated_replacement_preserves_session_and_updates_quality(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    old_sources = []
    for rate, title in [(44100, "First"), (48000, "Second"), (44100, "Third")]:
        await coordinator.async_play_local_media(
            [SPEAKER_A], _flac(tmp_path, rate, 16), trackname=title
        )
        await asyncio.sleep(0)
        old_sources.append(senders[0].source)
        assert len(senders) == 1 and senders[0].paired
        track = coordinator.active_local_media(SPEAKER_A)
        assert track.title == title and track.info.samplerate == rate
    assert all(source.closed for source in old_sources[:-1])
    assert not old_sources[-1].closed
    assert not senders[0].volumes  # omitted volume preserves current volume
    await coordinator.async_stop_local_media([SPEAKER_A])
    assert senders[0].unpaired == 1 and old_sources[-1].closed
    assert coordinator.active_local_media(SPEAKER_A) is None


async def test_quality_does_not_describe_an_external_source(hass, tmp_path, senders):
    from .test_integration import _broadcast

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    _broadcast(coordinator, SPEAKER_A, metadata={"msource": "Spotify", "trackname": "Other"})
    await hass.async_block_till_done()
    assert coordinator.active_local_media(SPEAKER_A) is None
    assert hass.states.get(_sensor(hass, SPEAKER_A)).state == "unknown"
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_stop_before_track_task_runs_closes_source_and_session(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    source = coordinator._local_media_sources[SPEAKER_A]
    await coordinator.async_stop_local_media([SPEAKER_A])
    assert source.closed and senders[0].unpaired == 1
    assert not coordinator.local_media_tasks
    assert coordinator.active_local_media(SPEAKER_A) is None


@pytest.mark.parametrize("change", ["address", "credentials", "membership", "unhealthy"])
async def test_incompatible_replacement_opens_new_session(hass, tmp_path, senders, change):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    await coordinator.async_play_local_media([SPEAKER_A], path)
    await asyncio.sleep(0)
    first = senders[0]
    if change == "address":
        coordinator.devices[SPEAKER_A].fields["ipaddress"] = "127.0.0.9"
    elif change == "credentials":
        hass.config_entries.async_update_entry(
            entry,
            options={CONF_VENDOR_CERT: "/example/new-cert", CONF_VENDOR_KEY: "/example/new-key"},
        )
    elif change == "membership":
        for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
            coordinator.devices[member].fields["multichannel"] = {
                "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
                "channel": channel,
            }
    else:
        first.broken = True
    await coordinator.async_play_local_media([SPEAKER_A], path)
    assert len(senders) == 2 and first.unpaired == 1 and first.source.closed
    assert coordinator.local_media_sessions[SPEAKER_A] is senders[1]
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_control_failure_during_handoff_opens_one_fresh_session(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    await coordinator.async_play_local_media([SPEAKER_A], path)
    await asyncio.sleep(0)
    first = senders[0]
    old_source = coordinator._local_media_sources[SPEAKER_A]
    original = FakeSender.stop_track

    async def disconnect(sender):
        await original(sender)
        if sender is first:
            sender.broken = True

    with patch.object(FakeSender, "stop_track", disconnect):
        await coordinator.async_play_local_media([SPEAKER_A], path)
    assert first.unpaired == 1 and first.closed and old_source.closed
    assert len(senders) == 2 and senders[1].healthy
    assert coordinator.local_media_sessions[SPEAKER_A] is senders[1]
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_stop_finishes_other_captured_cleanup_when_one_unpair_fails(hass, tmp_path, senders):
    from io import BytesIO

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    sources = []
    for deviceid in (SPEAKER_A, SPEAKER_B):
        sender = FakeSender("127.0.0.1", volume=10, client_cert=None)
        await sender.connect()
        source = BytesIO(b"example")
        sources.append(source)
        coordinator.local_media_sessions[deviceid] = sender
        coordinator._local_media_sources[deviceid] = source
        coordinator._local_media_members[deviceid] = {deviceid}
    original = FakeSender.unpair

    async def unpair(sender, **kwargs):
        if sender is senders[0]:
            raise OSError("example cleanup failure")
        await original(sender, **kwargs)

    with patch.object(FakeSender, "unpair", unpair):
        await coordinator.async_stop_local_media([SPEAKER_A, SPEAKER_B])
    assert all(source.closed for source in sources)
    assert senders[1].closed and senders[1].unpaired == 1
    assert not coordinator.local_media_sessions and not coordinator._local_media_sources


@pytest.mark.parametrize("requested", [None, 12])
async def test_pair_replacement_volume_and_quality(hass, tmp_path, senders, requested):
    from custom_components.playfi.coordinator import pair_key

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        coordinator.devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": channel,
        }
    coordinator.async_set_updated_data(dict(coordinator.devices))
    await hass.async_block_till_done()
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    await coordinator.async_play_local_media([SPEAKER_A], path)
    await asyncio.sleep(0)
    await coordinator.async_play_local_media([SPEAKER_B], path, volume=requested)
    await hass.async_block_till_done()
    assert len(senders) == 1
    expected = (
        [] if requested is None else [(member, 12) for member in sorted([SPEAKER_A, SPEAKER_B])]
    )
    assert senders[0].volumes == expected
    key = pair_key(coordinator.devices[SPEAKER_A])
    reg = er.async_get(hass)
    for suffix in ("media_format", "media_bitrate", "media_source_format", "media_source_bitrate"):
        entity = reg.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}-{key}-{suffix}")
        assert entity and hass.states.get(entity).state != "unknown"
    await coordinator.async_stop_local_media([SPEAKER_B])
    assert not coordinator.local_media_sessions


async def test_bad_file_does_not_replace_playing_track(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    path = tmp_path / "invalid.flac"
    path.write_bytes(b"fLaC")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_play_local_media([SPEAKER_A], str(path))
    assert coordinator.local_media_sessions[SPEAKER_A] is senders[0]
    assert senders[0].unpaired == 0
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_queue_prepares_flac_on_dispatch_and_releases_reader_on_stop(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = tmp_path / "original.flac"
    path.write_bytes(_flac_with_streaminfo(4096, 4096, 44100, 2, 16, 4410000))
    reader = BytesIO(_flac_with_streaminfo(512, 512, 44100, 2, 16, 4410000))
    prepared = read_flac(reader)

    with patch(
        "custom_components.playfi.coordinator.reblock_flac", return_value=([reader], prepared)
    ) as reblock:
        await coordinator.async_play_local_media([SPEAKER_A], str(path), enqueue="add")
        assert not senders
        reblock.assert_not_called()
        await coordinator.async_set_local_media_paused([SPEAKER_A], False)
        await hass.async_block_till_done()

    reblock.assert_called_once()
    original, source_info = reblock.call_args.args
    assert original.closed and source_info.blocksize == 4096
    assert senders[0].source is reader
    assert senders[0].kwargs["info"] == prepared
    assert coordinator.active_local_media(SPEAKER_A).info == source_info
    await coordinator.async_stop_local_media([SPEAKER_A])
    assert reader.closed


async def test_failed_reblock_does_not_interrupt_playing_track(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    path = tmp_path / "unreadable.flac"
    path.write_bytes(_flac_with_streaminfo(4096, 4096, 44100, 2, 16, 4410000))

    with (
        patch(
            "custom_components.playfi.coordinator.reblock_flac",
            side_effect=FlacPreparationError("FFmpeg could not prepare this local FLAC file"),
        ) as reblock,
        pytest.raises(HomeAssistantError, match="FFmpeg could not prepare"),
    ):
        await coordinator.async_play_local_media([SPEAKER_A], str(path))

    assert reblock.call_args.args[0].closed
    assert coordinator.local_media_sessions[SPEAKER_A] is senders[0]
    assert len(senders) == 1 and senders[0].stopped_tracks == 0
    await coordinator.async_stop_local_media([SPEAKER_A])


async def test_file_outside_allowed_directory_is_rejected(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    hass.config.allowlist_external_dirs.clear()
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    assert not senders


async def test_partial_pairing_failure_closes_all_connections(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    original = FakeSender.connect
    attempts = 0

    async def connect(sender):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError("example failure")
        await original(sender)

    with patch.object(FakeSender, "connect", connect):
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_play_local_media(
                [SPEAKER_A, SPEAKER_B], _flac(tmp_path, 44100, 16)
            )
    assert len(senders) == 2 and all(s.unpaired == 1 for s in senders)
    assert not entry.runtime_data.local_media_sessions


async def test_unload_waits_for_playback_cleanup(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    await coordinator.async_play_local_media([SPEAKER_A], _flac(tmp_path, 44100, 16))
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert senders[0].unpaired == 1 and senders[0].source.closed
    assert not coordinator.local_media_sessions and not coordinator.local_media_tasks


async def test_options_accept_paths_preserve_hires_and_redact_diagnostics(hass, tmp_path):
    from custom_components.playfi.diagnostics import async_get_config_entry_diagnostics
    from homeassistant.data_entry_flow import FlowResultType

    entry = await _setup(hass, tmp_path)
    entry.runtime_data.set_hires_enabled(SPEAKER_A, True)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "paths"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_VENDOR_CERT: "/example/cert", CONF_VENDOR_KEY: ""}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "missing_key"}
    with patch(
        "custom_components.playfi.config_flow.validate_paths",
        return_value=("/example/cert", "/example/key"),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={CONF_VENDOR_CERT: "/example/cert", CONF_VENDOR_KEY: "/example/key"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[OPTION_HIRES] == {SPEAKER_A: True}
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["entry"][CONF_VENDOR_CERT] == "**REDACTED**"
    assert diagnostics["entry"][CONF_VENDOR_KEY] == "**REDACTED**"


@pytest.fixture
async def tv_aux(hass, tmp_path, _fake_discovery):  # noqa: F811
    """An active TV source with a stereo pair listening to its external input."""
    devices = _fake_discovery.devices
    devices[SOURCE].fields.update(
        {"partnerid": "PhilipsTV", "extin": "AndroidTV", "ipaddress": "192.0.2.50"}
    )
    for member, channel in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        devices[member].fields.update(
            {
                "ipaddress": "192.0.2.51" if member == SPEAKER_A else "192.0.2.52",
                "paired": "192.0.2.50",
                "multichannel": {
                    "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
                    "channel": channel,
                },
            }
        )
    return (await _setup(hass, tmp_path)).runtime_data


def _release_tv_aux(coordinator):
    coordinator.devices[SOURCE].fields["extin"] = "off"
    for member in (SPEAKER_A, SPEAKER_B):
        coordinator.devices[member].fields["paired"] = ""
    coordinator.async_set_updated_data(dict(coordinator.devices))


async def test_tv_aux_handoff_prepares_before_close_and_retains_zone(
    hass, tmp_path, senders, tv_aux
):
    coordinator = tv_aux
    FakeSender.hold = True
    events = []
    original_prepare = coordinator._prepare_local_media
    original_connect = FakeSender.connect

    async def prepare(path):
        prepared = await original_prepare(path)
        events.append("prepared")
        return prepared

    async def close(source):
        assert source == SOURCE and not senders
        events.append("closed")

    async def release(*args):
        assert events == ["prepared", "closed"] and not senders
        _release_tv_aux(coordinator)
        events.append("released")

    async def connect(sender):
        assert events == ["prepared", "closed", "released"]
        events.append("connected")
        await original_connect(sender)

    try:
        with (
            patch.object(coordinator, "_prepare_local_media", prepare),
            patch.object(
                coordinator, "async_close_aux_zone", AsyncMock(side_effect=close)
            ) as closing,
            patch.object(
                coordinator, "_wait_tv_aux_release", AsyncMock(side_effect=release)
            ) as waiting,
            patch.object(FakeSender, "connect", connect),
        ):
            await coordinator.async_play_local_media(
                [SOURCE], _flac(tmp_path, 44100, 16), volume=10
            )
        closing.assert_awaited_once_with(SOURCE)
        waiting.assert_awaited_once()
        assert events == ["prepared", "closed", "released", "connected"]
        assert coordinator.local_media_zone(SOURCE) == (SPEAKER_A, SPEAKER_B, SOURCE)
        assert coordinator.local_media_zone(SPEAKER_B) == (SPEAKER_A, SPEAKER_B, SOURCE)
        assert list(coordinator.local_media_sessions) == [SPEAKER_A]
        assert senders[0].linked_devices == ((SPEAKER_B, 10), (SOURCE, 10))
    finally:
        await coordinator.async_stop_local_media([SOURCE])


@pytest.mark.parametrize("kind", ["missing", "invalid", "outside"])
async def test_tv_aux_bad_file_never_closes(hass, tmp_path, senders, tv_aux, kind):
    coordinator = tv_aux
    path = tmp_path / "missing.flac"
    if kind == "invalid":
        path.write_bytes(b"fLaC")
    elif kind == "outside":
        path = _flac(tmp_path, 44100, 16)
        hass.config.allowlist_external_dirs.clear()
    with patch.object(coordinator, "async_close_aux_zone", AsyncMock()) as closing:
        with pytest.raises(HomeAssistantError):
            await coordinator.async_play_local_media([SOURCE], str(path))
    closing.assert_not_awaited()
    assert not senders and coordinator.local_media_zone(SOURCE) is None
    assert coordinator.devices[SOURCE].aux_input == "AndroidTV"


@pytest.mark.parametrize("selection,mode", [(SOURCE, "add"), (SOURCE, "next"), (SPEAKER_B, None)])
async def test_tv_aux_non_handoff_selection_never_closes(
    hass, tmp_path, senders, tv_aux, selection, mode
):
    coordinator = tv_aux
    with patch.object(coordinator, "async_close_aux_zone", AsyncMock()) as closing:
        with pytest.raises(HomeAssistantError):
            await coordinator.async_play_local_media(
                [selection], _flac(tmp_path, 44100, 16), enqueue=mode
            )
    closing.assert_not_awaited()
    assert not senders and coordinator.local_media_zone(SOURCE) is None


async def test_tv_aux_connect_failure_restores_exact_input(hass, tmp_path, senders, tv_aux):
    coordinator = tv_aux
    coordinator.devices[SOURCE].fields["extin"] = "HDMI1"

    async def release(*args):
        _release_tv_aux(coordinator)

    with (
        patch.object(coordinator, "async_close_aux_zone", AsyncMock()) as closing,
        patch.object(coordinator, "_wait_tv_aux_release", AsyncMock(side_effect=release)),
        patch.object(coordinator, "async_open_aux_zone", AsyncMock()) as reopening,
        patch.object(FakeSender, "connect", side_effect=OSError("example connect failure")),
    ):
        with pytest.raises(HomeAssistantError):
            await coordinator.async_play_local_media([SOURCE], _flac(tmp_path, 44100, 16))
    closing.assert_awaited_once_with(SOURCE)
    reopening.assert_awaited_once_with(SOURCE, [SPEAKER_A, SPEAKER_B], "HDMI1")
    assert not coordinator.local_media_sessions
    assert coordinator.local_media_zone(SOURCE) is None
    assert senders and all(sender.closed for sender in senders)


async def test_tv_aux_handoff_leaves_new_source_alone(hass, tmp_path, senders, tv_aux):
    coordinator = tv_aux

    async def release(*args):
        _release_tv_aux(coordinator)
        coordinator.devices[SPEAKER_A].fields["metadata"] = {"msource": "Spotify_Media"}

    with (
        patch.object(coordinator, "async_close_aux_zone", AsyncMock()) as closing,
        patch.object(coordinator, "_wait_tv_aux_release", AsyncMock(side_effect=release)),
        patch.object(coordinator, "async_open_aux_zone", AsyncMock()) as reopening,
    ):
        with pytest.raises(HomeAssistantError, match="Another source took over"):
            await coordinator.async_play_local_media([SOURCE], _flac(tmp_path, 44100, 16))
    closing.assert_awaited_once_with(SOURCE)
    reopening.assert_not_awaited()
    assert not senders and coordinator.local_media_zone(SOURCE) is None
