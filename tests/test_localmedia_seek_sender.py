"""Seek real sender state over in-memory transports and synthetic valid FLAC."""

from __future__ import annotations

import asyncio
from io import BytesIO
import struct
import threading

import pytest

from custom_components.playfi import localmedia as lm
from custom_components.playfi.flacseek import crc16

from .test_flacseek import _frame, _source
from .test_localmedia_sender import response
from .test_localmedia_sender import wire as wire  # noqa: F401


@pytest.fixture(autouse=True)
def _responsive_control_peer(monkeypatch):
    """Keep the peer responsive while executor work exceeds fixture read deadlines."""
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)


async def _until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


def _seek_requests(wire, transactions):
    """The captured peer requests bytes after seek; no seek response is invented."""
    reader, control, _, _, _ = wire
    answer = control.on_write
    transactions = iter(transactions)

    def on_write(raw):
        answer(raw)
        if lm._parse_frame(raw)["type"] == "phone-to-speaker-track-seek":
            for tid in next(transactions):
                reader.feed_data(
                    response("track-data-request", f"<transactionid>{tid}</transactionid>")
                )

    control.on_write = on_write


async def _start(wire, *, count=10, block=48000, body=None):
    encoded = [_frame(i, block, sample=i, body=body) for i in range(count)]
    data = _source(encoded, [block] * count)
    source = BytesIO(data)
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    wire[4]["requests"] = (len(data) + lm.CHUNK - 1) // lm.CHUNK
    task = asyncio.create_task(
        sender.play_flac(source, info=lm.read_flac(source), duration_ms=60000)
    )
    await _until(lambda: len(wire[2].data) == wire[4]["requests"])
    await _until(lambda: sender._track_ready.is_set())
    return sender, task, source, encoded


async def _close(sender, task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await sender.unpair()


def _acks(wire):
    return [f["payload"] for f in wire[3] if f["type"] == "phone-to-speaker-track-data-ack"]


def _track_write_counts(wire):
    """Independent keep-alive pulses do not constitute a track transition."""
    control = sum(f["type"] != "phone-to-speaker-keep-alive-pulse" for f in wire[3])
    return control, len(wire[2].data)


async def test_forward_and_backward_seek_reuse_buffered_connections_and_renumber_frames(wire):
    _seek_requests(wire, [[713], [29]])
    sender, playing, source, original = await _start(wire)
    reader, control, audio, frames, settings = wire
    try:
        assert source.tell() == len(_source(original, [48000] * 10))
        assert not playing.done() and not audio.closed
        await sender.seek(5.8)
        first = audio.data[-1]
        assert struct.unpack_from("<III", first, 24) == (1, 60000, 5000)
        expected = [_frame(10 + i, 48000, sample=5 + i) for i in range(5)]
        assert first[128:] == b"".join(expected)
        assert b"fLaC" not in first[128:]
        assert all(crc16(frame) == 0 for frame in expected)
        assert 5 <= sender.playback_position < 5.2
        await sender.seek(2.9)
        second = audio.data[-1]
        assert struct.unpack_from("<III", second, 24) == (1, 60000, 2000)
        assert second[128:] == b"".join(_frame(15 + i, 48000, sample=2 + i) for i in range(8))
        assert 2 <= sender.playback_position < 2.2
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "713", "29"]
        assert [int(ack["amount"]) for ack in _acks(wire)] == [len(chunk) for chunk in audio.data]
        assert settings["control_connections"] == len(settings["audio_writers"]) == 1
        assert sum(f["type"] == "phone-to-speaker-pairing-request" for f in frames) == 1
        assert not reader._eof and not control.closed and not audio.closed and sender.healthy
    finally:
        await _close(sender, playing)


async def test_seeked_tail_plays_to_its_remaining_duration_without_another_request(wire):
    _seek_requests(wire, [[901]])
    sender, playing, _, _ = await _start(wire)
    try:
        await sender.seek(8.1)
        assert not playing.done() and 8 <= sender.playback_position < 8.2
        # Reach the selected track's full lifetime without a wall-clock minute.
        sender._playback_started -= 52.1
        sender._notify_playback()
        await asyncio.wait_for(playing, 1)
        assert wire[2].closed and not wire[1].closed and sender.healthy
        assert sender.playback_position is None
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "901"]
    finally:
        await _close(sender, playing)


