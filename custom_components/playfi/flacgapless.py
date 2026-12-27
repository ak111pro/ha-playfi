"""Offline, bounded joining of prepared FLAC legs without sample loss.

This produces FLAC bytes only; Play-Fi boundary headers belong to the transport.
Sources stay owned by the caller and must remain open and unchanged. Continuous
re-encoding carries an intermediate partial block into the successor frame.
"""

from __future__ import annotations

from collections.abc import Iterator
from threading import Event
import time
from typing import BinaryIO

from .flacseek import FlacSeekError, FlacSeekIndex, _encode_number, crc8, crc16


def _stream_metadata(rate: int, channels: int, depth: int, total: int) -> bytes:
    packed = (rate << 44) | ((channels - 1) << 41) | ((depth - 1) << 36) | total
    # Fixed-block STREAMINFO excludes a shorter final block from min/max.
    info = (512).to_bytes(2, "big") * 2 + bytes(6)
    return b"fLaC\x80\x00\x00\x22" + info + packed.to_bytes(8, "big") + bytes(16)


class FlacGaplessRun:
    """An ordered run with cumulative frame boundaries and bounded PCM tails.

    Sources remain caller-owned. For continuous encoding, each fallback contains
    the PCM since the last global 512-sample boundary, ending at that leg's end.
    """

    @property
    def sample_counts(self) -> tuple[int, ...]:
        """Logical sample counts, independently of physical frame splits."""
        return self._sample_counts

    @staticmethod
    def _check_index(index: FlacSeekIndex, *, short: bool) -> None:
        if index.blocking_strategy != "fixed" or not (
            index.fixed_block_size == 512
            or (short and index.frame_count == 1 and index.fixed_block_size <= 512)
        ):
            raise FlacSeekError("Gapless FLAC requires fixed 512-sample frames")
        if index.frame_info(index.frame_count - 1).block_size > 512:
            raise FlacSeekError("Terminal gapless FLAC block exceeds 512 samples")

    def _configure(self, indexes: tuple[FlacSeekIndex, ...], counts: tuple[int, ...]) -> None:
        if len(counts) > 100:
            raise FlacSeekError("Gapless run supports at most 100 tracks")
        if not counts or any(type(n) is not int or n <= 0 for n in counts):
            raise FlacSeekError("Gapless logical sample counts must be positive integers")
        self._sample_counts = counts
        self.total_samples = sum(counts)
        if self.total_samples >= 1 << 36:
            raise FlacSeekError("Combined gapless FLAC sample count exceeds STREAMINFO limit")
        first = indexes[0]
        self.sample_rate = first.sample_rate
        self.channels = first.channels
        self.bits_per_sample = first.bits_per_sample
        self.first_samples = counts[0]
        self._indexes = indexes
        self._fallbacks = (b"",) * len(counts)
        if sum(index.frame_count for index in indexes) > 1 << 31:
            raise FlacSeekError("Combined gapless FLAC frame count exceeds numbering limit")

    @classmethod
    def from_sources(
        cls,
        sources: tuple[BinaryIO, ...],
        *,
        cancelled: Event | None = None,
        **index_limits: int | float,
    ) -> FlacGaplessRun:
        """Join independently encoded legs; every nonterminal leg must align."""
        if not sources:
            raise FlacSeekError("Gapless run requires at least one source")
        if len(sources) > 100:
            raise FlacSeekError("Gapless run supports at most 100 tracks")
        budget = index_limits.get("max_scan_seconds", 15.0)
        indexes_list = []
        started = time.monotonic()
        for source in sources:
            limits = dict(index_limits)
            if indexes_list:
                remaining = budget - (time.monotonic() - started)
                if remaining <= 0:
                    raise FlacSeekError("FLAC scan time budget exceeded")
                limits["max_scan_seconds"] = remaining
            indexes_list.append(FlacSeekIndex(source, cancelled=cancelled, **limits))
        indexes = tuple(indexes_list)
        run = cls.__new__(cls)
        run._configure(indexes, tuple(index.total_samples for index in indexes))
        offsets = [0]
        for position, index in enumerate(indexes):
            cls._check_index(index, short=position == len(indexes) - 1)
            if (index.sample_rate, index.channels, index.bits_per_sample) != (
                run.sample_rate,
                run.channels,
                run.bits_per_sample,
            ):
                raise FlacSeekError("Gapless FLAC legs must have matching audio formats")
            if position < len(indexes) - 1 and index.total_samples != index.frame_count * 512:
                raise FlacSeekError("Nonterminal gapless FLAC leg must be block-aligned")
            offsets.append(offsets[-1] + index.frame_count)
        run._boundaries = tuple(offsets)
        run._continuous = False
        return run

    @classmethod
    def from_continuous(
        cls,
        encoded: BinaryIO,
        sample_counts: tuple[int, ...],
        fallback_pcm: tuple[bytes, ...],
        *,
        cancelled: Event | None = None,
        **index_limits: int | float,
    ) -> FlacGaplessRun:
        """Partition one encoding at cumulative floors, preserving boundary PCM."""
        index = FlacSeekIndex(encoded, cancelled=cancelled, **index_limits)
        cls._check_index(index, short=True)
        run = cls.__new__(cls)
        run._configure((index,), tuple(sample_counts))
        if index.total_samples != run.total_samples:
            raise FlacSeekError("Gapless logical sample counts do not match FLAC sources")
        if run.bits_per_sample != 16:
            raise FlacSeekError("Gapless fallback PCM requires 16-bit audio")
        if len(fallback_pcm) == len(sample_counts) - 1:
            fallback_pcm = (*fallback_pcm, b"")
        if len(fallback_pcm) != len(sample_counts) or fallback_pcm[-1] != b"":
            raise FlacSeekError("Gapless fallback PCM must cover each nonterminal leg")
        boundaries = [0]
        tails = []
        cumulative = 0
        for position, (count, pcm) in enumerate(zip(sample_counts, fallback_pcm, strict=True)):
            cumulative += count
            terminal = position == len(sample_counts) - 1
            remainder = 0 if terminal else cumulative % 512
            if not isinstance(pcm, bytes) or len(pcm) != remainder * run.channels * 2:
                raise FlacSeekError("Gapless fallback PCM length does not match boundary remainder")
            number = cumulative // 512
            tails.append(run._verbatim_tail(pcm, remainder, number) if remainder else b"")
            boundaries.append(index.frame_count if terminal else number)
        run._fallbacks = tuple(tails)
        run._boundaries = tuple(boundaries)
        run._continuous = True
        return run

    def _verbatim_tail(self, pcm: bytes, samples: int, number: int) -> bytes:
        # Explicit block length, rate/depth from STREAMINFO, independent channels.
        prefix = bytes((255, 248, 0x70, (self.channels - 1) << 4))
        prefix += _encode_number(number) + (samples - 1).to_bytes(2, "big")
        frame = bytearray(prefix + bytes((crc8(prefix),)))
        for channel in range(self.channels):
            frame.append(2)  # VERBATIM subframe, no wasted bits.
            for sample in range(samples):
                offset = (sample * self.channels + channel) * 2
                frame.extend(pcm[offset : offset + 2][::-1])
        return bytes(frame) + crc16(frame).to_bytes(2, "big")

    def _check_track(self, track_index: int) -> None:
        if type(track_index) is not int or not 0 <= track_index < len(self.sample_counts):
            raise FlacSeekError("Gapless track index out of range")

    def metadata(self, *, unknown_total: bool = False, combined_total: bool = False) -> bytes:
        """Return one STREAMINFO with the receiver's first-track sample count."""
        total = self.total_samples if combined_total else self.first_samples
        return _stream_metadata(
            self.sample_rate, self.channels, self.bits_per_sample, 0 if unknown_total else total
        )

    def iter_frames(self, track_index: int) -> Iterator[bytes]:
        """Yield this leg's frames, with numbers continuous across the run."""
        self._check_track(track_index)
        start, end = self._boundaries[track_index : track_index + 2]
        index = self._indexes[0] if self._continuous else self._indexes[track_index]
        for number in range(start, end):
            yield index.read_frame(number if self._continuous else number - start, number)

    def read_fallback_tail(self, track_index: int) -> bytes:
        """Return the exact partial boundary frame needed when a run ends early."""
        self._check_track(track_index)
        return self._fallbacks[track_index]
