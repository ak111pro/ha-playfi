"""Synthetic valid FLAC frames: no household files, hardware, or codec dependency."""

from __future__ import annotations

from io import BytesIO
import os
import random
import struct
import sys
from types import SimpleNamespace

import pytest

from custom_components.playfi.flacseek import FlacSeekError, FlacSeekIndex, crc8, crc16


def _bitwise_crc16(data, initial=0):
    """Independent slow oracle using polynomial long division, no lookup tables."""
    remainder = initial
    for byte in data:
        remainder ^= byte << 8
        for _ in range(8):
            remainder = ((remainder << 1) ^ (0x8005 if remainder & 0x8000 else 0)) & 0xFFFF
    return remainder


def test_sliced_crc16_matches_independent_bitwise_oracle():
    rng = random.Random(817231)
    for size in (*range(40), 63, 64, 65, 255, 256, 257, 4096, 4099):
        data = rng.randbytes(size)
        for initial in (0, 1, 0x8000, 0xFFFF, rng.randrange(65536)):
            expected = _bitwise_crc16(data, initial)
            assert crc16(data, initial) == expected
            assert crc16(bytearray(data), initial) == expected
            assert crc16(memoryview(data), initial) == expected
            pivot = size // 2
            assert crc16(data[pivot:], crc16(data[:pivot], initial)) == expected


@pytest.mark.parametrize("budget", [0, -1, True, None, "15", float("nan"), float("inf"), 10**1000])
def test_invalid_scan_time_budget(budget):
    with pytest.raises(FlacSeekError, match="finite and positive"):
        FlacSeekIndex(BytesIO(_source([_frame(0)])), max_scan_seconds=budget)


def test_deterministic_scan_deadline_leaves_source_cursor_untouched(monkeypatch):
    source = BytesIO(_source([_frame(0), _frame(1)]))
    source.seek(9)
    clock = iter((100.0, 100.0, 100.5))
    monkeypatch.setattr(
        sys.modules[FlacSeekIndex.__module__],
        "time",
        SimpleNamespace(monotonic=lambda: next(clock)),
    )
    with pytest.raises(FlacSeekError, match="scan time budget"):
        FlacSeekIndex(source, max_scan_seconds=0.25)
    assert source.tell() == 9
    assert not source.closed


def _number(number: int) -> bytes:
    """Independent test encoder for FLAC's extended UTF-8 integer coding."""
    if number < 128:
        return bytes([number])
    for width, limit in enumerate((1 << 11, 1 << 16, 1 << 21, 1 << 26, 1 << 31, 1 << 36), 2):
        if number < limit:
            low = [(0x80 | ((number >> (6 * index)) & 63)) for index in range(width - 1)]
            first = ((255 << (8 - width)) & 255) | (number >> (6 * (width - 1)))
            return bytes([first, *reversed(low)])
    raise AssertionError("test number too large")


def _header(number: int, block: int, *, variable=False, rate_code=10) -> bytes:
    # Stereo, independent channels, signed 16-bit PCM, explicit block size.
    head = bytes([255, 249 if variable else 248, 0x70 | rate_code, 0x18])
    head += _number(number) + struct.pack("!H", block - 1)
    if rate_code >= 12:
        head += {12: bytes([48]), 13: (48000).to_bytes(2, "big"), 14: (4800).to_bytes(2, "big")}[
            rate_code
        ]
    return head + bytes([crc8(head)])


def _frame(number: int, block=512, *, variable=False, sample=0, body=None, rate_code=10):
    header = _header(number, block, variable=variable, rate_code=rate_code)
    # Constant subframe: zero padding + type0 + no wasted bits, then one
    # signed16 sample. Two independently coded channels; no decoded PCM needed.
    encoded = body if body is not None else (b"\x00" + struct.pack("!h", sample)) * 2
    data = header + encoded
    return data + crc16(data).to_bytes(2, "big")


def _source(frames, blocks=None, *, metadata=b"", last_streaminfo=True, samples=None):
    blocks = blocks or [512] * len(frames)
    total = sum(blocks) if samples is None else samples
    # STREAMINFO min/max exclude any shorter final fixed-block frame.
    regular = blocks[:-1] or blocks
    minimum, maximum = min(regular), max(blocks)
    packed = (48000 << 44) | (1 << 41) | (15 << 36) | total
    info = struct.pack("!HH", minimum, maximum) + bytes(6) + packed.to_bytes(8, "big") + bytes(16)
    return (
        b"fLaC"
        + bytes([128 if last_streaminfo else 0, 0, 0, 34])
        + info
        + metadata
        + b"".join(frames)
    )


def test_crc_known_vectors():
    assert crc16(b"123456789") == 0xFEE8
    assert crc8(b"123456789") == 0xF4
    frame = _frame(0)
    assert crc16(frame) == 0
    assert crc16(frame[7:], crc16(frame[:7])) == 0


