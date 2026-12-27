"""Bounded, immutable local playback history and selection."""

from __future__ import annotations

from dataclasses import dataclass, replace
from random import shuffle as shuffle_items

MAX_ENTRIES = 100


@dataclass(frozen=True)
class LocalQueue[T]:
    entries: tuple[T, ...]
    cursor: int = 0
    shuffle: bool = False
    # Indices keep insertion order separate from playback order, even for duplicate files.
    _order: tuple[int, ...] | None = None

    @property
    def _play_order(self) -> tuple[int, ...]:
        return self._order if self._order is not None else tuple(range(len(self.entries)))

    @property
    def _selected_index(self) -> int:
        return self.cursor if self._order is None else self._order[self.cursor]

    @property
    def selected(self) -> T:
        return self.entries[self._selected_index]

    def replace_selected(self, entry: T) -> LocalQueue[T]:
        """Refresh the selected entry without changing history or playback order."""
        index = self._selected_index
        return replace(self, entries=self.entries[:index] + (entry,) + self.entries[index + 1 :])

    def set_shuffle(self, enabled: bool) -> LocalQueue[T]:
        if self.shuffle == enabled:
            return self
        order = self._play_order
        after_current = self.cursor + 1
        upcoming = list(order[after_current:])
        if enabled:
            shuffle_items(upcoming)
        else:
            upcoming.sort()
        return replace(self, shuffle=enabled, _order=order[:after_current] + tuple(upcoming))

    def insert(self, entry: T, mode: str) -> LocalQueue[T]:
        return self.insert_many((entry,), mode)

    def insert_many(self, new_entries: tuple[T, ...], mode: str) -> LocalQueue[T]:
        """Insert a whole selection in order and select its first entry for Play Now."""
        if not new_entries:
            raise ValueError("No tracks to queue")
        if mode == "replace":
            if len(new_entries) > MAX_ENTRIES:
                raise ValueError("Local-media queue is full")
            return LocalQueue(new_entries)
        if mode not in ("play", "add", "next"):
            raise ValueError("Unsupported local-media enqueue mode")
        if len(self.entries) + len(new_entries) > MAX_ENTRIES:
            raise ValueError("Local-media queue is full")
        position = len(self.entries) if mode == "add" else self.cursor + 1
        index = position
        order = self._order
        if order is not None:
            if mode != "add":
                index = order[self.cursor] + 1
            shifted = tuple(i + len(new_entries) if i >= index else i for i in order)
            inserted = tuple(range(index, index + len(new_entries)))
            order = shifted[:position] + inserted + shifted[position:]
        entries = self.entries[:index] + new_entries + self.entries[index:]
        return replace(
            self, entries=entries, cursor=position if mode == "play" else self.cursor, _order=order
        )

    def navigate(self, direction: int, *, wrap: bool = False) -> LocalQueue[T] | None:
        if direction not in (-1, 1):
            raise ValueError("Invalid local-media navigation direction")
        index = max(0, self.cursor + direction)
        if index < len(self.entries):
            return replace(self, cursor=index)
        if not wrap:
            return None
        if not self.shuffle:
            return replace(self, cursor=0, _order=None)
        order = list(range(len(self.entries)))
        shuffle_items(order)
        if len(order) > 1 and order[0] == self._play_order[self.cursor]:
            # Avoid replaying the last entry at the start of the next cycle.
            order.append(order.pop(0))
        return replace(self, cursor=0, _order=tuple(order))
