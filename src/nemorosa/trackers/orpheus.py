"""Orpheus JSON API implementation for nemorosa."""

import math
from http.cookies import SimpleCookie
from typing import Any

import anyio
import msgspec
from aiohttp import ClientSession

from nemorosa import logger

from .api_common import RateLimitedException, RequestException, TrackerSpec
from .gazelle_json import GazelleJSONAPI


class _Endpoint(msgspec.Struct):
    """One entry of the catalog."""

    endpoint: str
    cost: int
    alias: list[str] | None = None


class _Info(msgspec.Struct):
    """What a reply says about the budget."""

    balance: int
    ttl: float


class _Reply(msgspec.Struct):
    """The part of a reply that matters here."""

    status: str = ""
    response: msgspec.Raw = msgspec.Raw()
    info: _Info | None = None


class OrpheusAPI(GazelleJSONAPI):
    """Orpheus, which limits what an account spends rather than its requests.

    Each action has a cost, and an account has credits for a short window. The
    site publishes the costs in a catalog, and its replies say what is left and
    when the window ends. Staff change all of these, so none is written here.

    The credits belong to the account, so other tools draw on them too. A
    request that does not fit is refused, charged, and visible to staff.
    """

    _catalog_lifetime = 3600.0

    # The site counts whole seconds, so wake up a little after the renewal.
    _renewal_margin = 1.0

    def __init__(
        self,
        server: str,
        spec: TrackerSpec,
        api_key: str | None = None,
        cookies: SimpleCookie | None = None,
        session: ClientSession | None = None,
    ) -> None:
        super().__init__(
            server, spec, api_key=api_key, cookies=cookies, session=session
        )
        # Empty when the site has no catalog, which means it has no budget.
        self._costs: dict[str, int] = {}
        self._catalog_expires = -math.inf
        # None when unknown: at the start, and once the window has renewed.
        self._balance: int | None = None
        self._renews_at = -math.inf
        # Whether a request went out that no known balance accounts for.
        self._uncounted = False
        # One request at a time, or two could spend the same credits.
        self._turn = anyio.Lock()

    async def _request_once(
        self,
        url: str,
        params: dict[str, Any] | None,
        check_status_code: bool,
    ) -> bytes:
        """Send one request, once there are credits for it."""
        action = (params or {}).get(self._api_action_key)
        if action is None or not url.endswith(self._api_endpoint):
            return await super()._request_once(url, params, check_status_code)

        async with self._turn:
            # A downloaded torrent does not say what is left, and neither does a
            # lost answer, so a run of them would not know when to stop. The
            # catalog says it, and costs little.
            blind = self._costs and self._uncounted and self._balance_now() is None
            if blind or anyio.current_time() >= self._catalog_expires:
                await self._load_catalog(url)
            if self._costs and action not in self._costs:
                raise RequestException(f"Orpheus has no API action '{action}'")
            return await self._spend(action, url, params, check_status_code)

    async def _load_catalog(self, url: str) -> None:
        """Ask for the cost of each action.

        Args:
            url: URL of the API.

        Raises:
            RequestException: If there is no readable answer. That does not
                mean that there is no budget, so the next request asks again.
        """
        params = {self._api_action_key: "endpoint"}
        content = await self._spend("endpoint", url, params, check_status_code=True)
        try:
            reply = msgspec.json.decode(content, type=_Reply)
            endpoints = (
                msgspec.json.decode(reply.response, type=list[_Endpoint])
                if reply.status != "failure"
                else []
            )
        except msgspec.DecodeError as e:
            raise RequestException(f"Unreadable Orpheus catalog: {e}") from e

        self._costs = {
            name: entry.cost
            for entry in endpoints
            for name in (entry.endpoint, *(entry.alias or ()))
        }
        self._catalog_expires = anyio.current_time() + self._catalog_lifetime

    async def _spend(
        self,
        action: str,
        url: str,
        params: dict[str, Any] | None,
        check_status_code: bool,
    ) -> bytes:
        """Wait until the action fits the budget, send it, and note what is left."""
        cost = self._costs.get(action, 0)
        await self._wait_for_credits(cost)
        # A request that gets no answer may still be charged. An answer corrects
        # this, except for a downloaded torrent, which says nothing about it.
        if self._balance is None:
            self._uncounted = True
        else:
            self._balance -= cost
        try:
            content = await super()._request_once(url, params, check_status_code)
        except RateLimitedException as e:
            # Below zero, so that nothing fits until the renewal.
            self._balance = -1
            if e.retry_after is not None:
                self._renews_at = anyio.current_time() + e.retry_after
            raise

        try:
            info = msgspec.json.decode(content, type=_Reply).info
        except msgspec.DecodeError:
            info = None
        if info is not None:
            self._uncounted = False
            self._balance = info.balance
            self._renews_at = anyio.current_time() + info.ttl
        return content

    def _balance_now(self) -> int | None:
        """Return the credits that are left, or None once the window has renewed."""
        if anyio.current_time() >= self._renews_at + self._renewal_margin:
            self._balance = None
        return self._balance

    async def _wait_for_credits(self, cost: int) -> None:
        """Wait for the window to renew when too few credits are left.

        The cost of one search stays free, for another tool on the account.

        Args:
            cost: Cost of the next request.

        Raises:
            RateLimitedException: If the renewal is too far away to wait for.
        """
        balance = self._balance_now()
        reserve = self._costs.get("browse", 0)
        if balance is None or balance - cost >= reserve:
            return
        wait = self._renews_at + self._renewal_margin - anyio.current_time()
        if wait > self._max_rate_limit_wait:
            raise RateLimitedException(
                f"No Orpheus credits for {wait:.0f}s", retry_after=wait
            )
        logger.debug("Waiting %.0fs for the Orpheus request budget", wait)
        await anyio.sleep(wait)
        self._balance = None