async def test_paused_seek_replaces_pending_target_but_defers_all_wire_until_play(wire):
    _seek_requests(wire, [[81]])
    sender, playing, _, _ = await _start(wire)
    seeking_states = []
    sender._on_progress = lambda: seeking_states.append(sender.seeking)
    try:
        await sender.pause()
        counts = _track_write_counts(wire)
        await sender.seek(7.7)
        await sender.seek(3.4)
        assert seeking_states and not any(seeking_states)
        assert sender.paused and sender.playback_position == pytest.approx(3, abs=1e-9)
        assert _track_write_counts(wire) == counts
        await asyncio.sleep(0.01)
        assert sender.playback_position == pytest.approx(3, abs=1e-9) and not playing.done()
        await sender.resume()
        assert any(seeking_states) and not seeking_states[-1]
        assert not sender.paused and 3 <= sender.playback_position < 3.2
        assert len(wire[2].data) == counts[1] + 1
        seeks = [f for f in wire[3] if f["type"] == "phone-to-speaker-track-seek"]
        assert len(seeks) == 1
        assert struct.unpack_from("<I", wire[2].data[-1], 32)[0] == 3000
        assert not any(f["type"] == "phone-to-speaker-track-resume" for f in wire[3])
    finally:
        await _close(sender, playing)


@pytest.mark.parametrize("position", [True, "1", float("nan"), float("inf"), -1, 10**400, 10])
async def test_invalid_seek_preserves_current_upload_clock_and_session(wire, position):
    sender, playing, _, _ = await _start(wire)
    try:
        before = sender.playback_position
        counts = _track_write_counts(wire)
        with pytest.raises(ValueError):
            await sender.seek(position)
        assert _track_write_counts(wire) == counts
        assert sender.healthy and not playing.done() and not wire[2].closed
        assert sender.playback_position >= before
    finally:
        await _close(sender, playing)


async def test_malformed_encoded_frames_leave_the_existing_track_playing(wire):
    sender, playing, source, _ = await _start(wire)
    try:
        source.seek(42)
        source.write(b"broken")
        source.seek(0, 2)
        counts = _track_write_counts(wire)
        with pytest.raises(ValueError):
            await sender.seek(3)
        assert _track_write_counts(wire) == counts
        assert sender.healthy and not playing.done() and sender.playback_position is not None
    finally:
        await _close(sender, playing)


async def test_seek_consumes_already_pending_request_without_dropping_its_transaction(wire):
    _seek_requests(wire, [[490], []])
    sender, playing, _, _ = await _start(wire)
    try:
        wire[0].feed_data(response("track-data-request", "<transactionid>802</transactionid>"))
        await _until(lambda: not sender._pending_requests.empty())
        await sender.seek(5)
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "802"]
        # The additional request remains valid for the next seek generation.
        await sender.seek(2)
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "802", "490"]
    finally:
        await _close(sender, playing)


async def test_multichunk_seek_preserves_each_arbitrary_request_id_and_exact_ack_amount(wire):
    _seek_requests(wire, [[1001, 4002]])
    body = (b"\x02" + bytes(1024)) * 2
    sender, playing, _, _ = await _start(wire, count=40, block=512, body=body)
    try:
        await sender.seek(512 / 48000)
        await _until(lambda: len(wire[2].data) == 4)
        post = wire[2].data[2:]
        assert len(post[0]) == lm.CHUNK
        expected = b"".join(_frame(40 + i, 512, body=body) for i in range(39))
        assert b"".join(post)[128:] == expected
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "1", "1001", "4002"]
        assert [int(ack["amount"]) for ack in _acks(wire)] == [len(chunk) for chunk in wire[2].data]
    finally:
        await _close(sender, playing)


