"""Home Assistant media browser and play-media regression tests.

These use HA's media_source integration and a fake Play-Fi sender. No speaker
or network traffic is involved.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import wave

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi.dlna_media import DlnaResource  # noqa: E402
from homeassistant.components import media_source  # noqa: E402
from homeassistant.components.media_player import (  # noqa: E402
    DATA_COMPONENT,
    MediaClass,
    MediaPlayerEntityFeature,
)
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402

from .test_integration import (  # noqa: E402
    SOURCE,
    SPEAKER_A,
    SPEAKER_B,
    _broadcast,
    _player,  # noqa: E402
)
from .test_integration import fake_discovery as _fake_discovery  # noqa: E402, F401
from .test_integration import no_refresh_delay as _no_refresh_delay  # noqa: E402, F401
from .test_integration import no_status_listener as _no_status_listener  # noqa: E402, F401
from .test_localmedia_play import (  # noqa: E402
    FakeSender,
    _flac,
    _setup,
)
from .test_localmedia_play import senders as _senders  # noqa: E402, F401


@pytest.fixture(autouse=True)
def _playfi_env(_fake_discovery, _no_status_listener, _no_refresh_delay):  # noqa: F401,F811
    """Reuse the integration-test env: fake discovery and no listener/delay."""


@pytest.fixture
def senders(_senders):  # noqa: F811
    """Expose the existing local-media sender fixture in this module."""
    return _senders


async def _setup_media_source(hass, tmp_path: Path) -> None:
    """Expose a temporary, example-only directory through HA's local provider."""
    hass.config.media_dirs["local"] = str(tmp_path)
    assert await async_setup_component(hass, "media_source", {})
    await hass.async_block_till_done()


async def _browse(hass, player: str, media_id: str = "media-source://media_source") -> dict:
    component = hass.data[DATA_COMPONENT]
    entity = component.get_entity(player)
    assert entity is not None
    result = await entity.async_browse_media(None, media_id)
    return result.as_dict()


async def _play(hass, player: str, media_id: str, **extra) -> None:
    await hass.services.async_call(
        "media_player",
        "play_media",
        {
            "entity_id": player,
            "media_content_type": "music",
            "media_content_id": media_id,
            **extra,
        },
        blocking=True,
    )


async def test_browse_media_source_lists_folders_and_supported_audio(hass, tmp_path, senders):
    await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    _flac(tmp_path, 44100, 16)
    (tmp_path / "example.mp3").write_bytes(b"example mp3")
    (tmp_path / "ignore.ogg").write_bytes(b"unsupported audio")
    nested = tmp_path / "Nested"
    nested.mkdir()
    # The existing fixture helper uses a fixed filename; rename its valid FLAC.
    nested_flac = Path(_flac(nested, 48000, 16))
    nested_flac.rename(nested / "Nested Track.flac")
    (nested / "example.wav").write_bytes(b"example wav")

    result = await _browse(hass, _player(hass, SPEAKER_A))
    root_items = result["children"]
    nested_item = next(item for item in root_items if item["title"] == "Nested")
    assert nested_item["can_expand"] and not nested_item["can_play"]
    root_tracks = [item for item in root_items if item["can_play"]]
    assert {item["title"] for item in root_tracks} == {"example.flac", "example.mp3"}
    nested = await _browse(hass, _player(hass, SPEAKER_A), nested_item["media_content_id"])
    nested_tracks = [item for item in nested["children"] if item["can_play"]]
    assert {item["title"] for item in nested_tracks} == {"Nested Track.flac", "example.wav"}
    assert senders == []


async def test_browse_dlna_lists_mislabeled_mp4_music_but_hides_video(hass, tmp_path, senders):
    await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    album = media_source.BrowseMediaSource(
        domain="dlna_dms",
        identifier="library/:album",
        media_class=MediaClass.ALBUM,
        media_content_type="album",
        title="Example Album",
        can_play=False,
        can_expand=True,
        children=[
            media_source.BrowseMediaSource(
                domain="dlna_dms",
                identifier=f"library/:{media_class}",
                media_class=media_class,
                media_content_type="video/mp4",
                title=title,
                can_play=True,
                can_expand=False,
            )
            for media_class, title in (
                (MediaClass.MUSIC, "Example Song"),
                (MediaClass.VIDEO, "Example Video"),
            )
        ],
    )
    # HA moved media item lookup into helper and made it async after 2025.8.
    lookup = getattr(media_source, "helper", media_source)
    item = media_source.MediaSourceItem.from_uri(hass, album.media_content_id, None)
    with (
        patch.object(lookup, "_get_media_item", return_value=item),
        patch.object(media_source.MediaSourceItem, "async_browse", return_value=album),
    ):
        result = await _browse(hass, _player(hass, SPEAKER_A), album.media_content_id)

    assert [child["title"] for child in result["children"]] == ["Example Song"]
    assert result["not_shown"] == 1
    assert senders == []


