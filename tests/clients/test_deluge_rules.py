"""Deluge picks the sanitize_paths fallback rules from its libtorrent version."""

from unittest.mock import MagicMock, patch

import pytest

from nemorosa.clients.deluge import DelugeClient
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
