"""Synthetic offline framing checks; no Play-Fi traffic or household media."""

from io import BytesIO
import struct

import pytest

from custom_components.playfi.flacgapless import FlacGaplessRun
from custom_components.playfi.flacseek import FlacSeekError, FlacSeekIndex, crc8, crc16

from .test_flacseek import _frame, _header, _source


def test_join_reindexes_without_metadata_or_sample_loss():
    first_frames = [_frame(number, sample=number) for number in range(128)]
    second_frames = [_frame(0, sample=-2), _frame(1, block=17, sample=-3)]
    first = BytesIO(_source(first_frames))
    successor = BytesIO(_source(second_frames, [512, 17]))
    first.seek(9)
    successor.seek(11)
    stream = FlacGaplessRun.from_sources((first, successor))
    first_out = list(stream.iter_frames(0))
    second_out = list(stream.iter_frames(1))
    assert first_out == first_frames
    assert second_out[0].startswith(_header(128, 512))
    assert second_out[1].startswith(_header(129, 17))
    for original, rewritten, block in zip(second_frames, second_out, [512, 17], strict=True):
        assert rewritten[len(_header(128, block)) : -2] == original[len(_header(0, block)) : -2]
        assert crc16(rewritten) == 0
    joined = stream.metadata(combined_total=True) + b"".join(first_out + second_out)
    parsed = FlacSeekIndex(BytesIO(joined))
    assert parsed.audio_offset == 42
    assert parsed.frame_count == 130
    assert parsed.total_samples == 128 * 512 + 512 + 17 == stream.total_samples
    assert parsed.frame_info(129).block_size == 17
    assert first.tell() == 9
    assert successor.tell() == 11
    assert not first.closed and not successor.closed


def test_default_and_unknown_total_metadata():
    sources = (BytesIO(_source([_frame(0)])), BytesIO(_source([_frame(0), _frame(1)])))
    stream = FlacGaplessRun.from_sources(sources)
    assert stream.sample_counts == (512, 1024)
    assert all(stream.read_fallback_tail(track) == b"" for track in range(2))
    default = stream.metadata()
    assert int.from_bytes(default[18:26], "big") & ((1 << 36) - 1) == 512
    metadata = stream.metadata(unknown_total=True)
    assert len(metadata) == 42
    assert metadata[:8] == b"fLaC\x80\x00\x00\x22"
    assert int.from_bytes(metadata[18:26], "big") & ((1 << 36) - 1) == 0
    assert metadata[26:] == bytes(16)


def test_nonterminal_partial_rejected_without_dropping_samples():
    first = BytesIO(_source([_frame(0), _frame(1, block=17)], [512, 17]))
    with pytest.raises(FlacSeekError, match="block-aligned"):
        FlacGaplessRun.from_sources((first, BytesIO(_source([_frame(0)]))))


@pytest.mark.parametrize("variable, block", [(True, 512), (False, 1024)])
def test_unsupported_blocking_rejected(variable, block):
    unsupported = BytesIO(_source([_frame(0, block, variable=variable)], [block]))
    with pytest.raises(FlacSeekError, match="fixed 512"):
        FlacGaplessRun.from_sources((BytesIO(_source([_frame(0)])), unsupported))


def test_mismatching_audio_format_rejected():
    first = BytesIO(_source([_frame(0)]))
    slower = bytearray(_source([_frame(0, rate_code=9)]))
    streaminfo = int.from_bytes(slower[18:26], "big")
    slower[18:26] = ((44100 << 44) | (streaminfo & ((1 << 44) - 1))).to_bytes(8, "big")
    with pytest.raises(FlacSeekError, match="matching audio formats"):
        FlacGaplessRun.from_sources((first, BytesIO(slower)))


def test_index_resource_limits_apply_to_each_leg():
    with pytest.raises(FlacSeekError, match="frame count"):
        FlacGaplessRun.from_sources(
            (BytesIO(_source([_frame(0)])), BytesIO(_source([_frame(0), _frame(1)]))),
            max_frames=1,
        )


def test_mutated_source_fails_integrity_check():
    first = BytesIO(_source([_frame(0)]))
    successor = BytesIO(_source([_frame(0)]))
    stream = FlacGaplessRun.from_sources((first, successor))
    successor.seek(-3, 2)
    successor.write(b"\xff")
    with pytest.raises(FlacSeekError, match="integrity"):
        next(stream.iter_frames(1))


