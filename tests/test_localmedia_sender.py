"""Exercise the actual sender against in-memory transports, without speaker traffic."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from io import BytesIO
import struct
from unittest.mock import Mock

import pytest

from custom_components.playfi import localmedia as lm
from custom_components.playfi.flacgapless import FlacGaplessRun

from .test_flacseek import _frame, _source
from .test_localmedia import _flac_with_streaminfo


def response(event, payload=""):
    return lm._frame(f"speaker-to-phone-{event}", payload)


class Writer:
    def __init__(self, on_write=None):
        self.data = []
        self.closed = False
        self.on_write = on_write

    def write(self, data):
        self.data.append(data)
        if self.on_write:
            self.on_write(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


@pytest.fixture
async def wire(monkeypatch):
    reader = asyncio.StreamReader()
    audio = Writer()
    frames = []
    settings = {"pair": "granted", "metadata": True, "data": True, "acks": 0, "link": "granted"}
    settings["audio_writers"] = []
    settings["control_connections"] = 0

    def answer(raw):
        frame = lm._parse_frame(raw)
        frames.append(frame)
        kind = frame["type"].removeprefix("phone-to-speaker-")
        if reader._eof:
            return
        if kind == "pairing-request":
            raw = response("pairing-response", f"<pairingresult>{settings['pair']}</pairingresult>")
            reader.feed_data(raw[:20])
            reader.feed_data(raw[20:])
        if kind == "track-changed":
            settings["acks"] = 0
            if settings["metadata"]:
                reader.feed_data(response("track-metadata-request"))
        if kind in ("link-device", "unlink-device"):
            deviceid = frame["payload"]["deviceid"]
            default = settings.get(kind.removesuffix("-device"), "granted")
            result = settings.get((kind, deviceid), default)
            if result is not None:
                reader.feed_data(
                    response(
                        f"{kind}-response",
                        f"<deviceid>{deviceid}</deviceid><errorcode>{result}</errorcode>",
                    )
                )
        if kind == "track-metadata" and settings["data"]:
            reader.feed_data(response("track-data-request", "<transactionid>0</transactionid>"))
        if kind == "track-data-ack":
            settings["acks"] += 1
            # Queue only the number of requests the test needs. EOF must not
            # depend on the speaker sending one more request after the last chunk.
            if settings["acks"] < settings.get("requests", 1):
                reader.feed_data(
                    response(
                        "track-data-request", f"<transactionid>{settings['acks']}</transactionid>"
                    )
                )
        if kind == "keep-alive-pulse":
            reader.feed_data(response("keep-alive-response"))
        if kind in ("control-track-pause", "track-resume"):
            action = "pause" if kind == "control-track-pause" else "resume"
            result = settings.get(action, "success")
            if result is not None:
                reader.feed_data(
                    response(f"track-{action}-response", f"<errorcode>{result}</errorcode>")
                )

    control = Writer(answer)

    async def connect(host, port, **kwargs):
        assert host == "example.invalid"
        if port == lm.CONTROL_PORT:
            settings["control_connections"] += 1
            return reader, control
        assert port == lm.STREAM_PORT
        writer = Writer() if settings["audio_writers"] else audio
        settings["audio_writers"].append(writer)
        return asyncio.StreamReader(), writer

    monkeypatch.setattr(lm.asyncio, "open_connection", connect)
    monkeypatch.setattr(lm, "IO_TIMEOUT", 0.1)
    monkeypatch.setattr(lm, "REQUEST_TIMEOUT", 0.1)
    return reader, control, audio, frames, settings


def source():
    data = _flac_with_streaminfo(512, 512, 44100, 2, 16, 44100) + b"a" * lm.CHUNK
    stream = BytesIO(data)
    return stream, lm.read_flac(stream), data


async def test_resync_reports_update_the_session_diagnostic(wire):
    reader, *_ = wire
    changed = asyncio.Event()
    sender = lm.LocalMediaSender("example.invalid", on_progress=changed.set)
    await sender.connect()
    try:
        assert sender.resync_status == lm.ResyncStatus()
        started = datetime.now(UTC)
        reader.feed_data(response("keep-alive-response"))
        reader.feed_data(
            response("report-error-resync", "<networkperformance>1,0,0</networkperformance>")
        )
        await asyncio.wait_for(changed.wait(), 1)
        first_report = sender.resync_status
        assert first_report.count == 1
        assert started <= first_report.last_reported_at <= datetime.now(UTC)
        changed.clear()
        reader.feed_data(response("report-error-resync"))
        await asyncio.wait_for(changed.wait(), 1)
        assert sender.resync_status.count == 2
        assert sender.resync_status.last_reported_at >= first_report.last_reported_at
        assert sender.healthy
    finally:
        await sender.unpair()


async def test_pump_headers_ack_sizes_and_no_extra_eof_request(wire):
    _, control, audio, frames, settings = wire
    settings["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    stream, info, data = source()
    await sender.play_flac(stream, info=info, duration_ms=1)
    sent = b"".join(audio.data)
    assert sent[128:] == data
    acks = [f["payload"] for f in frames if f["type"].endswith("track-data-ack")]
    assert acks == [
        {"protocolversion": "1.1", "amount": str(lm.CHUNK + 128), "transactionid": "0"},
        {"protocolversion": "1.1", "amount": "42", "transactionid": "1"},
    ]
    assert audio.closed and not control.closed
    transport_and_ack = [
        (f["type"], f["payload"].get("transport"))
        for f in frames
        if f["type"].endswith(("report-transport-control", "track-data-ack"))
    ]
    assert transport_and_ack[:3] == [
        ("phone-to-speaker-report-transport-control", "3"),
        ("phone-to-speaker-track-data-ack", None),
        ("phone-to-speaker-report-transport-control", "1"),
    ]
    await sender.unpair()
    assert control.closed
    assert sender._rx_task is None and sender._keepalive_task is None
    await sender.unpair()  # idempotent


@pytest.mark.parametrize("continue_pair", [True, False])
@pytest.mark.parametrize("partial_first", [False, True])
@pytest.mark.parametrize("first_position", [0.0, 37.5])
async def test_gapless_pair_uses_one_audio_connection_and_receiver_boundaries(
    wire, continue_pair, partial_first, first_position
):
    reader, control, audio, frames, settings = wire
    prefix = _frame(0, sample=11)
    if partial_first:
        sources = (
            BytesIO(
                _source(
                    [prefix, _frame(1, sample=31), _frame(2, block=17, sample=32)], [512, 512, 17]
                )
            ),
        )
        stream = FlacGaplessRun.from_continuous(sources[0], (529, 512), (b"\x1f\x00" * 34,))
    else:
        sources = (BytesIO(_source([prefix])), BytesIO(_source([_frame(0, sample=21)])))
        stream = FlacGaplessRun.from_sources(sources)
    first_ms, successor_ms = (count * 1000 // stream.sample_rate for count in stream.sample_counts)
    sender = lm.LocalMediaSender("example.invalid")
    advance = Mock()

    async def ack_count(count):
        async with asyncio.timeout(1):
            while settings["acks"] < count:
                await asyncio.sleep(0)

    def request(number):
        reader.feed_data(response("track-data-request", f"<transactionid>{number}</transactionid>"))

    await sender.connect()
    sender._av_latency = 0.05
    try:
        async with asyncio.TaskGroup() as group:
            playback = group.create_task(
                sender.play_gapless_run(
                    stream,
                    (lm.GaplessTrack("A"), lm.GaplessTrack("B")),
                    first_position=first_position,
                    commit=lambda _index: continue_pair,
                    on_track=advance,
                )
            )
            await ack_count(1)
            assert sender.playback_position == pytest.approx(
                first_position + sender._playback_elapsed(), abs=0.01
            )
            assert sender._playback_elapsed() < 1
            request(1)
            await ack_count(2)
            assert len(audio.data) == 1
            reader.feed_data(response("track-nearly-finished", "<trackid>1</trackid>"))
            request(2)
            await ack_count(3)
            advance.assert_not_called()
            if continue_pair:
                reader.feed_data(response("new-track-detected", "<trackid>4</trackid>"))
                reader.feed_data(response("track-nearly-finished", "<trackid>4</trackid>"))
                request(3)
                await ack_count(4)
                assert sender.playback_position < 1
                assert sender._gapless_first_position == 0
        assert playback.result() is lm.PlayResult.TAIL_ELAPSED
        assert sender.playback_position is None
        assert sender._gapless_first_position == 0
        assert len(settings["audio_writers"]) == settings["control_connections"] == 1
        expected = [lm.build_stream_header(1, first_ms) + stream.metadata() + prefix]
        if continue_pair:
            expected.append(
                lm.build_stream_header(4, successor_ms) + b"".join(stream.iter_frames(1))
            )
            advance.assert_called_once_with(1)
        else:
            advance.assert_not_called()
        end = lm.build_stream_header(0xFFFFFFFF, 0)
        expected.append(end if continue_pair else stream.read_fallback_tail(0) + end)
        assert audio.data == expected
        assert [
            (frame["payload"]["transactionid"], int(frame["payload"]["amount"]))
            for frame in frames
            if frame["type"].endswith("track-data-ack")
        ] == [("0", len(expected[0])), ("1", 0)] + [
            (str(index), len(value)) for index, value in enumerate(expected[1:], 2)
        ]
        assert sum(frame["type"].endswith("track-changed") for frame in frames) == 1
        assert [
            (frame["payload"]["trackname"], frame["payload"]["duration"])
            for frame in frames
            if frame["type"].endswith("update-metadata-request")
        ] == [("A", "0")] + ([("B", str(successor_ms))] if continue_pair else [])
        assert audio.closed and not control.closed
        assert all(not source.closed for source in sources)
    finally:
        await sender.unpair()


async def test_gapless_boundary_waits_for_buffered_audio_past_request_timeout(monkeypatch):
    monkeypatch.setattr(lm, "REQUEST_TIMEOUT", 0.02)
    sender = lm.LocalMediaSender("example.invalid")
    sender._playback_started = asyncio.get_running_loop().time()
    sender._gapless_nearly_finished = 1
    boundary = asyncio.create_task(sender._gapless_boundary_request(1, 0.5))
    try:
        await asyncio.sleep(0.06)
        assert not boundary.done()
        sender._pending_requests.put_nowait(42)
        sender._notify_playback()
        assert await asyncio.wait_for(boundary, 0.5) == 42
    finally:
        if not boundary.done():
            boundary.cancel()
        await asyncio.gather(boundary, return_exceptions=True)


@pytest.mark.parametrize("reject_third", [False, True])
async def test_album_gapless_uses_one_socket_and_commits_each_successor(
    wire, reject_third, monkeypatch
):
    monkeypatch.setattr(lm, "REQUEST_TIMEOUT", 1.0)
    reader, _, audio, frames, settings = wire
    sources = tuple(BytesIO(_source([_frame(0, sample=i)])) for i in range(3))
    stream = FlacGaplessRun.from_sources(sources)
    sender = lm.LocalMediaSender("example.invalid")
    advances = []
    commits = []

    def commit(index):
        commits.append(index)
        return index != 2 or not reject_third

    async def ack_count(count):
        async with asyncio.timeout(1):
            while settings["acks"] < count:
                await asyncio.sleep(0)

    def event(kind, track):
        reader.feed_data(response(kind, f"<trackid>{track}</trackid>"))

    await sender.connect()
    sender._av_latency = 0.1
    try:
        async with asyncio.TaskGroup() as group:
            playback = group.create_task(
                sender.play_gapless_run(
                    stream,
                    tuple(lm.GaplessTrack(title) for title in ("A", "B", "C")),
                    commit=commit,
                    on_track=advances.append,
                )
            )
            await ack_count(1)
            for index in range(2 if reject_third else 3):
                assert advances == list(range(1, index))
                track = 1 + 3 * index
                if index:
                    event("new-track-detected", track)
                event("track-nearly-finished", track)
                reader.feed_data(
                    response("track-data-request", f"<transactionid>{index + 1}</transactionid>")
                )
                await ack_count(index + 2)
        assert playback.result() is lm.PlayResult.TAIL_ELAPSED
        assert commits == [1, 2]
        assert advances == ([1] if reject_third else [1, 2])
        assert len(settings["audio_writers"]) == 1
        assert [struct.unpack_from("<I", data, 24)[0] for data in audio.data] == (
            [1, 4, 0xFFFFFFFF] if reject_third else [1, 4, 7, 0xFFFFFFFF]
        )
        titles = [
            frame["payload"]["trackname"]
            for frame in frames
            if frame["type"].endswith("update-metadata-request")
        ]
        assert titles == (["A", "B"] if reject_third else ["A", "B", "C"])
    finally:
        await sender.unpair()


async def test_gapless_single_track_suffix_restarts_with_fresh_headers(wire):
    reader, _, audio, _, settings = wire
    stream = FlacGaplessRun.from_sources((BytesIO(_source([_frame(0)])),))
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0.02
    duration_ms = stream.sample_counts[0] * 1000 // stream.sample_rate
    try:
        for expected_id in (1, 2):
            playback = asyncio.create_task(
                sender.play_gapless_run(stream, (lm.GaplessTrack("Suffix"),), first_position=42.0)
            )
            try:
                await asyncio.wait_for(sender._track_ready.wait(), 1)
                writer = settings["audio_writers"][-1]
                assert writer.data[0] == (
                    lm.build_stream_header(expected_id, duration_ms)
                    + stream.metadata()
                    + b"".join(stream.iter_frames(0))
                )
                assert sender.playback_position == pytest.approx(
                    42.0 + sender._playback_elapsed(), abs=0.01
                )
                assert sender._position_offset == 0
                assert sender._duration_ms == duration_ms
                reader.feed_data(
                    response("new-track-detected", f"<trackid>{expected_id}</trackid>")
                )
                reader.feed_data(
                    response("track-nearly-finished", f"<trackid>{expected_id}</trackid>")
                )
                if expected_id == 2:
                    reader.feed_data(response("new-track-detected", "<trackid>1</trackid>"))
                    reader.feed_data(response("track-nearly-finished", "<trackid>1</trackid>"))
                reader.feed_data(response("track-data-request", "<transactionid>1</transactionid>"))
                assert await asyncio.wait_for(playback, 1) is lm.PlayResult.TAIL_ELAPSED
                assert writer.data[-1] == lm.build_stream_header(0xFFFFFFFF, 0)
                assert sender._gapless_detected == expected_id
                assert sender.playback_position is None
                assert sender._gapless_first_position == 0
            finally:
                if not playback.done():
                    playback.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await playback
        assert len(settings["audio_writers"]) == 2
        assert audio.closed
    finally:
        await sender.unpair()


async def test_track_details_wait_for_first_data_request(wire):
    reader, _, _, frames, settings = wire
    settings["data"] = False
    settings["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    stream, info, _ = source()
    task = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=1))
    async with asyncio.timeout(1):
        while not any(f["type"].endswith("track-metadata") for f in frames):
            await asyncio.sleep(0)
    # Give the sender time to run on. It must wait for the speaker's readiness
    # request instead of sending the human-readable track details immediately.
    for _ in range(5):
        await asyncio.sleep(0)
    assert not any(f["type"].endswith("update-metadata-request") for f in frames)
    reader.feed_data(response("track-data-request", "<transactionid>0</transactionid>"))
    await task
    assert any(f["type"].endswith("update-metadata-request") for f in frames)
    await sender.unpair()


async def test_control_stays_paired_after_upload_until_playback_tail(wire):
    _, control, audio, _, settings = wire
    settings["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=60000))
    async with asyncio.timeout(1):
        while len(audio.data) < 2:
            await asyncio.sleep(0)
    assert not playing.done() and sender.paired and not control.closed and not audio.closed
    playing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await playing
    await sender.unpair()
    assert control.closed


async def _start_track(wire, monkeypatch, *, requests=2, duration_ms=100, linked_devices=()):
    """Start a real sender and keep its control peer responsive during pauses."""
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    wire[4]["requests"] = requests
    sender = lm.LocalMediaSender("example.invalid", linked_devices=linked_devices)
    await sender.connect()
    sender._av_latency = 0
    stream, info, _ = source()
    task = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=duration_ms))
    await asyncio.wait_for(sender._track_ready.wait(), 1)
    return sender, task


async def _start_reporting_track(wire, monkeypatch):
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    wire[4]["requests"] = 2
    reports = []

    def report():
        reports.append((sender.playback_position, sender.paused))

    sender = lm.LocalMediaSender("example.invalid", on_progress=report)
    await sender.connect()
    sender._av_latency = 0
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=60000))
    async with asyncio.timeout(1):
        while len(wire[2].data) < 2:
            await asyncio.sleep(0)
    return sender, playing, reports


async def test_progress_reports_lifecycle_not_chunks_or_keepalives(wire, monkeypatch):
    sender, playing, reports = await _start_reporting_track(wire, monkeypatch)
    try:
        # Two chunks were requested/acknowledged, but only startup and initial
        # audio readiness notify the owner. Upload EOF retains the clock.
        assert reports[0] == (None, False)
        assert len(reports) == 2 and reports[-1][0] is not None
        assert sender.playback_position is not None and sender.healthy
        await sender.pause()
        frozen = sender.playback_position
        assert reports[-1] == (frozen, True)
        count = len(reports)
        await asyncio.sleep(0.03)
        await sender.pause()  # Idempotence also avoids an unnecessary state write.
        assert sender.playback_position == frozen and len(reports) == count
        await sender.resume()
        assert reports[-1][1] is False
        assert reports[-1][0] >= frozen
        assert len(reports) == count + 1
        playing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await playing
        assert reports[-1] == (None, False)
        assert sender.playback_position is None and sender.healthy
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()
    assert sender.playback_position is None


async def test_progress_waits_until_initial_audio_transport_is_accepted(wire, monkeypatch):
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    wire[4]["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    assert sender.playback_position is None
    entered, release = asyncio.Event(), asyncio.Event()
    original = sender._send

    async def delayed_start(frame):
        parsed = lm._parse_frame(frame)
        if (
            parsed["type"].endswith("report-transport-control")
            and parsed["payload"]["transport"] == "1"
        ):
            entered.set()
            await release.wait()
        await original(frame)

    monkeypatch.setattr(sender, "_send", delayed_start)
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=60000))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert sender._playback_started is None and wire[2].data
        assert sender.playback_position is None
        release.set()
        await asyncio.wait_for(sender._track_ready.wait(), 1)
        assert sender.playback_position is not None
    finally:
        release.set()
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_failed_session_clears_progress_before_owner_cleanup(wire, monkeypatch):
    sender, playing, reports = await _start_reporting_track(wire, monkeypatch)
    try:
        sender._fail(ConnectionError("example control failure"))
        # _fail also sets readiness to wake waiters. That must never make a
        # failed track look ready for a progress estimate.
        assert sender._track_ready.is_set()
        assert sender.playback_position is None and reports[-1][0] is None
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(playing, 1)
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_rejected_transport_publishes_previous_progress_state(wire, monkeypatch, action):
    sender, playing, reports = await _start_reporting_track(wire, monkeypatch)
    try:
        if action == "resume":
            await sender.pause()
        before = sender.playback_position
        wire[4][action] = "denied"
        count = len(reports)
        with pytest.raises(ValueError):
            await getattr(sender, action)()
        assert len(reports) == count + 1
        position, paused = reports[-1]
        assert paused == (action == "resume")
        assert position == before if paused else position >= before
        assert sender.healthy
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_replacement_resets_public_progress_on_reused_sender(wire, monkeypatch):
    sender, playing, reports = await _start_reporting_track(wire, monkeypatch)
    try:
        # Advance the sender's monotonic origin without a long real-time sleep.
        sender._playback_started -= 20
        await sender.pause()
        assert sender.playback_position >= 20
        playing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await playing
        assert sender.playback_position is None
        count = len(reports)
        stream, info, _ = source()
        playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=60000))
        async with asyncio.timeout(1):
            while len(reports) < count + 2:
                await asyncio.sleep(0)
        assert reports[count] == (None, False)
        assert 0 <= reports[count + 1][0] < 1
        assert wire[4]["control_connections"] == 1
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_pause_extends_buffered_tail_past_original_ending(wire, monkeypatch):
    _, control, audio, frames, _ = wire
    sender, playing = await _start_track(wire, monkeypatch)
    try:
        async with asyncio.timeout(1):
            while len(audio.data) < 2:
                await asyncio.sleep(0)
        await sender.pause()
        elapsed = sender._playback_elapsed()
        await sender.pause()  # Idempotent, no duplicate remote command.
        await asyncio.sleep(0.2)  # Longer than both track duration and request timeout.
        assert sender.paused and sender.healthy and not playing.done()
        assert sender._playback_elapsed() == elapsed
        assert not audio.closed and not control.closed
        assert any(f["type"].endswith("keep-alive-pulse") for f in frames)
        await sender.resume()
        await sender.resume()
        await asyncio.wait_for(playing, 1)
        kinds = [f["type"].removeprefix("phone-to-speaker-") for f in frames]
        assert kinds.count("control-track-pause") == 1
        assert kinds.count("track-resume") == 1
        assert [
            f["payload"]["transport"]
            for f in frames
            if f["type"].endswith("report-transport-control")
        ] == ["3", "1"]
        assert not sender.paused and sender.healthy
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_pause_holds_data_and_suspends_request_timeout(wire, monkeypatch):
    reader, _, audio, _, _ = wire
    sender, playing = await _start_track(wire, monkeypatch, requests=1, duration_ms=1)
    try:
        await sender.pause()
        # A pending request may arrive after the pause reply. Retain it until resume.
        reader.feed_data(response("track-data-request", "<transactionid>1</transactionid>"))
        await asyncio.sleep(0.2)
        assert len(audio.data) == 1 and not audio.closed
        assert not playing.done() and sender.healthy
        await sender.resume()
        await asyncio.wait_for(playing, 1)
        assert len(audio.data) == 2 and audio.closed
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_missing_data_still_times_out_while_playing(wire, monkeypatch):
    sender, playing = await _start_track(wire, monkeypatch, requests=1)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(playing, 1)
    finally:
        await sender.unpair()


@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_transport_rejection_preserves_previous_clock_state(wire, monkeypatch, action):
    sender, playing = await _start_track(wire, monkeypatch, duration_ms=60000)
    try:
        if action == "resume":
            await sender.pause()
        wire[4][action] = "denied"
        with pytest.raises(ValueError, match="refused"):
            await getattr(sender, action)()
        assert sender.paused == (action == "resume")
        assert sender.healthy and not playing.done()
        assert sender._transport_waiter is None
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


@pytest.mark.parametrize("action", ["pause", "resume"])
@pytest.mark.parametrize("reply", [None, ""])
async def test_missing_transport_response_fails_session(wire, monkeypatch, action, reply):
    sender, playing = await _start_track(wire, monkeypatch, duration_ms=60000)
    try:
        if action == "resume":
            await sender.pause()
        wire[4][action] = reply
        with pytest.raises(TimeoutError if reply is None else ConnectionError):
            await getattr(sender, action)()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(playing, 1)
        assert not sender.healthy and sender._transport_waiter is None
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


@pytest.mark.parametrize("buffered", [False, True])
async def test_disconnect_unblocks_paused_track(wire, monkeypatch, buffered):
    sender, playing = await _start_track(
        wire, monkeypatch, requests=2 if buffered else 1, duration_ms=60000
    )
    try:
        if buffered:
            async with asyncio.timeout(1):
                while len(wire[2].data) < 2:
                    await asyncio.sleep(0)
        await sender.pause()
        wire[0].feed_eof()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(playing, 1)
    finally:
        await sender.unpair()


async def test_cancel_paused_track_and_replace_on_same_session(wire, monkeypatch):
    sender, playing = await _start_track(wire, monkeypatch, requests=1, duration_ms=60000)
    try:
        await sender.pause()
        playing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await playing
        assert not sender.paused and sender.healthy
        wire[4]["requests"] = 2
        stream, info, data = source()
        await asyncio.wait_for(sender.play_flac(stream, info=info, duration_ms=1), 1)
        assert b"".join(wire[4]["audio_writers"][1].data)[128:] == data
        assert wire[4]["control_connections"] == 1
    finally:
        await sender.unpair()


async def test_pause_waits_for_initial_audio_readiness(wire, monkeypatch):
    reader, _, _, frames, settings = wire
    settings.update(data=False, requests=2)
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info))
    pausing = asyncio.create_task(sender.pause())
    try:
        async with asyncio.timeout(1):
            while not any(f["type"].endswith("track-metadata") for f in frames):
                await asyncio.sleep(0)
        assert not pausing.done()
        reader.feed_data(response("track-data-request", "<transactionid>0</transactionid>"))
        await asyncio.wait_for(pausing, 1)
        assert sender.paused
    finally:
        pausing.cancel()
        playing.cancel()
        await asyncio.gather(pausing, playing, return_exceptions=True)
        await sender.unpair()


@pytest.mark.parametrize("stage", ["request", "tail"])
async def test_pause_wins_timeout_delivery_race(wire, monkeypatch, stage):
    """A timeout already being delivered must reinspect a concurrent Pause."""
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._track_active = True
    sender._track_ready.set()
    sender._playback_started = asyncio.get_running_loop().time()
    target_event = sender._playback_changed
    real_wait_for = asyncio.wait_for
    raced = asyncio.Event()

    async def deliver_timeout_after_pause(awaitable, timeout):
        # Intercept only the playback wait, leaving RX and control reply waits real.
        frame = getattr(awaitable, "cr_frame", None)
        if frame is not None and frame.f_locals.get("self") is target_event:
            awaitable.close()
            await sender.pause()
            raced.set()
            raise TimeoutError
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(lm.asyncio, "wait_for", deliver_timeout_after_pause)
    waiting = asyncio.create_task(
        sender._next_request() if stage == "request" else sender._wait_playback_tail(0.01)
    )
    try:
        await asyncio.wait_for(raced.wait(), 1)
        for _ in range(5):
            await asyncio.sleep(0)
        assert sender.paused and not waiting.done()
        if stage == "request":
            wire[0].feed_data(response("track-data-request", "<transactionid>7</transactionid>"))
            sender._accept_data_requests = True
        await sender.resume()
        result = await asyncio.wait_for(waiting, 1)
        assert result == (7 if stage == "request" else lm.PlayResult.TAIL_ELAPSED)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await sender.unpair()


@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_cancel_unacknowledged_transport_fails_and_releases_session(
    wire, monkeypatch, action
):
    sender, playing = await _start_track(wire, monkeypatch, requests=1, duration_ms=60000)
    control_task = None
    try:
        if action == "resume":
            await sender.pause()
        wire[4][action] = None
        control_task = asyncio.create_task(getattr(sender, action)())
        async with asyncio.timeout(1):
            while sender._transport_waiter is None:
                await asyncio.sleep(0)
        control_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await control_task
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(playing, 1)
        assert not sender.healthy and sender._transport_waiter is None
    finally:
        if control_task is not None:
            control_task.cancel()
        playing.cancel()
        await asyncio.gather(
            playing, *([control_task] if control_task else []), return_exceptions=True
        )
        await sender.unpair()
    assert wire[1].closed and wire[2].closed
    assert sender._rx_task is None and sender._keepalive_task is None


async def test_change_linked_devices_reuses_running_track_and_sockets(wire, monkeypatch):
    reader, _, audio, frames, settings = wire
    sender, playing = await _start_track(
        wire, monkeypatch, duration_ms=60000, linked_devices=(("old", 20),)
    )
    changing = None
    try:
        settings["unlink"] = None
        start = len(frames)
        changing = asyncio.create_task(sender.change_linked_devices((("new", 30),)))
        async with asyncio.timeout(1):
            while not any(f["type"].endswith("unlink-device") for f in frames[start:]):
                await asyncio.sleep(0)
        reader.feed_data(
            response(
                "link-device-response", "<deviceid>old</deviceid><errorcode>granted</errorcode>"
            )
        )
        await sender.pause()  # Membership ACKs do not hold the transport lock.
        assert sender.linked_devices == (("old", 20),)
        assert not changing.done()
        reader.feed_data(
            response(
                "unlink-device-response", "<deviceid>old</deviceid><errorcode>granted</errorcode>"
            )
        )
        await changing
        await sender.resume()
        assert sender.linked_devices == (("new", 30),)
        membership = [f for f in frames[start:] if f["type"].endswith("link-device")]
        assert [f["type"] for f in membership] == [
            "phone-to-speaker-link-device",
            "phone-to-speaker-unlink-device",
        ]
        assert membership[0]["payload"]["volume"] == "30"
        assert membership[1]["payload"] == {
            "deviceid": "old",
            "protocolversion": lm.PROTOCOL_VERSION,
        }
        await sender.change_linked_devices((("new", 30),))
        assert len([f for f in frames[start:] if f["type"].endswith("link-device")]) == 2
        assert settings["control_connections"] == 1 and settings["audio_writers"] == [audio]
        assert sender.healthy and not audio.closed and not playing.done()
        assert len([f for f in frames if f["type"].endswith("track-changed")]) == 1
    finally:
        if changing is not None:
            changing.cancel()
            await asyncio.gather(changing, return_exceptions=True)
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


@pytest.mark.parametrize(
    "reply,rollback_reply,error",
    [
        ("denied", "granted", lm.PairingError),
        ("denied", "denied", ConnectionError),
        (None, "granted", TimeoutError),
    ],
)
async def test_change_linked_devices_rolls_back_partial_grants(
    wire, monkeypatch, reply, rollback_reply, error
):
    _, _, _, frames, settings = wire
    sender, playing = await _start_track(
        wire, monkeypatch, duration_ms=60000, linked_devices=(("old", 20),)
    )
    try:
        settings[("link-device", "denied")] = reply
        settings[("unlink-device", "granted")] = rollback_reply
        start = len(frames)
        with pytest.raises(error):
            await sender.change_linked_devices((("denied", 30), ("granted", 25)))
        membership = [f for f in frames[start:] if f["type"].endswith("link-device")]
        assert [(f["type"], f["payload"]["deviceid"]) for f in membership] == [
            ("phone-to-speaker-link-device", "denied"),
            ("phone-to-speaker-link-device", "granted"),
            ("phone-to-speaker-unlink-device", "old"),
            ("phone-to-speaker-unlink-device", "granted"),
            ("phone-to-speaker-link-device", "old"),
        ]
        assert membership[-1]["payload"]["volume"] == "20"
        assert sender.linked_devices == (("old", 20),) and not sender._link_waiters
        assert sender.healthy is (error is lm.PairingError)
        if sender.healthy:
            assert not playing.done()
        else:
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(playing, 1)
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_cancel_unacknowledged_membership_marks_session_unusable(wire, monkeypatch):
    sender, playing = await _start_track(wire, monkeypatch, duration_ms=60000)
    wire[4]["link"] = None
    changing = asyncio.create_task(sender.change_linked_devices((("new", 30),)))
    try:
        async with asyncio.timeout(1):
            while not any(f["type"].endswith("link-device") for f in wire[3]):
                await asyncio.sleep(0)
        changing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await changing
        assert not sender.healthy and not sender._link_waiters and not sender.linked_devices
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(playing, 1)
    finally:
        changing.cancel()
        playing.cancel()
        await asyncio.gather(changing, playing, return_exceptions=True)
        await sender.unpair()


async def test_stereo_follower_linked_before_track_setup(wire):
    _, control, audio, frames, settings = wire
    settings["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid", linked_devices=(("example-right", 10),))
    await sender.connect()
    sender._av_latency = 0
    stream, info, _ = source()
    await sender.play_flac(stream, info=info, duration_ms=1)
    kinds = [frame["type"].removeprefix("phone-to-speaker-") for frame in frames]
    assert kinds[:4] == ["pairing-request", "switch-audio-input", "link-device", "track-changed"]
    link = frames[2]["payload"]
    assert link == {
        "protocolversion": "1.1",
        "deviceid": "example-right",
        "volume": "10",
        "volumeinternal": "10.0",
    }
    assert audio.closed and not sender._link_waiters
    await sender.unpair()
    assert control.closed


async def test_fixed_zone_links_all_followers_before_starting_track(wire):
    reader, _, _, frames, settings = wire
    settings["requests"] = 2
    settings["link"] = None
    members = (("example-left", 10), ("example-right", 15))
    sender = lm.LocalMediaSender("example.invalid", linked_devices=members)
    await sender.connect()
    sender._av_latency = 0
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=1))
    try:
        async with asyncio.timeout(1):
            while sum(f["type"].endswith("link-device") for f in frames) < 2:
                await asyncio.sleep(0)
        assert not any(f["type"].endswith("track-changed") for f in frames)
        for device, _ in reversed(members):
            reader.feed_data(
                response(
                    "link-device-response",
                    f"<deviceid>{device}</deviceid><errorcode>granted</errorcode>",
                )
            )
        await playing
        kinds = [f["type"].removeprefix("phone-to-speaker-") for f in frames]
        assert kinds[:5] == [
            "pairing-request",
            "switch-audio-input",
            "link-device",
            "link-device",
            "track-changed",
        ]
        assert len(settings["audio_writers"]) == settings["control_connections"] == 1
        assert not sender._link_waiters
    finally:
        playing.cancel()
        await asyncio.gather(playing, return_exceptions=True)
        await sender.unpair()


async def test_consecutive_tracks_reuse_control_and_link_but_open_new_audio(wire):
    _, control, _, frames, settings = wire
    settings["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid", linked_devices=(("example-right", 10),))
    assert not sender.healthy
    await sender.connect()
    sender._av_latency = 0
    for title in ("Example A", "Example B"):
        stream, info, data = source()
        await sender.play_flac(stream, info=info, trackname=title, duration_ms=1)
        assert sender.healthy and not stream.closed
        assert b"".join(settings["audio_writers"][-1].data)[128:] == data
    kinds = [f["type"].removeprefix("phone-to-speaker-") for f in frames]
    assert settings["control_connections"] == 1
    assert kinds.count("pairing-request") == 1
    assert kinds.count("switch-audio-input") == 1
    assert kinds.count("link-device") == 1
    assert kinds.count("track-changed") == kinds.count("track-metadata") == 2
    assert [
        f["payload"]["trackname"] for f in frames if f["type"].endswith("update-metadata-request")
    ] == ["Example A", "Example B"]
    writers = settings["audio_writers"]
    assert len(writers) == 2 and writers[0] is not writers[1]
    assert all(w.closed for w in writers)
    assert [struct.unpack_from("<I", w.data[0], 24)[0] for w in writers] == [1, 2]
    assert "control-track-pause" not in kinds and "unpairing-request" not in kinds
    await sender.unpair()
    assert not sender.healthy and control.closed
    assert sender._rx_task is None and sender._keepalive_task is None
    assert [f["type"] for f in frames[-2:]] == [
        "phone-to-speaker-control-track-pause",
        "phone-to-speaker-unpairing-request",
    ]


async def test_replacement_discards_stale_requests_and_waits_for_new_metadata(wire):
    reader, _, _, frames, settings = wire
    settings["requests"] = 2
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    stream, info, _ = source()
    await sender.play_flac(stream, info=info, duration_ms=1)
    boundary = len(frames)
    settings["metadata"] = False
    sender._pending_requests.put_nowait(99)
    sender._metadata_requested.set()
    sender._first_data_request.set()
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=1))
    async with asyncio.timeout(1):
        while not any(f["type"].endswith("track-changed") for f in frames[boundary:]):
            await asyncio.sleep(0)
    reader.feed_data(response("track-data-request", "<transactionid>98</transactionid>"))
    for _ in range(10):
        await asyncio.sleep(0)
    assert sender._pending_requests.empty()
    assert not sender._first_data_request.is_set()
    assert len(settings["audio_writers"]) == 1
    assert not any(f["type"].endswith("track-metadata") for f in frames[boundary:])
    reader.feed_data(response("track-metadata-request"))
    await playing
    acks = [
        f["payload"]["transactionid"]
        for f in frames[boundary:]
        if f["type"].endswith("track-data-ack")
    ]
    assert acks == ["0", "1"]
    await sender.unpair()


async def test_stop_track_keeps_control_and_keepalive_running(wire, monkeypatch):
    _, control, audio, frames, _ = wire
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.001)
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    rx_task, keepalive_task = sender._rx_task, sender._keepalive_task
    sender._stream_writer = audio
    sender._accept_data_requests = True
    sender._pending_requests.put_nowait(42)
    await sender.stop_track()
    assert audio.closed and sender._stream_writer is None
    assert sender.healthy and not control.closed
    assert not sender._accept_data_requests and sender._pending_requests.empty()
    assert sender._rx_task is rx_task and not rx_task.done()
    assert sender._keepalive_task is keepalive_task and not keepalive_task.done()
    async with asyncio.timeout(1):
        while not any(f["type"].endswith("keep-alive-pulse") for f in frames):
            await asyncio.sleep(0)
    assert not any(f["type"].endswith(("control-track-pause", "unpairing-request")) for f in frames)
    await sender.stop_track()
    await sender.unpair()


async def test_cancel_closes_audio_without_unpairing_or_closing_source(wire):
    _, control, audio, frames, settings = wire
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    stream, info, _ = source()
    playing = asyncio.create_task(sender.play_flac(stream, info=info))
    async with asyncio.timeout(1):
        while not any(f["type"].endswith("track-data-ack") for f in frames):
            await asyncio.sleep(0)
    playing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await playing
    assert audio.closed and sender._stream_writer is None
    assert sender.healthy and not control.closed and not stream.closed
    assert not any(f["type"].endswith(("control-track-pause", "unpairing-request")) for f in frames)
    settings["requests"] = 2
    sender._av_latency = 0
    replacement, info, _ = source()
    await sender.play_flac(replacement, info=info, duration_ms=1)
    assert len(settings["audio_writers"]) == 2
    assert struct.unpack_from("<I", settings["audio_writers"][1].data[0], 24)[0] == 2
    assert settings["control_connections"] == 1 and sender.healthy
    await sender.unpair()


async def test_audio_failure_closes_stream_but_leaves_control_to_owner(wire, monkeypatch):
    _, control, audio, frames, _ = wire

    async def fail_drain():
        raise OSError("example audio failure")

    monkeypatch.setattr(audio, "drain", fail_drain)
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    stream, info, _ = source()
    with pytest.raises(OSError, match="example audio failure"):
        await sender.play_flac(stream, info=info)
    assert audio.closed and sender._stream_writer is None
    assert sender.healthy and not control.closed and not stream.closed
    assert not any(f["type"].endswith(("control-track-pause", "unpairing-request")) for f in frames)
    await sender.unpair()


@pytest.mark.parametrize("reply", [None, "denied", ""])
async def test_link_failure_prevents_track_and_audio_start(wire, reply):
    _, control, audio, frames, settings = wire
    settings["link"] = reply
    sender = lm.LocalMediaSender("example.invalid", linked_devices=(("example-right", 10),))
    await sender.connect()
    stream, info, _ = source()
    with pytest.raises((TimeoutError, lm.PairingError)):
        await sender.play_flac(stream, info=info)
    assert not any(f["type"].endswith("track-changed") for f in frames)
    assert not audio.data and not sender._link_waiters
    await sender.unpair()
    assert control.closed


async def test_link_wait_aborts_on_disconnect(wire):
    reader, control, _, _, settings = wire
    settings["link"] = None
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    task = asyncio.create_task(sender._link_devices((("example-right", 10),)))
    await asyncio.sleep(0)
    reader.feed_eof()
    with pytest.raises(ConnectionError):
        await task
    assert not sender._link_waiters
    await sender.unpair()
    assert control.closed


@pytest.mark.parametrize("missing", ["metadata", "data"])
async def test_missing_handshake_event_times_out_and_closes(wire, missing):
    _, control, _, _, settings = wire
    settings[missing] = False
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    stream, info, _ = source()
    with pytest.raises((TimeoutError, ConnectionError)):
        await sender.play_flac(stream, info=info)
    await sender.unpair()
    assert control.closed


async def test_pairing_refusal_closes_even_before_paired(wire):
    _, control, _, _, settings = wire
    settings["pair"] = "certificate_required"
    sender = lm.LocalMediaSender("example.invalid")
    with pytest.raises(lm.PairingError):
        await sender.connect()
    assert control.closed and not sender.paired


@pytest.mark.parametrize("payload", ["bad", "-1", "4294967296"])
async def test_bad_transaction_unblocks_waiter(wire, payload):
    reader, control, _, _, _ = wire
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    reader.feed_data(response("track-data-request", f"<transactionid>{payload}</transactionid>"))
    with pytest.raises(ConnectionError):
        await sender._next_request()
    await sender.unpair()
    assert control.closed


async def test_disconnect_unblocks_metadata_wait(wire):
    reader, _, _, _, _ = wire
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    reader.feed_eof()
    with pytest.raises(ConnectionError):
        await sender._wait_event(sender._metadata_requested)
    await sender.unpair()


async def test_oversize_control_frame_is_rejected(wire, monkeypatch):
    reader, _, _, _, _ = wire
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    monkeypatch.setattr(lm, "MAX_FRAME_BYTES", 100)
    reader.feed_data(b"<api>" + b"x" * 101)
    with pytest.raises(ConnectionError):
        await sender._next_request()
    await sender.unpair()


def test_metadata_xml_roundtrip():
    frame = lm.build_update_metadata("A & B", "<Album>", '"Track"')
    payload = lm._parse_frame(frame)["payload"]
    assert payload["artist"] == "A & B"
    assert payload["album"] == "<Album>"
    assert payload["trackname"] == '"Track"'


@pytest.mark.parametrize("data", [b"<api>", b"<api/>", b"<!DOCTYPE api><api/>"])
def test_malformed_xml_rejected(data):
    with pytest.raises(ValueError):
        lm._parse_frame(data)


async def test_certificate_loaded_directly_from_supplied_paths(wire, monkeypatch):
    from custom_components.playfi import credentials

    ctx = Mock()
    monkeypatch.setattr(credentials.ssl, "SSLContext", Mock(return_value=ctx))
    sender = lm.LocalMediaSender("example.invalid", client_cert=("/example/cert", "/example/key"))
    await sender.connect()
    try:
        ctx.load_cert_chain.assert_called_once()
        assert ctx.load_cert_chain.call_args.args == ("/example/cert", "/example/key")
        assert ctx.load_cert_chain.call_args.kwargs["password"]() == ""
    finally:
        await sender.unpair()