@pytest.mark.parametrize("cancel", [False, True])
async def test_seek_without_a_fresh_request_fails_and_unpairs_cleanly(wire, monkeypatch, cancel):
    sender, playing, _, _ = await _start(wire)
    answer = wire[1].on_write

    def on_write(raw):
        answer(raw)
        if lm._parse_frame(raw)["type"] == "phone-to-speaker-track-seek":
            # Only missing post-seek requests get this short deadline. Indexing
            # and the live control peer retain their normal preparation budget.
            monkeypatch.setattr(lm, "REQUEST_TIMEOUT", 0.03)

    wire[1].on_write = on_write
    seek = asyncio.create_task(sender.seek(4))
    try:
        await _until(lambda: any(f["type"] == "phone-to-speaker-track-seek" for f in wire[3]))
        if cancel:
            seek.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else (ConnectionError, TimeoutError)):
            await seek
        assert not sender.healthy and sender.playback_position is None
        assert len(wire[2].data) == 1
        await asyncio.wait_for(asyncio.gather(playing, return_exceptions=True), 1)
    finally:
        seek.cancel()
        await asyncio.gather(seek, return_exceptions=True)
        await _close(sender, playing)
    assert wire[1].closed and wire[2].closed
    assert sender._rx_task is None and sender._keepalive_task is None


async def test_slow_seek_preflight_keeps_peer_alive_before_missing_request_deadline(
    wire, monkeypatch
):
    sender, playing, _, _ = await _start(wire)
    entered, release = threading.Event(), threading.Event()
    index = lm.FlacSeekIndex
    answer = wire[1].on_write
    seek_sent = asyncio.Event()

    def blocking_index(stream):
        entered.set()
        assert release.wait(2)
        return index(stream)

    def on_write(raw):
        answer(raw)
        if lm._parse_frame(raw)["type"] == "phone-to-speaker-track-seek":
            monkeypatch.setattr(lm, "REQUEST_TIMEOUT", 0.03)
            seek_sent.set()

    monkeypatch.setattr(lm, "FlacSeekIndex", blocking_index)
    wire[1].on_write = on_write
    seek = asyncio.create_task(sender.seek(4))
    try:
        await _until(entered.is_set)
        assert sender.seeking
        # Deliberately exceed the fixture's 100ms control-read timeout. Pulses
        # keep that peer responsive while the index executor is delayed.
        await asyncio.sleep(0.12)
        assert sender.healthy and not seek.done() and not seek_sent.is_set()
        assert sum(f["type"] == "phone-to-speaker-keep-alive-pulse" for f in wire[3]) >= 2
        assert lm.REQUEST_TIMEOUT == 0.1
        release.set()
        await asyncio.wait_for(seek_sent.wait(), 1)
        with pytest.raises((ConnectionError, TimeoutError)):
            await seek
        assert not sender.seeking
        assert not sender.healthy and len(wire[2].data) == 1
        await asyncio.wait_for(asyncio.gather(playing, return_exceptions=True), 1)
    finally:
        release.set()
        seek.cancel()
        await asyncio.gather(seek, return_exceptions=True)
        await _close(sender, playing)


async def test_cancelled_index_read_finishes_before_seek_returns_without_changing_audio(
    wire, monkeypatch
):
    sender, playing, source, _ = await _start(wire)
    entered, release = threading.Event(), threading.Event()
    index = lm.FlacSeekIndex

    def blocking_index(stream):
        entered.set()
        assert release.wait(2)
        return index(stream)

    monkeypatch.setattr(lm, "FlacSeekIndex", blocking_index)
    seek = asyncio.create_task(sender.seek(3))
    try:
        await _until(entered.is_set)
        seek.cancel()
        await asyncio.sleep(0)
        assert not seek.done() and not source.closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await seek
        assert sender.healthy and sender.playback_position is not None and not playing.done()
        assert len(wire[2].data) == 1
        assert not any(f["type"] == "phone-to-speaker-track-seek" for f in wire[3])
    finally:
        release.set()
        seek.cancel()
        await asyncio.gather(seek, return_exceptions=True)
        await _close(sender, playing)


