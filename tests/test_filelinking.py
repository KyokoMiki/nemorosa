"""Unit tests for link-path handling in nemorosa.filelinking."""

from pathlib import Path
from unittest.mock import patch

import pytest
from torf import Torrent

from nemorosa.config import LinkType
from nemorosa.filelinking import (
    create_file_links_for_torrent,
    map_links_to_client_paths,
    sanitize_path_element,
)

# --- sanitize_path_element (libtorrent 2.1 rules) ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Bidi marks, embeddings/overrides and isolates are dropped
        ("Artist‎ - Album", "Artist - Album"),
        ("a‏b", "ab"),
        ("a‪b‮c", "abc"),
        ("a⁦b⁩c", "abc"),
        ("a؜b", "ab"),
        # Zero-width characters, word joiner, BOM are dropped
        ("a​b‌c‍d", "abcd"),
        ("a⁠b⁤c", "abc"),
        ("﻿Track.flac", "Track.flac"),
        # Separators and NUL are dropped
        ("AC/DC", "ACDC"),
        ("a\\b", "ab"),
        ("a\x00b", "ab"),
        # C1 controls become "_" (cp1252 apostrophe decoded as latin-1)
        ("Mark\u0092s Theme.flac", "Mark_s Theme.flac"),
        ("a\x80b\x9fc", "a_b_c"),
        # C0 controls and DEL become "_"
        ("a\x01b", "a_b"),
        ("a\tb\nc", "a_b_c"),
        ("a\x7fb", "a_b"),
    ],
)
def test_sanitize_rewrites_like_libtorrent_2_1(raw: str, expected: str) -> None:
    """Dropped and replaced code points follow libtorrent 2.1."""
    assert sanitize_path_element(raw) == expected  # nosec B101


@pytest.mark.parametrize(
    "name",
    [
        # Soft hyphen is Cf but libtorrent keeps it
        "Some­thing.flac",
        # U+2065 sits between the dropped ranges and is kept
        "a⁥b",
        # Ordinary non-ASCII text
        "Björk – Homogenic (1997) [FLAC]",
        "坂本龍一 - 戦場のメリークリスマス",
        # Decomposed (NFD) combining marks are left untouched, not normalized
        "Björk - Café.flac",
        # Narrow no-break space and other spaces are kept
        "a b c",
    ],
)
def test_sanitize_keeps_other_characters(name: str) -> None:
    """Characters libtorrent 2.1 keeps pass through unchanged."""
    assert sanitize_path_element(name) == name  # nosec B101


# --- map_links_to_client_paths ---


def _torrent(files: list[dict], name: str = "Album") -> Torrent:
    """Build a multi-file Torrent from raw info-dict file entries."""
    t = Torrent()
    t.metainfo["info"]["name"] = name
    t.metainfo["info"]["files"] = files
    return t


def test_map_uses_client_reported_paths() -> None:
    """Link paths come from the client, not from the torrent metadata."""
    torrent = _torrent(
        [
            {"path": ["Mark\u0092s Theme.flac"], "length": 4},
            {"path": ["CD1", "b.flac"], "length": 2},
        ]
    )
    mapping = {"local a.flac": "Mark\u0092s Theme.flac", "b.flac": "CD1/b.flac"}
    client_files = [("Album/Mark_s Theme.flac", 4), ("Album/CD1/b.flac", 2)]

    result = map_links_to_client_paths(torrent, mapping, client_files)

    assert result == {  # nosec B101
        "local a.flac": "Album/Mark_s Theme.flac",
        "b.flac": "Album/CD1/b.flac",
    }


def test_map_follows_client_content_layout() -> None:
    """A client that strips the root folder gets links without it."""
    torrent = _torrent([{"path": ["a.flac"], "length": 4}])

    result = map_links_to_client_paths(torrent, {"a.flac": "a.flac"}, [("a.flac", 4)])

    assert result == {"a.flac": "a.flac"}  # nosec B101


def test_map_skips_padding_files() -> None:
    """BEP 47 padding files are not part of the client's file list."""
    torrent = _torrent(
        [
            {"path": ["a.flac"], "length": 4},
            {"path": [".pad", "12"], "length": 12, "attr": "p"},
            {"path": ["b.flac"], "length": 2},
        ]
    )
    client_files = [("Album/a.flac", 4), ("Album/b.flac", 2)]

    result = map_links_to_client_paths(torrent, {"x": "b.flac"}, client_files)

    assert result == {"x": "Album/b.flac"}  # nosec B101


@pytest.mark.parametrize(
    "client_files",
    [
        [("Album/a.flac", 4)],
        [("Album/a.flac", 4), ("Album/b.flac", 3)],
    ],
    ids=["count-mismatch", "size-mismatch"],
)
def test_map_returns_none_when_lists_do_not_align(
    client_files: list[tuple[str, int]],
) -> None:
    """Refuse to guess when the client's list does not match the torrent."""
    torrent = _torrent(
        [{"path": ["a.flac"], "length": 4}, {"path": ["b.flac"], "length": 2}]
    )

    result = map_links_to_client_paths(torrent, {"a.flac": "a.flac"}, client_files)

    assert result is None  # nosec B101


# --- create_file_links_for_torrent with sanitize (fallback path) ---


def test_create_links_sanitized_on_disk(tmp_path: Path) -> None:
    """With sanitize on, links land at libtorrent 2.1's on-disk names."""
    local_dir = tmp_path / "downloads"
    (local_dir / "Local Album").mkdir(parents=True)
    (local_dir / "Local Album" / "01.flac").write_bytes(b"x")
    link_root = tmp_path / "links"
    torrent = _torrent(
        [{"path": ["Mark\u0092s Theme.flac"], "length": 1}],
        name="Album‎",
    )

    with (
        patch("nemorosa.filelinking.get_link_directory", return_value=link_root),
        patch("nemorosa.filelinking.config") as mock_config,
    ):
        mock_config.cfg.linking.link_type = LinkType.HARDLINK
        result = create_file_links_for_torrent(
            torrent,
            local_dir,
            "Local Album",
            {"01.flac": "Mark\u0092s Theme.flac"},
            "tracker",
            sanitize=True,
        )

    assert result == link_root / "tracker"  # nosec B101
    linked = link_root / "tracker" / "Album" / "Mark_s Theme.flac"
    assert linked.read_bytes() == b"x"  # nosec B101
