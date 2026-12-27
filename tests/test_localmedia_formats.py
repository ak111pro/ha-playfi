"""Offline coverage for preparing additional audio formats for Play-Fi."""

from __future__ import annotations

from hashlib import md5
import random
import shutil
import subprocess
from threading import Event

import pytest

from custom_components.playfi.flacseek import FlacSeekIndex
from custom_components.playfi.localmedia import read_flac
from custom_components.playfi.localmedia_prepare import (
    FlacPreparationError,
    read_audio,
    reblock_flac,
)


def _ffmpeg(*args, pcm=None):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1", *args],
        input=pcm,
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is required for real audio")
@pytest.mark.parametrize(
    ("suffix", "codec", "container", "rate", "channels", "depth", "lossless"),
    [
        pytest.param(".mp3", "libmp3lame", "mp3", 44100, 1, 16, False, id="mp3"),
        pytest.param(".aac", "aac", "adts", 48000, 2, 16, False, id="adts-aac"),
        pytest.param(".m4a", "aac", "ipod", 44100, 2, 16, False, id="m4a-aac"),
        pytest.param(".m4a", "alac", "ipod", 96000, 2, 24, True, id="m4a-alac"),
        pytest.param(".wav", "pcm_s16le", "wav", 44100, 1, 16, True, id="wav-16"),
        pytest.param(".wav", "pcm_s24le", "wav", 96000, 2, 24, True, id="wav-24"),
    ],
)
def test_prepare_audio_formats(tmp_path, suffix, codec, container, rate, channels, depth, lossless):
    samples = rate // 5 + 37
    bytes_per_frame = channels * (depth // 8)
    pcm = random.Random(127).randbytes(samples * bytes_per_frame)
    pcm_format = f"s{depth}le"
    path = tmp_path / f"original{suffix}"
    _ffmpeg(
        "-f",
        pcm_format,
        "-ar",
        str(rate),
        "-ac",
        str(channels),
        "-i",
        "pipe:0",
        "-c:a",
        codec,
        "-threads",
        "1",
        "-f",
        container,
        str(path),
        pcm=pcm,
    )
    original = path.read_bytes()
    if suffix == ".m4a":
        assert 0 < original.find(b"mdat") < original.rfind(b"moov")

    # Lossy encoders can add padding. Use the reference decoder's sample count
    # so the check covers the full stream, including any trailing samples.
    if not lossless:
        expected = _ffmpeg("-i", str(path), "-f", pcm_format, "pipe:1")
        samples = len(expected) // bytes_per_frame
        assert 150 <= samples * 1000 // rate <= 300

    with path.open("rb") as source:
        info = read_audio(source, suffix)
        assert info.codec == ("mp3" if codec == "libmp3lame" else codec)
        assert info.source_bitdepth == (depth if lossless else None)
        readers, prepared = reblock_flac(source, info, directory=str(tmp_path), cancelled=Event())
        (reader,) = readers
        with reader:
            assert not source.closed
            assert read_flac(reader) == prepared
            assert (prepared.min_blocksize, prepared.blocksize) == (512, 512)
            assert (prepared.samplerate, prepared.channels, prepared.bitdepth) == (
                rate,
                channels,
                depth,
            )
            assert prepared.total_samples == samples
            assert prepared.duration_ms == samples * 1000 // rate
            index = FlacSeekIndex(reader)
            blocks = [index.frame_info(frame).block_size for frame in range(index.frame_count)]
            full_blocks, remainder = divmod(samples, 512)
            assert blocks == [512] * full_blocks + ([remainder] if remainder else [])
            if lossless:
                assert prepared.pcm_md5 == md5(pcm, usedforsecurity=False).digest()
                reader.seek(0)
                decoded = _ffmpeg(
                    "-f", "flac", "-i", "pipe:0", "-f", pcm_format, "pipe:1", pcm=reader.read()
                )
                assert decoded == pcm

    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("suffix", [".aac", ".m4a", ".mp3"])
def test_prepare_rejects_wav_disguised_as_another_format(tmp_path, suffix):
    import wave

    path = tmp_path / f"mislabelled{suffix}"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(4096))

    with path.open("rb") as source, pytest.raises(FlacPreparationError):
        read_audio(source, suffix)
