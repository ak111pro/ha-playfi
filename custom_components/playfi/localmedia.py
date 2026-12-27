"""Local media sender: Home Assistant as the Play-Fi phone/PC sender.

Reimplements the sender side of the local-file playback path observed on real
speakers (captured from the official phone app):
- TCP 10109: TLS + cleartext XML control frames (pairing, track bring-up, acks),
- TCP 10110: the FLAC stream, plain bytes, 128-byte stream header + data.

Verified wire facts (from packet captures, see project docs):
- Control frames: <?xml ...?><api><phoruslink><event><type>...</type>
  <payload>...</payload></event></phoruslink></api>  (TX has no trailing
  newline; RX frames are newline-terminated).
- Bring-up order after pairing: switch-audio-input -> track-changed ->
  (rx track-metadata-request) -> track-metadata -> (rx track-data-request
  tid 0) -> update-metadata-request -> transport 3 -> ack tid0 -> transport 1
  (amount 65664 = 128-byte stream header + first 65536-byte chunk).
- Stream pump: every speaker-to-phone-track-data-request(tid N) is answered
  by sending the next 65536-byte chunk on 10110 and a
  phone-to-speaker-track-data-ack with the SAME tid and amount = bytes sent.
- 10110 header (128 bytes): the 24-byte marker at offset 0, LE u32 stream
  counter @24, LE u32 duration_ms @28, LE u32 seek offset in ms @32,
  68 zero bytes, the same bare marker at 104; then the plain FLAC file at
  offset 128 ("fLaC").
- Speakers that hard-reject unauthenticated pairing answer with
  <pairingresult>certificate_required</pairingresult>; others accept a
  session with no client certificate.

This module has no Home Assistant imports so it can be unit tested offline.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto
from functools import partial
from itertools import accumulate, chain
import logging
import math
from pathlib import Path
import struct
from typing import BinaryIO
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

from .credentials import playback_ssl_context
from .flacgapless import FlacGaplessRun
from .flacseek import FlacSeekIndex

_LOGGER = logging.getLogger(__name__)

CONTROL_PORT = 10109
STREAM_PORT = 10110
CHUNK = 65536
HEADER_LEN = 128
MARKER = b"PLAYFI-STREAM-MARKER-ABC"  # 24 bytes
FIRST_ACK = HEADER_LEN + CHUNK  # 65664, observed on real speakers
KEEP_ALIVE_SECONDS = 1.0  # official sender pulses ~1s during playback; the speaker
# measures link quality (networkperformance in report-error-resync) from these.
PROTOCOL_VERSION = "1.1"
IO_TIMEOUT = 10.0
REQUEST_TIMEOUT = 30.0
MAX_FRAME_BYTES = 256 * 1024
MAX_PENDING_REQUESTS = 128

XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>'
API_CLOSE = "</api>"


def _frame(event_type: str, payload: str) -> bytes:
    """Serialize one control frame exactly as the phone app sends it (no trailing newline)."""
    return (
        f"{XML_HEAD}<api><phoruslink><event><type>{event_type}</type>"
        f"<payload>{payload}</payload></event></phoruslink></api>"
    ).encode("utf-8")


def _fields(pairs: list[tuple[str, str]]) -> str:
    return "".join(f"<{k}>{escape(v)}</{k}>" for k, v in pairs)


def build_pairing_request(make: str, model: str, name: str, volume: int) -> bytes:
    payload = _fields(
        [
            ("protocolversion", PROTOCOL_VERSION),
            ("devicemake", make),
            ("devicemodel", model),
            ("devicename", name),
            ("volume", str(volume)),
            ("volumeinternal", str(volume)),
            ("stream", "1"),
            ("source", ""),
        ]
    )
    return _frame("phone-to-speaker-pairing-request", payload)


def build_switch_audio_input(source: str) -> bytes:
    return _frame(
        "phone-to-speaker-switch-audio-input",
        _fields([("protocolversion", PROTOCOL_VERSION), ("audiosource", source)]),
    )


def build_track_changed() -> bytes:
    return _frame(
        "phone-to-speaker-track-changed", f"<protocolversion>{PROTOCOL_VERSION}</protocolversion>"
    )


def build_link_device(deviceid: str, volume: int) -> bytes:
    """Link a follower through the leader's existing control session."""
    if not deviceid or not 0 <= volume <= 100:
        raise ValueError("invalid linked member or volume")
    return _frame(
        "phone-to-speaker-link-device",
        _fields(
            [
                ("protocolversion", PROTOCOL_VERSION),
                ("deviceid", deviceid),
                ("volume", str(volume)),
                ("volumeinternal", f"{volume}.0"),
            ]
        ),
    )


def build_unlink_device(deviceid: str) -> bytes:
    """Unlink a follower through the leader's existing control session."""
    return _frame(
        "phone-to-speaker-unlink-device",
        _fields([("protocolversion", PROTOCOL_VERSION), ("deviceid", deviceid)]),
    )


def build_track_metadata(source: str, samplerate: int, bitdepth: int) -> bytes:
    payload = _fields(
        [
            ("protocolversion", PROTOCOL_VERSION),
            ("mediatype", "flac"),
            ("source", source),
            ("samplerate", str(samplerate)),
            ("bitdepth", str(bitdepth)),
        ]
    )
    return _frame("phone-to-speaker-track-metadata", payload)


def build_update_metadata(
    artist: str,
    album: str,
    trackname: str,
    imageurl: str = "",
    iconurl: str = "",
    *,
    duration_ms: int = 0,
) -> bytes:
    payload = _fields(
        [
            ("protocolversion", PROTOCOL_VERSION),
            ("artist", artist),
            ("album", album),
            ("trackname", trackname),
            ("station", ""),
            ("imageurl", imageurl),
            ("msource", "Local_Media"),
            ("iconurl", iconurl),
            ("stationid", ""),
            ("username", ""),
            ("contenttype", ""),
            ("duration", str(duration_ms)),
            ("extra", ""),
            ("sqt", "0"),
        ]
    )
    return _frame("phone-to-speaker-update-metadata-request", payload)


def build_transport(transport: int) -> bytes:
    return _frame(
        "phone-to-speaker-report-transport-control",
        _fields([("protocolversion", PROTOCOL_VERSION), ("transport", str(transport))]),
    )


