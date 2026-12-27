"""Local queue ownership, handoff and failure handling with a fake sender."""

import asyncio
import threading

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from custom_components.playfi import async_unload_entry  # noqa: E402
from custom_components.playfi.coordinator import PlayFiError  # noqa: E402
from custom_components.playfi.localmedia import PlayResult  # noqa: E402
from homeassistant.components.media_player.const import RepeatMode  # noqa: E402

from .common import SPEAKER_A, SPEAKER_B  # noqa: E402
from .test_integration import _broadcast  # noqa: E402
from .test_localmedia_play import (  # noqa: E402
    FakeSender,
    _fake_discovery,  # noqa: F401
    _flac,
    _no_refresh_delay,  # noqa: F401
    _no_status_listener,  # noqa: F401
    _playfi_env,  # noqa: F401
    _setup,
    senders,  # noqa: F401
)


@pytest.fixture
async def playback(hass, tmp_path, senders):  # noqa: F811
    entry = await _setup(hass, tmp_path)
    coordinator = entry.runtime_data
    path = _flac(tmp_path, 44100, 16)
    FakeSender.hold = True

    async def request(title, mode=None, targets=(SPEAKER_A,)):
        await coordinator.async_play_local_media(list(targets), path, trackname=title, enqueue=mode)

    try:
        yield coordinator, request, senders
    finally:
        await coordinator.async_stop_local_media([SPEAKER_A, SPEAKER_B])


async def test_pending_roundtrip_restarts_even_same_entry(playback):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    sender = created[0]
    sender.ready()
    await coord.async_set_local_media_paused([SPEAKER_A], True)
    source = sender.source
    for step, title in [(1, "B"), (-1, "A")]:
        await coord.async_navigate_local_media([SPEAKER_A], step)
        snapshot = coord.local_media_queue(SPEAKER_A)
        assert snapshot.pending and snapshot.paused and snapshot.selected.title == title
        assert not coord.local_media_seekable(SPEAKER_A)
        assert coord.local_media_progress(SPEAKER_A).position == 0
        assert sender.source is source and not source.closed
    await coord.async_set_local_media_paused([SPEAKER_A], False)
    await asyncio.sleep(0)
    assert len(created) == 1 and source.closed
    assert sender.source is not source and sender.resume_calls == 0
    assert not coord.local_media_queue(SPEAKER_A).pending


async def test_quiet_selection_and_disappeared_file_clear(playback, tmp_path):
    coord, request, created = playback
    await request("A", "next")
    await request("B", "add")
    assert not created
    snap = coord.local_media_queue(SPEAKER_A)
    assert (snap.length, snap.position, snap.remaining) == (2, 1, 1)
    assert snap.paused and snap.pending
    (tmp_path / "example.flac").unlink()
    with pytest.raises(PlayFiError):
        await coord.async_set_local_media_paused([SPEAKER_A], False)
    assert not created and coord.local_media_queue(SPEAKER_A) is None


async def test_replaced_file_stops_retained_paused_source(playback, tmp_path):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    sender = created[0]
    await coord.async_set_local_media_paused([SPEAKER_A], True)
    await coord.async_navigate_local_media([SPEAKER_A], 1)
    file = tmp_path / "example.flac"
    new = tmp_path / "changed.flac"
    new.write_bytes(file.read_bytes())
    new.replace(file)
    with pytest.raises(PlayFiError, match="changed"):
        await coord.async_set_local_media_paused([SPEAKER_A], False)
    assert sender.source.closed and sender.unpaired == 1 and sender.resume_calls == 0
    assert coord.local_media_queue(SPEAKER_A) is None


async def test_takeover_then_local_announcement_cannot_restore_queue(playback, hass):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    _broadcast(coord, SPEAKER_A, metadata={"msource": "external", "trackname": "external"})
    _broadcast(coord, SPEAKER_A, metadata={"msource": "local_media", "trackname": "A"})
    await hass.async_block_till_done()
    await asyncio.gather(*coord._queue_transitions)
    assert coord.local_media_queue(SPEAKER_A) is None and created[0].abandon_calls >= 1