def test_index_fixed_targets_and_cursor_untouched(tmp_path):
    frames = [_frame(0, sample=-13), _frame(1, sample=20), _frame(2, block=100)]
    encoded = _source(frames, [512, 512, 100])
    path = tmp_path / "example.flac"
    path.write_bytes(encoded)
    with path.open("rb") as source:
        source.seek(7)
        index = FlacSeekIndex(source)
        assert source.tell() == 7
        assert index.source_bytes == len(encoded)
        assert index.audio_offset == 42
        assert index.sample_rate == 48000
        assert index.total_samples == 1124
        assert index.frame_count == 3
        assert index.blocking_strategy == "fixed"
        assert index.fixed_block_size == 512
        assert index.frame_info(1).sample_start == 512
        assert index.frame_info(1).frame_number == 1
        assert index.frame_info(1).sample_number is None
        assert index.frame_info(2).block_size == 100
        assert index.locate(-10) == index.locate(0) == 0
        assert index.locate(511 / 48000) == 0
        assert index.locate(512 / 48000) == 1
        assert index.locate(1024 / 48000) == 2
        assert index.locate(1124 / 48000) == index.locate(10**1000) == 2
        assert index.read_frame(0, 0) == frames[0]
        assert source.tell() == 7
        assert not source.closed


@pytest.mark.parametrize("new_number", [1, 127, 128, 2047, 2048, 65535, 65536, (1 << 31) - 1])
def test_renumber_growth_preserves_encoded_subframes(new_number):
    original = _frame(0, sample=-2000)
    index = FlacSeekIndex(BytesIO(_source([original])))
    rewritten = index.read_frame(0, new_number)
    old_header_length = len(_header(0, 512))
    header_length = len(_header(new_number, 512))
    assert rewritten[:header_length] == _header(new_number, 512)
    assert rewritten[header_length:-2] == original[old_header_length:-2]
    assert crc16(rewritten) == 0
    assert len(rewritten) - len(original) == len(_number(new_number)) - 1


def test_variable_blocks_and_sample_number_renumbering():
    blocks = [512, 256, 100]
    frames = [
        _frame(0, 512, variable=True),
        _frame(512, 256, variable=True),
        _frame(768, 100, variable=True),
    ]
    source = BytesIO(_source(frames, blocks))
    source.seek(9)
    index = FlacSeekIndex(source)
    assert index.blocking_strategy == "variable"
    assert index.fixed_block_size is None
    assert index.total_samples == 868
    assert index.frame_info(1).sample_number == 512
    assert index.frame_info(1).frame_number is None
    assert index.locate(768 / 48000) == 2
    rewritten = index.read_frame(1, (1 << 35) + 15)
    header = _header((1 << 35) + 15, 256, variable=True)
    assert rewritten.startswith(header)
    assert crc16(rewritten) == 0
    assert source.tell() == 9


@pytest.mark.parametrize("code", [0, 10, 12, 13, 14])
def test_explicit_and_streaminfo_sample_rates(code):
    frame = _frame(0, rate_code=code)
    index = FlacSeekIndex(BytesIO(_source([frame])))
    assert index.read_frame(0, 0) == frame


def test_false_valid_crc8_header_inside_verbatim_subframe_is_not_boundary():
    # Verbatim stereo samples are arbitrary 16-bit patterns. Embed a valid header
    # for the expected next frame in those PCM bits; its prefix lacks CRC16.
    channel = (bytes(16) + _header(1, 512) + bytes(1024))[:1024]
    verbatim = b"\x02" + channel + b"\x02" + bytes(1024)
    frames = [_frame(0, body=verbatim), _frame(1)]
    index = FlacSeekIndex(BytesIO(_source(frames)))
    assert index.frame_count == 2
    assert index.frame_info(1).offset == 42 + len(frames[0])
    assert index.read_frame(0, 0) == frames[0]


def test_metadata_payload_skipped_with_bounded_reads(monkeypatch, tmp_path):
    padding = bytes(200000)
    metadata = bytes([0x81]) + len(padding).to_bytes(3, "big") + padding
    path = tmp_path / "example.flac"
    path.write_bytes(_source([_frame(0)], metadata=metadata, last_streaminfo=False))
    real_pread = os.pread
    calls = []

    def pread(fd, size, offset):
        calls.append((size, offset))
        assert size <= 65536
        return real_pread(fd, size, offset)

    monkeypatch.setattr(os, "pread", pread)
    with path.open("rb") as source:
        index = FlacSeekIndex(source)
    assert index.audio_offset == 42 + 4 + len(padding)
    assert sum(size for size, _ in calls) < 256


def test_scan_chunk_boundary_and_large_valid_frame():
    # Verbatim blocks of 32768 16-bit stereo PCM cross the 64KiB scan boundary.
    block = 32768
    encoded = b"\x02" + bytes(block * 2) + b"\x02" + bytes(block * 2)
    frames = [_frame(0, block, body=encoded), _frame(1, block)]
    index = FlacSeekIndex(BytesIO(_source(frames, [block, block])))
    assert index.frame_count == 2
    assert index.frame_info(1).offset == 42 + len(frames[0])


