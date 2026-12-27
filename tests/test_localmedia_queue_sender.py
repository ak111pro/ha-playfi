"""Verify which sender completions may advance the local queue."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.playfi import localmedia as lm

from .test_localmedia_seek_sender import _close, _seek_requests, _start, _until
from .test_localmedia_sender import source
from .test_localmedia_sender import wire as wire  # noqa: F401


@pytest.mark.parametrize("peer_failed", [False, True])
async def test_control_close_during_tail_never_completes_naturally(wire, monkeypatch, peer_failed):
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    entered_tail = asyncio.Event()
    original = sender._wait_playback_tail

    async def wait_tail(duration, generation):
        entered_tail.set()
        return await original(duration, generation)

    monkeypatch.setattr(sender, "_wait_playback_tail", wait_tail)
    stream, info, _ = source()
    wire[4]["requests"] = 2
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=60000))
    try:
        await asyncio.wait_for(entered_tail.wait(), 1)
        if peer_failed:
            wire[0].feed_eof()
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(playing, 1)
        else:
            await sender.unpair()
            assert await asyncio.wait_for(playing, 1) is lm.PlayResult.CLOSED
        assert wire[2].closed
    finally:
        await _close(sender, playing)


async def test_playback_clock_starts_after_first_audio_request(wire, monkeypatch):
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    sender._av_latency = 0
    original = sender._next_request
    waiting_for_request, release = asyncio.Event(), asyncio.Event()

    async def delayed_request():
        waiting_for_request.set()
        await release.wait()
        return await original()

    monkeypatch.setattr(sender, "_next_request", delayed_request)
    stream, info, _ = source()
    wire[4]["requests"] = 2
    playing = asyncio.create_task(sender.play_flac(stream, info=info, duration_ms=60000))
    try:
        await asyncio.wait_for(waiting_for_request.wait(), 1)
        assert not wire[2].data
        assert sender._playback_started is None
        released_at = asyncio.get_running_loop().time()
        release.set()
        await asyncio.wait_for(sender._track_ready.wait(), 1)
        assert sender._playback_started >= released_at
        assert len(wire[2].data[0]) == lm.FIRST_ACK
    finally:
        release.set()
        await _close(sender, playing)


async def test_paused_seek_tail_completes_after_remaining_playback(wire, monkeypatch):
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    _seek_requests(wire, [[713]])
    sender, playing, _, _ = await _start(wire)
    try:
        await sender.pause()
        await sender.seek(8.1)
        assert sender.playback_position == pytest.approx(8)
        assert not playing.done()
        await sender.resume()
        assert 8 <= sender.playback_position < 9
        await _until(lambda: len(wire[2].data) == 2)
        # Model 52 seconds of resumed playback without a wall-clock minute.
        sender._playback_started -= 52
        sender._notify_playback()
        assert await asyncio.wait_for(playing, 1) is lm.PlayResult.TAIL_ELAPSED
        assert wire[2].closed and sender.healthy
    finally:
        await _close(sender, playing)


async def test_takeover_closes_session_without_sending_transport_commands(wire, monkeypatch):
    monkeypatch.setattr(lm, "KEEP_ALIVE_SECONDS", 0.01)
    sender, playing, _, _ = await _start(wire)
    try:
        await sender.abandon()
        assert await asyncio.wait_for(playing, 1) is lm.PlayResult.CLOSED
        await sender.unpair()
        assert wire[1].closed and wire[2].closed
        sent = {frame["type"] for frame in wire[3]}
        assert "phone-to-speaker-control-track-pause" not in sent
        assert "phone-to-speaker-unpairing-request" not in sent
    finally:
        await _close(sender, playing)


async def test_unpair_rechecks_ownership_after_waiting_for_control_write_lock(wire, monkeypatch):
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    may_notify = True
    attempting_write = asyncio.Event()
    send = sender._send

    async def signal_write(frame, **kwargs):
        attempting_write.set()
        await send(frame, **kwargs)

    monkeypatch.setattr(sender, "_send", signal_write)
    async with sender._send_lock:
        closing = asyncio.create_task(sender.unpair(can_notify=lambda: may_notify))
        await asyncio.wait_for(attempting_write.wait(), 1)
        may_notify = False
    await asyncio.wait_for(closing, 1)
    assert wire[1].closed
    sent = {frame["type"] for frame in wire[3]}
    assert "phone-to-speaker-control-track-pause" not in sent
    assert "phone-to-speaker-unpairing-request" not in sent


async def test_unpair_rechecks_ownership_after_pause_drain(wire, monkeypatch):
    sender = lm.LocalMediaSender("example.invalid")
    await sender.connect()
    may_notify = True
    control = wire[1]
    drain = control.drain

    async def takeover_during_drain():
        nonlocal may_notify
        await drain()
        may_notify = False

    monkeypatch.setattr(control, "drain", takeover_during_drain)
    await sender.unpair(can_notify=lambda: may_notify)
    assert control.closed
    sent = {frame["type"] for frame in wire[3]}
    assert "phone-to-speaker-control-track-pause" in sent
    assert "phone-to-speaker-unpairing-request" not in sent
