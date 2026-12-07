"""Deluge picks the sanitize_paths fallback rules from its libtorrent version."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from torf import Torrent

from nemorosa.clients.client_common import (
    ClientTorrentFile,
    ClientTorrentInfo,
    TorrentClient,
)
from nemorosa.clients.deluge import DelugeClient
from nemorosa.config import LinkType
from nemorosa.core.models import ProcessStatus
from nemorosa.core.processor import NemorosaCore
from nemorosa.filelinking import LIBTORRENT_2_0_RULES, LIBTORRENT_2_1_RULES


def _deluge(version_reply: object) -> DelugeClient:
    rpc = MagicMock()
    if isinstance(version_reply, Exception):
        rpc.call.side_effect = version_reply
    else:
        rpc.call.return_value = version_reply
    config = MagicMock(url="deluge://localhost:58846", effective_sanitize_paths=True)
    with patch("deluge_client.DelugeRPCClient", return_value=rpc):
        client = DelugeClient(config, MagicMock(), MagicMock())
    rpc.call.assert_called_once_with("core.get_libtorrent_version")
    return client


@pytest.mark.parametrize(
    ("reply", "rules"),
    [
        ("2.1.3.0", LIBTORRENT_2_1_RULES),
        ("2.0.10.0", LIBTORRENT_2_0_RULES),
        (RuntimeError("unknown method"), LIBTORRENT_2_0_RULES),
        (None, LIBTORRENT_2_0_RULES),
    ],
)
def test_rules_follow_libtorrent_version(reply: object, rules: dict) -> None:
    """2.1+ gets the 2.1 table; 2.0 or an unknown version gets 2.0's."""
    assert _deluge(reply).link_path_rules is rules  # nosec B101


def test_no_rules_when_sanitize_off() -> None:
    """sanitize_paths: false still means raw names."""
    client = _deluge("2.0.10.0")
    client.downloader_config.effective_sanitize_paths = False
    assert client.link_path_rules is None  # nosec B101


@pytest.mark.anyio
async def test_reverse_announce_links_with_the_clients_rules(tmp_path: Path) -> None:
    """Reverse announce into a client without file paths (Deluge) links with
    that client's rules, as normal injection does: libtorrent 2.0 drops
    U+200E from the root and keeps the C1 control in the file name."""
    (tmp_path / "links").mkdir()
    album = tmp_path / "downloads" / "Local Album"
    album.mkdir(parents=True)
    (album / "01.flac").write_bytes(b"audio")
    local = ClientTorrentInfo(
        hash="local",
        name="Local Album",
        files=[ClientTorrentFile(name="Local Album/01.flac", size=5, progress=1.0)],
        download_dir=str(tmp_path / "downloads"),
    )
    torrent = Torrent(trackers=["https://tracker.example/announce"])
    torrent.metainfo["info"]["name"] = "Album\u200e"
    torrent.metainfo["info"]["files"] = [{"path": ["Mark\u0092s.flac"], "length": 5}]
    torrent.metainfo["info"]["piece length"] = 16384
    torrent.metainfo["info"]["pieces"] = b"\x00" * 20
    deluge = MagicMock(spec=TorrentClient)
    deluge.supports_client_file_paths = False
    deluge.link_path_rules = LIBTORRENT_2_0_RULES
    deluge.inject_torrent = AsyncMock(return_value=(True, True))
    deluge.track_verification = AsyncMock()
    api = MagicMock(link_dir="tracker")
    api.download_torrent = AsyncMock(return_value=torrent)
    core = NemorosaCore(
        torrent_clients=[deluge],
        database=MagicMock(),
        searcher=MagicMock(),
        target_apis=[],
    )
    cfg = MagicMock()
    cfg.linking.enable_linking = True
    cfg.linking.link_type = LinkType.HARDLINK
    cfg.linking.link_dirs = [str(tmp_path / "links")]

    with patch("nemorosa.config.cfg", cfg, create=True):
        response = await core._inject_reverse_announce(
            deluge,
            api,
            "1",
            "name",
            "https://tracker.example/1",
            local,
            {"Mark\u0092s.flac": 5},
        )

    assert response.status == ProcessStatus.SUCCESS  # nosec B101
    link = tmp_path / "links" / "tracker" / "Album" / "Mark\u0092s.flac"
    assert link.read_bytes() == b"audio"  # nosec B101