@pytest.mark.parametrize("first_samples", [17, 512, 529, 1024])
def test_continuous_split_and_fallback_for_first_boundary(first_samples):
    successor_samples = 600
    total = first_samples + successor_samples
    blocks = [512] * (total // 512)
    if total % 512:
        blocks.append(total % 512)
    frames = [_frame(n, block=b, sample=7) for n, b in enumerate(blocks)]
    encoded = BytesIO(_source(frames, blocks))
    encoded.seek(11)
    remainder = first_samples % 512
    pcm = struct.pack("<hh", 7, 7) * remainder
    stream = FlacGaplessRun.from_continuous(encoded, (first_samples, successor_samples), (pcm,))
    split = first_samples // 512
    assert list(stream.iter_frames(0)) == frames[:split]
    assert list(stream.iter_frames(1)) == frames[split:]
    tail = stream.read_fallback_tail(0)
    if remainder:
        prefix = stream.metadata() + b"".join(frames[:split])
        fallback = FlacSeekIndex(BytesIO(prefix + tail))
        assert fallback.total_samples == first_samples
        assert fallback.frame_info(split).block_size == remainder
    else:
        assert tail == b""
    assert stream.read_fallback_tail(1) == b""
    assert stream.sample_counts == (first_samples, successor_samples)
    metadata = stream.metadata(combined_total=True)
    assert metadata[26:] == bytes(16)
    parsed = FlacSeekIndex(BytesIO(metadata + b"".join(frames)))
    assert parsed.total_samples == total
    assert int.from_bytes(stream.metadata()[18:26], "big") & ((1 << 36) - 1) == first_samples
    assert encoded.tell() == 11
    assert not encoded.closed


@pytest.mark.parametrize("counts", [(0, 512), (512, -1), (True, 512), (512.0, 512), (511, 512)])
def test_continuous_rejects_invalid_logical_counts(counts):
    with pytest.raises(FlacSeekError, match="sample counts"):
        FlacGaplessRun.from_continuous(BytesIO(_source([_frame(0), _frame(1)])), counts, (b"",))


def test_continuous_revalidates_encoded_source_after_indexing():
    encoded = BytesIO(_source([_frame(0), _frame(1), _frame(2, block=17)], [512, 512, 17]))
    stream = FlacGaplessRun.from_continuous(encoded, (529, 512), (bytes(68),))
    encoded.seek(-3, 2)
    encoded.write(b"\xff")
    with pytest.raises(FlacSeekError, match="integrity"):
        list(stream.iter_frames(1))


def test_continuous_index_limits_apply_to_encoded_source():
    with pytest.raises(FlacSeekError, match="frame count"):
        FlacGaplessRun.from_continuous(
            BytesIO(_source([_frame(0), _frame(1)])), (512, 512), (b"",), max_frames=1
        )


@pytest.mark.parametrize("continuous", [False, True])
def test_bad_crc_rejected_before_iteration(continuous):
    first = _source([_frame(0)])
    encoded = bytearray(_source([_frame(0), _frame(1)]))
    encoded[-1] ^= 1
    with pytest.raises(FlacSeekError, match="CRC16"):
        if continuous:
            FlacGaplessRun.from_continuous(BytesIO(encoded), (512, 512), (b"",))
        else:
            FlacGaplessRun.from_sources((BytesIO(first), BytesIO(encoded)))


def test_run_three_sources_reindexes_and_preserves_samples():
    sources = tuple(BytesIO(_source([_frame(0, sample=n)])) for n in range(3))
    run = FlacGaplessRun.from_sources(sources)
    frames = [frame for n in range(3) for frame in run.iter_frames(n)]
    parsed = FlacSeekIndex(BytesIO(run.metadata(combined_total=True) + b"".join(frames)))
    assert run.sample_counts == (512, 512, 512)
    assert parsed.total_samples == 1536
    assert parsed.frame_count == 3
    assert all(run.read_fallback_tail(n) == b"" for n in range(3))
    assert frames[-1].startswith(_header(2, 512))


def test_run_cumulative_boundary_fallback_verbatim_pcm():
    # The second fallback includes 17 samples from the preceding logical leg.
    counts = (529, 20, 600)
    blocks = [512, 512, 125]
    frames = [_frame(n, block=b) for n, b in enumerate(blocks)]
    pcm = tuple(bytes([n, 128, n + 1, 127]) * size for n, size in enumerate((17, 37)))
    run = FlacGaplessRun.from_continuous(BytesIO(_source(frames, blocks)), counts, pcm)
    assert list(run.iter_frames(0)) == frames[:1]
    assert list(run.iter_frames(1)) == []
    assert list(run.iter_frames(2)) == frames[1:]
    for track, size in enumerate((17, 37)):
        tail = run.read_fallback_tail(track)
        assert tail[:4] == b"\xff\xf8\x70\x10"
        assert tail[4] == 1
        assert int.from_bytes(tail[5:7], "big") + 1 == size
        assert tail[7] == crc8(tail[:7])
        assert crc16(tail) == 0
        assert tail[8] == tail[9 + size * 2] == 2
        assert tail[9 : 9 + size * 2] == bytes([128, track]) * size
        assert tail[10 + size * 2 : -2] == bytes([127, track + 1]) * size
    assert run.read_fallback_tail(2) == b""


@pytest.mark.parametrize("tails", [(b"", b""), (bytes(68), b"x"), (bytes(64), b"")])
def test_run_rejects_bad_fallback_lengths(tails):
    with pytest.raises(FlacSeekError, match="fallback PCM"):
        FlacGaplessRun.from_continuous(
            BytesIO(_source([_frame(0), _frame(1, block=17)], [512, 17])),
            (17, 512),
            tails,
        )


def test_run_rejects_partial_intermediate_source():
    with pytest.raises(FlacSeekError, match="block-aligned|fixed 512"):
        FlacGaplessRun.from_sources(
            tuple(BytesIO(_source([_frame(0, block=b)], [b])) for b in (512, 17, 512))
        )
