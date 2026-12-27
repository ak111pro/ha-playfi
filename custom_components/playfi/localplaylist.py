"""Read an ordered list of local paths from a bounded M3U playlist."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat

from .localqueue import MAX_ENTRIES

PLAYLIST_SUFFIXES = frozenset({".m3u", ".m3u8"})
MAX_PLAYLIST_BYTES = 256 * 1024
_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def _open_nonblocking(path: str, flags: int) -> int:
    # A FIFO replacing the regular file after stat must not block the reader.
    return os.open(path, flags | os.O_NONBLOCK)


def load_playlist(path: Path) -> list[Path]:
    """Load playlist entries for subsequent media path and format validation."""
    try:
        if not path.is_file():
            raise ValueError("Local playlist must be a regular file")
        with open(path, "rb", opener=_open_nonblocking) as playlist:
            if not stat.S_ISREG(os.fstat(playlist.fileno()).st_mode):
                raise ValueError("Local playlist must be a regular file")
            data = playlist.read(MAX_PLAYLIST_BYTES + 1)
    except OSError as err:
        raise ValueError("Could not read local playlist") from err

    if len(data) > MAX_PLAYLIST_BYTES:
        raise ValueError("Local playlist exceeds the 256 KiB size limit")
    try:
        contents = data.decode("utf-8-sig")
    except UnicodeDecodeError as err:
        raise ValueError("Local playlist must be UTF-8 encoded") from err

    entries: list[Path] = []
    for line in contents.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.strip()
        if line.upper().startswith("#EXT-X-"):
            raise ValueError("HLS playlists are unsupported")
        if not line or line.startswith("#"):
            continue
        if _URI_SCHEME.match(line) or line.startswith(("//", "\\\\")):
            raise ValueError("Local playlist entries must be local file paths")
        if "\x00" in line:
            raise ValueError("Local playlist contains an invalid file path")

        entry = Path(line)
        if entry.suffix.lower() in PLAYLIST_SUFFIXES:
            raise ValueError("Nested local playlists are unsupported")
        if len(entries) >= MAX_ENTRIES:
            raise ValueError(f"Local playlist exceeds the {MAX_ENTRIES}-track limit")
        entries.append(path.parent / entry)

    if not entries:
        raise ValueError("Local playlist contains no tracks")
    return entries