async def test_seek_generation_discards_an_old_prefetched_chunk(wire, monkeypatch):
    body = (b"\x02" + bytes(1024)) * 2
    encoded = [_frame(i, 512, body=body) for i in range(40)]
    source = BytesIO(_source(encoded, [512] * 40))
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    wire[4]["requests"] = 2
    original_read = sender._read_audio
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def read(stream):
        nonlocal calls
        calls += 1
        chunk = await original_read(stream)
        if calls == 2:
            entered.set()
            await release.wait()
        return chunk

    monkeypatch.setattr(sender, "_read_audio", read)
    _seek_requests(wire, [[401]])
    answer = wire[1].on_write

    def on_write(raw):
        answer(raw)
        if lm._parse_frame(raw)["type"] == "phone-to-speaker-track-seek":
            release.set()

    wire[1].on_write = on_write
    playing = asyncio.create_task(
        sender.play_flac(source, info=lm.read_flac(source), duration_ms=60000)
    )
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await sender.seek(512 / 48000)
        await _until(lambda: len(wire[2].data) == 3)
        expected = b"".join(_frame(40 + i, 512, body=body) for i in range(39))
        assert b"".join(wire[2].data[1:])[128:] == expected
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "1", "401"]
        assert sender.healthy
    finally:
        release.set()
        await _close(sender, playing)


@pytest.mark.parametrize("paused", [False, True])
async def test_cached_regular_file_mutation_rejects_seek_before_clock_or_wire_changes(
    wire, tmp_path, paused
):
    path = tmp_path / "example.flac"
    encoded = _source([_frame(i, 48000, sample=i) for i in range(10)], [48000] * 10)
    path.write_bytes(encoded)
    source = path.open("rb")
    _seek_requests(wire, [[701]])
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    playing = asyncio.create_task(
        sender.play_flac(source, info=lm.read_flac(source), duration_ms=60000)
    )
    try:
        await _until(lambda: sender._track_ready.is_set())
        await sender.seek(6)
        assert sender._seek_index is not None
        if paused:
            await sender.pause()
        before = (
            sender._position_offset,
            sender._playback_started,
            sender._paused_at,
            sender._deferred_seek,
            sender._generation,
            sender._seek_reader,
        )
        counts = _track_write_counts(wire)
        with path.open("ab") as writer:
            writer.write(b"\x00")
        with pytest.raises(ValueError, match="changed"):
            await sender.seek(2)
        assert (
            sender._position_offset,
            sender._playback_started,
            sender._paused_at,
            sender._deferred_seek,
            sender._generation,
            sender._seek_reader,
        ) == before
        assert _track_write_counts(wire) == counts
        assert sender.paused is paused and sender.healthy and not playing.done()
    finally:
        await _close(sender, playing)
        source.close()


async def test_disconnect_during_indexing_delays_playback_owner_file_cleanup(wire, monkeypatch):
    sender, playing, source, _ = await _start(wire)
    entered, release = threading.Event(), threading.Event()
    index = lm.FlacSeekIndex

    def blocking_index(stream):
        entered.set()
        assert release.wait(2)
        assert not stream.closed
        return index(stream)

    async def owner():
        try:
            await playing
        finally:
            source.close()

    monkeypatch.setattr(lm, "FlacSeekIndex", blocking_index)
    owned = asyncio.create_task(owner())
    seek = asyncio.create_task(sender.seek(3))
    try:
        await _until(entered.is_set)
        wire[0].feed_eof()
        await _until(lambda: not sender.healthy)
        await _until(lambda: not sender._track_active)
        assert not playing.done() and not owned.done() and not seek.done()
        assert not source.closed
        release.set()
        results = await asyncio.wait_for(asyncio.gather(seek, owned, return_exceptions=True), 1)
        assert all(isinstance(result, ConnectionError) for result in results)
        assert source.closed and sender.playback_position is None
        assert not any(f["type"] == "phone-to-speaker-track-seek" for f in wire[3])
    finally:
        release.set()
        await _close(sender, playing)
        await asyncio.gather(seek, owned, return_exceptions=True)


