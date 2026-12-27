"""Tests for resolving tracks from Home Assistant's DLNA media source."""

from __future__ import annotations

import asyncio
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi import dlna_media  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402

SERVER_URL = "http://library.example.test:8200"
SOURCE_ID = "example-library"
TRACK_ID = f"media-source://dlna_dms/{SOURCE_ID}/:42"
ENTITY_ID = "media_player.example_playfi"


@pytest.fixture
def dlna_source(monkeypatch):
    """Expose an example config entry and a controllable media source resolver."""
    entry = SimpleNamespace(
        domain=dlna_media.DLNA_DOMAIN,
        data={"source_id": SOURCE_ID, "url": f"{SERVER_URL}/description.xml"},
        state=ConfigEntryState.LOADED,
    )
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=Mock(return_value=[entry])))
    resolved = SimpleNamespace(url=f"{SERVER_URL}/music/example.mp3", mime_type="audio/mpeg")
    resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(dlna_media.media_source, "async_resolve_media", resolve)
    track = dlna_media.DlnaTrack(TRACK_ID, ENTITY_ID, "music")
    return SimpleNamespace(hass=hass, entry=entry, resolved=resolved, resolve=resolve, track=track)


async def test_resolve_dlna_uses_selected_configured_server(dlna_source):
    resource = await dlna_media.async_resolve_dlna(dlna_source.hass, dlna_source.track)

    assert resource.url == dlna_source.resolved.url
    assert resource.suffix == ".mp3"
    assert resource.title == "example"
    dlna_source.resolve.assert_awaited_once_with(
        dlna_source.hass,
        TRACK_ID,
        ENTITY_ID,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://other.example.test:8200/music/example.mp3",
        "http://library.example.test:8201/music/example.mp3",
        "https://library.example.test:8200/music/example.mp3",
        "http://user:example@library.example.test:8200/music/example.mp3",
        f"{SERVER_URL}/music/example.mp3#fragment",
        "/music/example.mp3",
    ],
)
async def test_resolve_dlna_rejects_invalid_resource_url(dlna_source, url):
    dlna_source.resolved.url = url

    with pytest.raises(dlna_media.DlnaMediaError):
        await dlna_media.async_resolve_dlna(dlna_source.hass, dlna_source.track)


@pytest.mark.parametrize("requested_type", ["music", "video/mp4"])
async def test_resolve_dlna_accepts_music_advertised_as_mp4_video(dlna_source, requested_type):
    dlna_source.resolved.mime_type = "Video/MP4; profile=example"
    dlna_source.resolved.didl_metadata = SimpleNamespace(
        upnp_class="object.item.audioItem.musicTrack", title="Example Song"
    )
    track = dlna_media.DlnaTrack(TRACK_ID, ENTITY_ID, requested_type)

    resource = await dlna_media.async_resolve_dlna(dlna_source.hass, track)

    assert resource == dlna_media.DlnaResource(dlna_source.resolved.url, ".m4a", "Example Song")


@pytest.mark.parametrize("upnp_class", [None, "object.item.videoItem.musicVideoClip"])
async def test_resolve_dlna_rejects_non_audio_resource(dlna_source, upnp_class):
    dlna_source.resolved.mime_type = "video/mp4"
    if upnp_class is not None:
        dlna_source.resolved.didl_metadata = SimpleNamespace(upnp_class=upnp_class)

    with pytest.raises(dlna_media.DlnaMediaError):
        await dlna_media.async_resolve_dlna(dlna_source.hass, dlna_source.track)


@pytest.mark.parametrize(
    ("mime", "is_music", "supported"),
    [
        ("Video/MP4; profile=example", True, True),
        ("video/mp4", False, False),
        ("video/webm", True, False),
        ("audio/mp4", False, True),
    ],
)
def test_browse_dlna_audio_mime(mime, is_music, supported):
    assert dlna_media.supported_dlna_audio(mime, is_music=is_music) is supported


async def test_resolve_dlna_uses_didl_title_and_normalizes_mime(dlna_source):
    dlna_source.resolved.didl_metadata = SimpleNamespace(title="Example Song")
    dlna_source.resolved.mime_type = "Audio/MPEG; charset=binary"

    resource = await dlna_media.async_resolve_dlna(dlna_source.hass, dlna_source.track)

    assert resource == dlna_media.DlnaResource(dlna_source.resolved.url, ".mp3", "Example Song")


async def test_resolve_dlna_rejects_origin_change_during_resolution(dlna_source):
    async def resolve_after_reconfiguration(*_args):
        dlna_source.entry.data["url"] = "http://replacement.example.test:8200/description.xml"
        return dlna_source.resolved

    dlna_source.resolve.side_effect = resolve_after_reconfiguration

    with pytest.raises(dlna_media.DlnaMediaError):
        await dlna_media.async_resolve_dlna(dlna_source.hass, dlna_source.track)
    dlna_source.resolve.assert_awaited_once()


@pytest.mark.parametrize("configured", [False, True], ids=["unknown-source", "unloaded-source"])
async def test_resolve_dlna_rejects_unavailable_source(dlna_source, configured):
    if configured:
        dlna_source.entry.state = ConfigEntryState.NOT_LOADED
    else:
        dlna_source.entry.data["source_id"] = "other-library"

    with pytest.raises(dlna_media.DlnaMediaError):
        await dlna_media.async_resolve_dlna(dlna_source.hass, dlna_source.track)
    dlna_source.resolve.assert_not_awaited()


@pytest.mark.parametrize(
    "status,limit,expected", [(200, 64, b"audio"), (302, 64, None), (200, 4, None)]
)
async def test_dlna_download_owns_a_bounded_anonymous_file(
    tmp_path, monkeypatch, status, limit, expected
):
    async def chunks(_size):
        yield b"audio"

    response = SimpleNamespace(
        status=status,
        headers={},
        content_length=None,
        content=SimpleNamespace(iter_chunked=chunks),
    )
    request = MagicMock()
    request.__aenter__.return_value = response
    client = Mock(get=Mock(return_value=request))
    session = MagicMock()
    session.__aenter__.return_value = client
    monkeypatch.setattr(dlna_media.aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(dlna_media, "MAX_PREPARE_BYTES", limit)
    hass = SimpleNamespace(
        config=SimpleNamespace(config_dir=str(tmp_path)), async_add_executor_job=asyncio.to_thread
    )
    track = dlna_media.DlnaResource(f"{SERVER_URL}/music/42", ".flac", "Example")
    if expected is not None:
        with await dlna_media.async_download_dlna(hass, track, Event()) as source:
            assert source.read() == expected
    else:
        with pytest.raises(dlna_media.DlnaMediaError):
            await dlna_media.async_download_dlna(hass, track, Event())
    assert client.get.call_args.kwargs["allow_redirects"] is False
    assert list(tmp_path.iterdir()) == []


async def test_dlna_browser_and_resolver_normalize_the_same_mime_type(dlna_source):
    mime = " Audio/MPEG ; profile=example"
    assert dlna_media.supported_dlna_audio(mime)
    dlna_source.resolved.mime_type = mime
    track = dlna_media.DlnaTrack(TRACK_ID, ENTITY_ID, " AUDIO/mpeg; charset=UTF-8")
    resource = await dlna_media.async_resolve_dlna(dlna_source.hass, track)
    assert resource.suffix == ".mp3"
