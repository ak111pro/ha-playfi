"""Offline FLAC reblocking tests using generated audio and no speakers."""

from __future__ import annotations

from hashlib import md5
from io import BytesIO
import os
import random
import shutil
import subprocess
from threading import Event

import pytest

from custom_components.playfi.flacseek import FlacSeekIndex
from custom_components.playfi.localmedia import FlacInfo, read_flac
from custom_components.playfi.localmedia_prepare import (
    FlacPreparationError,
    encode_gapless_run,
    prepare_gapless_run,
    reblock_flac,
)


@pytest.mark.parametrize(
    ("bitdepth", "samplerate", "source_blocksize"), [(16, 44100, 4096), (24, 96000, 4608)]
)
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is required for real FLAC")
def test_reblock_preserves_pcm_and_provides_independent_readers(
    tmp_path, bitdepth, samplerate, source_blocksize
):
    total_samples = source_blocksize * 2 + 257
    pcm = random.Random(127).randbytes(total_samples * 2 * (bitdepth // 8))
    pcm_format = f"s{bitdepth}le"
    path = tmp_path / "original.flac"
    spool = tmp_path / "spool"
    spool.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            pcm_format,
            "-ar",
            str(samplerate),
            "-ac",
            "2",
            "-i",
            "pipe:0",
            "-c:a",
            "flac",
            "-frame_size",
            str(source_blocksize),
            "-threads",
            "1",
            str(path),
        ],
        input=pcm,
        capture_output=True,
        check=True,
        timeout=10,
    )
    original = path.read_bytes()
    with path.open("rb") as source:
        info = read_flac(source)
        assert (info.min_blocksize, info.blocksize) == (source_blocksize,) * 2
        assert (info.samplerate, info.bitdepth, info.channels) == (samplerate, bitdepth, 2)
        assert info.total_samples == total_samples
        assert info.pcm_md5 == md5(pcm, usedforsecurity=False).digest()

        readers, prepared = reblock_flac(
            source, info, directory=str(spool), cancelled=Event(), copies=2
        )
        try:
            assert not source.closed
            assert (prepared.min_blocksize, prepared.blocksize) == (512, 512)
            assert (prepared.samplerate, prepared.bitdepth, prepared.channels) == (
                samplerate,
                bitdepth,
                2,
            )
            assert prepared.total_samples == total_samples
            assert prepared.duration_ms == info.duration_ms
            assert prepared.pcm_md5 == info.pcm_md5

            first, second = readers
            assert first.read(4) == b"fLaC"
            assert second.tell() == 0
            flac = second.read()
            assert first.tell() == 4
            assert first.read() == flac[4:]
            assert read_flac(first) == prepared
            index = FlacSeekIndex(first)
            blocks = [index.frame_info(frame).block_size for frame in range(index.frame_count)]
            assert blocks == [512] * (total_samples // 512) + [257]
            decoded = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-threads",
                    "1",
                    "-f",
                    "flac",
                    "-i",
                    "pipe:0",
                    "-f",
                    pcm_format,
                    "pipe:1",
                ],
                input=flac,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
            assert decoded == pcm
        finally:
            for reader in readers:
                reader.close()

    assert path.read_bytes() == original
    assert list(spool.iterdir()) == []


def test_reblock_rejects_already_cancelled_work(tmp_path):
    cancelled = Event()
    cancelled.set()
    info = FlacInfo(44100, 2, 16, 4096, 200)

    with BytesIO() as source, pytest.raises(FlacPreparationError, match="cancelled"):
        reblock_flac(source, info, directory=str(tmp_path), cancelled=cancelled)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is required for real FLAC")
def test_gapless_encoder_preserves_every_sample_and_lossless_rejection_tail(tmp_path):
    a_samples, b_samples = 2 * 512 + 147, 4096 + 313
    pcm_a, pcm_b = (random.Random(count).randbytes(count * 4) for count in (a_samples, b_samples))
    paths = [tmp_path / f"{number}.flac" for number in (1, 2)]
    for path, block, pcm in zip(paths, (512, 4096), (pcm_a, pcm_b), strict=True):
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "s16le",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-i",
                "pipe:0",
                "-c:a",
                "flac",
                "-frame_size",
                str(block),
                "-threads",
                "1",
                str(path),
            ],
            input=pcm,
            capture_output=True,
            check=True,
            timeout=10,
        )

    def decode(payload: bytes, *, samples: int | None = None) -> bytes:
        filters = [] if samples is None else ["-af", f"atrim=end_sample={samples}"]
        return subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-threads",
                "1",
                "-f",
                "flac",
                "-i",
                "pipe:0",
                *filters,
                "-f",
                "s16le",
                "pipe:1",
            ],
            input=payload,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout

    with paths[0].open("rb") as first, paths[1].open("rb") as successor:
        gapless, encoded = prepare_gapless_run(
            (first, successor), directory=str(tmp_path), cancelled=Event()
        )
        assert encoded is not None
        with encoded:
            assert gapless.sample_counts == (a_samples, b_samples)
            first_part = b"".join(gapless.iter_frames(0))
            second_part = b"".join(gapless.iter_frames(1))
            assert decode(gapless.metadata(combined_total=True) + first_part + second_part) == (
                pcm_a + pcm_b
            )
            fallback = gapless.metadata() + first_part + gapless.read_fallback_tail(0)
            index = FlacSeekIndex(BytesIO(fallback))
            assert index.total_samples == a_samples
            assert [index.frame_info(n).block_size for n in range(index.frame_count)] == [
                512,
                512,
                147,
            ]
            # FFmpeg 7.1 can emit an extra decoded block after the valid
            # verbatim tail. The index above verifies the actual wire frames.
            assert decode(fallback, samples=a_samples) == pcm_a
        assert not first.closed and not successor.closed
    assert sorted(tmp_path.iterdir()) == paths


