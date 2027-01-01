"""Unit tests for the errors of every JSON site."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from nemorosa.core.searcher import TorrentSearcher
from nemorosa.trackers import (
    GazelleGamesNet,
    GazelleJSONAPI,
    get_api_instance,
)

pytestmark = pytest.mark.anyio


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


def failure(status: int, error: str, **headers: str) -> FakeResponse:
    body = {"status": "failure", "error": error}
    headers = {k.replace("_", "-"): v for k, v in headers.items()}
    return FakeResponse(status, json.dumps(body).encode(), headers)


JSON_SITES = ["https://redacted.sh", "https://orpheus.network"]


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch, server: str):
    """The API as the config builds it, with the network replaced."""
    instance = get_api_instance(server, api_key="secret")
    assert isinstance(instance, GazelleJSONAPI | GazelleGamesNet)
    monkeypatch.setattr(instance, "_rate_limiter", AsyncMock())
    monkeypatch.setattr(instance.client, "get", MagicMock())
    yield instance
    await instance.close()


def answer(api: GazelleJSONAPI, *responses: FakeResponse) -> None:
    api.client.get.side_effect = responses  # type: ignore[attr-defined]


class TestSearch:
    """A miss is an empty result, and an error is not."""

    @pytest.mark.parametrize("server", [*JSON_SITES, "https://gazellegames.net"])
    @pytest.mark.parametrize(
        ("status", "error"),
        [(401, "Invalid API token"), (403, "disabled"), (503, "unavailable")],
    )
    async def test_refused_search_is_not_finished(
        self, api: GazelleJSONAPI, sample_details: MagicMock, status: int, error: str
    ) -> None:
        """search_success is what decides whether the search is recorded."""
        # One for the filename and one for the fallback, so that the only error
        # here is the site's own.
        answer(api, failure(status, error), failure(status, error))
        result = await TorrentSearcher().search_torrent_match(sample_details, api, None)
        assert result.torrent_id is None
        assert result.search_success is False


@pytest.fixture
def sample_details() -> MagicMock:
    details = MagicMock()
    details.fdict = {"01 - Track.flac": 1024}
    details.total_size = 1024
    return details
