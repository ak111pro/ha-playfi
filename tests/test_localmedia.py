"""Local media sender tests. Fixtures use example data only.

Frame shapes mirror the sender binary's own templates (native_strings.txt)
and the hi-res wire sessions documented in the project notes (blocksize 512).
"""

from __future__ import annotations

import struct

import pytest

from custom_components.playfi.localmedia import (
    FlacInfo,
    build_stream_header,
    read_flac,
    valid_seek_position,
)


def _flac_with_streaminfo(
    minblk: int, maxblk: int, sr: int, ch: int, bps: int, samples: int
) -> bytes:
    tail = (sr << 44) | ((ch - 1) << 41) | ((bps - 1) << 36) | samples
    streaminfo = (
        struct.pack(">HH", minblk, maxblk)
        + bytes(6)  # min/max frame size
        + tail.to_bytes(8, "big")
        + bytes(16)  # md5
    )
    # FLAC metadata header: flags+type byte, then 24-bit length.
    return b"fLaC" + bytes([0]) + struct.pack(">I", len(streaminfo))[1:] + streaminfo


def test_read_flac_streaminfo(tmp_path):
    path = tmp_path / "example.flac"
    # The placeholder bytes stand for encoded frames and FLAC metadata. They are
    # counted in the whole-file average bitrate, but never read by read_flac.
    path.write_bytes(_flac_with_streaminfo(512, 512, 96000, 2, 24, 15452691) + bytes(1125))
    info = read_flac(path)
    assert (info.samplerate, info.channels, info.bitdepth) == (96000, 2, 24)
    assert info.blocksize == 512
    assert info.duration_ms == 160965
    assert info.average_bitrate == path.stat().st_size * 8 * 96000 // 15452691
    assert info.average_bitrate == 57  # using rounded milliseconds would produce 58
    assert info.hires


def test_flac_info_bitrate_is_optional_for_existing_constructors():
    info = FlacInfo(44100, 2, 16, 512, 1000)
    assert info.average_bitrate is None


@pytest.mark.parametrize(
    "data",
    [
        b"fLaC",
        b"fLaC\x00",
        b"fLaC" + bytes(38),
        _flac_with_streaminfo(0, 0, 0, 1, 1, 0),
        _flac_with_streaminfo(512, 512, 44100, 2, 16, 0),
    ],
)
def test_read_flac_rejects_invalid_or_unknown_duration(tmp_path, data):
    path = tmp_path / "invalid.flac"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        read_flac(path)


def test_read_flac_rejects_non_flac(tmp_path):
    path = tmp_path / "notflac.bin"
    path.write_bytes(b"RIFF\x00\x00\x00\x00")
    try:
        read_flac(path)
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_stream_header_layout():
    header = build_stream_header(3, 160965)
    assert len(header) == 128
    assert header[:24] == header[104:128]
    assert struct.unpack("<II", header[24:32]) == (3, 160965)
    assert header[32:104] == bytes(72)


def test_read_flac_does_not_read_audio_into_memory():
    from io import BytesIO

    class BoundedRead(BytesIO):
        def read(self, size=-1):
            assert size == 42
            return super().read(size)

    data = _flac_with_streaminfo(512, 512, 44100, 2, 16, 44100)
    source = BoundedRead(data + bytes(100000))
    info = read_flac(source)
    assert info.duration_ms == 1000
    assert info.average_bitrate == len(data + bytes(100000)) * 8
    assert source.tell() == 0


@pytest.mark.parametrize("value", [0, 0.5, 120, 10**400])
def test_valid_seek_seconds(value):
    assert valid_seek_position(value)


@pytest.mark.parametrize("value", [True, False, None, "1", -1, float("inf"), float("nan")])
def test_invalid_seek_seconds(value):
    assert not valid_seek_position(value)
