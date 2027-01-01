"""
Gazelle API base module for nemorosa.

Provides base class, common types, and exceptions for Gazelle-based
torrent site API implementations.
"""

import logging
from abc import ABC, abstractmethod
from enum import StrEnum
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlparse

import anyio
import msgspec
from aiohttp import (
    ClientConnectionError,
    ClientPayloadError,
    ClientSession,
    ClientTimeout,
    CookieJar,
    TooManyRedirects,
)
from aiolimiter import AsyncLimiter
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential,
)
from torf import Torrent

from nemorosa import logger


class AuthMethod(StrEnum):
    """Authentication method enumeration."""

    COOKIES = "cookies"
    API_KEY = "api_key"


class InvalidCredentialsException(Exception):
    pass


class RequestException(Exception):
    pass


class ConnectionFailedException(RequestException):
    """No complete answer arrived: a timeout, or a dropped connection."""


class RateLimitedException(RequestException):
    """The site answered 429."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


# Reusable retry decorator for API calls. Each attempt has retries of its own,
# and the other sites wait for it at startup, so the time is limited too.
_auth_retry = retry(
    stop=stop_after_attempt(8) | stop_after_delay(120),
    wait=wait_exponential(multiplier=0.4, max=60),
    before_sleep=before_sleep_log(logging.getLogger("nemorosa"), logging.WARNING),
    retry=retry_if_exception_type(RequestException),
    reraise=True,
)


class TorrentSearchResult(msgspec.Struct):
    """Standardized torrent search result structure.

    Attributes:
        torrent_id: Unique identifier for the torrent.
        size: Size of the torrent in bytes.
        title: Display title of the torrent.
    """

    torrent_id: int
    size: int
    title: str


class TrackerSpec(msgspec.Struct):
    """Predefined Tracker specification."""

    rate_limit_max_requests: int
    rate_limit_period: float
    source_flag: str
    tracker_url: str
    tracker_query: str
    # Top-level keys for API response envelope.
    # Standard Gazelle uses "response" for data and "error" for errors.
    # Some trackers (e.g. bemaniso) use "data" for both.
    response_key: str = "response"
    error_key: str = "error"


class GazelleBase(ABC):
    """Base class for Gazelle API, containing common attributes and methods."""

    # API configuration — subclasses override at class level
    _api_endpoint: str = "/ajax.php"
    _api_action_key: str = "action"
    _auth_action: str = "index"

    # A longer wait means a quota rather than a burst, so give up instead.
    _max_rate_limit_wait: float = 120.0
    _request_attempts: int = 3

    # Seconds to wait after a failed connection, times the failures so far.
    _connection_retry_wait: float = 5.0

    # Errors that mean that the site does not have the torrent.
    _not_found_errors: tuple[str, ...] = (
        "bad parameters",
        "bad hash parameter",
        "bad id parameter",
        "torrent not found",
    )

    # Whether this tracker provides exact byte-level sizes from search
    # results and file lists. False means sizes are approximate (parsed
    # from human-readable strings like "154.66 MB").
    has_precise_sizes: bool = True

    # Whether the total sizes in search results are exact byte counts. False
    # means they are rounded, so they can narrow candidates but not match one.
    has_exact_search_sizes: bool = True

    def __init__(
        self,
        server: str,
        spec: TrackerSpec,
        session: ClientSession | None = None,
    ) -> None:
        if session is not None:
            self.client = session
        else:
            cookie_jar = CookieJar()
            timeout = ClientTimeout(total=60.0, connect=30.0, sock_read=60.0)

            headers = {
                "Accept-Charset": "utf-8",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/137.0.0.0 Safari/537.36 Edg/137.0.0.0"
                ),
            }
            self.client = ClientSession(
                timeout=timeout, headers=headers, cookie_jar=cookie_jar
            )

        self.server = server
        self.authkey = None
        self.passkey = None
        self.auth_method = AuthMethod.COOKIES  # Default authentication method

        self._rate_limiter = None
        self.spec = spec
        self.link_dir: str = urlparse(spec.tracker_url).hostname or "unknown"

    @property
    def rate_limiter(self) -> AsyncLimiter:
        """Get rate limiter for current event loop."""
        if self._rate_limiter is None:
            self._rate_limiter = AsyncLimiter(
                self.spec.rate_limit_max_requests, self.spec.rate_limit_period
            )
        return self._rate_limiter

    @property
    def announce(self) -> str:
        return f"{self.spec.tracker_url}/{self.passkey}/announce"

    @property
    def site_host(self) -> str:
        return str(urlparse(self.server).hostname)

    async def close(self) -> None:
        """Close the aiohttp ClientSession."""
        await self.client.close()

    async def get_torrent_fdict(self, torrent_id: int | str) -> dict[str, int]:
        """Get file dictionary for a torrent by its ID.

        Args:
            torrent_id: The ID of the torrent to retrieve.

        Returns:
            Mapping of filename to file size in bytes. Empty dict if the site
            does not have the torrent.

        Raises:
            RequestException: If the lookup fails. That is no mismatch.
        """
        logger.debug("Getting torrent by id: %s", torrent_id)
        torrent_lookup = await self._get_torrent_data(torrent_id)
        if torrent_lookup.get("status") != "success":
            error = torrent_lookup.get(self.spec.error_key, "unknown error")
            if error in self._not_found_errors:
                logger.debug("No torrent found with id: %s", torrent_id)
                return {}
            raise RequestException(f"Lookup of torrent {torrent_id} failed: {error}")

        logger.debug("Torrent lookup successful for id: %s", torrent_id)
        torrent_data = torrent_lookup[self.spec.response_key]["torrent"]
        return self.parse_file_list(torrent_data.get("fileList", ""))

    async def _get_torrent_data(self, torrent_id: int | str) -> dict[str, Any]:
        """Get torrent data using the Gazelle API.

        Args:
            torrent_id (int | str): The ID of the torrent to retrieve.

        Returns:
            dict[str, Any]: Response data from the API.
        """
        return await self.api("torrent", id=torrent_id)

    def parse_file_list(self, file_list_str: Any) -> dict[str, int]:
        """Parse the file list from a torrent object.

        Default implementation expects a string with entries separated by '|||'.
        Each entry is in the format 'filename{{{filesize}}}'.
        Subclasses may override to handle different formats.

        Args:
            file_list_str: Raw file list data from torrent object.

        Returns:
            dict[str, int]: Dictionary mapping filename to file size.
        """
        if not file_list_str:
            logger.warning("File list is empty or None")
            return {}

        logger.debug("Parsing file list")
        # split the string into individual entries
        entries = file_list_str.split("|||")
        file_list = {}
        for entry in entries:
            # split filename and filesize
            parts = entry.split("{{{")
            if len(parts) == 2:
                filename = unescape(parts[0].strip())
                filesize = parts[1].removesuffix("}}}").strip()
                try:
                    file_list[filename] = int(filesize)
                except ValueError:
                    logger.warning(
                        "Invalid file size '%s' for file: %s", filesize, filename
                    )
            else:
                logger.warning("Malformed entry in file list: %s", entry)

        return file_list

    async def download_torrent(self, torrent_id: int | str) -> Torrent:
        """Download a torrent by its ID and parse it using torf.

        Args:
            torrent_id (int | str): The ID of the torrent to download.

        Returns:
            Torrent: The parsed torrent object.
        """
        if self.auth_method == AuthMethod.API_KEY:
            ajaxpage = self.server + "/ajax.php"
            response = await self.request(
                ajaxpage, params={"action": "download", "id": torrent_id}
            )
        else:
            torrent_link = self.get_torrent_link(torrent_id)
            response = await self.request(torrent_link)

        logger.debug("Torrent %s downloaded successfully", torrent_id)
        return Torrent.read_stream(response)

    def get_torrent_url(self, torrent_id: int | str) -> str:
        """Get the permalink for a torrent by its ID.

        Args:
            torrent_id (int | str): The ID of the torrent.

        Returns:
            str: Torrent permalink.
        """
        return f"{self.server}/torrents.php?torrentid={torrent_id}"

    def get_torrent_link(self, torrent_id: int | str) -> str:
        """Get the direct download link for a torrent by its ID.

        Args:
            torrent_id (int | str): The ID of the torrent.

        Returns:
            str: Direct download URL for the torrent.
        """
        return (
            f"{self.server}/torrents.php?action=download"
            f"&id={torrent_id}"
            f"&authkey={self.authkey}"
            f"&torrent_pass={self.passkey}"
        )

    @abstractmethod
    async def search_torrent_by_filename(
        self, filename: str
    ) -> list[TorrentSearchResult]:
        """Search torrents by filename - subclasses must implement specific logic.

        Args:
            filename (str): Filename to search for.

        Returns:
            list[TorrentSearchResult]: List containing torrent information.
        """

    async def search_torrent_by_hash(
        self, torrent_hash: str
    ) -> TorrentSearchResult | None:
        """Search torrent by hash using the Gazelle API.

        Args:
            torrent_hash: Torrent hash to search for.

        Returns:
            TorrentSearchResult if found, None otherwise.

        Raises:
            RequestException: If the API returns an unexpected error.
        """
        try:
            response = await self.api("torrent", hash=torrent_hash)
            if response.get("status") == "success":
                logger.debug("Hash search successful for hash '%s'", torrent_hash)
                data = response[self.spec.response_key]
                torrent_data = data["torrent"]
                group_name = data.get("group", {}).get("name", "")
                return TorrentSearchResult(
                    torrent_id=int(torrent_data["id"]),
                    size=int(torrent_data.get("size", 0)),
                    title=group_name or f"Torrent {torrent_data['id']}",
                )
            else:
                error = response.get(self.spec.error_key, "unknown error")
                if error in self._not_found_errors:
                    logger.debug("No torrent found matching hash '%s'", torrent_hash)
                    return None
                else:
                    raise RequestException(
                        f"Error searching for torrent by hash '{torrent_hash}': {error}"
                    )
        except RequestException:
            raise
        except Exception as e:
            logger.error(
                "Error searching for torrent by hash '%s': %s", torrent_hash, e
            )
            raise

    async def api(self, action: str, **kwargs: Any) -> dict[str, Any]:
        """Make an API request at a given endpoint.

        Args:
            action (str): The action to perform.
            **kwargs (Any): Additional parameters for the request.

        Returns:
            dict[str, Any]: JSON response from the server.

        Raises:
            RequestException: If the request fails.
        """
        apipage = self.server + self._api_endpoint
        params = {self._api_action_key: action}
        if self.auth_method != AuthMethod.API_KEY and self.authkey:
            params["auth"] = self.authkey
        params.update(kwargs)

        try:
            # Do not check status code, because Gazelle API may return valid
            # JSON on error
            content = await self.request(
                apipage, params=params, check_status_code=False
            )
            return msgspec.json.decode(content)
        except (ValueError, msgspec.DecodeError) as e:
            raise RequestException from e

    async def request(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        check_status_code: bool = True,
    ) -> bytes:
        """Send HTTP GET request and return response content.

        A failed connection is tried again. A rate limit is waited out when the
        site says how long, within reason.

        Args:
            url (str): Request URL.
            params (dict[str, Any] | None, optional): Query parameters.
            check_status_code (bool): If True, raise exception for non-200
                status. Defaults to True.

        Returns:
            bytes: Response content.

        Raises:
            ConnectionFailedException: If the connection keeps failing.
            RateLimitedException: If the wait is unknown, too long, or repeated.
            RequestException: If request fails and check_status_code is True.
        """
        for attempt in range(1, self._request_attempts + 1):
            try:
                return await self._request_once(url, params, check_status_code)
            except ConnectionFailedException as e:
                if attempt == self._request_attempts:
                    raise
                wait = self._connection_retry_wait * attempt
                logger.debug("%s: %s. Retrying in %ss", self.server, e, wait)
                await anyio.sleep(wait)
            except RateLimitedException as e:
                wait = e.retry_after
                if (
                    wait is None
                    or wait > self._max_rate_limit_wait
                    or attempt == self._request_attempts
                ):
                    raise
                logger.warning("Rate limited by %s, waiting %ss", self.server, wait)
                await anyio.sleep(wait)
        raise AssertionError("unreachable")

    async def _request_once(
        self,
        url: str,
        params: dict[str, Any] | None,
        check_status_code: bool,
    ) -> bytes:
        """Send one request. A 429 raises whatever check_status_code says."""
        async with self.rate_limiter:
            full_url = urljoin(self.server, url)

            try:
                async with self.client.get(full_url, params=params) as aio_response:
                    # Read response efficiently
                    chunks = []
                    async for chunk in aio_response.content.iter_chunked(8192):
                        chunks.append(chunk)
                    content = b"".join(chunks)
                    status = aio_response.status
                    retry_after = aio_response.headers.get("Retry-After", "")
            except TooManyRedirects as e:
                # Too many redirects usually means invalid/expired cookies
                raise InvalidCredentialsException(
                    f"Too many redirects (likely invalid cookies): {e}"
                ) from e
            except (ClientConnectionError, ClientPayloadError, TimeoutError) as e:
                # A timeout has no message, so name its type.
                raise ConnectionFailedException(f"Connection failed: {e!r}") from e
            except Exception as e:
                raise RequestException(f"Request error: {e}") from e

            if status == 429:
                raise RateLimitedException(
                    f"HTTP 429: {content[:500]}",
                    float(retry_after) if retry_after.isdecimal() else None,
                )

            if status != 200 and check_status_code:
                logger.debug("Status of request is %s. Aborting...", status)
                logger.debug("Response content (first 500 bytes): %s", content[:500])
                raise RequestException(f"HTTP {status}: {content[:500]}")

            return content

    @_auth_retry
    async def auth(self) -> None:
        """Authenticate with the server and get authkey/passkey.

        Raises:
            InvalidCredentialsException: If credentials are invalid.
            RequestException: If authentication fails for other reasons.
        """
        accountinfo = await self.api(self._auth_action)
        if accountinfo.get("status") != "success":
            error = accountinfo.get(self.spec.error_key, "unknown error")
            if error in ("bad credentials", "invalid token", "APIKey is not valid."):
                raise InvalidCredentialsException(f"Invalid credentials: {error}")
            raise RequestException(f"Authentication failed: {error}")
        try:
            self.authkey = accountinfo[self.spec.response_key]["authkey"]
            self.passkey = accountinfo[self.spec.response_key]["passkey"]
        except KeyError as e:
            raise RequestException(f"Invalid response format: missing {e}") from e
