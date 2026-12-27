"""Offline tests for local M3U parsing."""

import os

import pytest

from custom_components.playfi.localplaylist import MAX_PLAYLIST_BYTES, load_playlist
from custom_components.playfi.localqueue import MAX_ENTRIES


def test_playlist_preserves_order_duplicates_and_local_paths(tmp_path):
    playlist = tmp_path / "mix.m3u8"
    absolute = tmp_path / "library" / "Other song.flac"
    playlist.write_bytes(
        (
            f"#EXTM3U\r\n\r\n#EXTINF:42,Artist - Title\r\nAlbum/Café.flac\r\n"
            f"{absolute}\r\nAlbum/Café.flac\r\n"
        ).encode("utf-8-sig")
    )
    assert load_playlist(playlist) == [
        tmp_path / "Album/Café.flac",
        absolute,
        tmp_path / "Album/Café.flac",
    ]


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("#EXTM3U\n# comment\n", "no tracks"),
        ("song.flac\nhttps://example.com/song.flac\n", "local file paths"),
        ("file:/music/song.flac", "local file paths"),
        ("//server/share/song.flac", "local file paths"),
        (r"\\server\share\song.flac", "local file paths"),
        ("#ext-x-endlist\nsong.flac\n", "HLS"),
        ("child.M3U8\n", "Nested"),
        ("song\x00.flac", "invalid file path"),
    ],
)
def test_reject_unsupported_playlist_entries(tmp_path, contents, message):
    playlist = tmp_path / "mix.m3u"
    playlist.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_playlist(playlist)


def test_playlist_requires_utf8(tmp_path):
    playlist = tmp_path / "mix.m3u"
    playlist.write_bytes(b"caf\xe9.flac\n")
    with pytest.raises(ValueError, match="UTF-8"):
        load_playlist(playlist)


def test_playlist_size_limit(tmp_path):
    playlist = tmp_path / "mix.m3u"
    tracks = b"song.flac\n"
    bounded = tracks + b"#" * (MAX_PLAYLIST_BYTES - len(tracks))
    playlist.write_bytes(bounded)
    assert load_playlist(playlist) == [tmp_path / "song.flac"]
    playlist.write_bytes(bounded + b"#")
    with pytest.raises(ValueError, match="size limit"):
        load_playlist(playlist)


def test_playlist_track_limit(tmp_path):
    playlist = tmp_path / "mix.m3u"
    playlist.write_bytes(b"song.flac\n" * MAX_ENTRIES)
    assert len(load_playlist(playlist)) == MAX_ENTRIES
    playlist.write_bytes(b"song.flac\n" * (MAX_ENTRIES + 1))
    with pytest.raises(ValueError, match="track limit"):
        load_playlist(playlist)


def test_playlist_rejects_nonregular_files(tmp_path):
    fifo = tmp_path / "fifo.m3u"
    os.mkfifo(fifo)
    for path in (fifo, tmp_path):
        with pytest.raises(ValueError, match="regular file"):
            load_playlist(path)