async def test_backward_seek_prepared_across_eof_deadline_extends_the_active_track(
    wire, monkeypatch
):
    _seek_requests(wire, [[987]])
    sender, playing, _, _ = await _start(wire)
    entered, release = threading.Event(), threading.Event()
    index = lm.FlacSeekIndex

    def blocking_index(stream):
        entered.set()
        assert release.wait(2)
        return index(stream)

    monkeypatch.setattr(lm, "FlacSeekIndex", blocking_index)
    seek = asyncio.create_task(sender.seek(2))
    try:
        await _until(entered.is_set)
        sender._playback_started -= 61
        sender._notify_playback()
        await asyncio.sleep(0)
        assert not playing.done() and sender._transport_lock.locked()
        release.set()
        await asyncio.wait_for(seek, 1)
        assert not playing.done() and sender.healthy
        assert 2 <= sender.playback_position < 2.2
        assert [ack["transactionid"] for ack in _acks(wire)] == ["0", "987"]
    finally:
        release.set()
        seek.cancel()
        await asyncio.gather(seek, return_exceptions=True)
        await _close(sender, playing)


async def test_double_cancelled_index_retains_file_lock_until_owner_can_close_source(
    wire, monkeypatch
):
    sender, playing, source, _ = await _start(wire)
    entered, release = threading.Event(), threading.Event()
    index = lm.FlacSeekIndex

    def blocking_index(stream):
        entered.set()
        assert release.wait(2)
        assert not stream.closed
        return index(stream)

    async def owner():
        try:
            await playing
        finally:
            source.close()

    monkeypatch.setattr(lm, "FlacSeekIndex", blocking_index)
    owned = asyncio.create_task(owner())
    seek = asyncio.create_task(sender.seek(3))
    try:
        await _until(entered.is_set)
        seek.cancel()
        await asyncio.sleep(0)
        seek.cancel()
        playing.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert not seek.done() and sender._file_lock.locked()
        assert not playing.done() and not owned.done() and not source.closed
        release.set()
        results = await asyncio.wait_for(asyncio.gather(seek, owned, return_exceptions=True), 1)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        assert source.closed and not sender._file_lock.locked()
        assert len(wire[2].data) == 1
    finally:
        release.set()
        await asyncio.gather(seek, owned, return_exceptions=True)
        await _close(sender, playing)


@pytest.mark.parametrize("rewritten", [False, True])
async def test_double_cancelled_audio_read_keeps_owner_source_open_until_worker_finishes(
    wire, monkeypatch, rewritten
):
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(lm, "REQUEST_TIMEOUT", 1)
    seek = None
    if rewritten:
        _seek_requests(wire, [[650]])
        sender, playing, source, _ = await _start(wire)
        read = lm._SeekFrames.read

        def blocking_read(reader, size):
            entered.set()
            assert release.wait(2)
            assert not source.closed
            return read(reader, size)

        monkeypatch.setattr(lm._SeekFrames, "read", blocking_read)
        seek = asyncio.create_task(sender.seek(4))
    else:

        class BlockingSource(BytesIO):
            block = False

            def read(self, size=-1):
                if self.block:
                    entered.set()
                    assert release.wait(2)
                    assert not self.closed
                return super().read(size)

        source = BlockingSource(_source([_frame(i, 48000) for i in range(10)], [48000] * 10))
        info = lm.read_flac(source)
        source.block = True
        sender = lm.LocalMediaSender("example.invalid")
        await sender.connect()
        playing = asyncio.create_task(sender.play_flac(source, info=info, duration_ms=60000))

    async def owner():
        try:
            await playing
        finally:
            source.close()

    owned = asyncio.create_task(owner())
    try:
        await _until(entered.is_set)
        playing.cancel()
        await asyncio.sleep(0)
        playing.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert not playing.done() and not owned.done()
        assert sender._file_lock.locked() and not source.closed
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owned, 1)
        if seek is not None:
            result = await asyncio.wait_for(asyncio.gather(seek, return_exceptions=True), 1)
            assert isinstance(result[0], ConnectionError)
        assert source.closed and not sender._file_lock.locked()
    finally:
        release.set()
        await _close(sender, playing)
        await asyncio.gather(owned, *([seek] if seek else []), return_exceptions=True)