def build_data_ack(transactionid: int, amount: int) -> bytes:
    # observed field order: amount before transactionid
    payload = _fields(
        [
            ("protocolversion", PROTOCOL_VERSION),
            ("amount", str(amount)),
            ("transactionid", str(transactionid)),
        ]
    )
    return _frame("phone-to-speaker-track-data-ack", payload)


def build_keep_alive() -> bytes:
    return _frame(
        "phone-to-speaker-keep-alive-pulse",
        f"<protocolversion>{PROTOCOL_VERSION}</protocolversion>",
    )


def build_pause() -> bytes:
    return _frame(
        "phone-to-speaker-control-track-pause",
        f"<protocolversion>{PROTOCOL_VERSION}</protocolversion>",
    )


def build_resume() -> bytes:
    return _frame(
        "phone-to-speaker-track-resume",
        f"<protocolversion>{PROTOCOL_VERSION}</protocolversion>",
    )


def valid_seek_position(position: object) -> bool:
    """Allow finite, non-negative seconds without coercing large ints to float."""
    return (
        isinstance(position, (int, float))
        and not isinstance(position, bool)
        and (not isinstance(position, float) or math.isfinite(position))
        and position >= 0
    )


def build_seek(millisecondselapsed: int) -> bytes:
    if (
        isinstance(millisecondselapsed, bool)
        or not isinstance(millisecondselapsed, int)
        or not 0 <= millisecondselapsed <= 0xFFFFFFFF
    ):
        raise ValueError("invalid seek offset")
    payload = _fields(
        [("protocolversion", PROTOCOL_VERSION), ("millisecondselapsed", str(millisecondselapsed))]
    )
    return _frame("phone-to-speaker-track-seek", payload)


def build_volume(deviceid: str, volume: int) -> bytes:
    payload = _fields(
        [
            ("protocolversion", PROTOCOL_VERSION),
            ("deviceid", deviceid),
            ("volume", str(volume)),
            ("volumeinternal", str(volume)),
        ]
    )
    return _frame("phone-to-speaker-volume-change-request", payload)


def build_unpairing() -> bytes:
    return _frame(
        "phone-to-speaker-unpairing-request",
        f"<protocolversion>{PROTOCOL_VERSION}</protocolversion>",
    )


def build_stream_header(stream_counter: int, duration_ms: int, offset_ms: int = 0) -> bytes:
    """128-byte marker with counter, full duration and optional elapsed milliseconds.

    Initial streams contain a FLAC file after this header; seek rewrites contain
    aligned raw frames, with the elapsed offset at +32 and the same counter.
    """
    if (
        isinstance(offset_ms, bool)
        or not isinstance(offset_ms, int)
        or not 0 <= offset_ms <= duration_ms
    ):
        raise ValueError("invalid stream offset")
    header = (
        MARKER + struct.pack("<III", stream_counter, duration_ms, offset_ms) + bytes(68) + MARKER
    )
    assert len(header) == HEADER_LEN
    return header


@dataclass(frozen=True)
class FlacInfo:
    samplerate: int
    channels: int
    bitdepth: int
    blocksize: int  # STREAMINFO max blocksize (hi-res official streams: 512)
    duration_ms: int
    average_bitrate: int | None = None  # whole-file average, including FLAC metadata, in bit/s
    min_blocksize: int = 512
    total_samples: int | None = None
    pcm_md5: bytes = b""

    @property
    def hires(self) -> bool:
        """Above CD quality (44.1 kHz / 16 bit), matching the Play-Fi hi-res badge."""
        return self.samplerate > 48000 or self.bitdepth > 16


def read_flac(path: str | Path | BinaryIO) -> FlacInfo:
    """Read only STREAMINFO; never buffer a whole track in memory.

    Known duration is required so the control session stays alive while the
    speaker drains its audio buffer. Run this file I/O in an executor.
    """
    if isinstance(path, (str, Path)):
        with Path(path).open("rb") as source:
            return read_flac(source)
    path.seek(0)
    data = path.read(42)
    path.seek(0)
    if not data.startswith(b"fLaC"):
        raise ValueError("not a FLAC file")
    if len(data) != 42 or data[4] & 0x7F or int.from_bytes(data[5:8], "big") != 34:
        raise ValueError("missing or invalid STREAMINFO")
    b = data[8:42]
    v = int.from_bytes(b[10:18], "big")
    samplerate = v >> 44
    channels = ((v >> 41) & 0x7) + 1
    bitdepth = ((v >> 36) & 0x1F) + 1
    total_samples = v & ((1 << 36) - 1)
    minblock, blocksize = struct.unpack(">HH", b[:4])
    if not 0 < samplerate <= 655350 or not 4 <= bitdepth <= 32 or not 16 <= minblock <= blocksize:
        raise ValueError("invalid FLAC audio parameters")
    if not total_samples:
        raise ValueError("FLAC must declare its total sample count")
    duration_ms = total_samples * 1000 // samplerate
    if not 0 < duration_ms <= 0xFFFFFFFF:
        raise ValueError("FLAC duration is out of range")
    # The whole-file rate includes STREAMINFO, tags, cover art, and audio frames.
    # Use the exact sample count rather than the rounded duration_ms value. Only
    # seek for the length; never read or buffer the encoded audio.
    path.seek(0, 2)
    file_size = path.tell()
    path.seek(0)
    average_bitrate = file_size * 8 * samplerate // total_samples
    return FlacInfo(
        samplerate,
        channels,
        bitdepth,
        blocksize,
        duration_ms,
        average_bitrate,
        minblock,
        total_samples,
        b[18:34],
    )


class PairingError(Exception):
    """Pairing was rejected (e.g. certificate_required)."""


class PlayResult(Enum):
    """How a local-media track finished without raising an error."""

    TAIL_ELAPSED = auto()
    CLOSED = auto()


class _SeekFrames:
    """Bounded encoded-frame reader; numbering continues across source seeks."""

    def __init__(self, index: FlacSeekIndex, frame: int, number: int) -> None:
        self.index = index
        self.frame = frame
        self.next_number = number
        self.pending = b""
        self._fill()

    def _fill(self) -> None:
        info = self.index.frame_info(self.frame)
        self.pending = self.index.read_frame(self.frame, self.next_number)
        self.next_number += 1 if info.blocking_strategy == "fixed" else info.block_size
        self.frame += 1

    def read(self, size: int) -> bytes:
        output = bytearray()
        while len(output) < size:
            if not self.pending:
                if self.frame >= self.index.frame_count:
                    break
                self._fill()
            take = min(size - len(output), len(self.pending))
            output.extend(self.pending[:take])
            self.pending = self.pending[take:]
        return bytes(output)


