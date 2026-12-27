"""Prepare a seekable, receiver-compatible FLAC from a validated local source."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import subprocess
from tempfile import TemporaryFile
from threading import Event
import time
from typing import BinaryIO

from .flacgapless import FlacGaplessRun
from .localmedia import FlacInfo, read_flac

PLAYFI_FLAC_BLOCK_SIZE = 512
MAX_PREPARE_BYTES = 512 * 1024 * 1024
MAX_PREPARE_SECONDS = 45.0
MAX_GAPLESS_PREPARE_SECONDS = 120.0
LOCAL_AUDIO_MIME_TYPES = {
    ".flac": {"audio/flac", "audio/x-flac"},
    ".mp3": {"audio/mpeg", "audio/mp3", "audio/x-mp3"},
    ".aac": {"audio/aac", "audio/x-aac", "audio/aacp"},
    ".m4a": {"audio/mp4", "audio/m4a", "audio/x-m4a", "audio/alac", "audio/x-alac"},
    ".wav": {"audio/wav", "audio/x-wav", "audio/wave", "audio/vnd.wave"},
}
_DEMUXERS = {".mp3": "mp3", ".aac": "aac", ".m4a": "mov", ".wav": "wav"}
_CODECS = {
    "mp3": {"mp3"},
    "aac": {"aac"},
    "mov": {"aac", "alac"},
    "wav": {"pcm_u8", "pcm_s16le", "pcm_s24le"},
}


@dataclass(frozen=True)
class AudioInput:
    demuxer: str
    codec: str
    samplerate: int
    channels: int
    source_bitdepth: int | None
    duration_ms: int
    average_bitrate: int | None = None

    @property
    def bitdepth(self) -> int:
        """Depth of the prepared FLAC, including when the source is lossy."""
        return 24 if self.source_bitdepth is not None and self.source_bitdepth > 16 else 16

    @property
    def hires(self) -> bool:
        return self.samplerate > 48000 or self.bitdepth > 16


class FlacPreparationError(ValueError):
    """A local audio source could not be prepared for playback."""


def _identity(source: BinaryIO) -> tuple[int, int, int, int]:
    info = os.fstat(source.fileno())
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _check_cancelled(cancelled: Event) -> None:
    if cancelled.is_set():
        raise FlacPreparationError("Local-media preparation was cancelled")


def _file_input(source: BinaryIO, demuxer: str) -> list[str]:
    # MOV/MP4 can place the index after the audio. Give the tool a seekable FD.
    options = ["-enable_drefs", "0"] if demuxer == "mov" else []
    return [
        "-f",
        demuxer,
        "-protocol_whitelist",
        "file",
        *options,
        "-i",
        f"/proc/self/fd/{source.fileno()}",
    ]


def read_audio(source: BinaryIO, suffix: str) -> FlacInfo | AudioInput:
    """Read the source header or probe the first audio track without decoding it."""
    demuxer = _DEMUXERS.get(suffix)
    if demuxer is None:
        return read_flac(source)
    size = _identity(source)[2]
    if size >= MAX_PREPARE_BYTES:
        raise FlacPreparationError("Local audio file exceeds the preparation size limit")
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                *_file_input(source, demuxer),
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name,sample_rate,channels,bits_per_sample,bits_per_raw_sample,duration:format=duration",
                "-of",
                "json",
            ],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            pass_fds=(source.fileno(),),
            timeout=5,
            check=True,
        )
        metadata = json.loads(result.stdout)
        stream = metadata["streams"][0]
        codec = stream["codec_name"]
        if codec not in _CODECS[demuxer]:
            raise FlacPreparationError("Unsupported codec in the local audio file")
        rate = int(stream["sample_rate"])
        channels = int(stream["channels"])
        depth = (
            None
            if codec in {"mp3", "aac"}
            else int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 0)
        )
        duration_ms = round(float(stream.get("duration") or metadata["format"]["duration"]) * 1000)
    except FileNotFoundError:
        raise FlacPreparationError("FFprobe is required to inspect this local audio file") from None
    except FlacPreparationError:
        raise
    except (subprocess.SubprocessError, KeyError, IndexError, TypeError, ValueError, OverflowError):
        raise FlacPreparationError("Unable to inspect the local audio file") from None
    if (
        not 0 < rate <= 655350
        or channels not in (1, 2)
        or (depth is not None and not 1 <= depth <= 24)
    ):
        raise FlacPreparationError("Local audio requires one or two channels and up to 24 bits")
    if not 0 < duration_ms <= 0xFFFFFFFF:
        raise FlacPreparationError("Local audio must have a valid duration")
    return AudioInput(
        demuxer, codec, rate, channels, depth, duration_ms, size * 8000 // duration_ms
    )


def _flac_output(output: BinaryIO, bitdepth: int) -> list[str]:
    sample_format = "s16" if bitdepth == 16 else "s32"
    return [
        "-map_metadata",
        "-1",
        "-c:a",
        "flac",
        "-sample_fmt",
        sample_format,
        "-bits_per_raw_sample",
        str(bitdepth),
        "-frame_size",
        str(PLAYFI_FLAC_BLOCK_SIZE),
        "-threads",
        "1",
        "-fs",
        str(MAX_PREPARE_BYTES),
        "-f",
        "flac",
        f"/proc/self/fd/{output.fileno()}",
    ]


def _run_encoder(
    args: list[str],
    *,
    stdin: BinaryIO | int,
    pass_fds: tuple[int, ...],
    cancelled: Event,
    timeout: float,
) -> None:
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(
            args,
            stdin=stdin,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=pass_fds,
        ) as process:
            try:
                while True:
                    _check_cancelled(cancelled)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FlacPreparationError("Local audio preparation took too long")
                    try:
                        result = process.wait(timeout=min(0.2, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                    if result:
                        raise FlacPreparationError("FFmpeg could not prepare this local audio file")
                    _check_cancelled(cancelled)
                    return
            finally:
                if process.poll() is None:
                    process.kill()
    except FileNotFoundError:
        raise FlacPreparationError("FFmpeg is required to prepare this local audio file") from None


def _encode(
    source: BinaryIO, output: BinaryIO, info: FlacInfo | AudioInput, cancelled: Event
) -> None:
    fd = output.fileno()
    if isinstance(info, AudioInput):
        input_options = _file_input(source, info.demuxer)
        pass_fds = (fd, source.fileno())
        stdin = subprocess.DEVNULL
    else:
        input_options = ["-f", "flac", "-protocol_whitelist", "pipe", "-i", "pipe:0"]
        pass_fds = (fd,)
        stdin = source
    # Keep a seekable anonymous output file so FFmpeg can finalize STREAMINFO.
    _run_encoder(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-y",
            "-filter_threads",
            "1",
            "-threads",
            "1",
            *input_options,
            "-map",
            "0:a:0",
            *_flac_output(output, info.bitdepth),
        ],
        stdin=stdin,
        pass_fds=pass_fds,
        cancelled=cancelled,
        timeout=MAX_PREPARE_SECONDS,
    )


def encode_gapless_run(
    sources: tuple[BinaryIO, ...],
    *,
    directory: str,
    cancelled: Event,
    timeout: float = MAX_PREPARE_SECONDS,
    start_sample: int | None = None,
) -> tuple[BinaryIO, tuple[bytes, ...]]:
    """Encode a matching run and retain at most 511 PCM frames per boundary.

    Each suffix repairs the partial block before its logical boundary if a
    receiver rejects continuation. The final leg has no continuation suffix.
    No decoded album-sized PCM file is written.
    """
    _check_cancelled(cancelled)
    seek_requested = start_sample is not None
    if start_sample is None:
        start_sample = 0
    if type(start_sample) is not int or start_sample < 0:
        raise FlacPreparationError("Invalid gapless start sample")
    if not sources or (len(sources) < 2 and not seek_requested):
        raise FlacPreparationError("A gapless run requires at least two tracks")
    identities = tuple(_identity(source) for source in sources)
    if sum(identity[2] for identity in identities) >= MAX_PREPARE_BYTES:
        raise FlacPreparationError("Gapless FLAC input exceeds the preparation size limit")
    infos = tuple(map(read_flac, sources))
    first_info = infos[0]
    if start_sample >= (first_info.total_samples or 0):
        raise FlacPreparationError("Gapless start sample exceeds the first track")
    audio_format = (first_info.samplerate, first_info.channels, first_info.bitdepth)
    if any((info.samplerate, info.channels, info.bitdepth) != audio_format for info in infos):
        raise FlacPreparationError("Gapless FLAC tracks must have matching audio formats")
    if first_info.bitdepth != 16 or first_info.hires:
        raise FlacPreparationError("Continuous gapless encoding requires standard 16-bit audio")
    boundaries = []
    total = -start_sample
    for info in infos:
        assert info.total_samples is not None
        total += info.total_samples
        boundaries.append(total)
    if total * 1000 < first_info.samplerate:
        raise FlacPreparationError("Prepared gapless FLAC duration is out of range")
    output = TemporaryFile(mode="w+b", dir=directory)
    tails: list[BinaryIO] = []
    try:
        # Split the concatenated stream: trimming in sample units keeps exact
        # boundaries even when the previous track ended inside a FLAC block.
        graph = [
            f"[{i}:a:0]"
            + (f"atrim=start_sample={start_sample}," if i == 0 and start_sample else "")
            + f"asetpts=N/SR/TB[a{i}]"
            for i in range(len(sources))
        ]
        labels = "".join(f"[a{i}]" for i in range(len(sources)))
        active = [(i, end) for i, end in enumerate(boundaries[:-1]) if end % 512]
        split_labels = "[out]" + "".join(f"[tail{i}]" for i, _ in active)
        graph.append(f"{labels}concat=n={len(sources)}:v=0:a=1[joined]")
        graph.append(f"[joined]asplit={len(active) + 1}{split_labels}")
        extra_outputs: list[str] = []
        for i, end in active:
            tail = TemporaryFile(mode="w+b", dir=directory)
            tails.append(tail)
            graph.append(f"[tail{i}]atrim=start_sample={end - end % 512}:end_sample={end}[pcm{i}]")
            extra_outputs.extend(
                [
                    "-map",
                    f"[pcm{i}]",
                    "-c:a",
                    "pcm_s16le",
                    "-threads",
                    "1",
                    "-fs",
                    str(512 * first_info.channels * 2),
                    "-f",
                    "s16le",
                    f"/proc/self/fd/{tail.fileno()}",
                ]
            )
        inputs = []
        for source in sources:
            inputs.extend(["-threads", "1", *_file_input(source, "flac")])
        _run_encoder(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-y",
                "-filter_complex_threads",
                "1",
                *inputs,
                "-filter_complex",
                ";".join(graph),
                "-map",
                "[out]",
                *_flac_output(output, first_info.bitdepth),
                *extra_outputs,
            ],
            stdin=subprocess.DEVNULL,
            pass_fds=tuple(source.fileno() for source in (*sources, output, *tails)),
            cancelled=cancelled,
            timeout=timeout,
        )
        if tuple(_identity(source) for source in sources) != identities:
            raise FlacPreparationError("A gapless FLAC source changed during preparation")
        if _identity(output)[2] >= MAX_PREPARE_BYTES:
            raise FlacPreparationError("Prepared gapless FLAC exceeds the size limit")
        prepared = read_flac(output)
        if (
            prepared.total_samples != total
            or prepared.blocksize != PLAYFI_FLAC_BLOCK_SIZE
            or prepared.min_blocksize != PLAYFI_FLAC_BLOCK_SIZE
            or (prepared.samplerate, prepared.channels, prepared.bitdepth) != audio_format
        ):
            raise FlacPreparationError("Prepared gapless FLAC does not match the source audio")
        suffixes = [b""] * len(sources)
        for (i, end), tail in zip(active, tails, strict=True):
            tail.seek(0)
            suffixes[i] = tail.read(512 * first_info.channels * 2 + 1)
            if len(suffixes[i]) != end % 512 * first_info.channels * 2:
                raise FlacPreparationError(
                    "Prepared gapless suffix does not match the source audio"
                )
        _check_cancelled(cancelled)
        return output, tuple(suffixes)
    except BaseException:
        output.close()
        raise
    finally:
        for tail in tails:
            tail.close()


def prepare_gapless_run(
    sources: tuple[BinaryIO, ...],
    *,
    directory: str,
    cancelled: Event,
    start_sample: int | None = None,
) -> tuple[FlacGaplessRun, BinaryIO | None]:
    """Prepare a compatible run under one cancellable time budget."""
    deadline = time.monotonic() + MAX_GAPLESS_PREPARE_SECONDS
    _check_cancelled(cancelled)
    infos = tuple(map(read_flac, sources))
    counts = tuple(info.total_samples or 0 for info in infos)
    seek_requested = start_sample is not None
    if start_sample is None:
        start_sample = 0
    if type(start_sample) is not int or start_sample < 0 or not counts or start_sample >= counts[0]:
        raise FlacPreparationError("Invalid gapless start sample")
    counts = (counts[0] - start_sample, *counts[1:])
    if not seek_requested and all(
        info.blocksize == info.min_blocksize == PLAYFI_FLAC_BLOCK_SIZE
        and (index == len(infos) - 1 or counts[index] % PLAYFI_FLAC_BLOCK_SIZE == 0)
        for index, info in enumerate(infos)
    ):
        return FlacGaplessRun.from_sources(
            sources, cancelled=cancelled, max_scan_seconds=deadline - time.monotonic()
        ), None

    encoded, tails = encode_gapless_run(
        sources,
        directory=directory,
        cancelled=cancelled,
        timeout=deadline - time.monotonic(),
        start_sample=start_sample,
    )
    try:
        stream = FlacGaplessRun.from_continuous(
            encoded,
            counts,
            tails,
            cancelled=cancelled,
            max_frames=1_000_000,
            max_scan_seconds=deadline - time.monotonic(),
        )
    except BaseException:
        encoded.close()
        raise
    return stream, encoded


def reblock_flac(
    source: BinaryIO,
    info: FlacInfo | AudioInput,
    *,
    directory: str,
    cancelled: Event,
    copies: int = 1,
) -> tuple[list[BinaryIO], FlacInfo]:
    """Encode 512-sample FLAC at the source rate and channel count."""
    _check_cancelled(cancelled)
    if info.bitdepth not in (16, 24):
        raise FlacPreparationError("FLAC block conversion requires 16-bit or 24-bit audio")
    identity = _identity(source)
    if identity[2] > MAX_PREPARE_BYTES:
        raise FlacPreparationError("Local FLAC file exceeds the preparation size limit")
    if copies < 1:
        raise ValueError("A prepared FLAC needs at least one reader")
    source.seek(0)
    readers: list[BinaryIO] = []
    try:
        with TemporaryFile(mode="w+b", dir=directory) as output:
            _encode(source, output, info, cancelled)
            if _identity(source) != identity:
                raise FlacPreparationError("Local FLAC source changed during preparation")
            if _identity(output)[2] >= MAX_PREPARE_BYTES:
                raise FlacPreparationError("Prepared FLAC exceeds the size limit")
            prepared = read_flac(output)
            if (
                prepared.blocksize != PLAYFI_FLAC_BLOCK_SIZE
                or prepared.min_blocksize != PLAYFI_FLAC_BLOCK_SIZE
                or prepared.samplerate != info.samplerate
                or prepared.channels != info.channels
                or prepared.bitdepth != info.bitdepth
            ):
                raise FlacPreparationError("Prepared FLAC does not match the source audio")
            if isinstance(info, FlacInfo) and (
                prepared.total_samples != info.total_samples
                or (any(info.pcm_md5) and prepared.pcm_md5 != info.pcm_md5)
            ):
                raise FlacPreparationError("Prepared FLAC does not match the source audio")
            _check_cancelled(cancelled)
            # os.dup would share a file offset; each sender needs its own reader.
            for _ in range(copies):
                readers.append(open(f"/proc/self/fd/{output.fileno()}", "rb"))
        return readers, prepared
    except BaseException:
        for reader in readers:
            reader.close()
        raise
