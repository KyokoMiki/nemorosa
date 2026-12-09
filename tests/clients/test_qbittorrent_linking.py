"""Linking-mode injection into qBittorrent at client-reported file paths.

Both entry points (matched injection and reverse announce) are covered.
The torrent is added stopped and renamed, its file list is read back from
qBittorrent, links are created at exactly those paths, and only then is it
rechecked.
qBittorrent's WebAPI is mocked; files are linked on a real temp filesystem.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import qbittorrentapi
from torf import Torrent

from nemorosa import filelinking
from nemorosa.clients.client_common import ClientTorrentFile, ClientTorrentInfo
from nemorosa.clients.qbittorrent import QBittorrentClient
from nemorosa.config import LinkType
from nemorosa.core.injector import TorrentInjector
from nemorosa.core.models import ProcessStatus
from nemorosa.core.processor import NemorosaCore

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


def _make_torrent(name: str, files: list[tuple[str, int]]) -> Torrent:
    """A multi-file torrent with the given raw names (piece hashes are dummies)."""
    t = Torrent(trackers=["https://tracker.example/announce"])
    t.metainfo["info"]["name"] = name
    t.metainfo["info"]["files"] = [
        {"path": path.split("/"), "length": size} for path, size in files
    ]
    t.metainfo["info"]["piece length"] = 16384
    pieces = -(-sum(size for _, size in files) // 16384)
    t.metainfo["info"]["pieces"] = b"\x00" * 20 * pieces
    return t


def _export_source(qbit: QBittorrentClient, name: str, files: list) -> None:
    """Let qBittorrent export the source torrent's .torrent (torrents/export)."""
    qbit.client.torrents_export.return_value = _make_torrent(name, files).dump()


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
def local(tmp_path: Path, qbit: QBittorrentClient) -> ClientTorrentInfo:
    """A completed local torrent whose single file is named differently."""
    _export_source(qbit, "Local Album", [("01 Theme.flac", 5)])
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
    return _make_torrent("Album", [(RAW_NAME, 5)])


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


# --- torrents/add arguments ---


async def test_add_without_linking_ignores_download_path(
    cfg: MagicMock, qbit: QBittorrentClient, matched: Torrent
) -> None:
    """The non-linking add also points qBittorrent at save_path only, and
    leaves the content layout to the server (data is laid out as it was)."""
    cfg.linking.enable_linking = False

    await qbit._add_torrent(matched.dump(), "/downloads", hash_match=False)

    add_kwargs = qbit.client.torrents_add.call_args.kwargs
    assert add_kwargs["use_download_path"] is False  # nosec B101
    assert add_kwargs["content_layout"] is None  # nosec B101
    assert add_kwargs["save_path"] == "/downloads"  # nosec B101


# --- Root rename outside the client-path flow ---


@pytest.mark.parametrize(
    "enable_linking", [False, True], ids=["no-linking", "in-place"]
)
async def test_in_place_rename_conflict_is_left_alone(
    enable_linking: bool,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    matched: Torrent,
) -> None:
    """A cross-seed sharing the source's data in place (non-linking mode, or
    linking mode's in-place fallback) keeps the old no-op on a rename 409:
    renaming the reported root could rename the source's own folder."""
    cfg.linking.enable_linking = enable_linking
    qbit.client.torrents_rename_folder.side_effect = qbittorrentapi.Conflict409Error(
        "Invalid path"
    )
    qbit.client.torrents_files.return_value = _files(("CD1/a.flac", 5))

    ok, _ = await qbit.inject_torrent(matched, "/downloads", "Local Album", {}, False)

    assert ok is True  # nosec B101
    qbit.client.torrents_rename_folder.assert_called_once_with(
        torrent_hash=matched.infohash, old_path="Album", new_path="Local Album"
    )
    qbit.client.torrents_files.assert_not_called()


# --- Injection flow ---

Inject = Callable[[Torrent, ClientTorrentInfo], Awaitable[bool]]