@pytest.mark.parametrize(
    "media_id",
    ["file:///tmp/example.flac", "https://example.invalid/media", "media-source://spotify/track/1"],
)
async def test_browse_rejects_nonlocal_roots(hass, tmp_path, media_id):
    from homeassistant.components.media_player import BrowseError

    await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    component = hass.data[DATA_COMPONENT]
    entity = component.get_entity(_player(hass, SPEAKER_A))
    assert entity is not None
    with pytest.raises(BrowseError):
        await entity.async_browse_media(None, media_id)


@pytest.mark.skipif(
    not (shutil.which("ffprobe") and shutil.which("ffmpeg")), reason="FFmpeg tools required"
)
async def test_queued_wav_uses_prepared_flac_on_native_play(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    wav_path = tmp_path / "example.wav"
    with wave.open(str(wav_path), "wb") as source:
        source.setparams((2, 2, 44100, 0, "NONE", "not compressed"))
        source.writeframes(bytes(44100 * 4))
    player = _player(hass, SPEAKER_A)
    FakeSender.hold = True
    try:
        await _play(hass, player, "media-source://media_source/local/example.wav", enqueue="add")
        assert not senders
        await hass.services.async_call(
            "media_player", "media_play", {"entity_id": player}, blocking=True
        )
        await hass.async_block_till_done()
        (sender,) = senders
        info = sender.kwargs["info"]
        assert (info.blocksize, info.total_samples, info.duration_ms) == (512, 44100, 1000)
        track = entry.runtime_data.active_local_media(SPEAKER_A)
        assert track and track.info == info
        registry = er.async_get(hass)
        format_id = registry.async_get_entity_id(
            "sensor", "playfi", f"playfi-{SPEAKER_A}-media_source_format"
        )
        bitrate_id = registry.async_get_entity_id(
            "sensor", "playfi", f"playfi-{SPEAKER_A}-media_source_bitrate"
        )
        assert format_id and bitrate_id
        source_format = hass.states.get(format_id)
        assert source_format.state == "PCM · 44.1 kHz · 16 bits · 2 channels"
        assert source_format.attributes["container"] == "WAV"
        source_bitrate = float(hass.states.get(bitrate_id).state)
        assert source_bitrate == round(wav_path.stat().st_size * 8 / 1000, 1)
        assert source_bitrate != round(info.average_bitrate / 1000, 1)
    finally:
        await entry.runtime_data.async_stop_local_media([SPEAKER_A])
    assert sender.source.closed


async def test_media_source_feature_is_conditional_but_play_media_remains(hass, tmp_path):
    entry = await _setup(hass, tmp_path)
    from custom_components.playfi.media_player import SpeakerPlayer

    player = SpeakerPlayer(entry.runtime_data, SPEAKER_A)
    player.hass = hass
    before = player.supported_features
    assert not before & MediaPlayerEntityFeature.BROWSE_MEDIA
    assert before & MediaPlayerEntityFeature.PLAY_MEDIA
    await _setup_media_source(hass, tmp_path)
    after = player.supported_features
    assert after & MediaPlayerEntityFeature.BROWSE_MEDIA
    assert after & MediaPlayerEntityFeature.PLAY_MEDIA


async def test_dlna_queue_downloads_on_dispatch_and_closes_reader(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    fixture = Path(_flac(tmp_path, 44100, 16))
    player = _player(hass, SPEAKER_A)
    FakeSender.hold = True

    async def download(_hass, _resource, _cancelled, **kwargs):
        return await hass.async_add_executor_job(fixture.open, "rb")

    with (
        patch(
            "custom_components.playfi.coordinator.async_resolve_dlna",
            return_value=DlnaResource(
                "http://example.test/audio/42", ".flac", "Example DLNA track"
            ),
        ) as resolve,
        patch(
            "custom_components.playfi.coordinator.async_download_dlna",
            new=AsyncMock(side_effect=download),
        ) as fetch,
        patch("custom_components.playfi.media_player.loaded_dlna_servers", return_value=[object()]),
    ):
        browser = await _browse(hass, player)
        assert any(
            child["media_content_id"] == "media-source://dlna_dms" for child in browser["children"]
        )
        await _play(hass, player, "media-source://dlna_dms/library/:42", enqueue="add")
        fetch.assert_not_called()
        assert not senders
        await hass.services.async_call(
            "media_player", "media_play", {"entity_id": player}, blocking=True
        )
        await hass.async_block_till_done()
        assert resolve.await_count == 2
        fetch.assert_awaited_once()
        (sender,) = senders
        assert sender.kwargs["trackname"] == "Example DLNA track"
        assert sender.kwargs["info"].samplerate == 44100
        await entry.runtime_data.async_stop_local_media([SPEAKER_A])
        assert sender.source.closed


async def test_play_resolves_local_media_id_and_preserves_device_volume(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    path = Path(_flac(tmp_path, 44100, 16))
    path.rename(tmp_path / "Example Song.flac")
    FakeSender.hold = True
    try:
        await _play(
            hass,
            _player(hass, SPEAKER_A),
            "media-source://media_source/local/Example Song.flac",
            extra={"title": "Example Title", "artist": "Example Artist", "album": "Example Album"},
        )
        track = entry.runtime_data.active_local_media(SPEAKER_A)
        assert track is not None
        assert Path(senders[0].source.name).name == "Example Song.flac"
        assert senders[0].volume == 30
        assert senders[0].kwargs["trackname"] == "Example Title"
        assert senders[0].kwargs["artist"] == "Example Artist"
        assert senders[0].kwargs["album"] == "Example Album"
    finally:
        await entry.runtime_data.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("route", ["browser", "media-source", "absolute"])
async def test_play_local_playlist(hass, tmp_path, senders, route):
    entry = await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    first = Path(_flac(tmp_path, 44100, 16))
    second = tmp_path / "Second Track.flac"
    shutil.copyfile(first, second)
    player = _player(hass, SPEAKER_A)
    playlist = tmp_path / ("Playlist.m3u" if route == "browser" else "Playlist.M3U8")
    playlist.write_text(f"#EXTM3U\n{first.name}\n{second.name}\n", encoding="utf-8")
    media_type = "playlist"
    if route == "browser":
        root = await _browse(hass, player)
        item = next(child for child in root["children"] if child["title"] == playlist.name)
        assert item["can_play"] and not item["can_expand"]
        media_id = item["media_content_id"]
        media_type = item["media_content_type"]
    elif route == "media-source":
        media_id = f"media-source://media_source/local/{playlist.name}"
        media_type = "application/vnd.apple.mpegurl"
    else:
        media_id = str(playlist)

    FakeSender.hold = True
    try:
        await _play(
            hass,
            player,
            media_id,
            media_content_type=media_type,
            enqueue="replace",
            extra={"title": "Playlist Title", "artist": "Playlist Artist"},
        )
        coordinator = entry.runtime_data
        assert coordinator.local_media_queue(SPEAKER_A).length == 2
        assert Path(senders[0].source.name) == first
        assert senders[0].kwargs["trackname"] == first.stem
        assert senders[0].kwargs["artist"] == ""

        await _play(hass, player, media_id, media_content_type=media_type, enqueue="add")
        assert coordinator.local_media_queue(SPEAKER_A).length == 4
        assert len(senders) == 1
    finally:
        await entry.runtime_data.async_stop_local_media([SPEAKER_A])


async def test_invalid_local_playlist_keeps_existing_track_and_queue(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    FakeSender.hold = True
    path = Path(_flac(tmp_path, 44100, 16))
    playlist = tmp_path / "Invalid.m3u"
    playlist.write_text(f"#EXTM3U\n{path.name}\nmissing.flac\n", encoding="utf-8")

    try:
        await coordinator.async_play_local_media([SPEAKER_A], str(path), trackname="Existing")
        existing = coordinator.active_local_media(SPEAKER_A)
        queue = coordinator.local_media_queue(SPEAKER_A)
        with pytest.raises(HomeAssistantError):
            await _play(hass, _player(hass, SPEAKER_A), str(playlist), enqueue="replace")
        assert coordinator.active_local_media(SPEAKER_A) is existing
        assert coordinator.local_media_queue(SPEAKER_A) == queue
        assert len(senders) == 1
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize(
    "media_type,media_id,extra",
    [
        ("video", "media-source://media_source/local/example.flac", {}),
        ("audio/mpeg", "media-source://media_source/local/example.flac", {}),
        ("music", "https://example.invalid/song.flac", {}),
        ("music", "media-source://spotify/track/example", {}),
        ("music", "media-source://media_source/local/example.flac", {"enqueue": "unknown"}),
        ("music", "media-source://media_source/local/example.flac", {"announce": True}),
        ("music", "media-source://media_source/local/example.ogg", {}),
        ("music", "media-source://media_source", {}),
        ("music", "media-source://media_source/local", {}),
        ("music", "media-source://media_source/local/example.flac", {"extra": {"title": 123}}),
    ],
)
async def test_unsupported_play_requests_fail_before_stream_change(
    hass, tmp_path, senders, media_type, media_id, extra
):
    entry = await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    await entry.runtime_data.async_play_local_media([SPEAKER_A], path, trackname="Existing")
    await asyncio.sleep(0)
    existing = entry.runtime_data.active_local_media(SPEAKER_A)
    # HA validates invalid enqueue values against its service schema before
    # calling the integration. The validation exception differs by HA version.
    expected_error = Exception if extra.get("enqueue") == "unknown" else HomeAssistantError
    schema_message = r"invalid boolean value unknown.*enqueue" if extra.get("enqueue") else None
    with pytest.raises(expected_error, match=schema_message):
        await hass.services.async_call(
            "media_player",
            "play_media",
            {
                "entity_id": _player(hass, SPEAKER_A),
                "media_content_type": media_type,
                "media_content_id": media_id,
                **extra,
            },
            blocking=True,
        )
    assert entry.runtime_data.active_local_media(SPEAKER_A) is existing
    assert len(senders) == 1
    await entry.runtime_data.async_stop_local_media([SPEAKER_A])


async def test_invalid_resolved_path_keeps_existing_track(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    await _setup_media_source(hass, tmp_path)
    FakeSender.hold = True
    await entry.runtime_data.async_play_local_media(
        [SPEAKER_A], _flac(tmp_path, 44100, 16), trackname="Existing"
    )
    await asyncio.sleep(0)
    existing = entry.runtime_data.active_local_media(SPEAKER_A)
    outside = tmp_path.parent / "outside.flac"
    outside.write_bytes(b"example")
    with patch(
        "custom_components.playfi.media_player.media_source.async_resolve_media",
        return_value=SimpleNamespace(
            url=outside.as_uri(), path=None, mime_type="audio/flac", title="Outside"
        ),
    ):
        with pytest.raises(HomeAssistantError):
            await _play(
                hass,
                _player(hass, SPEAKER_A),
                "media-source://media_source/local/example.flac",
            )
    assert entry.runtime_data.active_local_media(SPEAKER_A) is existing
    assert len(senders) == 1
    await entry.runtime_data.async_stop_local_media([SPEAKER_A])


@pytest.mark.parametrize("bad_kind", ["corrupt", "outside", "symlink"])
async def test_bad_local_path_keeps_existing_track(hass, tmp_path, senders, bad_kind):
    entry = await _setup(hass, tmp_path)
    FakeSender.hold = True
    await entry.runtime_data.async_play_local_media(
        [SPEAKER_A], _flac(tmp_path, 44100, 16), trackname="Existing"
    )
    await asyncio.sleep(0)
    existing = entry.runtime_data.active_local_media(SPEAKER_A)
    if bad_kind == "corrupt":
        bad_path = tmp_path / "broken.flac"
        bad_path.write_bytes(b"not a FLAC stream")
    else:
        outside_dir = tmp_path.parent / f"{tmp_path.name}-external"
        outside_dir.mkdir()
        bad_path = Path(_flac(outside_dir, 44100, 16))
        if bad_kind == "symlink":
            link = tmp_path / "escape.flac"
            link.symlink_to(bad_path)
            bad_path = link
    with pytest.raises(HomeAssistantError):
        await _play(hass, _player(hass, SPEAKER_A), str(bad_path))
    assert entry.runtime_data.active_local_media(SPEAKER_A) is existing
    assert len(senders) == 1
    await entry.runtime_data.async_stop_local_media([SPEAKER_A])


async def test_pair_routes_to_pair_members_and_stop_clears_local_playback(hass, tmp_path, senders):
    from custom_components.playfi.coordinator import pair_key

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    old_player = _player(hass, SPEAKER_A)
    pair_name = f"Example Pair${SPEAKER_A}${SPEAKER_B}"
    for deviceid, channel in ((SPEAKER_A, "l"), (SPEAKER_B, "r")):
        coordinator.devices[deviceid].fields["multichannel"] = {
            "name": pair_name,
            "channel": channel,
        }
    coordinator.async_set_updated_data(dict(coordinator.devices))
    await hass.async_block_till_done()
    FakeSender.hold = True
    path = _flac(tmp_path, 44100, 16)
    try:
        await _play(
            hass,
            _player(hass, pair_key(coordinator.devices[SPEAKER_A])),
            path,
        )
        assert senders[0].linked_devices == ((SPEAKER_B, coordinator.volume_of(SPEAKER_B) or 0),)
        assert coordinator.active_local_media(SPEAKER_A) is not None
        assert hass.states.get(old_player) is None
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])
    assert not coordinator.local_media_sessions
    assert not coordinator.local_media_tasks


async def test_transport_features_track_owned_local_stream(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    FakeSender.hold = True
    player_id = _player(hass, SPEAKER_A)
    try:
        await _play(hass, player_id, _flac(tmp_path, 44100, 16))
        await hass.async_block_till_done()
        state = hass.states.get(player_id)
        expected = (
            MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.PAUSE
            | MediaPlayerEntityFeature.STOP
            | MediaPlayerEntityFeature.MEDIA_ENQUEUE
            | MediaPlayerEntityFeature.NEXT_TRACK
            | MediaPlayerEntityFeature.PREVIOUS_TRACK
            | MediaPlayerEntityFeature.SHUFFLE_SET
            | MediaPlayerEntityFeature.REPEAT_SET
        )
        assert state.attributes["supported_features"] & expected == expected
        assert state.attributes["source"] == "Home Assistant"
        assert not state.attributes["supported_features"] & MediaPlayerEntityFeature.SEEK
        assert entry.runtime_data.active_local_media(SPEAKER_A) is not None
        await hass.services.async_call(
            "media_player", "media_stop", {"entity_id": player_id}, blocking=True
        )
        await hass.async_block_till_done()
        assert entry.runtime_data.active_local_media(SPEAKER_A) is None
        assert senders[0].unpaired == 1
        assert not (
            hass.states.get(player_id).attributes["supported_features"]
            & MediaPlayerEntityFeature.STOP
        )
    finally:
        await entry.runtime_data.async_stop_local_media([SPEAKER_A])


async def test_hi_res_refusal_through_media_player_keeps_existing_track(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    FakeSender.hold = True
    await entry.runtime_data.async_play_local_media(
        [SPEAKER_A], _flac(tmp_path, 44100, 16), trackname="Existing"
    )
    await asyncio.sleep(0)
    existing = entry.runtime_data.active_local_media(SPEAKER_A)
    with pytest.raises(HomeAssistantError, match="hi-res switch is off"):
        await _play(hass, _player(hass, SPEAKER_A), _flac(tmp_path, 96000, 24))
    assert entry.runtime_data.active_local_media(SPEAKER_A) is existing
    assert len(senders) == 1
    await entry.runtime_data.async_stop_local_media([SPEAKER_A])


async def test_tv_source_player_can_play_local_flac(hass, tmp_path, senders):
    entry = await _setup(hass, tmp_path)
    FakeSender.hold = True
    try:
        await _play(hass, _player(hass, SOURCE), _flac(tmp_path, 44100, 16))
        assert entry.runtime_data.active_local_media(SOURCE) is not None
        assert senders[0].linked_devices == ()
    finally:
        await entry.runtime_data.async_stop_local_media([SOURCE])


async def test_external_source_stop_does_not_stop_local_sender(hass, tmp_path, senders):
    from unittest.mock import AsyncMock

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player_id = _player(hass, SPEAKER_A)
    player = hass.data[DATA_COMPONENT].get_entity(player_id)
    assert player is not None
    _broadcast(coordinator, SPEAKER_A, metadata={"msource": "spotify_media", "trackname": "Other"})
    await hass.async_block_till_done()
    stop_local = AsyncMock(wraps=coordinator.async_stop_local_media)
    coordinator.async_stop_local_media = stop_local
    await player.async_media_stop()
    stop_local.assert_not_awaited()
    assert player.source == "Spotify"
    assert senders == []


@pytest.mark.parametrize("partial_first", [False, True])
async def test_opt_in_gapless_playlist_commits_then_advances_on_receiver_callback(
    hass, tmp_path, senders, monkeypatch, partial_first
):
    from .test_flacseek import _frame, _source

    if partial_first and shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg is required for continuous FLAC")
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    paths = [tmp_path / f"Track {number}.flac" for number in range(4)]
    for path in paths:
        path.write_bytes(_source([_frame(0), _frame(1)]))
    if partial_first:
        paths[0].write_bytes(_source([_frame(0), _frame(1, block=257)], [512, 257]))
    playlist = tmp_path / "Gapless.m3u"
    playlist.write_text("\n".join(path.name for path in paths[:3]), encoding="utf-8")
    started = asyncio.Event()
    callbacks = {}
    readers = []

    async def play_run(self, stream, tracks, *, commit, on_track, first_position=0.0):
        readers.extend(index._source for index in stream._indexes)
        readers.append(coordinator._local_media_sources[SPEAKER_A])
        assert stream.sample_counts == ((769 if partial_first else 1024), 1024, 1024)
        assert bool(stream.read_fallback_tail(0)) == partial_first
        assert len(tracks) == 3
        callbacks.update(commit=commit, advance=on_track)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeSender, "play_gapless_run", play_run, raising=False)
    try:
        await _play(
            hass,
            _player(hass, SPEAKER_A),
            str(playlist),
            media_content_type="playlist",
            extra={"gapless": True},
        )
        await asyncio.wait_for(started.wait(), 5)
        assert coordinator.local_media_queue(SPEAKER_A).position == 1
        assert coordinator.active_local_media(SPEAKER_A).title == paths[0].stem
        assert callbacks["commit"](1)
        # Sending the successor header reserves its place without selecting it.
        assert coordinator.local_media_queue(SPEAKER_A).position == 1
        await _play(hass, _player(hass, SPEAKER_A), str(paths[3]), enqueue="next")
        queue = coordinator._queues[SPEAKER_A]
        assert [item.path for item in queue.playlist.entries] == [
            str(paths[index]) for index in (0, 1, 3, 2)
        ]
        callbacks["advance"](1)
        assert coordinator.local_media_queue(SPEAKER_A).position == 2
        assert coordinator.active_local_media(SPEAKER_A).title == paths[1].stem
        assert queue.playlist.navigate(1).selected.path == str(paths[3])
        assert not callbacks["commit"](2)
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])
    assert len(set(readers)) == (2 if partial_first else 3)
    assert all(reader.closed for reader in readers)


@pytest.mark.parametrize("gapless", [False, True])
async def test_playlist_default_and_incompatible_gapless_use_ordinary_sender(
    hass, tmp_path, senders, monkeypatch, gapless
):
    entry = await _setup(hass, tmp_path)
    first = Path(_flac(tmp_path, 44100, 16)).rename(tmp_path / "First.flac")
    second = Path(_flac(tmp_path, 48000, 16))
    playlist = tmp_path / "Ordinary.m3u"
    playlist.write_text(f"{first.name}\n{second.name}\n", encoding="utf-8")
    pair = AsyncMock()
    monkeypatch.setattr(FakeSender, "play_gapless_run", pair, raising=False)
    started = asyncio.Event()
    play_flac = FakeSender.play_flac

    async def signal_play_flac(self, source, **kwargs):
        started.set()
        await play_flac(self, source, **kwargs)

    monkeypatch.setattr(FakeSender, "play_flac", signal_play_flac)
    FakeSender.hold = True
    try:
        await _play(
            hass,
            _player(hass, SPEAKER_A),
            str(playlist),
            media_content_type="playlist",
            extra={"gapless": gapless},
        )
        await asyncio.wait_for(started.wait(), 5)
        pair.assert_not_awaited()
        assert Path(senders[0].source.name) == first
        assert entry.runtime_data.local_media_queue(SPEAKER_A).position == 1
    finally:
        await entry.runtime_data.async_stop_local_media([SPEAKER_A])


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg required for gapless seek")
@pytest.mark.parametrize("paused", [False, True])
async def test_gapless_seek_retains_sender_queue_and_selected_suffix(
    hass, tmp_path, senders, monkeypatch, paused
):
    from .test_flacseek import _frame, _source

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    paths = [tmp_path / f"Track {number}.flac" for number in range(3)]
    for path in paths:
        path.write_bytes(_source([_frame(number) for number in range(4)]))
    playlist_path = tmp_path / "Seek.m3u"
    playlist_path.write_text("\n".join(path.name for path in paths), encoding="utf-8")
    runs = asyncio.Queue()

    async def play_run(self, stream, tracks, *, commit, on_track, first_position=0.0):
        self.playback_active = True
        self.paused = False
        self.elapsed = first_position
        self.ready()
        runs.put_nowait((tracks, commit, on_track, first_position))
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeSender, "play_gapless_run", play_run, raising=False)
    prepare_sources = coordinator._prepare_gapless_sources
    entity_id = _player(hass, SPEAKER_A)
    fields = coordinator.devices[SPEAKER_A].fields

    async def prepare_while_buffering(*args, **kwargs):
        assert hass.states.get(entity_id).state == "buffering"
        if kwargs.get("start_sample"):
            fields["pstate"] = "2"
            coordinator.async_update_listeners()
        return await prepare_sources(*args, **kwargs)

    prepare = AsyncMock(side_effect=prepare_while_buffering)
    monkeypatch.setattr(coordinator, "_prepare_gapless_sources", prepare)
    try:
        await _play(
            hass,
            _player(hass, SPEAKER_A),
            str(playlist_path),
            media_content_type="playlist",
            extra={"gapless": True},
        )
        _, old_commit, old_advance, _ = await asyncio.wait_for(runs.get(), 5)
        (sender,) = senders
        queue = coordinator._queues[SPEAKER_A]
        entries = queue.playlist.entries
        assert old_commit(1)
        old_advance(1)
        assert old_commit(2)
        selected_playlist = queue.playlist
        selected = selected_playlist.selected
        assert selected is entries[1]
        fields.update(
            pstate="1", metadata={"msource": "local_media", "trackname": selected.track.title}
        )
        coordinator.async_update_listeners()
        assert selected_playlist.cursor == 1
        assert queue.buffered_next is entries[2]
        assert coordinator.local_media_seekable(SPEAKER_A)
        old_task = coordinator.local_media_tasks[SPEAKER_A]
        if paused:
            await hass.services.async_call(
                "media_player",
                "media_pause",
                {"entity_id": _player(hass, SPEAKER_A)},
                blocking=True,
            )
            fields["pstate"] = "2"
            coordinator.async_update_listeners()
        prepare.reset_mock()
        position = 512 / selected.track.info.samplerate
        await hass.services.async_call(
            "media_player",
            "media_seek",
            {"entity_id": _player(hass, SPEAKER_A), "seek_position": position},
            blocking=True,
        )
        if paused:
            # Paused seeking changes the displayed position without touching audio.
            assert sender.paused
            assert hass.states.get(entity_id).state == "paused"
            assert queue.gapless_seek_sample == 512
            assert coordinator.local_media_progress(SPEAKER_A).position == 0
            assert coordinator.local_media_tasks[SPEAKER_A] is old_task
            assert queue.buffered_next is entries[2]
            prepare.assert_not_awaited()
            assert runs.empty()
            await hass.services.async_call(
                "media_player", "media_play", {"entity_id": _player(hass, SPEAKER_A)}, blocking=True
            )
        tracks, commit, advance, first_position = await asyncio.wait_for(runs.get(), 5)
        assert fields["pstate"] == "2"
        assert hass.states.get(entity_id).state == "playing"
        fields["pstate"] = "1"
        coordinator.async_update_listeners()
        fields["pstate"] = "2"
        coordinator.async_update_listeners()
        assert hass.states.get(entity_id).state == "playing"
        queue.gapless_seek_report_until = 0.0
        coordinator.async_update_listeners()
        assert hass.states.get(entity_id).state == "paused"
        fields["pstate"] = "1"
        coordinator.async_update_listeners()
        assert senders == [sender]
        assert sender.unpair_calls == 0
        assert sender.stopped_tracks >= 1
        assert not sender.paused
        assert old_task.done()
        assert coordinator.local_media_sessions[SPEAKER_A] is sender
        assert coordinator._queues[SPEAKER_A] is queue
        assert queue.playlist is selected_playlist
        assert queue.playlist.entries is entries
        assert queue.playlist.cursor == 1
        assert queue.playlist.selected is selected
        assert queue.buffered_next is entries[2]
        assert queue.gapless_seek_sample is None
        assert first_position == position
        assert len(tracks) == 2
        assert prepare.await_args.kwargs["start_sample"] == 512
        assert not old_commit(2)
        old_advance(2)
        assert queue.playlist is selected_playlist
        assert commit(1)
        assert queue.buffered_next is entries[2]
        assert queue.playlist is selected_playlist
        advance(1)
        assert queue.playlist.cursor == 2
        assert queue.playlist.selected is entries[2]
        assert queue.buffered_next is None
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="FFmpeg and FFprobe required for mixed-format gapless",
)
@pytest.mark.parametrize("dlna", [False, True])
async def test_mixed_gapless_keeps_decoded_audio_and_metadata_for_seek(
    hass, tmp_path, senders, monkeypatch, dlna
):
    from .test_flacseek import _frame, _source

    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    player = _player(hass, SPEAKER_A)
    paths = (tmp_path / "First.flac", tmp_path / "Second.wav", tmp_path / "Third.flac")
    for path in (paths[0], paths[2]):
        path.write_bytes(_source([_frame(number) for number in range(4)]))
    with wave.open(str(paths[1]), "wb") as file:
        file.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        file.writeframes(bytes(2305 * 4))

    runs = asyncio.Queue()
    readers = []

    async def play_run(self, stream, tracks, *, commit, on_track, first_position=0.0):
        self.playback_active = True
        self.paused = False
        self.elapsed = first_position
        self.ready()
        queue = coordinator._queues[SPEAKER_A]
        readers.extend(leg.source for leg in queue.gapless_legs)
        runs.put_nowait((stream.sample_counts, tracks, commit, on_track))
        await asyncio.Event().wait()

    async def resolve(_hass, track):
        index = int(track.media_id.rsplit(":", 1)[1])
        path = paths[index]
        return DlnaResource(f"http://example.test/{index}", path.suffix, path.stem)

    async def download(_hass, resource, _cancelled, **kwargs):
        index = int(resource.url.rsplit("/", 1)[1])
        return await hass.async_add_executor_job(paths[index].open, "rb")

    monkeypatch.setattr(FakeSender, "play_gapless_run", play_run, raising=False)
    fetch = AsyncMock(side_effect=download)
    monkeypatch.setattr("custom_components.playfi.coordinator.async_resolve_dlna", resolve)
    monkeypatch.setattr("custom_components.playfi.coordinator.async_download_dlna", fetch)
    try:
        if dlna:
            await _setup_media_source(hass, tmp_path)
            for index in range(len(paths)):
                await _play(
                    hass,
                    player,
                    f"media-source://dlna_dms/library/:{index}",
                    enqueue="add",
                    extra={"gapless": index == 0},
                )
            fetch.assert_not_called()
            await hass.services.async_call(
                "media_player", "media_play", {"entity_id": player}, blocking=True
            )
        else:
            playlist = tmp_path / "Mixed.m3u"
            playlist.write_text("\n".join(path.name for path in paths), encoding="utf-8")
            await _play(
                hass, player, str(playlist), media_content_type="playlist", extra={"gapless": True}
            )

        samples, tracks, commit, advance = await asyncio.wait_for(runs.get(), 15)
        assert samples == (2048, 2305, 2048)
        assert [track.title for track in tracks] == [path.stem for path in paths]
        assert fetch.await_count == (3 if dlna else 0)

        assert commit(1)
        advance(1)
        senders[0].notify_progress()
        track = coordinator.active_local_media(SPEAKER_A)
        assert track.title == paths[1].stem
        assert track.info.total_samples == 2305
        assert track.source_info.codec == "pcm_s16le"
        assert track.duration_ms == track.info.duration_ms
        assert commit(2)
        await hass.services.async_call(
            "media_player",
            "media_seek",
            {"entity_id": player, "seek_position": 512 / 48000},
            blocking=True,
        )
        samples, _, commit, advance = await asyncio.wait_for(runs.get(), 15)
        assert samples == (2305 - 512, 2048)
        assert fetch.await_count == (3 if dlna else 0)
        assert commit(1)
        advance(1)
        assert coordinator.active_local_media(SPEAKER_A).title == paths[2].stem
        assert len(senders) == 1
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A])
    assert len(readers) == 5
    assert all(reader.closed for reader in readers)
