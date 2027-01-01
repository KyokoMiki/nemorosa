"""Unit tests for the request budget of Orpheus."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nemorosa.trackers import RequestException, get_api_instance
from nemorosa.trackers.api_common import RateLimitedException
from nemorosa.trackers.orpheus import OrpheusAPI

pytestmark = pytest.mark.anyio

BUDGET = 60_000
COSTS = {"endpoint": 500, "browse": 10_000, "torrent": 1_500, "download": 1_000}
CATALOG = [
    {"endpoint": name, "alias": [], "cost": cost} for name, cost in COSTS.items()
]


class Site:
    """Orpheus: a fixed window that starts at the first call, and a clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.ends = 0.0
        self.balance = BUDGET
        self.costs = dict(COSTS)
        self.headers: dict[str, str] = {}
        self.calls: list[str] = []
        self.sleeps: list[float] = []
        self.refused = 0
        # Answers that replace the site's own, first in first out.
        self.instead: list[Any] = []
        # What comes back in place of every search.
        self.lost: Any = None

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def spend(self, cost: int) -> bool:
        if self.now >= self.ends:
            self.ends = self.now + 60
            self.balance = BUDGET
        self.balance -= cost
        return self.balance >= 0

    def get(self, _url: str, params: dict[str, Any]) -> MagicMock:
        action = params["action"]
        self.calls.append(action)
        allowed = self.spend(self.costs[action])
        ttl = max(1, int(self.ends - self.now))
        body: dict[str, Any] = {
            "status": "success",
            "response": {"results": []},
            "info": {"balance": self.balance, "ttl": ttl},
        }
        status, headers = 200, {}
        if action == "endpoint":
            body["response"] = [
                e | {"cost": self.costs[e["endpoint"]]} for e in CATALOG
            ]
        if not allowed:
            self.refused += 1
            status, headers = 429, {"Retry-After": str(ttl)} | self.headers
            body |= {"status": "failure", "error": "Rate limit exceeded"}
        content = b"d4:infoe" if action == "download" else json.dumps(body).encode()

        answer = self.instead.pop(0) if self.instead else None
        if self.lost is not None and action == "browse":
            answer = self.lost
        if answer is not None:
            if isinstance(answer, Exception):
                raise answer
            status, content = answer

        async def chunks(_size: int):
            yield content

        response = MagicMock(status=status, headers=headers)
        response.content.iter_chunked = chunks
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=None)
        return context


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch, site: Site):
    instance = get_api_instance("https://orpheus.network", api_key="secret")
    assert isinstance(instance, OrpheusAPI)
    monkeypatch.setattr(instance, "_rate_limiter", AsyncMock())
    monkeypatch.setattr(instance.client, "get", site.get)
    monkeypatch.setattr("anyio.sleep", site.sleep)
    monkeypatch.setattr("anyio.current_time", lambda: site.now)
    yield instance
    await instance.close()