@pytest.fixture(params=["matched", "reverse_announce"])
def inject(request: pytest.FixtureRequest, qbit: QBittorrentClient) -> Inject:
    """Run an injection through either entry point that links at client paths.

    "matched" is TorrentInjector.inject_matched_torrent (as a hash match, which
    must still be checked); "reverse_announce" is
    NemorosaCore._inject_reverse_announce, whose tracker file list
    deliberately disagrees with the client's names.
    """
    if request.param == "matched":

        async def run_matched(torrent: Torrent, local: ClientTorrentInfo) -> bool:
            return await TorrentInjector().inject_matched_torrent(
                qbit, torrent, local, link_dir="tracker", hash_match=True
            )

        return run_matched

    core = NemorosaCore(
        torrent_clients=[qbit],
        database=MagicMock(),
        searcher=MagicMock(),
        target_apis=[],
    )
    qbit.track_verification = AsyncMock()

    async def run_reverse(torrent: Torrent, local: ClientTorrentInfo) -> bool:
        api = MagicMock(link_dir="tracker")
        api.download_torrent = AsyncMock(return_value=torrent)
        response = await core._inject_reverse_announce(
            qbit,
            api,
            "1",
            "name",
            "https://tracker.example/1",
            local,
            {RAW_NAME: 5},
        )
        return response.status == ProcessStatus.SUCCESS

    return run_reverse


class FakeQbitFolders:
    """Models how qBittorrent reports and renames a torrent's root folder.

    The root starts as libtorrent's sanitized name and torrents/files reports
    it. rename_folder moves it to the new name verbatim (libtorrent does not
    sanitize renames) and 409s for a folder that does not exist.
    """

    def __init__(self, qbit: QBittorrentClient, root: str, files: list) -> None:
        self.root = root
        self.files = files
        self.renamed_to: list[str] = []
        qbit.client.torrents_files.side_effect = self.torrents_files
        qbit.client.torrents_rename_folder.side_effect = self.rename_folder

    def torrents_files(self, torrent_hash: str):
        return _files(*((f"{self.root}/{n}", size) for n, size in self.files))

    def rename_folder(self, torrent_hash: str, old_path: str, new_path: str):
        if old_path != self.root:
            raise qbittorrentapi.Conflict409Error("Invalid path")
        self.renamed_to.append(new_path)
        self.root = new_path


def _all_paths(root: Path) -> list[str]:
    return [str(p) for p in root.rglob("*")]


