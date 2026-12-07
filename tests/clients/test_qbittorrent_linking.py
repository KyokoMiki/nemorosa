"""Linking-mode injection into qBittorrent at client-reported file paths.

The torrent is added stopped, its file list is read back from qBittorrent,
links are created at exactly those paths, and only then is it rechecked.
qBittorrent's WebAPI is mocked; files are linked on a real temp filesystem.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import qbittorrentapi
from torf import Torrent

from nemorosa.clients.client_common import ClientTorrentFile, ClientTorrentInfo
from nemorosa.clients.qbittorrent import QBittorrentClient
from nemorosa.config import LinkType
from nemorosa.core.injector import TorrentInjector

pytestmark = pytest.mark.anyio

RAW_NAME = "Mark\u0092s Theme.flac"
CLIENT_NAME = "Mark_s Theme.flac"


def _not_found() -> qbittorrentapi.NotFound404Error:
    return qbittorrentapi.NotFound404Error("Torrent hash was not found")


def _files(*entries: tuple[str, int]) -> qbittorrentapi.TorrentFilesList:
    """Build a torrents/files response."""
    return qbittorrentapi.TorrentFilesList(
        [{"index": i, "name": n, "size": s} for i, (n, s) in enumerate(entries)]
    )


@pytest.fixture
def cfg(tmp_path: Path):
    """Global config with linking enabled (hard links into tmp_path/links)."""
    mock_cfg = MagicMock()
    mock_cfg.linking.enable_linking = True
    mock_cfg.linking.link_type = LinkType.HARDLINK
    mock_cfg.linking.link_dirs = [str(tmp_path / "links")]
    with patch("nemorosa.config.cfg", mock_cfg, create=True):
        yield mock_cfg


@pytest.fixture
def qbit() -> QBittorrentClient:
    """QBittorrentClient with a mocked WebAPI and no network or database."""
    client = object.__new__(QBittorrentClient)
    client.downloader_config = MagicMock(
        use_unified_labels=True,
        label="",
        tags=None,
        duplicate_categories=False,
        effective_sanitize_paths=True,
    )
    client.notifier = None
    client.client = MagicMock()
    client.client.torrents_add.return_value = "Ok."
    return client


@pytest.fixture
def no_sleep():
    """Skip the polling and pre-recheck sleeps."""
    with patch("anyio.sleep", AsyncMock()):
        yield


@pytest.fixture
def local(tmp_path: Path) -> ClientTorrentInfo:
    """A completed local torrent whose single file is named differently."""
    (tmp_path / "links").mkdir()
    album = tmp_path / "downloads" / "Local Album"
    album.mkdir(parents=True)
    (album / "01 Theme.flac").write_bytes(b"audio")
    return ClientTorrentInfo(
        hash="local",
        name="Local Album",
        files=[
            ClientTorrentFile(name="Local Album/01 Theme.flac", size=5, progress=1.0)
        ],
        download_dir=str(tmp_path / "downloads"),
    )


@pytest.fixture
def matched() -> Torrent:
    """The cross-seed: its metadata names the file with a C1 control."""
    t = Torrent(trackers=["https://tracker.example/announce"])
    t.metainfo["info"]["name"] = "Album"
    t.metainfo["info"]["files"] = [{"path": [RAW_NAME], "length": 5}]
    t.metainfo["info"]["piece length"] = 16384
    t.metainfo["info"]["pieces"] = b"\x00" * 20
    return t


# --- get_client_file_paths ---


async def test_file_paths_in_index_order(qbit: QBittorrentClient) -> None:
    """Returns (name, size) as qBittorrent reports them."""
    qbit.client.torrents_files.return_value = _files(("A/x", 1), ("A/y", 2))

    result = await qbit.get_client_file_paths("h")

    assert result == [("A/x", 1), ("A/y", 2)]  # nosec B101


async def test_file_paths_polls_until_listed(
    qbit: QBittorrentClient, no_sleep: None
) -> None:
    """A torrent not yet in the session (404, empty list) is polled for."""
    qbit.client.torrents_files.side_effect = [
        _not_found(),
        _files(),
        _files(("A/x", 1)),
    ]

    result = await qbit.get_client_file_paths("h")

    assert result == [("A/x", 1)]  # nosec B101
    assert qbit.client.torrents_files.call_count == 3  # nosec B101


async def test_file_paths_gives_up_after_timeout(
    qbit: QBittorrentClient, no_sleep: None
) -> None:
    """Polling is bounded; None is returned when the list never appears."""
    qbit.client.torrents_files.side_effect = _not_found()

    with patch("nemorosa.clients.qbittorrent.FILE_LIST_TIMEOUT", 0):
        result = await qbit.get_client_file_paths("h")

    assert result is None  # nosec B101


async def test_file_paths_none_on_api_error(qbit: QBittorrentClient) -> None:
    """Any other API error means no list, without retrying."""
    qbit.client.torrents_files.side_effect = qbittorrentapi.APIConnectionError("x")

    result = await qbit.get_client_file_paths("h")

    assert result is None  # nosec B101
    qbit.client.torrents_files.assert_called_once()


# --- Injection flow ---


async def test_links_at_client_reported_names(
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """Links use qBittorrent's name; the torrent is added stopped, then
    rechecked, and left stopped for post-processing to start."""
    qbit.client.torrents_files.return_value = _files((f"Album/{CLIENT_NAME}", 5))
    events: list[str] = []
    link = tmp_path / "links" / "tracker" / "Album" / CLIENT_NAME
    qbit.client.torrents_add.side_effect = lambda **_: events.append("add") or "Ok."
    qbit.client.torrents_recheck.side_effect = lambda **_: events.append(
        f"recheck(link exists={link.exists()})"
    )

    ok = await TorrentInjector().inject_matched_torrent(
        qbit, matched, local, link_dir="tracker", hash_match=True
    )

    assert ok is True  # nosec B101
    assert link.read_bytes() == b"audio"  # nosec B101
    assert not (link.parent / RAW_NAME).exists()  # nosec B101
    assert events == ["add", "recheck(link exists=True)"]  # nosec B101
    add_kwargs = qbit.client.torrents_add.call_args.kwargs
    assert add_kwargs["is_paused"] is True  # nosec B101
    assert add_kwargs["is_skip_checking"] is False  # nosec B101
    assert add_kwargs["save_path"] == str(tmp_path / "links" / "tracker")  # nosec B101
    qbit.client.torrents_files.assert_called_once_with(torrent_hash=matched.infohash)
    qbit.client.torrents_resume.assert_not_called()


async def test_falls_back_to_sanitized_names(
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """If the file list cannot be read, links use libtorrent 2.1 rules."""
    qbit.client.torrents_files.side_effect = qbittorrentapi.APIConnectionError("x")

    ok = await TorrentInjector().inject_matched_torrent(
        qbit, matched, local, link_dir="tracker"
    )

    assert ok is True  # nosec B101
    link = tmp_path / "links" / "tracker" / "Album" / CLIENT_NAME
    assert link.read_bytes() == b"audio"  # nosec B101
    assert qbit.client.method_calls.index(  # nosec B101
        call.torrents_recheck(torrent_hashes=matched.infohash)
    ) > qbit.client.method_calls.index(
        call.torrents_files(torrent_hash=matched.infohash)
    )


async def test_injection_fails_when_no_link_is_created(
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
) -> None:
    """No links at all fails the injection instead of rechecking nothing."""
    qbit.client.torrents_files.return_value = _files((f"Album/{CLIENT_NAME}", 5))
    (Path(local.download_dir) / "Local Album" / "01 Theme.flac").unlink()

    ok = await TorrentInjector().inject_matched_torrent(
        qbit, matched, local, link_dir="tracker"
    )

    assert ok is False  # nosec B101
    qbit.client.torrents_recheck.assert_not_called()
