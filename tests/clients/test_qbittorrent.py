"""Tests for QBittorrentClient."""

from unittest.mock import MagicMock

import anyio
import pytest
import qbittorrentapi

from nemorosa.clients.client_common import TorrentState
from nemorosa.clients.qbittorrent import QBittorrentClient, SyncSnapshot

pytestmark = pytest.mark.anyio


def make_client() -> QBittorrentClient:
    """Build a client with no configuration, to exercise one method alone."""
    client = QBittorrentClient.__new__(QBittorrentClient)
    client.client = MagicMock()
    client._snapshot = SyncSnapshot()
    client._sync_lock = anyio.Lock()
    return client


RED = "https://flacsfor.me/secret/announce"
OPS = "https://home.opsfet.ch/secret/announce"
TARGETS = {"flacsfor.me", "home.opsfet.ch"}


def full_update() -> dict:
    """An answer that holds every torrent: one album on RED, another on OPS."""
    return {
        "rid": 1,
        "full_update": True,
        "torrents": {
            "a": {"name": "Album", "state": "stalledUP"},
            "b": {"name": "Other", "state": "checkingUP"},
        },
        "trackers": {RED: ["a"], OPS: ["b"]},
    }


class TestSync:
    """Tests for what QBittorrentClient keeps from sync/maindata."""

    async def test_finds_trackers_without_listing_every_torrent(self) -> None:
        """Should answer from the sync data, and never ask for a list."""
        client = make_client()
        client.client.sync_maindata.return_value = full_update()

        assert await client.get_existing_trackers("Album", TARGETS) == {"flacsfor.me"}
        client.client.torrents_info.assert_not_called()

    async def test_asks_only_for_changes_after_the_first_time(self) -> None:
        """Should send the last rid, whichever method synced before."""
        client = make_client()
        client.client.sync_maindata.side_effect = [
            full_update(),
            {"rid": 2},
            {"rid": 3},
        ]

        await client.get_existing_trackers("Album", TARGETS)
        await client.get_torrents_for_monitoring({"a"})
        await client.get_existing_trackers("Album", TARGETS)

        rids = [c.kwargs["rid"] for c in client.client.sync_maindata.call_args_list]
        assert rids == [0, 1, 2]

    async def test_sees_a_torrent_added_later(self) -> None:
        """Should merge a cross seed that arrives in a later answer."""
        client = make_client()
        client.client.sync_maindata.side_effect = [
            full_update(),
            {
                "rid": 2,
                "torrents": {"c": {"name": "Album", "state": "stoppedUP"}},
                "trackers": {OPS: ["b", "c"]},
            },
        ]

        await client.get_existing_trackers("Album", TARGETS)

        assert await client.get_existing_trackers("Album", TARGETS) == TARGETS

    async def test_forgets_what_was_removed(self) -> None:
        """Should drop removed torrents and trackers."""
        client = make_client()
        client.client.sync_maindata.side_effect = [
            full_update(),
            {"rid": 2, "torrents_removed": ["a"], "trackers_removed": [RED]},
        ]

        await client.get_existing_trackers("Album", TARGETS)

        assert await client.get_existing_trackers("Album", TARGETS) == set()
        assert await client.get_torrents_for_monitoring({"a"}) == {}

    async def test_starts_over_on_a_full_update(self) -> None:
        """Should keep nothing from before the client restarted."""
        client = make_client()
        client.client.sync_maindata.side_effect = [
            full_update(),
            {"rid": 1, "full_update": True, "torrents": {}, "trackers": {}},
        ]

        await client.get_existing_trackers("Album", TARGETS)

        assert await client.get_existing_trackers("Album", TARGETS) == set()

    async def test_keeps_a_state_that_did_not_change(self) -> None:
        """Should not read a field that an answer leaves out as unknown."""
        client = make_client()
        client.client.sync_maindata.side_effect = [
            full_update(),
            {"rid": 2, "torrents": {"a": {"upspeed": 10}}},
        ]

        await client.get_torrents_for_monitoring({"a"})

        states = await client.get_torrents_for_monitoring({"a"})
        assert states == {"a": TorrentState.SEEDING}

    async def test_uses_the_last_snapshot_when_the_client_is_away(self) -> None:
        """Should answer from what is known, and keep the rid for later."""
        client = make_client()
        client.client.sync_maindata.side_effect = [
            full_update(),
            qbittorrentapi.APIConnectionError("away"),
        ]

        await client.get_existing_trackers("Album", TARGETS)

        assert await client.get_existing_trackers("Album", TARGETS) == {"flacsfor.me"}
        assert client._snapshot.rid == 1