class TestBudget:
    """A request is only sent when there are credits for it."""

    async def test_never_overspends(self, api: OrpheusAPI, site: Site) -> None:
        for _ in range(20):
            await api.api("torrent", hash="0")
            await api.api("browse", filelist="a.flac")
        assert site.refused == 0
        assert site.calls.count("browse") == 20

    async def test_leaves_room_for_another_tool(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        """Another tool can search at any moment, and nobody is refused."""
        for _ in range(20):
            await api.api("browse", filelist="a.flac")
            assert site.balance >= COSTS["browse"]

    async def test_wakes_after_the_renewal(self, api: OrpheusAPI, site: Site) -> None:
        while not site.sleeps:
            await api.api("browse", filelist="a.flac")
        assert site.sleeps == [61]

    async def test_follows_a_new_price(self, api: OrpheusAPI, site: Site) -> None:
        site.costs["browse"] = 25_000
        for _ in range(6):
            await api.api("browse", filelist="a.flac")
        assert site.refused == 0

    async def test_counts_a_download(self, api: OrpheusAPI, site: Site) -> None:
        """Its reply is a torrent, which says nothing about the budget."""
        url = "https://orpheus.network/ajax.php"
        await api.api("torrent", hash="0")
        for _ in range(5):
            await api.request(url, params={"action": "download", "id": 1})
        assert api._balance == site.balance

    async def test_run_of_downloads_does_not_overspend(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        url = "https://orpheus.network/ajax.php"
        for _ in range(300):
            await api.request(url, params={"action": "download", "id": 1})
        assert site.refused == 0

    async def test_start_in_a_window_that_is_used_up(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        """The wait is in whole seconds, and the window ends within one."""
        site.spend(BUDGET)
        site.now += 29.1
        await api.api("browse", filelist="a.flac")
        assert site.refused == 1
        assert site.calls == ["endpoint", "endpoint", "browse"]

    async def test_does_not_wait_for_hours(self, api: OrpheusAPI, site: Site) -> None:
        """One request fails, and the others are not held up behind it."""
        await api.api("torrent", hash="0")
        site.spend(site.balance)
        site.headers = {"Retry-After": "86400"}
        for _ in range(2):
            with pytest.raises(RateLimitedException):
                await api.api("torrent", hash="0")
        assert site.sleeps == []
        assert site.refused == 1

    async def test_waits_out_what_another_tool_spent(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        await api.api("browse", filelist="a.flac")
        site.spend(site.balance)
        await api.api("browse", filelist="a.flac")
        assert site.refused == 1
        assert site.calls == ["endpoint", "browse", "browse", "browse"]
        assert sum(site.sleeps) == 61

    async def test_counts_a_request_without_an_answer(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        """The site charged it, although the reply was lost."""
        await api.api("browse", filelist="a.flac")
        site.instead = [TimeoutError()] * 2
        for _ in range(10):
            await api.api("browse", filelist="a.flac")
        assert site.refused == 0

    @pytest.mark.parametrize("lost", [(502, b"<html>"), TimeoutError()])
    async def test_run_without_answers_does_not_overspend(
        self, api: OrpheusAPI, site: Site, lost: Any
    ) -> None:
        """Nothing says what is left, right after a renewal."""
        await api.api("browse", filelist="a.flac")
        site.now += 120
        # The catalog gets through, and the searches do not.
        site.lost = lost
        for _ in range(12):
            with pytest.raises(RequestException):
                await api.api("browse", filelist="a.flac")
        assert site.refused == 0


class TestCatalog:
    """The costs come from the site."""

    async def test_is_asked_for_once_an_hour(self, api: OrpheusAPI, site: Site) -> None:
        for _ in range(3):
            await api.api("torrent", hash="0")
        assert site.calls.count("endpoint") == 1
        site.now += 3600
        await api.api("torrent", hash="0")
        assert site.calls.count("endpoint") == 2

    async def test_unknown_action_is_not_sent(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        with pytest.raises(RequestException, match="no API action"):
            await api.api("nonsense")
        assert site.calls == ["endpoint"]

    async def test_failure_means_no_budget(self, api: OrpheusAPI, site: Site) -> None:
        site.instead = [(200, b'{"status": "failure", "error": "no such endpoint"}')]
        for _ in range(3):
            await api.api("torrent", hash="0")
        assert site.calls == ["endpoint", *["torrent"] * 3]

    @pytest.mark.parametrize(
        "answer",
        [
            (502, b"<html>"),
            (503, b'{"status": "failure", "error": "down"}'),
            (200, b"<html>"),
            (200, b"{}"),
            (200, b'{"status": "success", "response": {"odd": 1}}'),
        ],
    )
    async def test_no_answer_is_not_no_budget(
        self, api: OrpheusAPI, site: Site, answer: tuple[int, bytes]
    ) -> None:
        site.instead = [answer]
        with pytest.raises(RequestException):
            await api.api("browse", filelist="a.flac")
        assert site.calls == ["endpoint"]
        await api.api("browse", filelist="a.flac")
        assert site.calls == ["endpoint", "endpoint", "browse"]

    async def test_gives_up_when_always_refused(
        self, api: OrpheusAPI, site: Site
    ) -> None:
        site.costs["endpoint"] = BUDGET + 1
        with pytest.raises(RateLimitedException):
            await api.api("browse", filelist="a.flac")
        assert site.calls == ["endpoint"] * 3
