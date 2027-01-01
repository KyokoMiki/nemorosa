"""Unit tests for how requests are repeated on the JSON sites."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientPayloadError, ServerDisconnectedError

from nemorosa.trackers import (
    GazelleJSONAPI,
    RequestException,
    api_common,
    get_api_instance,
)
from nemorosa.trackers.api_common import RateLimitedException

pytestmark = pytest.mark.anyio

BROWSE = {
    "results": [
        {"groupName": "Gira", "torrents": [{"torrentId": 99550, "size": 252404618}]}
    ]
}


class FakeResponse:
    """The part of an aiohttp response that request() reads."""

    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.status = status
        self.headers = headers
        self.content = MagicMock()
        self.content.iter_chunked = self._chunks
        self._body = body

    async def _chunks(self, _size: int):
        yield self._body

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


def ok(response: Any) -> FakeResponse:
    body = {"status": "success", "response": response}
    return FakeResponse(200, json.dumps(body).encode(), {})


def failure(status: int, error: str, **headers: str) -> FakeResponse:
    body = {"status": "failure", "error": error}
    headers = {k.replace("_", "-"): v for k, v in headers.items()}
    return FakeResponse(status, json.dumps(body).encode(), headers)


JSON_SITES = [
    "https://redacted.sh",
    "https://orpheus.network",
    "https://libble.me",
]
every_json_site = pytest.mark.parametrize("server", JSON_SITES)


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch, server: str):
    """The API as the config builds it, with the network replaced."""
    instance = get_api_instance(server, api_key="secret")
    assert isinstance(instance, GazelleJSONAPI)
    monkeypatch.setattr(instance, "_rate_limiter", AsyncMock())
    monkeypatch.setattr(instance.client, "get", MagicMock())
    monkeypatch.setattr(api_common.anyio, "sleep", AsyncMock())
    yield instance
    await instance.close()


def answer(api: GazelleJSONAPI, *responses: FakeResponse | Exception) -> None:
    api.client.get.side_effect = responses  # type: ignore[attr-defined]


@every_json_site
class TestRateLimit:
    """Retry-After is honoured, within reason."""

    async def test_waits_then_retries(self, api: GazelleJSONAPI) -> None:
        limited = failure(429, "Rate limit exceeded", Retry_After="7")
        answer(api, limited, ok(BROWSE))
        assert len(await api.search_torrent_by_filename("a.flac")) == 1
        api_common.anyio.sleep.assert_awaited_once_with(7.0)  # type: ignore[attr-defined]

    @pytest.mark.parametrize("headers", [{}, {"Retry_After": "3600"}])
    async def test_gives_up_on_a_quota(
        self, api: GazelleJSONAPI, headers: dict[str, str]
    ) -> None:
        answer(api, failure(429, "limit reached", **headers))
        with pytest.raises(RateLimitedException):
            await api.search_torrent_by_filename("a.flac")
        api_common.anyio.sleep.assert_not_awaited()  # type: ignore[attr-defined]

    async def test_stops_retrying(self, api: GazelleJSONAPI) -> None:
        answer(api, *[failure(429, "slow down", Retry_After="1") for _ in range(9)])
        with pytest.raises(RequestException):
            await api.search_torrent_by_filename("a.flac")
        assert api.client.get.call_count == 3  # type: ignore[attr-defined]


@every_json_site
class TestConnectionFailure:
    """A dropped connection says nothing about the torrent, so ask again."""

    @pytest.mark.parametrize(
        "error",
        [TimeoutError(), ServerDisconnectedError(), ClientPayloadError("cut short")],
    )
    async def test_retries(self, api: GazelleJSONAPI, error: Exception) -> None:
        answer(api, error, error, ok(BROWSE))
        assert len(await api.search_torrent_by_filename("a.flac")) == 1

    async def test_gives_up(self, api: GazelleJSONAPI) -> None:
        answer(api, *[TimeoutError() for _ in range(9)])
        with pytest.raises(RequestException, match="TimeoutError"):
            await api.search_torrent_by_filename("a.flac")
        assert api.client.get.call_count == 3  # type: ignore[attr-defined]