@pytest.mark.parametrize("result", [PlayResult.TAIL_ELAPSED, PlayResult.CLOSED, None])
async def test_only_elapsed_tail_starts_the_next_entry(playback, monkeypatch, result):
    coord, request, created = playback
    started = asyncio.Queue()
    complete = asyncio.Event()
    hold_next = asyncio.Event()

    async def play(sender, source, **kwargs):
        sender.source = source
        started.put_nowait(kwargs["trackname"])
        if kwargs["trackname"] == "A":
            await complete.wait()
            return result
        await hold_next.wait()
        return PlayResult.TAIL_ELAPSED

    monkeypatch.setattr(FakeSender, "play_flac", play)
    await request("A")
    assert await asyncio.wait_for(started.get(), 1) == "A"
    attempt = coord._queues[SPEAKER_A].attempt
    await request("B", "next")
    assert coord._queues[SPEAKER_A].attempt is attempt
    task = coord.local_media_tasks[SPEAKER_A]
    complete.set()
    await asyncio.wait_for(asyncio.shield(task), 1)
    await asyncio.gather(*coord._queue_transitions)
    if result is PlayResult.TAIL_ELAPSED:
        assert await asyncio.wait_for(started.get(), 1) == "B"
        assert len(created) == 1 and coord._queues[SPEAKER_A].attempt is not attempt
        task = coord.local_media_tasks[SPEAKER_A]
        hold_next.set()
        await asyncio.wait_for(asyncio.shield(task), 1)
        await asyncio.gather(*coord._queue_transitions)
    assert started.empty() and coord.local_media_queue(SPEAKER_A) is None
    assert created[0].source.closed


@pytest.mark.parametrize("repeat", [RepeatMode.OFF, RepeatMode.ONE])
async def test_end_seek_paused_selects_once_and_explicit_replace_clears(playback, repeat):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    await request("C", "add")
    created[0].ready()
    await coord.async_set_local_media_modes([SPEAKER_A], repeat=repeat)
    await coord.async_set_local_media_paused([SPEAKER_A], True)
    await coord.async_seek_local_media([SPEAKER_A], 100)
    selected = coord.local_media_queue(SPEAKER_A)
    assert selected.position == 2 and selected.selected.title == "B" and selected.pending
    await request("D")
    selected = coord.local_media_queue(SPEAKER_A)
    assert selected.length == selected.position == 1 and selected.selected.title == "D"


@pytest.mark.parametrize("manual_first", [False, True])
async def test_simultaneous_next_and_tail_consume_one_entry(playback, monkeypatch, manual_first):
    coord, request, _ = playback
    complete = asyncio.Event()
    started = asyncio.Queue()

    async def play(sender, source, **kwargs):
        started.put_nowait(kwargs["trackname"])
        if kwargs["trackname"] == "A":
            await complete.wait()
            return PlayResult.TAIL_ELAPSED
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeSender, "play_flac", play)
    await request("A")
    assert await asyncio.wait_for(started.get(), 1) == "A"
    await request("B", "add")
    await request("C", "add")
    runner = coord.local_media_tasks[SPEAKER_A]
    async with coord._local_media_lock:
        if manual_first:
            navigate = asyncio.create_task(coord.async_navigate_local_media([SPEAKER_A], 1))
            await asyncio.sleep(0)
        complete.set()
        await asyncio.wait_for(asyncio.shield(runner), 1)
        if not manual_first:
            navigate = asyncio.create_task(coord.async_navigate_local_media([SPEAKER_A], 1))
            await asyncio.sleep(0)
    await asyncio.wait_for(navigate, 1)
    await asyncio.gather(*coord._queue_transitions)
    assert await asyncio.wait_for(started.get(), 1) == "B"
    assert started.empty() and coord.local_media_queue(SPEAKER_A).position == 2


async def test_invalid_explicit_request_preserves_current_attempt(playback, tmp_path):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    before = coord.local_media_queue(SPEAKER_A)
    attempt = coord._queues[SPEAKER_A].attempt
    with pytest.raises(PlayFiError):
        await coord.async_play_local_media([SPEAKER_A], str(tmp_path / "missing.flac"))
    assert coord.local_media_queue(SPEAKER_A) == before
    assert coord._queues[SPEAKER_A].attempt is attempt and not created[0].source.closed


async def test_cap_on_second_target_does_not_change_first(playback):
    coord, request, created = playback
    await request("A", "add", (SPEAKER_A, SPEAKER_B))
    # Build history through the real immutable model without ninety-nine file opens.
    queue = coord._queues[SPEAKER_B]
    for _ in range(99):
        queue.playlist = queue.playlist.insert(queue.playlist.selected, "add")
    before = [coord.local_media_queue(k) for k in (SPEAKER_A, SPEAKER_B)]
    with pytest.raises(PlayFiError, match="full"):
        await request("B", "play", (SPEAKER_A, SPEAKER_B))
    assert before == [coord.local_media_queue(k) for k in (SPEAKER_A, SPEAKER_B)]
    assert not created