@pytest.mark.parametrize("target", [float("nan"), float("inf"), -float("inf"), "1", None, True])
def test_invalid_seek_targets(target):
    index = FlacSeekIndex(BytesIO(_source([_frame(0)])))
    with pytest.raises(FlacSeekError):
        index.locate(target)


@pytest.mark.parametrize("value", [-1, 1 << 31, 1.5, True, None])
def test_invalid_fixed_rewrite_numbers(value):
    index = FlacSeekIndex(BytesIO(_source([_frame(0)])))
    with pytest.raises(FlacSeekError):
        index.read_frame(0, value)


def test_original_source_offset_numbering_is_conservative():
    index = FlacSeekIndex(BytesIO(_source([_frame(0), _frame(1)])))
    start, second = index.audio_offset, index.frame_info(1).offset
    assert index.next_number_after_offset(0) == 0
    assert index.next_number_after_offset(start) == 0
    assert index.next_number_after_offset(start + 1) == 1
    assert index.next_number_after_offset(second) == 1
    assert index.next_number_after_offset(second + 1) == 2
    variable = FlacSeekIndex(BytesIO(_source([_frame(0, variable=True)])))
    assert variable.next_number_after_offset(variable.audio_offset + 1) == 512
    with pytest.raises(FlacSeekError):
        index.next_number_after_offset(-1)


def test_source_changes_detected_and_source_not_closed(tmp_path):
    path = tmp_path / "example.flac"
    raw = _source([_frame(0)])
    path.write_bytes(raw)
    with path.open("rb") as source:
        index = FlacSeekIndex(source)
        path.write_bytes(raw + b"x")
        with pytest.raises(FlacSeekError, match="changed"):
            index.read_frame(0, 0)
        assert not source.closed


def test_reject_nonregular_file():
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd, "rb") as source:
            with pytest.raises(FlacSeekError, match="regular"):
                FlacSeekIndex(source)
    finally:
        os.close(write_fd)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"max_file_bytes": 10}, "file exceeds"),
        ({"max_metadata_bytes": 20}, "metadata exceeds"),
        ({"max_frame_bytes": 10}, "frame exceeds"),
        ({"max_frames": 1}, "frame count exceeds"),
        ({"max_frames": 0}, "positive"),
        ({"max_frames": True}, "positive"),
    ],
)
def test_explicit_limits(kwargs, match):
    with pytest.raises(FlacSeekError, match=match):
        FlacSeekIndex(BytesIO(_source([_frame(0), _frame(1)])), **kwargs)


@pytest.mark.parametrize(
    "raw",
    [
        b"not a FLAC file",
        b"fLaC",
        _source([_frame(0)])[:-1],
        _source([_frame(0)]) + b"trailing junk",
        _source([_frame(0), _frame(2)]),  # skipped encoded fixed frame number
        _source([_frame(0), _frame(1)], samples=100),
        _source([_frame(1)]),
        _source([_frame(0), _frame(1, variable=True)]),
        _source([_frame(0), _frame(256, variable=True)]),
        _source([_frame(0, 256), _frame(1, 512), _frame(2)], [256, 512, 512]),
        _source([_frame(0)], samples=0),
    ],
)
def test_malformed_or_unsupported_source(raw):
    with pytest.raises(FlacSeekError):
        FlacSeekIndex(BytesIO(raw))


def test_crc8_crc16_corruption_and_noncanonical_number():
    original = _source([_frame(0), _frame(1)])
    for offset in (42 + 7, 42 + 9, len(original) - 1):
        corrupt = bytearray(original)
        corrupt[offset] ^= 1
        with pytest.raises(FlacSeekError):
            FlacSeekIndex(BytesIO(corrupt))
    header = b"\xff\xf8\x7a\x18\xc0\x80\x01\xff"  # overlong encoded zero
    header += bytes([crc8(header)])
    body = header + b"\x00\x00\x00" * 2
    with pytest.raises(FlacSeekError):
        FlacSeekIndex(BytesIO(_source([body + crc16(body).to_bytes(2, "big")])))


def test_duplicate_oversize_and_too_many_metadata_blocks():
    raw = _source([_frame(0)])
    cases = [
        raw[:4] + bytes([0, 0, 0, 34]) + raw[8:42] + raw[4:],
        raw[:4] + bytes([0x80, 0xFF, 0xFF, 0xFF]) + raw[8:],
        raw[:4] + bytes([0, 0, 0, 34]) + raw[8:42] + bytes([1, 0, 0, 0]) * 128,
    ]
    for malformed in cases:
        with pytest.raises(FlacSeekError):
            FlacSeekIndex(BytesIO(malformed))
