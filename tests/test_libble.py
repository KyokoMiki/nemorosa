"""Unit tests for Libble's token API."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from torf import Torrent

from nemorosa.core.searcher import TorrentSearcher
from nemorosa.trackers import (
    InvalidCredentialsException,
    api_common,
    get_api_instance,
)
from nemorosa.trackers.api_common import RateLimitedException
from nemorosa.trackers.libble import Libble, LibbleAPI

from .test_requests import BROWSE, FakeResponse, answer, failure, ok

pytestmark = pytest.mark.anyio

FOUND = {"torrent": {"id": 99550, "size": 252404618}, "group": {"name": "Gira"}}


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch):
    """The API as the config builds it, with the network replaced."""
    instance = get_api_instance("https://libble.me", api_key="secret")
    assert isinstance(instance, LibbleAPI)
    monkeypatch.setattr(instance, "_rate_limiter", AsyncMock())
    monkeypatch.setattr(instance.client, "get", MagicMock())
    monkeypatch.setattr(api_common.anyio, "sleep", AsyncMock())
    yield instance
    await instance.close()


class TestSelection:
    """The config decides between the API and the pages."""

    async def test_cookie_alone_scrapes(self) -> None:
        api = get_api_instance("https://libble.me")
        await api.close()
        assert isinstance(api, Libble)

    @pytest.mark.parametrize("key", ["secret", "token secret", " secret "])
    async def test_token_is_sent_with_its_prefix(self, key: str) -> None:
        api = get_api_instance("https://libble.me", api_key=key)
        await api.close()
        assert api.client.headers["Authorization"] == "token secret"


class TestAuth:
    """The login check has no passkey to look for."""

    async def test_accepts_index_without_a_passkey(self, api: LibbleAPI) -> None:
        answer(api, ok({"username": "u", "id": 1, "userstats": {}}))
        await api.auth()
        assert api.passkey is None

    async def test_rejects_bad_token(self, api: LibbleAPI) -> None:
        answer(api, failure(401, "Invalid API token"))
        with pytest.raises(InvalidCredentialsException):
            await api.auth()


class TestSearch:
    """What the filename search sends and reads."""

    async def test_filename_result(self, api: LibbleAPI) -> None:
        answer(api, ok(BROWSE))
        results = await api.search_torrent_by_filename("a.flac")
        assert [(r.torrent_id, r.size) for r in results] == [(99550, 252404618)]

    async def test_brackets_are_left_out_of_the_query(self, api: LibbleAPI) -> None:
        answer(api, ok(BROWSE))
        await api.search_torrent_by_filename("15 - Lie_(Feat. A) [x].flac")
        params = api.client.get.call_args.kwargs["params"]  # type: ignore[attr-defined]
        assert params["filelist"] == "15 - Lie_Feat. A x.flac"


class TestPasskey:
    """A hash match needs an announce URL, and the API has no passkey."""

    async def test_first_match_downloads_and_the_next_does_not(
        self, api: LibbleAPI, local_torrent: Torrent
    ) -> None:
        site_copy = Torrent.copy(local_torrent)
        site_copy.trackers = ["https://tracker.libble.me:34443/pk/announce"]
        download = FakeResponse(200, site_copy.dump(), {})
        searcher = TorrentSearcher()

        answer(api, ok(FOUND), download)
        tid, first = await searcher.hash_based_search(
            torrent_object=local_torrent, api=api
        )
        answer(api, ok(FOUND))
        _, second = await searcher.hash_based_search(
            torrent_object=local_torrent, api=api
        )

        assert tid == 99550
        assert first is not None and second is not None
        assert first.trackers.flat == second.trackers.flat
        assert api.passkey == "pk"

    async def test_failed_download_keeps_the_match(
        self, api: LibbleAPI, local_torrent: Torrent
    ) -> None:
        """The ID is saved, so the download is tried again later."""
        answer(api, ok(FOUND), failure(429, "download limit"))
        found = await TorrentSearcher().hash_based_search(
            torrent_object=local_torrent, api=api
        )
        assert found == (99550, None)


class TestDownloadQuota:
    """Libble refuses downloads past a daily number."""

    async def test_asks_once_until_the_wait_is_over(
        self, api: LibbleAPI, local_torrent: Torrent
    ) -> None:
        answer(api, failure(429, "Daily download limit reached"))
        for _ in range(2):
            with pytest.raises(RateLimitedException):
                await api.download_torrent(1)
        assert api.client.get.call_count == 1  # type: ignore[attr-defined]

        api._no_download_before = 0.0
        site_copy = Torrent.copy(local_torrent)
        site_copy.trackers = ["https://tracker.libble.me:34443/pk/announce"]
        answer(api, FakeResponse(200, site_copy.dump(), {}))
        assert (await api.download_torrent(1)).infohash == local_torrent.infohash

    @pytest.mark.parametrize(
        ("error", "minutes"),
        [
            ("Daily download limit reached. Next new torrent in 9 h 43 min", 584),
            ("Daily download limit reached. Next new torrent in 43 min", 44),
            ("Daily download limit reached. Next new torrent in 2 h", 121),
            ("Daily download limit reached. Next new torrent in 0 min", 1),
            ("Daily download limit reached. Next new torrent in a while", 30),
            ("Daily download limit reached", 30),
        ],
    )
    async def test_waits_as_long_as_the_refusal_says(
        self,
        api: LibbleAPI,
        monkeypatch: pytest.MonkeyPatch,
        error: str,
        minutes: int,
    ) -> None:
        now = 1000.0
        monkeypatch.setattr(api_common.anyio, "current_time", lambda: now)
        answer(api, failure(429, error), failure(429, error))
        with pytest.raises(RateLimitedException):
            await api.download_torrent(1)

        now += minutes * 60 - 1
        with pytest.raises(RateLimitedException):
            await api.download_torrent(1)
        assert api.client.get.call_count == 1  # type: ignore[attr-defined]

        now += 1
        with pytest.raises(RateLimitedException):
            await api.download_torrent(1)
        assert api.client.get.call_count == 2  # type: ignore[attr-defined]

    async def test_wait_is_shorter_than_an_hourly_retry(self) -> None:
        assert LibbleAPI._refused_download_wait < 3600


@pytest.fixture
def local_torrent(tmp_path) -> Torrent:
    album = tmp_path / "album"
    album.mkdir()
    (album / "01 - Track.flac").write_bytes(b"\x00" * 1024)
    torrent = Torrent(path=str(album))
    torrent.generate()
    return torrent