async def test_idle_queue_swap_roles_invalidates_even_if_swapped_back(playback):
    coord, request, created = playback
    for member, role in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        coord.devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": role,
        }
    await request("A", "add", (SPEAKER_B,))
    assert coord.local_media_queue(SPEAKER_A) == coord.local_media_queue(SPEAKER_B)
    for _ in range(2):
        for member in (SPEAKER_A, SPEAKER_B):
            node = coord.devices[member].fields["multichannel"]
            node["channel"] = "r" if node["channel"] == "l" else "l"
        coord.async_update_listeners()
    await asyncio.gather(*coord._queue_transitions)
    assert not created and not coord._queues


async def test_shutdown_while_next_file_is_opening_prevents_dispatch(playback, monkeypatch):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    entered, release = asyncio.Event(), asyncio.Event()
    original = coord._prepare_local_media

    async def prepare(path):
        entered.set()
        await release.wait()
        return await original(path)

    monkeypatch.setattr(coord, "_prepare_local_media", prepare)
    next_track = asyncio.create_task(coord.async_navigate_local_media([SPEAKER_A], 1))
    await asyncio.wait_for(entered.wait(), 1)
    shutdown = asyncio.create_task(coord.async_quiesce_local_media())
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(PlayFiError, match="shutting down"):
        await asyncio.wait_for(next_track, 1)
    await asyncio.wait_for(shutdown, 1)
    assert len(created) == 1 and created[0].kwargs["trackname"] == "A"
    assert not coord._queues and not coord._queue_transitions and created[0].source.closed


async def test_takeover_during_stop_drain_never_sends_terminal_commands(playback, monkeypatch):
    coord, request, created = playback
    started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def play(sender, source, **kwargs):
        sender.source = source
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()

    monkeypatch.setattr(FakeSender, "play_flac", play)
    await request("A")
    await asyncio.wait_for(started.wait(), 1)
    stop = asyncio.create_task(coord.async_stop_local_media([SPEAKER_A]))
    await asyncio.wait_for(draining.wait(), 1)
    _broadcast(coord, SPEAKER_A, metadata={"msource": "external"})
    _broadcast(coord, SPEAKER_A, metadata={"msource": "local_media"})
    release.set()
    await asyncio.wait_for(stop, 1)
    assert created[0].source.closed and created[0].peer_unpairs == 0
    assert not coord._queues and not coord._queue_watches


async def test_idle_selected_is_revoked_by_fresh_local_source_without_title(playback):
    coord, request, created = playback
    await request("A", "add")
    _broadcast(coord, SPEAKER_A, metadata={"msource": "Local_Media"}, pstate="1")
    assert coord.local_media_queue(SPEAKER_A) is None
    await asyncio.gather(*coord._queue_transitions)
    assert not created and not coord._queues


async def test_changed_local_title_and_previously_observed_peer_revoke_retained_sender(playback):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    _broadcast(
        coord,
        SPEAKER_A,
        metadata={"msource": "Local_Media", "trackname": "A"},
        paired="192.0.2.40",
        pstate="1",
    )
    await coord.async_set_local_media_paused([SPEAKER_A], True)
    await coord.async_navigate_local_media([SPEAKER_A], 1)
    _broadcast(
        coord,
        SPEAKER_A,
        metadata={"msource": "Local_Media", "trackname": "External"},
        paired="192.0.2.41",
        pstate="1",
    )
    await asyncio.gather(*coord._queue_transitions)
    assert coord.local_media_queue(SPEAKER_A) is None and created[0].peer_unpairs == 0


async def test_explicit_takeover_can_report_progress_through_previous_source(playback):
    coord, request, created = playback
    _broadcast(coord, SPEAKER_A, metadata={"msource": "external", "trackname": "Previous"})
    await request("A")
    await asyncio.sleep(0)
    created[0].ready()
    assert coord.active_local_media(SPEAKER_A).title == "A"
    assert coord.local_media_seekable(SPEAKER_A)


@pytest.mark.parametrize("mode", ["add", "play"])
async def test_repeated_cancel_waits_for_validation_file_close(playback, monkeypatch, mode):
    coord, request, created = playback
    await request("A")
    await request("B", "add")
    original = coord._open_local_media
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    opened = []

    def delayed_open(path):
        prepared = original(path)
        opened.append(prepared[0])
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        return prepared

    monkeypatch.setattr(coord, "_open_local_media", delayed_open)
    pending = asyncio.create_task(request("C", mode))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        for _ in range(2):
            pending.cancel()
            await asyncio.sleep(0)
        assert not pending.done() and not opened[0].closed
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, 1)
    assert opened[0].closed and not created[0].source.closed
    assert coord.local_media_queue(SPEAKER_A).length == 2


