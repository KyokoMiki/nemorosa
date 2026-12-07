"""Unit tests for link-path handling in nemorosa.filelinking."""

from pathlib import Path
from unittest.mock import patch

import pytest
from torf import Torrent

from nemorosa.config import LinkType
from nemorosa.filelinking import (
    LIBTORRENT_2_0_RULES,
    LIBTORRENT_2_1_RULES,
    create_directory_links,
    create_file_links_for_torrent,
    libtorrent_path_rules,
    sanitize_path_element,
    sanitize_rel_path,
)

# --- sanitize_path_element (default: libtorrent 2.1 rules) ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Bidi marks, embeddings/overrides and isolates are dropped
        ("Artist\u200e - Album", "Artist - Album"),
        ("a\u200fb", "ab"),
        ("a\u202ab\u202ec", "abc"),
        ("a\u2066b\u2069c", "abc"),
        ("a\u061cb", "ab"),
        # Zero-width characters, word joiner, BOM are dropped
        ("a\u200bb\u200cc\u200dd", "abcd"),
        ("a\u2060b\u2064c", "abc"),
        ("\ufeffTrack.flac", "Track.flac"),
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
        "Some\u00adthing.flac",
        # U+2065 sits between the dropped ranges and is kept
        "a\u2065b",
        # Ordinary non-ASCII text
        "Björk – Homogenic (1997) [FLAC]",
        "坂本龍一 - 戦場のメリークリスマス",
        # Decomposed (NFD) combining marks are left untouched, not normalized
        "Bjo\u0308rk - Cafe\u0301.flac",
        # Narrow no-break space and other spaces are kept
        "a\u202fb\u00a0c",
    ],
)
def test_sanitize_keeps_other_characters(name: str) -> None:
    """Characters libtorrent 2.1 keeps pass through unchanged."""
    assert sanitize_path_element(name) == name  # nosec B101


# --- LIBTORRENT_2_0_RULES ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Only the bidi marks and embeddings/overrides are dropped
        ("Artist\u200e - Album", "Artist - Album"),
        ("a\u200fb\u202ac\u202ed", "abcd"),
        ("AC/DC", "ACDC"),
        ("a\\b", "ab"),
        # C0 controls, NUL included, become "_"
        ("a\x01b\tc", "a_b_c"),
        ("a\x00b", "a_b"),
    ],
)
def test_sanitize_2_0_rewrites(raw: str, expected: str) -> None:
    """Dropped and replaced code points follow libtorrent 2.0."""
    assert sanitize_path_element(raw, LIBTORRENT_2_0_RULES) == expected  # nosec B101


@pytest.mark.parametrize(
    "name",
    [
        # C1 controls and DEL are kept by 2.0
        "Mark\u0092s Theme.flac",
        "a\x7fb\x85c",
        # Format characters 2.1 drops are kept by 2.0
        "a\u200bb\u200dc\u2060d\u2067e\ufefff\u061cg",
        "Some\u00adthing.flac",
        "Bjo\u0308rk - Cafe\u0301",
    ],
)
def test_sanitize_2_0_keeps_other_characters(name: str) -> None:
    """Characters libtorrent 2.0 keeps pass through unchanged."""
    assert sanitize_path_element(name, LIBTORRENT_2_0_RULES) == name  # nosec B101


@pytest.mark.parametrize(
    ("version", "rules"),
    [
        ("2.1.3.0", LIBTORRENT_2_1_RULES),
        ("2.2.0", LIBTORRENT_2_1_RULES),
        ("2.0.10.0", LIBTORRENT_2_0_RULES),
        ("1.2.19.0", LIBTORRENT_2_0_RULES),
        (None, LIBTORRENT_2_0_RULES),
        ("unknown", LIBTORRENT_2_0_RULES),
    ],
)
def test_rules_by_libtorrent_version(version: str | None, rules: dict) -> None:
    """2.1+ gets the 2.1 table; older or unknown versions get 2.0's."""
    assert libtorrent_path_rules(version) is rules  # nosec B101


