"""Tests for what every torrent client shares."""

from unittest.mock import MagicMock, patch

import pytest

from nemorosa.clients.qbittorrent import QBittorrentClient


def test_filter_log_has_no_passkey(caplog: pytest.LogCaptureFixture) -> None:
    """An announce URL holds the passkey, so only its host is logged."""
    client = QBittorrentClient.__new__(QBittorrentClient)
    torrent = MagicMock(trackers=["https://flacsfor.me/SECRET/announce"])

    with patch("nemorosa.clients.client_common.config") as mock_config:
        mock_config.cfg.global_config.check_trackers = ["home.opsfet.ch"]
        with caplog.at_level("DEBUG", logger="nemorosa"):
            assert client._should_include_torrent(torrent) is False

    assert "flacsfor.me" in caplog.text
    assert "SECRET" not in caplog.text