async def test_loss_of_prepared_sender_prevents_multi_target_commit(playback, monkeypatch):
    coord, request, created = playback
    original = FakeSender.connect

    async def connect(sender):
        await original(sender)
        if len(created) == 2:
            created[0].broken = True

    monkeypatch.setattr(FakeSender, "connect", connect)
    with pytest.raises(PlayFiError):
        await request("A", targets=(SPEAKER_A, SPEAKER_B))
    assert all(sender.closed for sender in created) and not coord._queues
    assert not coord.local_media_tasks


async def test_right_source_change_hides_pair_track_before_cleanup(playback):
    coord, request, created = playback
    for member, role in [(SPEAKER_A, "l"), (SPEAKER_B, "r")]:
        coord.devices[member].fields["multichannel"] = {
            "name": f"Example Pair${SPEAKER_A}${SPEAKER_B}",
            "channel": role,
        }
    await request("A")
    await asyncio.sleep(0)
    created[0].ready()
    assert coord.local_media_seekable(SPEAKER_B)
    _broadcast(coord, SPEAKER_B, metadata={"msource": "external"})
    for member in (SPEAKER_A, SPEAKER_B):
        assert coord.active_local_media(member) is None
        assert not coord.local_media_seekable(member)
        assert coord.local_media_progress(member) is None
    await asyncio.gather(*coord._queue_transitions)
    assert not coord._queues and created[0].peer_unpairs == 0


@pytest.mark.parametrize("outcome", ["success", "false", "exception", "cancel"])
async def test_unload_quiesces_completed_tail_before_platform_wait(
    playback, hass, monkeypatch, outcome
):
    coord, request, created = playback
    elapsed, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    titles = []

    async def play(sender, source, **kwargs):
        titles.append(kwargs["trackname"])
        if kwargs["trackname"] == "A":
            await elapsed.wait()
            return PlayResult.TAIL_ELAPSED
        await asyncio.Event().wait()

    async def unload_platforms(entry, platforms):
        entered.set()
        await release.wait()
        if outcome == "exception":
            raise RuntimeError("platform unload failed")
        return outcome == "success"

    monkeypatch.setattr(FakeSender, "play_flac", play)
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", unload_platforms)
    await request("A")
    await request("B", "add")
    async with coord._local_media_lock:
        runner = coord.local_media_tasks[SPEAKER_A]
        elapsed.set()
        await asyncio.wait_for(asyncio.shield(runner), 1)
        unload = asyncio.create_task(async_unload_entry(hass, coord.config_entry))
        await asyncio.sleep(0)
        assert coord._local_media_shutdown
    await asyncio.wait_for(entered.wait(), 1)
    assert titles == ["A"] and not coord._queues and not coord._queue_transitions
    assert created[0].closed
    try:
        with pytest.raises(PlayFiError, match="shutting down"):
            await request("C")
    finally:
        if outcome == "cancel":
            unload.cancel()
        release.set()
    if outcome == "exception":
        with pytest.raises(RuntimeError, match="platform unload failed"):
            await unload
    elif outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await unload
    else:
        assert await unload is (outcome == "success")
    if outcome != "success":
        assert titles == ["A"] and not coord._queues
        await request("D")
        await asyncio.sleep(0)
        assert titles == ["A", "D"]


async def test_cancel_during_pre_unload_drain_reopens_only_after_cleanup(
    playback, hass, monkeypatch
):
    coord, request, created = playback
    draining, release = asyncio.Event(), asyncio.Event()
    titles = []

    async def play(sender, source, **kwargs):
        titles.append(kwargs["trackname"])
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()

    async def unexpected_unload(*args):
        pytest.fail("Cancelled pre-unload must finish draining before returning")

    monkeypatch.setattr(FakeSender, "play_flac", play)
    with monkeypatch.context() as unload_patch:
        unload_patch.setattr(hass.config_entries, "async_unload_platforms", unexpected_unload)
        await request("A")
        await request("B", "add")
        unload = asyncio.create_task(async_unload_entry(hass, coord.config_entry))
        await asyncio.wait_for(draining.wait(), 1)
        try:
            for _ in range(2):
                unload.cancel()
                await asyncio.sleep(0)
            assert not unload.done() and coord._local_media_shutdown
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(unload, 1)
        assert not coord._queues and created[0].closed and titles == ["A"]
        await request("D")
        await asyncio.sleep(0)
        assert titles == ["A", "D"]


async def test_transition_is_registered_before_it_can_run(playback):
    coord, _, _ = playback
    entered = asyncio.Event()

    async def transition():
        assert coord._queue_transitions[asyncio.current_task()] == SPEAKER_A
        entered.set()

    coord._schedule_queue_task(SPEAKER_A, transition())
    assert not entered.is_set()
    await asyncio.gather(*coord._queue_transitions)
    assert entered.is_set() and not coord._queue_transitions