def _torrent(files: list[dict], name: str = "Album") -> Torrent:
    """Build a multi-file Torrent from raw info-dict file entries."""
    t = Torrent()
    t.metainfo["info"]["name"] = name
    t.metainfo["info"]["files"] = files
    t.metainfo["info"]["piece length"] = 16384
    total = sum(f["length"] for f in files)
    t.metainfo["info"]["pieces"] = b"\x00" * 20 * max(1, -(-total // 16384))
    return t


# --- create_file_links_for_torrent with sanitize (fallback path) ---


def test_create_links_sanitized_on_disk(tmp_path: Path) -> None:
    """With sanitize on, links land at libtorrent 2.1's on-disk names."""
    local_dir = tmp_path / "downloads"
    (local_dir / "Local Album").mkdir(parents=True)
    (local_dir / "Local Album" / "01.flac").write_bytes(b"x")
    link_root = tmp_path / "links"
    torrent = _torrent(
        [{"path": ["Mark\u0092s Theme.flac"], "length": 1}],
        name="Album\u200e",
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
            path_rules=LIBTORRENT_2_1_RULES,
        )

    assert result == link_root / "tracker"  # nosec B101
    linked = link_root / "tracker" / "Album" / "Mark_s Theme.flac"
    assert linked.read_bytes() == b"x"  # nosec B101


# --- Path traversal ---


def _link_one(
    tmp_path: Path, torrent: Torrent, remote: str, rules: dict | None
) -> tuple[Path | None, Path]:
    """Link downloads/Local Album/01.flac to <remote> under links/tracker."""
    local_dir = tmp_path / "downloads"
    (local_dir / "Local Album").mkdir(parents=True)
    (local_dir / "Local Album" / "01.flac").write_bytes(b"x")
    link_root = tmp_path / "links"
    link_root.mkdir()
    with (
        patch("nemorosa.filelinking.get_link_directory", return_value=link_root),
        patch("nemorosa.filelinking.config") as mock_config,
    ):
        mock_config.cfg.linking.link_type = LinkType.HARDLINK
        result = create_file_links_for_torrent(
            torrent,
            local_dir,
            "Local Album",
            {"01.flac": remote},
            "tracker",
            path_rules=rules,
        )
    return result, link_root / "tracker"


def _files_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("‎../x.flac", "x.flac"),
        ("CD1/./‎.​./x.flac", "CD1/x.flac"),
        ("/abs/x.flac", "abs/x.flac"),
        ("‎..", ""),
    ],
)
def test_sanitize_rel_path_drops_dot_elements(raw: str, expected: str) -> None:
    """Elements that sanitize to "", "." or ".." are dropped, as libtorrent does."""
    assert sanitize_rel_path(raw, LIBTORRENT_2_1_RULES) == expected  # nosec B101


def test_dot_dot_file_name_is_refused(tmp_path: Path) -> None:
    """A file named "‎.." has no path left once sanitized: no link."""
    torrent = _torrent([{"path": ["‎.."], "length": 1}])

    result, target = _link_one(tmp_path, torrent, "‎..", LIBTORRENT_2_1_RULES)

    assert result is None  # nosec B101
    assert _files_under(tmp_path / "links") == []  # nosec B101


def test_invisible_only_root_becomes_infohash(tmp_path: Path) -> None:
    """A root of only U+200E sanitizes to nothing; libtorrent names the
    folder after the info-hash, and the link stays inside the link dir."""
    torrent = _torrent([{"path": ["01.flac"], "length": 1}], name="‎")

    result, target = _link_one(tmp_path, torrent, "01.flac", LIBTORRENT_2_1_RULES)

    assert result == target  # nosec B101
    assert _files_under(target) == [f"{torrent.infohash}/01.flac"]  # nosec B101


@pytest.mark.parametrize("remote", ["../escaped.flac", "ABS"], ids=["dotdot", "abs"])
def test_paths_outside_the_link_dir_are_refused(tmp_path: Path, remote: str) -> None:
    """Without sanitizing, a path that would leave the link dir is refused."""
    (tmp_path / "src.flac").write_bytes(b"x")
    links = tmp_path / "links"
    links.mkdir()
    escaped = tmp_path / "escaped.flac"
    if remote == "ABS":
        remote = str(escaped)

    result = create_directory_links(tmp_path, links, {"src.flac": remote})

    assert result == {"src.flac": False}  # nosec B101
    assert not escaped.exists()  # nosec B101


def test_ordinary_path_still_links(tmp_path: Path) -> None:
    """Ordinary nested paths are linked as before."""
    torrent = _torrent([{"path": ["CD1", "01.flac"], "length": 1}])

    result, target = _link_one(tmp_path, torrent, "CD1/01.flac", LIBTORRENT_2_1_RULES)

    assert result == target  # nosec B101
    assert _files_under(target) == ["Album/CD1/01.flac"]  # nosec B101
