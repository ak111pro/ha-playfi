"""Resolve and stage audio from Home Assistant's configured DLNA Media Servers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath
from tempfile import TemporaryFile
from threading import Event
from typing import BinaryIO

import aiohttp
from yarl import URL

from homeassistant.components import media_source
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant

from .localmedia_prepare import LOCAL_AUDIO_MIME_TYPES, MAX_PREPARE_BYTES

DLNA_DOMAIN = "dlna_dms"
_CONF_SOURCE_ID = "source_id"
_AUDIO_SUFFIX = {
    mime: suffix for suffix, mime_types in LOCAL_AUDIO_MIME_TYPES.items() for mime in mime_types
}
_MP4_VIDEO_MIME = "video/mp4"
_DIDL_MUSIC_CLASSES = {"object.item.audioItem", "object.item.audioItem.musicTrack"}


class DlnaMediaError(ValueError):
    """A configured DLNA server could not supply a supported track."""


@dataclass(frozen=True)
class DlnaTrack:
    """An HA Media Source selection that can be resolved again when queued."""

    media_id: str
    entity_id: str
    media_type: str


@dataclass(frozen=True)
class DlnaResource:
    url: str
    suffix: str
    title: str


def loaded_dlna_servers(hass: HomeAssistant) -> list[ConfigEntry]:
    return [
        entry
        for entry in hass.config_entries.async_entries(DLNA_DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


def _mime_type(value: str) -> str:
    return value.partition(";")[0].strip().lower()


def _audio_suffix(mime: str, *, is_music: bool) -> str | None:
    # Some DLNA servers advertise audio-only MP4 containers as video/mp4.
    # M4A preparation still probes the stream for a supported audio codec.
    if mime == _MP4_VIDEO_MIME and is_music:
        return ".m4a"
    return _AUDIO_SUFFIX.get(mime)


def supported_dlna_audio(media_type: str, *, is_music: bool = False) -> bool:
    mime = _mime_type(media_type)
    return _audio_suffix(mime, is_music=is_music) is not None


def _origin(url: str) -> tuple[str, str, int]:
    try:
        parsed = URL(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.raw_host
            or parsed.user is not None
            or parsed.password is not None
            or parsed.fragment
            or not parsed.port
            or any(c.isspace() or c == "\\" for c in parsed.raw_authority)
        ):
            raise ValueError
        return parsed.scheme, parsed.raw_host, parsed.port
    except (TypeError, ValueError):
        raise DlnaMediaError("DLNA requires an HTTP(S) resource on the configured server") from None


async def async_resolve_dlna(hass: HomeAssistant, track: DlnaTrack) -> DlnaResource:
    item = media_source.MediaSourceItem.from_uri(hass, track.media_id, track.entity_id)
    server, _, selection = (item.identifier or "").partition("/")
    if item.domain != DLNA_DOMAIN or not server or not selection:
        raise DlnaMediaError("Select an audio track on a configured DLNA server")

    def configured_origin() -> tuple[str, str, int]:
        for entry in loaded_dlna_servers(hass):
            if entry.data.get(_CONF_SOURCE_ID) == server:
                return _origin(entry.data.get(CONF_URL, ""))
        raise DlnaMediaError("The selected DLNA server is not configured or loaded")

    origin = configured_origin()
    try:
        async with asyncio.timeout(10):
            resolved = await media_source.async_resolve_media(hass, track.media_id, track.entity_id)
    except (TimeoutError, media_source.Unresolvable):
        raise DlnaMediaError("The DLNA server could not resolve the selected track") from None
    if configured_origin() != origin or _origin(resolved.url) != origin:
        raise DlnaMediaError("The DLNA resource must be on the configured server's HTTP(S) origin")
    mime = _mime_type(resolved.mime_type)
    requested_type = _mime_type(track.media_type)
    metadata = getattr(resolved, "didl_metadata", None)
    suffix = _audio_suffix(
        mime, is_music=getattr(metadata, "upnp_class", None) in _DIDL_MUSIC_CLASSES
    )
    if suffix is None or requested_type not in {"music", "audio", mime}:
        raise DlnaMediaError("The DLNA server did not offer a supported audio format")
    title = getattr(metadata, "title", None) or PurePosixPath(URL(resolved.url).path).stem
    return DlnaResource(resolved.url, suffix, title or "DLNA audio")


async def async_download_dlna(
    hass: HomeAssistant,
    resource: DlnaResource,
    cancelled: Event,
    *,
    byte_limit: int | None = None,
) -> BinaryIO:
    """Download one bounded track into an anonymous seekable file."""
    if cancelled.is_set():
        raise DlnaMediaError("Local-media preparation was cancelled")
    byte_limit = MAX_PREPARE_BYTES if byte_limit is None else min(byte_limit, MAX_PREPARE_BYTES)
    source = await hass.async_add_executor_job(
        partial(TemporaryFile, mode="w+b", dir=hass.config.config_dir)
    )
    try:
        timeout = aiohttp.ClientTimeout(total=45, sock_connect=5, sock_read=5)
        async with (
            aiohttp.ClientSession(
                timeout=timeout, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False
            ) as session,
            session.get(
                resource.url, allow_redirects=False, headers={"Accept-Encoding": "identity"}
            ) as response,
        ):
            if (
                response.status != 200
                or response.headers.get("Content-Encoding", "identity").lower() != "identity"
            ):
                raise DlnaMediaError("The DLNA server did not return a complete audio file")
            if response.content_length is not None and response.content_length >= byte_limit:
                raise DlnaMediaError("DLNA audio exceeds the preparation size limit")
            size = 0
            async for chunk in response.content.iter_chunked(256 * 1024):
                if cancelled.is_set():
                    raise DlnaMediaError("Local-media preparation was cancelled")
                size += len(chunk)
                if size >= byte_limit:
                    raise DlnaMediaError("DLNA audio exceeds the preparation size limit")
                await hass.async_add_executor_job(source.write, chunk)
            if not size or cancelled.is_set():
                raise DlnaMediaError("The DLNA download was empty or cancelled")
            await hass.async_add_executor_job(source.seek, 0)
            return source
    except BaseException as err:
        await hass.async_add_executor_job(source.close)
        if isinstance(err, (aiohttp.ClientError, TimeoutError)):
            raise DlnaMediaError("Unable to download audio from the DLNA server") from None
        raise