async def test_links_at_client_reported_names(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """Links use qBittorrent's names after the rename; the torrent is added
    stopped, then rechecked, and left stopped for post-processing to start."""
    fake = FakeQbitFolders(qbit, "Album", [(CLIENT_NAME, 5)])
    events: list[str] = []
    link = tmp_path / "links" / "tracker" / "Local Album" / CLIENT_NAME
    qbit.client.torrents_add.side_effect = lambda **_: events.append("add") or "Ok."
    qbit.client.torrents_recheck.side_effect = lambda **_: events.append(
        f"recheck(link exists={link.exists()})"
    )

    ok = await inject(matched, local)

    assert ok is True  # nosec B101
    assert fake.renamed_to == ["Local Album"]  # nosec B101
    assert link.read_bytes() == b"audio"  # nosec B101
    assert not (link.parent / RAW_NAME).exists()  # nosec B101
    assert events == ["add", "recheck(link exists=True)"]  # nosec B101
    add_kwargs = qbit.client.torrents_add.call_args.kwargs
    assert add_kwargs["is_paused"] is True  # nosec B101
    assert add_kwargs["is_skip_checking"] is False  # nosec B101
    assert add_kwargs["use_download_path"] is False  # nosec B101
    assert add_kwargs["content_layout"] == "Original"  # nosec B101
    assert add_kwargs["save_path"] == str(tmp_path / "links" / "tracker")  # nosec B101
    qbit.client.torrents_files.assert_called_once_with(torrent_hash=matched.infohash)
    qbit.client.torrents_resume.assert_not_called()


async def test_rename_target_is_sanitized_source_root(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """A source whose raw name has U+200B is on disk (and reported by the
    client) without them; the rename target and the links must match that."""
    raw_name = "Milo - Who Told You To Think\u200b\u200b\u200b!\u200b!"
    clean_name = "Milo - Who Told You To Think!!"
    (tmp_path / "links").mkdir()
    (tmp_path / "downloads" / clean_name).mkdir(parents=True)
    (tmp_path / "downloads" / clean_name / "01 Theme.flac").write_bytes(b"audio")
    local = ClientTorrentInfo(
        hash="local",
        name=raw_name,
        files=[
            ClientTorrentFile(name=f"{clean_name}/01 Theme.flac", size=5, progress=1.0)
        ],
        download_dir=str(tmp_path / "downloads"),
    )
    _export_source(qbit, raw_name, [("01 Theme.flac", 5)])
    fake = FakeQbitFolders(qbit, "Album", [(CLIENT_NAME, 5)])

    ok = await inject(matched, local)

    assert ok is True  # nosec B101
    assert fake.renamed_to == [clean_name]  # nosec B101
    qbit.client.torrents_rename.assert_called_once_with(
        torrent_hash=matched.infohash, new_torrent_name=clean_name
    )
    link = tmp_path / "links" / "tracker" / clean_name / CLIENT_NAME
    assert link.read_bytes() == b"audio"  # nosec B101
    reported = [f.name for f in fake.torrents_files(matched.infohash)]
    assert reported == [f"{clean_name}/{CLIENT_NAME}"]  # nosec B101
    every_path = _all_paths(tmp_path / "links") + reported + fake.renamed_to
    assert not [p for p in every_path if "\u200b" in p]  # nosec B101


async def test_rename_target_is_client_reported_root(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """The rename target is the source's folder exactly as the client reports
    it, even where the libtorrent 2.1 rules would give something else."""
    raw_name = "Album\u200b (Deluxe)"
    # Not what the 2.1 rules give ("Album (Deluxe)"): e.g. renamed by the user
    client_root = "Album \u00ad(Deluxe Edition)"
    (tmp_path / "links").mkdir()
    (tmp_path / "downloads" / client_root).mkdir(parents=True)
    (tmp_path / "downloads" / client_root / "01 Theme.flac").write_bytes(b"audio")
    local = ClientTorrentInfo(
        hash="local",
        name=raw_name,
        files=[
            ClientTorrentFile(name=f"{client_root}/01 Theme.flac", size=5, progress=1.0)
        ],
        download_dir=str(tmp_path / "downloads"),
    )
    _export_source(qbit, raw_name, [("01 Theme.flac", 5)])
    fake = FakeQbitFolders(qbit, "Album", [(CLIENT_NAME, 5)])

    ok = await inject(matched, local)

    assert ok is True  # nosec B101
    assert fake.renamed_to == [client_root]  # nosec B101
    link = tmp_path / "links" / "tracker" / client_root / CLIENT_NAME
    assert link.read_bytes() == b"audio"  # nosec B101


async def test_rename_starts_from_the_client_reported_root(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """The cross-seed's raw name has U+200B that the client dropped from its
    folder: the rename must start from the folder the client reports."""
    matched.metainfo["info"]["name"] = "Album\u200b"
    fake = FakeQbitFolders(qbit, "Album", [(CLIENT_NAME, 5)])

    ok = await inject(matched, local)

    assert ok is True  # nosec B101
    assert fake.renamed_to == ["Local Album"]  # nosec B101
    link = tmp_path / "links" / "tracker" / "Local Album" / CLIENT_NAME
    assert link.read_bytes() == b"audio"  # nosec B101


async def test_no_rename_when_source_has_no_root(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """A source added with "No subfolder" whose only folder is CD1/: CD1 is
    not a root, so the cross-seed keeps its root and the links follow the
    cross-seed's reported paths."""
    (tmp_path / "links").mkdir()
    (tmp_path / "downloads" / "CD1").mkdir(parents=True)
    (tmp_path / "downloads" / "CD1" / "01 Theme.flac").write_bytes(b"audio")
    local = ClientTorrentInfo(
        hash="local",
        name="Album",
        files=[ClientTorrentFile(name="CD1/01 Theme.flac", size=5, progress=1.0)],
        download_dir=str(tmp_path / "downloads"),
    )
    _export_source(qbit, "Album", [("CD1/01 Theme.flac", 5)])
    fake = FakeQbitFolders(qbit, "Album", [(CLIENT_NAME, 5)])

    ok = await inject(matched, local)

    assert ok is True  # nosec B101
    assert fake.renamed_to == []  # nosec B101
    qbit.client.torrents_rename.assert_not_called()
    target = tmp_path / "links" / "tracker"
    on_disk = [str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()]
    reported = [f.name for f in fake.torrents_files(matched.infohash)]
    assert on_disk == reported == [f"Album/{CLIENT_NAME}"]  # nosec B101
    assert (target / reported[0]).samefile(  # nosec B101
        tmp_path / "downloads" / "CD1" / "01 Theme.flac"
    )


async def test_falls_back_to_sanitized_names(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """If the file list cannot be read, links use libtorrent 2.1 rules under
    the rename target."""
    qbit.client.torrents_files.side_effect = qbittorrentapi.APIConnectionError("x")

    ok = await inject(matched, local)

    assert ok is True  # nosec B101
    link = tmp_path / "links" / "tracker" / "Local Album" / CLIENT_NAME
    assert link.read_bytes() == b"audio"  # nosec B101
    calls = qbit.client.method_calls
    hash_ = matched.infohash
    rename = calls.index(
        call.torrents_rename_folder(
            torrent_hash=hash_, old_path="Album", new_path="Local Album"
        )
    )
    files = calls.index(call.torrents_files(torrent_hash=hash_))
    recheck = calls.index(call.torrents_recheck(torrent_hashes=hash_))
    assert rename < files < recheck  # nosec B101


async def test_injection_fails_when_no_link_is_created(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    local: ClientTorrentInfo,
    matched: Torrent,
    tmp_path: Path,
) -> None:
    """No links at all fails at once (no retries), removes the torrent with its
    data kept, and leaves no directories behind."""
    FakeQbitFolders(qbit, "Album", [(CLIENT_NAME, 5)])
    (Path(local.download_dir) / "Local Album" / "01 Theme.flac").unlink()

    ok = await inject(matched, local)

    assert ok is False  # nosec B101
    qbit.client.torrents_files.assert_called_once()
    qbit.client.torrents_recheck.assert_not_called()
    qbit.client.torrents_delete.assert_called_once_with(
        torrent_hashes=matched.infohash, delete_files=False
    )
    assert _all_paths(tmp_path / "links") == []  # nosec B101


async def test_failed_attempt_removes_only_its_own_links(
    inject: Inject,
    cfg: MagicMock,
    qbit: QBittorrentClient,
    no_sleep: None,
    tmp_path: Path,
) -> None:
    """Linking that breaks midway removes the links it made and nothing else."""
    album = tmp_path / "downloads" / "Local Album"
    album.mkdir(parents=True)
    names = ["01.flac", "02.flac", "03.flac"]
    for i, name in enumerate(names):
        (album / name).write_bytes(b"x" * (i + 1))
    local = ClientTorrentInfo(
        hash="local",
        name="Local Album",
        files=[
            ClientTorrentFile(name=f"Local Album/{n}", size=i + 1, progress=1.0)
            for i, n in enumerate(names)
        ],
        download_dir=str(tmp_path / "downloads"),
    )
    torrent = Torrent(trackers=["https://tracker.example/announce"])
    torrent.metainfo["info"]["name"] = "Album"
    torrent.metainfo["info"]["files"] = [
        {"path": [n], "length": i + 1} for i, n in enumerate(names)
    ]
    torrent.metainfo["info"]["piece length"] = 16384
    torrent.metainfo["info"]["pieces"] = b"\x00" * 20
    _export_source(qbit, "Local Album", [(n, i + 1) for i, n in enumerate(names)])
    FakeQbitFolders(qbit, "Album", [(n, i + 1) for i, n in enumerate(names)])
    # Already there before this attempt: one of the link paths, and a neighbour
    linked_dir = tmp_path / "links" / "tracker" / "Local Album"
    linked_dir.mkdir(parents=True)
    (linked_dir / "01.flac").write_bytes(b"older")
    (linked_dir / "unrelated.txt").write_bytes(b"keep")

    real_create_file_link = filelinking.create_file_link

    def create_file_link(
        source: Path,
        dest: Path,
        link_type: LinkType | None = None,
        created: list[Path] | None = None,
    ) -> bool:
        if dest.name == "03.flac":
            raise RuntimeError("disk went away")
        return real_create_file_link(source, dest, link_type, created)

    with patch.object(filelinking, "create_file_link", create_file_link):
        ok = await inject(torrent, local)

    assert ok is False  # nosec B101
    qbit.client.torrents_delete.assert_called_once_with(
        torrent_hashes=torrent.infohash, delete_files=False
    )
    qbit.client.torrents_recheck.assert_not_called()
    assert not (linked_dir / "02.flac").exists()  # nosec B101
    assert (linked_dir / "01.flac").read_bytes() == b"older"  # nosec B101
    assert (linked_dir / "unrelated.txt").read_bytes() == b"keep"  # nosec B101
    assert (album / "02.flac").read_bytes() == b"xx"  # nosec B101