def test_reblock_cancellation_kills_encoder_and_closes_temporary_file(tmp_path, monkeypatch):
    cancelled = Event()
    info = FlacInfo(44100, 2, 16, 4096, 200)
    path = tmp_path / "original.flac"
    path.touch()

    class Encoder:
        killed = False
        reaped = False
        output_fd = None

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.reaped = True

        def wait(self, timeout):
            cancelled.set()
            raise subprocess.TimeoutExpired("ffmpeg", timeout)

        def poll(self):
            return None

        def kill(self):
            self.killed = True

    encoder = Encoder()
    with path.open("rb") as source:

        def start(_args, *, stdin, pass_fds, **_kwargs):
            assert stdin is source
            (encoder.output_fd,) = pass_fds
            os.fstat(encoder.output_fd)
            return encoder

        monkeypatch.setattr(subprocess, "Popen", start)
        with pytest.raises(FlacPreparationError, match="cancelled"):
            reblock_flac(source, info, directory=str(tmp_path), cancelled=cancelled)

        assert not source.closed
    assert encoder.killed and encoder.reaped
    with pytest.raises(OSError):
        os.fstat(encoder.output_fd)
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "counts", [(1171, 4409, 3007), (913, 71, 207, 901), (1024, 1536, 2048), (1171,)]
)
@pytest.mark.parametrize("start_sample", [0, 147, 1170])
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is required for real FLAC")
def test_gapless_run_has_exact_pcm_and_cumulative_boundary_suffixes(tmp_path, counts, start_sample):
    if start_sample >= counts[0] or sum(counts) - start_sample < 45:
        pytest.skip("Seek exceeds this fixture")
    from contextlib import ExitStack

    pcms = [random.Random(count).randbytes(count * 4) for count in counts]
    with ExitStack() as stack:
        sources = []
        for number, pcm in enumerate(pcms):
            path = tmp_path / f"track-{number}.flac"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-threads",
                    "1",
                    "-f",
                    "s16le",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-i",
                    "pipe:0",
                    "-c:a",
                    "flac",
                    "-frame_size",
                    "4096",
                    "-threads",
                    "1",
                    str(path),
                ],
                input=pcm,
                capture_output=True,
                check=True,
                timeout=10,
            )
            sources.append(stack.enter_context(path.open("rb")))
        output, suffixes = encode_gapless_run(
            tuple(sources), directory=str(tmp_path), cancelled=Event(), start_sample=start_sample
        )
        stack.enter_context(output)
        output.seek(0)
        decoded = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-threads",
                "1",
                "-f",
                "flac",
                "-i",
                "pipe:0",
                "-threads",
                "1",
                "-f",
                "s16le",
                "pipe:1",
            ],
            input=output.read(),
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        assert decoded == pcms[0][start_sample * 4 :] + b"".join(pcms[1:])
        cumulative = -start_sample
        for i, count in enumerate(counts[:-1]):
            cumulative += count
            remainder = cumulative % 512
            assert suffixes[i] == decoded[(cumulative - remainder) * 4 : cumulative * 4]
            assert len(suffixes[i]) <= 511 * 4
        assert suffixes[-1] == b""
        assert len(suffixes) == len(sources)
        assert all(not source.closed for source in sources)


def test_gapless_run_rejects_cancelled_work_before_reading_sources(tmp_path):
    cancelled = Event()
    cancelled.set()
    with pytest.raises(FlacPreparationError, match="cancelled"):
        encode_gapless_run((), directory=str(tmp_path), cancelled=cancelled)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("start_sample", [-1, True, 1.5, 100, 101])
def test_seek_preparation_rejects_bounds_before_encoding(tmp_path, monkeypatch, start_sample):
    import custom_components.playfi.localmedia_prepare as preparation

    monkeypatch.setattr(
        preparation, "read_flac", lambda _: FlacInfo(44100, 2, 16, 512, 200, total_samples=100)
    )

    def unexpected_encode(*args, **kwargs):
        pytest.fail("Invalid seek must not decode audio")

    monkeypatch.setattr(preparation, "encode_gapless_run", unexpected_encode)
    with pytest.raises(FlacPreparationError, match="start sample"):
        prepare_gapless_run(
            (BytesIO(),), directory=str(tmp_path), cancelled=Event(), start_sample=start_sample
        )
