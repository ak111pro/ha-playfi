"""Bounded, positional FLAC frame indexing and lossless header renumbering.

The caller owns the source and serializes its lifetime. Regular files use pread;
the caller's cursor never moves. BytesIO is supported only for isolated tests.
Compressed subframes are preserved, not decoded. CRC8/CRC16 validate encoded
headers and candidate frame boundaries; they are integrity checks, not signatures.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from io import BytesIO
import math
import os
import stat
from struct import iter_unpack
from threading import Event
import time
from typing import BinaryIO

_READ_BYTES = 65536
_MAX_HEADER = 16


class FlacSeekError(ValueError):
    """The FLAC source is malformed, unsupported, changed, or exceeds a limit."""


def _crc_table(bits: int, polynomial: int) -> tuple[int, ...]:
    values = []
    high, mask = 1 << (bits - 1), (1 << bits) - 1
    for number in range(256):
        value = number << (bits - 8)
        for _ in range(8):
            value = ((value << 1) ^ (polynomial if value & high else 0)) & mask
        values.append(value)
    return tuple(values)


_CRC8 = _crc_table(8, 0x07)
_CRC16 = _crc_table(16, 0x8005)


def _crc16_slices() -> tuple[tuple[int, ...], ...]:
    tables = [_CRC16]
    for _ in range(7):
        tables.append(tuple(((value << 8) & 0xFFFF) ^ _CRC16[value >> 8] for value in tables[-1]))
    return tuple(tables)


_CRC16_SLICES = _crc16_slices()


def crc8(data: bytes) -> int:
    """FLAC header CRC8, polynomial 0x07, initial value zero."""
    value = 0
    for byte in data:
        value = _CRC8[value ^ byte]
    return value


def crc16(data: bytes | bytearray | memoryview, value: int = 0) -> int:
    """FLAC frame CRC16, polynomial 0x8005, initial value zero."""
    # Each table advances one input byte through its remaining zero bytes.
    # Eight 256-entry tables avoid a large 65536-entry lookup table. iter_unpack
    # walks the buffer without copying it or constructing Python integers wider
    # than one byte for every input position.
    t0, t1, t2, t3, t4, t5, t6, t7 = _CRC16_SLICES
    view = memoryview(data)
    stop = len(view) & ~7
    for a, b, c, d, e, f, g, h in iter_unpack("8B", view[:stop]):
        value = (
            t7[(value >> 8) ^ a]
            ^ t6[(value & 255) ^ b]
            ^ t5[c]
            ^ t4[d]
            ^ t3[e]
            ^ t2[f]
            ^ t1[g]
            ^ t0[h]
        )
    for byte in view[stop:]:
        value = ((value << 8) & 0xFFFF) ^ t0[(value >> 8) ^ byte]
    return value


def _encode_number(number: int) -> bytes:
    if number < 128:
        return bytes([number])
    for width, bits in ((2, 11), (3, 16), (4, 21), (5, 26), (6, 31), (7, 36)):
        if number < 1 << bits:
            tail = bytearray(width)
            for index in range(width - 1, 0, -1):
                tail[index] = 0x80 | (number & 0x3F)
                number >>= 6
            tail[0] = ((0xFF << (8 - width)) & 0xFF) | number
            return bytes(tail)
    raise FlacSeekError("FLAC encoded number exceeds 36 bits")


@dataclass(frozen=True, slots=True)
class _Header:
    length: int
    number_bytes: int
    number: int
    block_size: int
    variable: bool


@dataclass(frozen=True, slots=True)
class FrameInfo:
    """One original encoded frame; numbers describe the source before rewriting."""

    offset: int
    byte_length: int
    sample_start: int
    block_size: int
    header_bytes: int
    blocking_strategy: str
    frame_number: int | None
    sample_number: int | None


class FlacSeekIndex:
    """Build a compact CRC-validated index without reading the whole source into RAM.

    Index storage is approximately 21 bytes/frame plus one <=max_frame_bytes
    scanning buffer. Metadata payloads other than STREAMINFO are skipped by
    offset. The index performs one sequential positional scan on construction.
    No source is closed, reopened, or written. Files must remain unchanged.
    """

    def __init__(
        self,
        source: BinaryIO,
        *,
        max_file_bytes: int = 2 * 1024 * 1024 * 1024,
        max_frames: int = 250000,
        max_frame_bytes: int = 1024 * 1024,
        max_metadata_bytes: int = 16 * 1024 * 1024,
        max_scan_seconds: float = 15.0,
        cancelled: Event | None = None,
    ) -> None:
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in (max_file_bytes, max_frames, max_frame_bytes, max_metadata_bytes)
        ):
            raise FlacSeekError("FLAC index limits must be positive integers")
        if (
            isinstance(max_scan_seconds, bool)
            or not isinstance(max_scan_seconds, (int, float))
            or max_scan_seconds <= 0
        ):
            raise FlacSeekError("FLAC scan time budget must be finite and positive")
        try:
            scan_budget = float(max_scan_seconds)
        except OverflowError as error:
            raise FlacSeekError("FLAC scan time budget must be finite and positive") from error
        if not math.isfinite(scan_budget):
            raise FlacSeekError("FLAC scan time budget must be finite and positive")
        self._scan_deadline = time.monotonic() + scan_budget
        self._cancelled = cancelled
        self._source = source
        self._fd: int | None = None
        if isinstance(source, BytesIO):
            # Test-only fallback uses buffer slices and also leaves tell() alone.
            with source.getbuffer() as view:
                self.source_bytes = len(view)
            self._identity = None
        else:
            try:
                self._fd = source.fileno()
                info = os.fstat(self._fd)
            except (AttributeError, OSError, ValueError) as error:
                raise FlacSeekError("FLAC seek requires an open regular file") from error
            if not stat.S_ISREG(info.st_mode):
                raise FlacSeekError("FLAC seek requires an open regular file")
            self.source_bytes = info.st_size
            self._identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if self.source_bytes > max_file_bytes:
            raise FlacSeekError("FLAC file exceeds index byte limit")
        self._max_frames = max_frames
        self._max_frame_bytes = max_frame_bytes
        self._offsets = array("Q")
        self._samples = array("Q")
        self._blocks = array("I")
        self._headers = array("B")
        self._metadata(max_metadata_bytes)
        self._build()
        self._check_source()

    @property
    def frame_count(self) -> int:
        """Number of complete CRC-validated frames in the source."""
        return len(self._offsets)

    def _read(self, offset: int, size: int) -> bytes:
        if self._fd is not None:
            return os.pread(self._fd, size, offset)
        assert isinstance(self._source, BytesIO)
        with self._source.getbuffer() as view:
            return bytes(view[offset : offset + size])

    def _exact(self, offset: int, size: int) -> bytes:
        data = self._read(offset, size)
        if len(data) != size:
            raise FlacSeekError("Truncated FLAC source")
        return data

    def _check_source(self) -> None:
        if self._fd is not None:
            info = os.fstat(self._fd)
            current = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if current != self._identity:
                raise FlacSeekError("FLAC source changed after indexing")
        else:
            assert isinstance(self._source, BytesIO)
            with self._source.getbuffer() as view:
                if len(view) != self.source_bytes:
                    raise FlacSeekError("FLAC source changed after indexing")

    def _metadata(self, limit: int) -> None:
        if self._exact(0, 4) != b"fLaC":
            raise FlacSeekError("FLAC seek requires a native fLaC file")
        offset = 4
        first = True
        for _ in range(128):
            head = self._exact(offset, 4)
            length = int.from_bytes(head[1:4], "big")
            block_type = head[0] & 0x7F
            end = offset + 4 + length
            if end > self.source_bytes:
                raise FlacSeekError("Truncated FLAC metadata")
            if end > limit:
                raise FlacSeekError("FLAC metadata exceeds byte limit")
            if block_type == 127 or (first and (block_type != 0 or length != 34)):
                raise FlacSeekError("Invalid first FLAC STREAMINFO metadata block")
            if first:
                info = self._exact(offset + 4, 34)
                self._min_block = int.from_bytes(info[:2], "big")
                self._max_block = int.from_bytes(info[2:4], "big")
                packed = int.from_bytes(info[10:18], "big")
                self.sample_rate = packed >> 44
                self.channels = ((packed >> 41) & 7) + 1
                self.bits_per_sample = ((packed >> 36) & 31) + 1
                self.total_samples = packed & ((1 << 36) - 1)
                if (
                    not 16 <= self._min_block <= self._max_block <= 65535
                    or not 1 <= self.sample_rate <= 655350
                    or not 4 <= self.bits_per_sample <= 32
                    or not self.total_samples
                ):
                    raise FlacSeekError("Unsupported or invalid FLAC STREAMINFO values")
            elif block_type == 0:
                raise FlacSeekError("Duplicate FLAC STREAMINFO metadata block")
            first = False
            offset = end
            if head[0] & 0x80:
                self.audio_offset = offset
                return
        raise FlacSeekError("FLAC metadata exceeds block count limit")

    def _header(self, data: bytes) -> _Header | None:
        if len(data) < 6 or data[0] != 0xFF or data[1] & 0xFE != 0xF8:
            return None
        block_code, rate_code = data[2] >> 4, data[2] & 15
        assignment, depth_code = data[3] >> 4, (data[3] >> 1) & 7
        if not block_code or rate_code == 15 or assignment > 10 or data[3] & 1:
            return None
        channels = assignment + 1 if assignment <= 7 else 2
        depth = {0: self.bits_per_sample, 1: 8, 2: 12, 4: 16, 5: 20, 6: 24, 7: 32}.get(depth_code)
        if channels != self.channels or depth != self.bits_per_sample:
            return None
        first = data[4]
        if first < 0x80:
            width, number = 1, first
        else:
            width = 0
            for shift in range(7, -1, -1):
                if first & (1 << shift):
                    width += 1
                else:
                    break
            if not 2 <= width <= 7 or len(data) < 4 + width:
                return None
            number = first & ((1 << (7 - width)) - 1)
            for byte in data[5 : 4 + width]:
                if byte & 0xC0 != 0x80:
                    return None
                number = (number << 6) | (byte & 63)
            if _encode_number(number) != data[4 : 4 + width]:
                return None
        variable = bool(data[1] & 1)
        if number >= 1 << (36 if variable else 31):
            return None
        position = 4 + width
        if block_code == 1:
            block = 192
        elif 2 <= block_code <= 5:
            block = 576 << (block_code - 2)
        elif block_code in (6, 7):
            size = block_code - 5
            if len(data) < position + size:
                return None
            block = int.from_bytes(data[position : position + size], "big") + 1
            position += size
        else:
            block = 256 << (block_code - 8)
        if block > self._max_block:
            return None
        rate = {
            0: self.sample_rate,
            1: 88200,
            2: 176400,
            3: 192000,
            4: 8000,
            5: 16000,
            6: 22050,
            7: 24000,
            8: 32000,
            9: 44100,
            10: 48000,
            11: 96000,
        }.get(rate_code)
        if rate_code >= 12:
            size = 1 if rate_code == 12 else 2
            if len(data) < position + size:
                return None
            rate = int.from_bytes(data[position : position + size], "big")
            rate *= {12: 1000, 13: 1, 14: 10}[rate_code]
            position += size
        if rate != self.sample_rate or len(data) <= position:
            return None
        if crc8(data[:position]) != data[position]:
            return None
        return _Header(position + 1, width, number, block, variable)

    def _append(self, offset: int, sample: int, header: _Header) -> None:
        if self.frame_count >= self._max_frames:
            raise FlacSeekError("FLAC frame count exceeds index limit")
        self._offsets.append(offset)
        self._samples.append(sample)
        self._blocks.append(header.block_size)
        self._headers.append(header.length)

    def _build(self) -> None:
        offset = self.audio_offset
        data = bytearray(
            self._read(
                offset,
                min(_READ_BYTES, self._max_frame_bytes + _MAX_HEADER, self.source_bytes - offset),
            )
        )
        current = self._header(bytes(data[:_MAX_HEADER]))
        if current is None or current.number != 0:
            raise FlacSeekError("Invalid initial FLAC frame header or nonzero initial number")
        self.blocking_strategy = "variable" if current.variable else "fixed"
        self.fixed_block_size = None if current.variable else current.block_size
        sample, scan, checked, checksum = 0, current.length, 0, 0
        while True:
            if self._cancelled is not None and self._cancelled.is_set():
                raise FlacSeekError("FLAC index preparation was cancelled")
            if time.monotonic() >= self._scan_deadline:
                raise FlacSeekError("FLAC index exceeded scan time budget")
            found = data.find(b"\xff", scan)
            eof = offset + len(data) == self.source_bytes
            if found >= 0 and (eof or found + _MAX_HEADER <= len(data)):
                candidate = self._header(bytes(data[found : found + _MAX_HEADER]))
                checksum = crc16(memoryview(data)[checked:found], checksum)
                checked = found
                expected = current.number + (current.block_size if current.variable else 1)
                if (
                    candidate is not None
                    and candidate.variable == current.variable
                    and candidate.number == expected
                    and found >= current.length + 3
                    and checksum == 0
                ):
                    if found > self._max_frame_bytes:
                        raise FlacSeekError("FLAC frame exceeds byte limit")
                    if current.block_size < self._min_block or (
                        not current.variable and current.block_size != self.fixed_block_size
                    ):
                        raise FlacSeekError("Invalid nonfinal FLAC block size")
                    self._append(offset, sample, current)
                    sample += current.block_size
                    offset += found
                    del data[:found]
                    current = candidate
                    scan, checked, checksum = current.length, 0, 0
                    continue
                scan = found + 1
                continue
            if eof:
                if len(data) > self._max_frame_bytes:
                    raise FlacSeekError("FLAC frame exceeds byte limit")
                if len(data) < current.length + 3 or crc16(memoryview(data)[checked:], checksum):
                    raise FlacSeekError("Invalid FLAC frame CRC16, boundary, or truncated tail")
                self._append(offset, sample, current)
                sample += current.block_size
                if sample != self.total_samples:
                    raise FlacSeekError("FLAC frame samples do not match STREAMINFO total")
                return
            capacity = self._max_frame_bytes + _MAX_HEADER - len(data)
            if capacity <= 0:
                raise FlacSeekError("FLAC frame exceeds byte limit or has an invalid boundary")
            new = self._read(
                offset + len(data),
                min(_READ_BYTES, capacity, self.source_bytes - offset - len(data)),
            )
            if not new:
                raise FlacSeekError("Truncated FLAC source while indexing")
            data.extend(new)

    def locate(self, seconds: float) -> int:
        """Return the aligned frame at/before a finite target, clamped to the file."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise FlacSeekError("FLAC seek target must be finite seconds")
        if isinstance(seconds, float) and not math.isfinite(seconds):
            raise FlacSeekError("FLAC seek target must be finite seconds")
        if seconds <= 0:
            return 0
        if seconds >= self.total_samples / self.sample_rate:
            return self.frame_count - 1
        sample = int(seconds * self.sample_rate)
        return max(0, bisect_right(self._samples, sample) - 1)

    def frame_info(self, index: int) -> FrameInfo:
        """Describe an original frame without exposing mutable index arrays."""
        self._validate_index(index)
        end = self._offsets[index + 1] if index + 1 < self.frame_count else self.source_bytes
        variable = self.blocking_strategy == "variable"
        return FrameInfo(
            offset=self._offsets[index],
            byte_length=end - self._offsets[index],
            sample_start=self._samples[index],
            block_size=self._blocks[index],
            header_bytes=self._headers[index],
            blocking_strategy=self.blocking_strategy,
            frame_number=None if variable else index,
            sample_number=self._samples[index] if variable else None,
        )

    def _validate_index(self, index: int) -> None:
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < self.frame_count
        ):
            raise FlacSeekError("FLAC frame index outside source")

    def next_number_after_offset(self, byte_offset: int) -> int:
        """Original-source next number after the last header strictly before offset.

        Midframe offsets conservatively consume that whole frame. This describes
        original source numbering, not numbers assigned by previous read_frame calls.
        """
        if isinstance(byte_offset, bool) or not isinstance(byte_offset, int) or byte_offset < 0:
            raise FlacSeekError("FLAC byte offset must be a nonnegative integer")
        index = bisect_left(self._offsets, byte_offset) - 1
        if index < 0:
            return 0
        return (
            self._samples[index] + self._blocks[index]
            if self.blocking_strategy == "variable"
            else index + 1
        )

    def read_frame(self, index: int, new_number: int) -> bytes:
        """Return one raw FLAC frame with a new frame/sample number and both CRCs."""
        self._validate_index(index)
        variable = self.blocking_strategy == "variable"
        if (
            isinstance(new_number, bool)
            or not isinstance(new_number, int)
            or not 0 <= new_number < 1 << (36 if variable else 31)
        ):
            raise FlacSeekError("Invalid rewritten FLAC frame/sample number")
        self._check_source()
        info = self.frame_info(index)
        frame = self._exact(info.offset, info.byte_length)
        header = self._header(frame[:_MAX_HEADER])
        original_number = info.sample_number if variable else info.frame_number
        if (
            header is None
            or header.number != original_number
            or header.block_size != info.block_size
            or header.length != info.header_bytes
            or header.variable != variable
            or crc16(frame)
        ):
            raise FlacSeekError("FLAC frame changed or failed integrity validation")
        prefix = (
            frame[:4]
            + _encode_number(new_number)
            + frame[4 + header.number_bytes : header.length - 1]
        )
        rewritten = prefix + bytes([crc8(prefix)]) + frame[header.length : -2]
        return rewritten + crc16(rewritten).to_bytes(2, "big")
