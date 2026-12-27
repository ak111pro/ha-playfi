"""History and pending requests are bounded together and preserve entry identity."""

import pytest

from custom_components.playfi import localqueue
from custom_components.playfi.localqueue import MAX_ENTRIES, LocalQueue


def test_mixed_insert_and_navigation_preserve_history():
    first, appended, next_entry, played = (object() for _ in range(4))
    old = LocalQueue((first,)).insert(appended, "add")
    new = old.insert(next_entry, "next").insert(played, "play")
    assert old.entries == (first, appended)
    assert new.entries == (first, played, next_entry, appended)
    assert new.selected is played
    assert new.navigate(-1).navigate(-1).selected is first
    assert new.navigate(1).navigate(1).navigate(1) is None


@pytest.mark.parametrize("mode", ["add", "next", "play"])
def test_full_history_rejects_extension_and_allows_replace(mode):
    queue = LocalQueue(tuple(range(MAX_ENTRIES)), MAX_ENTRIES - 1)
    with pytest.raises(ValueError, match="full"):
        queue.insert(0, mode)
    assert queue.selected == MAX_ENTRIES - 1
    assert queue.insert(0, "replace") == LocalQueue((0,))


def test_repeated_next_places_new_request_immediately_after_current():
    queue = LocalQueue(("A",)).insert("B", "next").insert("C", "next")
    assert queue.entries == ("A", "C", "B")


@pytest.mark.parametrize(
    ("mode", "expected", "cursor"),
    [
        ("replace", ("X", "Y"), 0),
        ("play", ("A", "X", "Y", "B"), 1),
        ("next", ("A", "X", "Y", "B"), 0),
        ("add", ("A", "B", "X", "Y"), 0),
    ],
)
def test_playlist_request_inserts_ordered_block(mode, expected, cursor):
    queue = LocalQueue(("A", "B"))
    updated = queue.insert_many(("X", "Y"), mode)
    assert updated.entries == expected
    assert updated.cursor == cursor
    assert queue.entries == ("A", "B")


def test_playlist_insertion_into_shuffled_queue_preserves_order(monkeypatch):
    monkeypatch.setattr(localqueue, "shuffle_items", list.reverse)
    queue = LocalQueue(("A", "B", "C")).set_shuffle(True)
    new = queue.insert_many(("X", "Y", "X"), "play")
    assert new.selected == "X"
    assert new.navigate(1).selected == "Y"
    assert new.navigate(1).navigate(1).selected == "X"
    assert new.navigate(1).navigate(1).navigate(1).selected == "C"
    assert new.set_shuffle(False).entries == ("A", "X", "Y", "X", "B", "C")


def test_playlist_request_does_not_partially_fill_queue():
    queue = LocalQueue(tuple(range(MAX_ENTRIES - 1)))
    with pytest.raises(ValueError, match="full"):
        queue.insert_many((100, 101), "add")
    assert queue.entries == tuple(range(MAX_ENTRIES - 1))


def test_refresh_replaces_the_selected_entry_in_shuffled_order(monkeypatch):
    monkeypatch.setattr(localqueue, "shuffle_items", list.reverse)
    queue = LocalQueue(("A", "B", "C")).set_shuffle(True).navigate(1)
    refreshed = queue.replace_selected("C refreshed")
    assert refreshed.entries == ("A", "B", "C refreshed")
    assert refreshed.selected == "C refreshed"
    assert refreshed.navigate(1).selected == "B"


def test_shuffle_keeps_history_and_honors_enqueue_order(monkeypatch):
    monkeypatch.setattr(localqueue, "shuffle_items", list.reverse)
    original = LocalQueue(("A", "B", "C", "D"), 1)
    queue = original.set_shuffle(True)
    assert queue.selected == "B"
    assert queue.navigate(-1).selected == "A"
    assert queue.set_shuffle(True) is queue

    queue = queue.navigate(1).insert("E", "add").insert("X", "next")
    assert queue.selected == "D"
    assert queue.navigate(1).selected == "X"
    queue = queue.insert("Y", "play")
    assert queue.selected == "Y"
    assert queue.navigate(1).selected == "X"
    assert queue.navigate(1).navigate(1).navigate(1).selected == "E"

    queue = queue.set_shuffle(False)
    assert queue.selected == "Y"
    assert queue.navigate(-1).selected == "D"
    assert queue.navigate(1).selected == "C"
    assert queue.navigate(1).navigate(1).selected == "X"
    assert original.entries == ("A", "B", "C", "D")


def test_wrapping_shuffles_all_entries_without_repeating_last_index(monkeypatch):
    monkeypatch.setattr(localqueue, "shuffle_items", list.reverse)
    queue = LocalQueue(("A", "B", "A"), 2).set_shuffle(True)
    assert queue.navigate(1) is None
    wrapped = queue.navigate(1, wrap=True)
    assert wrapped.cursor == 0 and wrapped.shuffle
    assert wrapped.selected == "B"
    assert wrapped.navigate(1).selected == "A"
    assert wrapped.navigate(1).navigate(1).selected == "A"
    assert wrapped.navigate(1).navigate(1).navigate(1) is None

    single = LocalQueue(("A",)).set_shuffle(True)
    assert single.navigate(1, wrap=True).selected == "A"