def _gapless_chunks(frames: Iterator[bytes]) -> Iterator[bytes]:
    """Split continuous FLAC bytes into bounded Play-Fi data responses."""
    pending = bytearray()
    for frame in frames:
        pending.extend(frame)
        while len(pending) >= CHUNK:
            yield bytes(pending[:CHUNK])
            del pending[:CHUNK]
    if pending:
        yield bytes(pending)


@dataclass(frozen=True)
class GaplessTrack:
    """Display information for one leg of a prepared gapless stream."""

    title: str
    artist: str = ""
    album: str = ""


@dataclass(frozen=True)
class ResyncStatus:
    """Resync reports received over one paired control session."""

    count: int = 0
    last_reported_at: datetime | None = None


class LocalMediaSender:
    """One paired sender session against one speaker."""

    def __init__(
        self,
        host: str,
        *,
        device_name: str = "HomeAssistant",
        device_make: str = "HomeAssistant",
        device_model: str = "homeassistant",
        audio_source: str = "andromeda",
        volume: int = 25,
        client_cert: tuple[str, str] | None = None,  # user-supplied certificate/key file paths
        linked_devices: tuple[tuple[str, int], ...] = (),
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        self.host = host
        self.device_name = device_name
        self.device_make = device_make
        self.device_model = device_model
        self.audio_source = audio_source
        self.volume = volume
        self.client_cert = client_cert
        self.linked_devices = linked_devices
        self._on_progress = on_progress
        self.resync_status = ResyncStatus()
        self._link_waiters: dict[tuple[bool, str], asyncio.Future[str]] = {}
        self._membership_lock = asyncio.Lock()
        self.paired = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._stream_writer: asyncio.StreamWriter | None = None
        self._rx_task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._buf = bytearray()
        self._pending_requests: asyncio.Queue[int] = asyncio.Queue(MAX_PENDING_REQUESTS)
        self._metadata_requested: asyncio.Event = asyncio.Event()
        self._first_data_request: asyncio.Event = asyncio.Event()
        self._awaiting_metadata = False
        self._accept_data_requests = False
        self._session_ready = False
        self._stream_counter = 0
        self._closed = asyncio.Event()
        self._error: Exception | None = None
        self._send_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._transport_lock = asyncio.Lock()
        self._seek_lock = asyncio.Lock()
        self._file_lock = asyncio.Lock()
        self._transport_waiter: tuple[str, asyncio.Future[str]] | None = None
        self._seek_waiter: asyncio.Future[None] | None = None
        self._source: BinaryIO | None = None
        self._seek_index: FlacSeekIndex | None = None
        self._seek_reader: _SeekFrames | None = None
        self._deferred_seek: float | None = None
        self.seeking = False
        self._generation = 0
        self._pending_header = b""
        self._initial_header = False
        self._duration_ms = 0
        self._position_offset = 0.0
        self._track_ready = asyncio.Event()
        self._track_active = False
        self._playback_changed = asyncio.Event()
        self._playback_started: float | None = None
        self._paused_at: float | None = None
        self._paused_seconds = 0.0
        self._av_latency = 3.7
        self._gapless_first_id: int | None = None
        self._gapless_nearly_finished: int | None = None
        self._gapless_detected: int | None = None
        self._gapless_successor: tuple[int, Callable[[], None] | None] | None = None
        self._gapless_position_base = 0.0
        self._gapless_first_position = 0.0
        self.gapless_active = False

    # -- low level -----------------------------------------------------

    @property
    def healthy(self) -> bool:
        """Whether this paired control session can serve another track."""
        return self.paired and self._error is None and not self._closed.is_set()

    @property
    def paused(self) -> bool:
        """Whether this sender has paused its current track."""
        return self._paused_at is not None

    @property
    def playback_position(self) -> float | None:
        """Estimated active seconds since stream start, not speaker measurements.

        Do not expose the lifetime clock until initial audio is accepted. The
        readiness event alone is insufficient: failure/close also set it to wake
        blocked controls. The owner clamps this estimate to its track duration.
        """
        if (
            not self.healthy
            or not self._track_active
            or not self._track_ready.is_set()
            or self._playback_started is None
        ):
            return None
        return self._gapless_first_position + max(
            0.0, self._playback_elapsed() - self._gapless_position_base
        )

    def _report_progress(self) -> None:
        """Notify the owner on timing changes and resync reports, never per data request."""
        if self._on_progress is not None:
            self._on_progress()

    def _notify_playback(self) -> None:
        # Swap the event so a waiter can capture it before inspecting state,
        # without losing a transition between the inspection and its await.
        self._playback_changed.set()
        self._playback_changed = asyncio.Event()

    def _playback_elapsed(self) -> float:
        if self._playback_started is None:
            return self._position_offset
        now = self._paused_at if self.paused else asyncio.get_running_loop().time()
        return self._position_offset + now - self._playback_started - self._paused_seconds

    async def _send(self, frame: bytes, *, can_notify: Callable[[], bool] | None = None) -> None:
        async with self._send_lock:
            if self._writer is None:
                raise ConnectionError("control connection is closed")
            if can_notify is not None and not can_notify():
                return
            self._writer.write(frame)
            await asyncio.wait_for(self._writer.drain(), IO_TIMEOUT)

    async def _read_frame(self) -> dict | None:
        """Read bounded XML frames, allowing fragmented and coalesced TCP reads."""
        assert self._reader is not None
        while True:
            start = self._buf.find(b"<api>")
            end = self._buf.find(b"</api>", max(start, 0))
            if start >= 0 and end >= 0:
                end += len(API_CLOSE)
                if end > MAX_FRAME_BYTES:
                    raise ValueError("control frame is too large")
                chunk = bytes(self._buf[start:end])
                del self._buf[:end]
                return _parse_frame(chunk)
            if len(self._buf) > MAX_FRAME_BYTES:
                raise ValueError("control frame is too large")
            data = await asyncio.wait_for(self._reader.read(4096), REQUEST_TIMEOUT)
            if not data:
                return None
            self._buf += data

    def _fail(self, error: Exception) -> None:
        self._error = error
        self._closed.set()
        self._track_ready.set()
        self._notify_playback()
        self._metadata_requested.set()
        self._first_data_request.set()
        if self._pending_requests.full():
            self._pending_requests.get_nowait()
        self._pending_requests.put_nowait(-1)
        for waiter in self._link_waiters.values():
            if not waiter.done():
                waiter.set_exception(ConnectionError("local-media control session failed"))
        if self._transport_waiter is not None:
            waiter = self._transport_waiter[1]
            if not waiter.done():
                waiter.set_exception(ConnectionError("local-media control session failed"))
        if self._seek_waiter is not None and not self._seek_waiter.done():
            self._seek_waiter.set_exception(ConnectionError("local-media control session failed"))
        self._report_progress()

    def _check_connection(self) -> None:
        if self._error is not None:
            raise ConnectionError("local-media control session failed") from self._error

    async def _rx_loop(self) -> None:
        try:
            while True:
                frame = await self._read_frame()
                if frame is None:
                    raise ConnectionError("control connection closed")
                etype = frame["type"]
                payload = frame["payload"]
                if etype == "speaker-to-phone-track-data-request":
                    tid = int(payload["transactionid"])
                    if not 0 <= tid <= 0xFFFFFFFF:
                        raise ValueError("invalid transaction id")
                    if self._accept_data_requests:
                        self._pending_requests.put_nowait(tid)
                        self._first_data_request.set()
                        self._notify_playback()
                elif etype == "speaker-to-phone-track-metadata-request":
                    if self._awaiting_metadata:
                        self._metadata_requested.set()
                elif etype == "speaker-to-phone-track-nearly-finished":
                    if (track_id := self._gapless_event_id(payload.get("trackid", ""))) is not None:
                        self._gapless_nearly_finished = track_id
                elif etype == "speaker-to-phone-new-track-detected":
                    if (track_id := self._gapless_event_id(payload.get("trackid", ""))) is not None:
                        self._gapless_detected = track_id
                        if (
                            self._gapless_successor is not None
                            and self._gapless_successor[0] == track_id
                        ):
                            _, on_successor = self._gapless_successor
                            self._gapless_successor = None
                            self._gapless_position_base = self._playback_elapsed()
                            self._gapless_first_position = 0.0
                            if on_successor is not None:
                                on_successor()
                            self._report_progress()
                elif etype == "speaker-to-phone-report-error-resync":
                    self.resync_status = ResyncStatus(
                        self.resync_status.count + 1, datetime.now(UTC)
                    )
                    self._report_progress()
                elif etype in (
                    "speaker-to-phone-link-device-response",
                    "speaker-to-phone-unlink-device-response",
                ):
                    link = etype == "speaker-to-phone-link-device-response"
                    waiter = self._link_waiters.get((link, payload.get("deviceid", "")))
                    if waiter is not None and not waiter.done():
                        waiter.set_result(payload.get("errorcode", ""))
                elif self._transport_waiter is not None and etype == self._transport_waiter[0]:
                    waiter = self._transport_waiter[1]
                    if not waiter.done():
                        waiter.set_result(payload.get("errorcode", ""))
        except (OSError, TimeoutError, ValueError, KeyError, asyncio.QueueFull) as err:
            self._fail(err)

    async def connect(self) -> None:
        try:
            ctx = await asyncio.to_thread(playback_ssl_context, self.client_cert)
            async with asyncio.timeout(IO_TIMEOUT):
                self._reader, self._writer = await asyncio.open_connection(
                    self.host, CONTROL_PORT, ssl=ctx
                )
                await self._send(
                    build_pairing_request(
                        self.device_make, self.device_model, self.device_name, self.volume
                    )
                )
                frame = await self._read_frame()
                if frame is None or frame["type"] != "speaker-to-phone-pairing-response":
                    raise PairingError("speaker did not return a pairing response")
                if frame["payload"].get("pairingresult") != "granted":
                    raise PairingError(
                        "speaker refused pairing; a client certificate may be required"
                    )
                latency = int(frame["payload"].get("avlatency", 3700))
                self._av_latency = max(0, min(latency, 30000)) / 1000
                self.paired = True
                self._rx_task = asyncio.create_task(self._rx_loop())
                self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        except BaseException:
            await self.unpair()
            raise

    async def _keepalive_loop(self) -> None:
        try:
            while self.paired:
                await asyncio.sleep(KEEP_ALIVE_SECONDS)
                await self._send(build_keep_alive())
        except (OSError, TimeoutError) as err:
            self._fail(err)

    async def _wait_event(self, event: asyncio.Event) -> None:
        await asyncio.wait_for(event.wait(), REQUEST_TIMEOUT)
        self._check_connection()

    async def _next_request(self, *, playback_deadline: float | None = None) -> int:
        # A paused speaker need not request more bytes. Count only unpaused
        # time towards the request timeout, while keeping RX and keep-alives on.
        remaining = REQUEST_TIMEOUT
        generation = self._generation
        while True:
            changed = self._playback_changed
            self._check_connection()
            if self._closed.is_set():
                raise ConnectionError("local-media control connection is closed")
            paused = self.paused
            if generation != self._generation:
                generation = self._generation
                remaining = REQUEST_TIMEOUT
            wait = remaining
            if not paused:
                if not self._pending_requests.empty():
                    return self._pending_requests.get_nowait()
                if playback_deadline is not None:
                    # The whole leg is already sent. A receiver can have more
                    # than REQUEST_TIMEOUT of audio buffered before its next request.
                    wait = playback_deadline - self._playback_elapsed()
                if wait <= 0:
                    raise TimeoutError("speaker did not request track data")
            before = asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(changed.wait(), None if paused else wait)
            except TimeoutError:
                if not self.paused:
                    remaining = 0
            finally:
                if not paused:
                    remaining -= asyncio.get_running_loop().time() - before

    async def _wait_until_playing(self) -> None:
        while self.paused:
            changed = self._playback_changed
            self._check_connection()
            if self._closed.is_set():
                raise ConnectionError("local-media control connection is closed")
            await changed.wait()

    async def _wait_playback_tail(
        self, duration: float, generation: int | None = None
    ) -> PlayResult | None:
        """Wait for the tail, returning None if a seek supersedes it."""
        while True:
            changed = self._playback_changed
            self._check_connection()
            if self._closed.is_set():
                return PlayResult.CLOSED
            if generation is not None and generation != self._generation:
                return None
            remaining = duration - self._playback_elapsed()
            if remaining <= 0 and not self.paused:
                # Commit EOF under the same lock as transport transitions. A
                # pause arriving at the deadline either extends this track or
                # sees it completed; it cannot acknowledge a track being closed.
                async with self._transport_lock:
                    self._check_connection()
                    if self._closed.is_set():
                        return PlayResult.CLOSED
                    if generation is not None and generation != self._generation:
                        return None
                    if not self.paused and duration <= self._playback_elapsed():
                        self._track_active = False
                        return PlayResult.TAIL_ELAPSED
            try:
                await asyncio.wait_for(changed.wait(), None if self.paused else remaining)
            except TimeoutError:
                # A pause may have arrived while wait_for cancelled its waiter.
                # Reinspect state before committing the natural ending.
                continue

    async def _finish_file_job(self, task: asyncio.Task):
        """Repeated caller cancellation must never release a still-running file worker."""
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                # The worker finished with an error. Retrieve it below, also
                # when cancellation takes precedence for the caller.
                break
        if cancelled:
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError
        return task.result()

    async def _file_job(self, function, *args):
        """Finish every executor operation before allowing file cleanup/cutover."""
        async with self._file_lock:
            task = asyncio.create_task(asyncio.to_thread(function, *args))
            return await self._finish_file_job(task)

    async def _read_audio(self, source: BinaryIO) -> bytes:
        async with self._file_lock:
            seek_reader = self._seek_reader
            reader = source if seek_reader is None else seek_reader
            size = CHUNK
            if seek_reader is not None and self._pending_header and not self._initial_header:
                size -= len(self._pending_header)
            task = asyncio.create_task(asyncio.to_thread(reader.read, size))
            return await self._finish_file_job(task)

    async def _link_devices(self, devices: tuple[tuple[str, int], ...]) -> None:
        responses = await self._change_links(
            {(True, deviceid): build_link_device(deviceid, volume) for deviceid, volume in devices}
        )
        if None in responses.values():
            raise TimeoutError("speaker did not acknowledge local playback member link")
        if any(result != "granted" for result in responses.values()):
            raise PairingError("speaker refused local playback member link")

    async def _change_links(
        self, frames: dict[tuple[bool, str], bytes]
    ) -> dict[tuple[bool, str], str | None]:
        if not frames:
            return {}
        loop = asyncio.get_running_loop()
        waiters = {operation: loop.create_future() for operation in frames}
        self._link_waiters.update(waiters)
        try:
            for frame in frames.values():
                self._check_connection()
                await self._send(frame)
            # Keep the replies already received if another member never answers.
            await asyncio.wait(waiters.values(), timeout=REQUEST_TIMEOUT)
            self._check_connection()
            if not self.healthy:
                raise ConnectionError("local-media session closed")
            return {
                operation: waiter.result() if waiter.done() else None
                for operation, waiter in waiters.items()
            }
        finally:
            for operation, waiter in waiters.items():
                self._link_waiters.pop(operation, None)
                if not waiter.done():
                    waiter.cancel()
                elif not waiter.cancelled():
                    waiter.exception()

    async def change_linked_devices(self, new_devices: tuple[tuple[str, int], ...]) -> None:
        """Change followers in place, or restore the prior membership after a refusal."""
        async with self._membership_lock:
            if not self.healthy or not self._session_ready:
                raise ConnectionError("local-media session is not ready")
            current = dict(self.linked_devices)
            proposed = dict(new_devices)
            if len(proposed) != len(new_devices) or any(
                not deviceid or not 0 <= volume <= 100 for deviceid, volume in new_devices
            ):
                raise ValueError("invalid local playback membership")
            frames = {
                (True, deviceid): build_link_device(deviceid, volume)
                for deviceid, volume in proposed.items()
                if deviceid not in current
            }
            frames.update(
                ((False, deviceid), build_unlink_device(deviceid))
                for deviceid in current
                if deviceid not in proposed
            )
            try:
                responses = await self._change_links(frames)
                if all(result == "granted" for result in responses.values()):
                    self.linked_devices = new_devices
                    return
                rollback = {
                    (not link, deviceid): (
                        build_unlink_device(deviceid)
                        if link
                        else build_link_device(deviceid, current[deviceid])
                    )
                    for (link, deviceid), result in responses.items()
                    if result == "granted"
                }
                restored = await self._change_links(rollback)
                # An absent or incomplete reply cannot establish whether the speaker
                # applied the command. Even a successful rollback of known grants
                # cannot make that session safe to reuse.
                if any(result is None for result in responses.values()):
                    raise TimeoutError("speaker did not acknowledge local playback membership")
                if "" in responses.values() or any(
                    result != "granted" for result in restored.values()
                ):
                    raise ConnectionError("local playback membership is uncertain")
            except asyncio.CancelledError:
                self._fail(ConnectionError("local playback membership change cancelled"))
                raise
            except (OSError, TimeoutError) as err:
                self._fail(err)
                raise
            raise PairingError("speaker refused local playback membership change")

    async def play_flac(
        self,
        source: BinaryIO,
        *,
        info: FlacInfo,
        artist: str = "",
        album: str = "",
        trackname: str = "",
        duration_ms: int = 0,
    ) -> PlayResult:
        """Stream a prevalidated, open file; caller owns the file and session.

        One bounded chunk per data request, with no empty acknowledgements.
        Keep control alive through the playback tail, not just file upload.
        """
        if not self.paired:
            raise RuntimeError("not paired")
        self._check_connection()
        self._track_ready.clear()
        self._track_active = True
        self._playback_started = None
        self._paused_at = None
        self._paused_seconds = 0.0
        self._source = source
        self._seek_index = None
        self._seek_reader = None
        self._deferred_seek = None
        self._position_offset = 0.0
        self._generation += 1
        self._pending_header = b""
        # Calls are sequential: the owner cancels and awaits the previous track
        # before starting its replacement. Keep the paired session between them.
        try:
            self._report_progress()
            await self.stop_track()
            return await self._play_flac(source, info, artist, album, trackname, duration_ms)
        finally:
            self._track_active = False
            self._track_ready.clear()
            self._paused_at = None
            # Network failure can finish the playback task while a separate seek
            # is still indexing in an executor. The owner may close this source
            # only after every positional read has finished.
            async with self._file_lock:
                self._source = None
                self._seek_index = None
                self._seek_reader = None
                self._deferred_seek = None
            if self._seek_waiter is not None and not self._seek_waiter.done():
                self._seek_waiter.set_exception(ConnectionError("local-media track ended"))
            self._notify_playback()
            self._report_progress()
            await self.stop_track()

    async def _open_audio_stream(
        self,
        samplerate: int,
        bitdepth: int,
        artist: str,
        album: str,
        trackname: str,
    ) -> None:
        if not self._session_ready:
            await self._send(build_switch_audio_input(self.audio_source))
            await self._link_devices(self.linked_devices)
            self._session_ready = True
        self._awaiting_metadata = True
        await self._send(build_track_changed())
        await self._wait_event(self._metadata_requested)
        self._awaiting_metadata = False
        # Earlier requests belong to the old track. Enable before sending the
        # new format so an immediate response cannot be lost during drain().
        self._accept_data_requests = True
        await self._send(build_track_metadata(self.audio_source, samplerate, bitdepth))
        await self._wait_event(self._first_data_request)
        await self._send(build_update_metadata(artist, album, trackname))
        _, self._stream_writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, STREAM_PORT), IO_TIMEOUT
        )
        await self._send(build_transport(3))

    async def _send_audio(self, tid: int, data: bytes) -> None:
        assert self._stream_writer is not None
        if data:
            self._stream_writer.write(data)
            await asyncio.wait_for(self._stream_writer.drain(), IO_TIMEOUT)
        await self._send(build_data_ack(tid, len(data)))

    async def _play_flac(
        self,
        source: BinaryIO,
        info: FlacInfo,
        artist: str,
        album: str,
        trackname: str,
        duration_ms: int,
    ) -> PlayResult:
        duration = duration_ms or info.duration_ms
        self._duration_ms = duration
        self._stream_counter += 1
        self._pending_header = build_stream_header(self._stream_counter, duration)
        self._initial_header = True
        await self._open_audio_stream(info.samplerate, info.bitdepth, artist, album, trackname)
        generation = self._generation
        chunk = await self._read_audio(source)
        if not chunk:
            raise ValueError("local-media source contains no encoded data")
        while True:
            if generation != self._generation:
                generation = self._generation
                chunk = await self._read_audio(source)
            if not chunk:
                # The app keeps this connection through buffered playback and
                # reuses it for seeks, including after the complete file upload.
                result = await self._wait_playback_tail(
                    duration / 1000 + self._av_latency, generation
                )
                if result is not None:
                    return result
                continue
            tid = await self._next_request()
            while True:
                await self._wait_until_playing()
                async with self._transport_lock:
                    if self.paused:
                        continue
                    self._check_connection()
                    if generation != self._generation:
                        generation = self._generation
                        chunk = await self._read_audio(source)
                        if not chunk:
                            raise ValueError("seek did not produce an encoded frame")
                    header = self._pending_header
                    await self._send_audio(tid, header + chunk)
                    if header:
                        if self._initial_header:
                            await self._send(build_transport(1))
                        self._playback_started = asyncio.get_running_loop().time()
                        self._pending_header = b""
                        self._initial_header = False
                        self._track_ready.set()
                        self._report_progress()
                        if self._seek_waiter is not None and not self._seek_waiter.done():
                            self._seek_waiter.set_result(None)
                    break
            generation = self._generation
            chunk = await self._read_audio(source)

    async def play_gapless_run(
        self,
        stream: FlacGaplessRun,
        tracks: tuple[GaplessTrack, ...],
        *,
        first_position: float = 0.0,
        commit: Callable[[int], bool] | None = None,
        on_track: Callable[[int], None] | None = None,
    ) -> PlayResult:
        """Send a prepared run over one connection.

        The caller owns the source files. Commit approves each successor before
        writing its header. Notify the owner on the matching receiver event.
        For a prepared seek suffix, first_position affects only reported progress;
        fresh headers and playback deadlines describe the suffix from zero.
        """
        if not self.healthy or self._track_active:
            raise RuntimeError("gapless playback needs an idle paired session")
        if len(tracks) != len(stream.sample_counts) or not tracks:
            raise ValueError("gapless track metadata must match the prepared run")
        # Increment by three between the two markers, as observed in the app.
        # The all-ones counter remains reserved for the end marker.
        first_id = self._stream_counter + 1
        final_id = first_id + 3 * (len(tracks) - 1)
        if final_id >= 0xFFFFFFFF:
            raise ValueError("gapless stream counter exhausted")
        self._stream_counter = final_id
        durations = tuple(samples * 1000 // stream.sample_rate for samples in stream.sample_counts)
        end_times = tuple(
            samples * 1000 // stream.sample_rate for samples in accumulate(stream.sample_counts)
        )
        chunks = _gapless_chunks(chain((stream.metadata(),), stream.iter_frames(0)))
        first = tracks[0]
        self._track_active = True
        self.gapless_active = True
        self._track_ready.clear()
        self._gapless_first_id = first_id
        self._gapless_nearly_finished = None
        self._gapless_detected = None
        self._gapless_position_base = 0.0
        self._gapless_first_position = first_position
        self._playback_started = None
        self._paused_at = None
        self._paused_seconds = 0.0
        self._position_offset = 0.0
        self._duration_ms = end_times[-1]
        try:
            await self.stop_track()
            await self._open_audio_stream(
                stream.sample_rate, stream.bits_per_sample, first.artist, first.album, first.title
            )
            header = build_stream_header(first_id, durations[0])
            for index, (track, end_time) in enumerate(zip(tracks, end_times, strict=True)):
                track_id = first_id + 3 * index
                while chunk := await self._file_job(next, chunks, b""):
                    await self._write_gapless_audio(header + chunk, start=bool(header))
                    header = b""
                fallback_tail = await self._file_job(stream.read_fallback_tail, index)
                tail_deadline = end_time / 1000 + self._av_latency
                try:
                    tid = await self._gapless_boundary_request(track_id, tail_deadline)
                except TimeoutError:
                    if fallback_tail or (index and self._gapless_detected != track_id):
                        raise
                    self._duration_ms = end_time
                    break
                if index and self._gapless_detected != track_id:
                    raise ConnectionError("speaker did not recognize a gapless track")
                metadata = (
                    build_update_metadata(
                        track.artist, track.album, track.title, duration_ms=durations[index]
                    )
                    if index
                    else None
                )
                if index == len(tracks) - 1:
                    await self._write_gapless_audio(
                        build_stream_header(0xFFFFFFFF, 0), tid=tid, final_metadata=metadata
                    )
                    break
                next_index = index + 1
                successor_id = track_id + 3
                chunks = _gapless_chunks(stream.iter_frames(next_index))
                chunk = await self._file_job(next, chunks, b"")
                data = build_stream_header(successor_id, durations[next_index]) + chunk
                if not await self._commit_gapless(
                    tid,
                    data,
                    successor_id,
                    partial(on_track, next_index) if on_track else None,
                    partial(commit, next_index) if commit else None,
                    fallback_tail,
                    metadata,
                ):
                    self._duration_ms = end_time
                    break
            result = await self._wait_playback_tail(self._duration_ms / 1000 + self._av_latency)
            assert result is not None
            return result
        finally:
            self.gapless_active = False
            self._gapless_first_id = None
            self._gapless_successor = None
            self._gapless_position_base = 0.0
            self._gapless_first_position = 0.0
            self._track_active = False
            self._track_ready.clear()
            self._paused_at = None
            self._notify_playback()
            self._report_progress()
            await self.stop_track()

    def _gapless_event_id(self, value: str) -> int | None:
        """Ignore marker events from audio streams that have been replaced."""
        first = self._gapless_first_id
        if first is None or not value.isascii() or not value.isdecimal() or len(value) > 10:
            return None
        track_id = int(value)
        if first <= track_id <= self._stream_counter and (track_id - first) % 3 == 0:
            return track_id
        return None

    async def _commit_gapless(
        self,
        tid: int,
        data: bytes,
        successor_id: int,
        on_successor: Callable[[], None] | None,
        commit: Callable[[], bool] | None,
        fallback_tail: bytes,
        metadata: bytes | None,
    ) -> bool:
        while True:
            await self._wait_until_playing()
            async with self._transport_lock:
                if self.paused:
                    continue
                self._check_connection()
                if metadata is not None:
                    await self._send(metadata)
                if commit is not None and not commit():
                    await self._send_audio(tid, fallback_tail + build_stream_header(0xFFFFFFFF, 0))
                    return False
                self._gapless_successor = (successor_id, on_successor)
                await self._send_audio(tid, data)
                return True

    async def _write_gapless_audio(
        self,
        data: bytes,
        *,
        start: bool = False,
        tid: int | None = None,
        final_metadata: bytes | None = None,
    ) -> None:
        if tid is None:
            tid = await self._next_request()
        while True:
            await self._wait_until_playing()
            async with self._transport_lock:
                if self.paused:
                    continue
                self._check_connection()
                if final_metadata is not None:
                    await self._send(final_metadata)
                    await self._send(build_transport(3))
                    await self._send(build_transport(1))
                await self._send_audio(tid, data)
                if start:
                    await self._send(build_transport(1))
                    self._playback_started = asyncio.get_running_loop().time()
                    self._track_ready.set()
                    self._report_progress()
                return

    async def _gapless_boundary_request(self, track_id: int, deadline: float) -> int:
        while True:
            tid = await self._next_request(playback_deadline=deadline)
            if self._gapless_nearly_finished == track_id:
                return tid
            if self._playback_elapsed() >= deadline:
                raise TimeoutError("speaker did not request a gapless boundary")
            # The official sender answers requests after a leg's data ends with
            # a zero-byte ACK until nearly-finished starts the next burst.
            await self._write_gapless_audio(b"", tid=tid)

    async def stop_track(self) -> None:
        """Close only the audio stream; the caller stops its task separately.

        Do not pause, unpair, close the source or stop the control/keep-alive
        tasks. This is also safe after cancellation before any audio was opened.
        """
        self._accept_data_requests = False
        self._awaiting_metadata = False
        self._metadata_requested.clear()
        self._first_data_request.clear()
        while not self._pending_requests.empty():
            self._pending_requests.get_nowait()
        writer, self._stream_writer = self._stream_writer, None
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), IO_TIMEOUT)
            except (OSError, TimeoutError):
                pass

    async def pause(self) -> None:
        """Pause the owned track without closing either session or its lifetime."""
        await self._set_paused(True)

    async def resume(self) -> None:
        """Resume the same audio stream using the captured track-resume event."""
        if self._deferred_seek is not None:
            await self._seek_to(self._deferred_seek, resume_paused=True)
        else:
            await self._set_paused(False)

    async def seek(self, position: float) -> None:
        """Seek encoded audio; a paused track defers the wire transition to Play."""
        if self.gapless_active:
            raise ValueError("Seeking is unavailable during a buffered gapless transition")
        await self._seek_to(position)

    def _make_seek_reader(self, index: FlacSeekIndex, frame: int) -> _SeekFrames:
        # Called under the file lock after any old prefetched read finishes.
        # Numbers already reserved by a discarded chunk are not reused.
        if self._seek_reader is not None:
            number = self._seek_reader.next_number
        else:
            if self._source is None:
                raise ConnectionError("local-media source is closed")
            number = index.next_number_after_offset(self._source.tell())
        return _SeekFrames(index, frame, number)

    async def _seek_to(self, position: float, *, resume_paused: bool = False) -> None:
        if not valid_seek_position(position):
            raise ValueError("seek position must be finite nonnegative seconds")
        async with self._seek_lock:
            self._check_connection()
            if not self._track_active:
                raise ConnectionError("no active local-media track")
            await self._wait_event(self._track_ready)
            waiter = None
            self.seeking = not self.paused or resume_paused
            try:
                if self.seeking:
                    self._report_progress()
                async with self._transport_lock:
                    self._check_connection()
                    if not self.healthy or not self._track_active or self._source is None:
                        raise ConnectionError("no active local-media track")
                    # Invalid files and positions must not disturb current audio.
                    # Holding the transport lock also excludes natural EOF cleanup
                    # while the positional-read worker owns this source.
                    index = self._seek_index
                    if index is None:
                        index = await self._file_job(FlacSeekIndex, self._source)
                        self._seek_index = index
                    self._check_connection()
                    if not self._track_active:
                        raise ConnectionError("local-media track ended during seek preparation")
                    if position >= min(
                        index.total_samples / index.sample_rate, self._duration_ms / 1000
                    ):
                        raise ValueError("seek position must be inside the track")
                    frame = index.locate(position)
                    offset_ms = index.frame_info(frame).sample_start * 1000 // index.sample_rate
                    # Validate the current source and first encoded frame before
                    # any wire/clock change, including a cached paused target.
                    reader = await self._file_job(self._make_seek_reader, index, frame)
                    self._check_connection()
                    if not self._track_active:
                        raise ConnectionError("local-media track ended during seek preparation")
                    if self.paused and not resume_paused:
                        # Seeking in the official app resumes immediately. Keep
                        # HA paused instead and apply the seek on explicit Play.
                        self._deferred_seek = position
                        self._position_offset = offset_ms / 1000
                        now = asyncio.get_running_loop().time()
                        self._playback_started = self._paused_at = now
                        self._paused_seconds = 0.0
                        self._notify_playback()
                        self._report_progress()
                        return
                    self._check_connection()
                    waiter = asyncio.get_running_loop().create_future()
                    self._seek_waiter = waiter
                    self._seek_reader = reader
                    self._pending_header = build_stream_header(
                        self._stream_counter, self._duration_ms, offset_ms
                    )
                    self._initial_header = False
                    self._generation += 1
                    self._deferred_seek = None
                    self._position_offset = offset_ms / 1000
                    self._playback_started = None
                    self._paused_at = None
                    self._paused_seconds = 0.0
                    self._track_ready.clear()
                    self._notify_playback()
                    self._report_progress()
                    # No guessed response or transaction-ID skip: requests keep
                    # their matching ACKs, with an inline marker on the same TCP
                    # connection. First accepted bytes complete this transition.
                    await self._send(build_seek(offset_ms))
                await asyncio.wait_for(asyncio.shield(waiter), REQUEST_TIMEOUT)
            except (OSError, TimeoutError, asyncio.CancelledError):
                if waiter is not None:
                    self._fail(ConnectionError("local-media seek failed"))
                raise
            finally:
                if waiter is not None:
                    if self._seek_waiter is waiter:
                        self._seek_waiter = None
                    if not waiter.done():
                        waiter.cancel()
                    elif not waiter.cancelled():
                        waiter.exception()
                if self.seeking:
                    self.seeking = False
                    self._report_progress()

    async def _set_paused(self, paused: bool) -> None:
        await self._wait_event(self._track_ready)
        async with self._transport_lock:
            self._check_connection()
            if not self._track_active or self._closed.is_set():
                raise ConnectionError("no active local-media track")
            if self.paused == paused:
                return
            # Freeze the lifetime before awaiting the reply, so EOF cannot
            # unpair the session while the pause command is still in flight.
            if paused:
                self._paused_at = asyncio.get_running_loop().time()
                self._notify_playback()
            waiter = asyncio.get_running_loop().create_future()
            reply = f"speaker-to-phone-track-{'pause' if paused else 'resume'}-response"
            self._transport_waiter = (reply, waiter)
            try:
                await self._send(build_pause() if paused else build_resume())
                result = await asyncio.wait_for(waiter, REQUEST_TIMEOUT)
                if not result:
                    raise ConnectionError("missing local-media transport result")
                if result != "success":
                    raise ValueError("speaker refused local-media transport command")
                self._check_connection()
                if not self.healthy or not self._track_active:
                    raise ConnectionError("local-media track ended during transport command")
            except ValueError:
                if paused:
                    self._paused_at = None
                raise
            except (OSError, TimeoutError, asyncio.CancelledError):
                # A missing reply leaves the remote transport state unknown.
                # End this session rather than continue with a fictitious clock.
                self._fail(ConnectionError("local-media transport command failed"))
                raise
            else:
                if not paused:
                    self._paused_seconds += asyncio.get_running_loop().time() - self._paused_at
                    self._paused_at = None
            finally:
                self._transport_waiter = None
                if not waiter.done():
                    waiter.cancel()
                elif not waiter.cancelled():
                    waiter.exception()  # Retrieve failures set before the response await.
                self._notify_playback()
                self._report_progress()

    async def set_volume(self, deviceid: str, volume: int) -> None:
        await self._send(build_volume(deviceid, volume))

    async def unpair(self, *, can_notify: Callable[[], bool] | None = None) -> None:
        """Idempotent, bounded cleanup, including refused or half-open sessions."""
        await self._close_session(notify_peer=True, can_notify=can_notify)

    async def abandon(self) -> None:
        """Close the local sockets silently after another source takes over."""
        await self._close_session(notify_peer=False)

    async def _close_session(
        self, *, notify_peer: bool, can_notify: Callable[[], bool] | None = None
    ) -> None:
        async with self._close_lock:
            was_paired, self.paired = self.paired, False
            self._closed.set()
            self._track_ready.set()
            self._notify_playback()
            self._report_progress()
            if self._transport_waiter is not None:
                waiter = self._transport_waiter[1]
                if not waiter.done():
                    waiter.set_exception(ConnectionError("local-media session closed"))
            if self._seek_waiter is not None and not self._seek_waiter.done():
                self._seek_waiter.set_exception(ConnectionError("local-media session closed"))
            tasks = [task for task in (self._keepalive_task, self._rx_task) if task is not None]
            for waiter in self._link_waiters.values():
                if not waiter.done():
                    waiter.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._keepalive_task = self._rx_task = None
            try:
                if notify_peer and was_paired and self._writer is not None:
                    send_options = {} if can_notify is None else {"can_notify": can_notify}
                    async with asyncio.timeout(IO_TIMEOUT):
                        await self._send(build_pause(), **send_options)
                        await self._send(build_unpairing(), **send_options)
            except (OSError, TimeoutError):
                pass
            finally:
                writers = [w for w in (self._stream_writer, self._writer) if w is not None]
                self._stream_writer = self._writer = None
                self._reader = None
                for writer in writers:
                    writer.close()
                for writer in writers:
                    try:
                        await asyncio.wait_for(writer.wait_closed(), IO_TIMEOUT)
                    except (OSError, TimeoutError):
                        pass
                self._closed.set()


def _parse_frame(chunk: bytes) -> dict:
    """Parse event XML without accepting malformed or incomplete envelopes."""
    if b"<!" in chunk:
        raise ValueError("XML declarations are not allowed inside control frames")
    try:
        root = ET.fromstring(chunk)
    except ET.ParseError as err:
        raise ValueError("invalid control XML") from err
    event = root.find("./phoruslink/event")
    if event is None or not event.findtext("type"):
        raise ValueError("missing control event")
    payload = event.find("payload")
    return {
        "type": event.findtext("type"),
        "payload": {child.tag: child.text or "" for child in payload}
        if payload is not None
        else {},
    }
