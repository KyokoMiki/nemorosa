"""Libble implementations for nemorosa: the JSON API and the HTML pages."""

import re
from http.cookies import SimpleCookie
from urllib.parse import urlparse

import anyio
from aiohttp import ClientSession
from torf import Torrent

from .api_common import (
    InvalidCredentialsException,
    RateLimitedException,
    RequestException,
    TorrentSearchResult,
    TrackerSpec,
    _auth_retry,
)
from .gazelle_html import GazelleParser
from .gazelle_json import GazelleJSONAPI


class Libble(GazelleParser):
    # Cells of a torrent row: name (colspan 4), files, time, size, snatched,
    # seeders, leechers. The default index lands on the snatch count, which
    # parses as a size in bytes.
    _size_column_index = 3


class LibbleAPI(GazelleJSONAPI):
    """Libble's token API, which follows the shape of Gazelle's JSON API."""

    # The search finds nothing for most names that hold brackets. They are
    # deleted, because a space in their place splits "like_(part_1" in two and
    # finds nothing either.
    _query_brackets = str.maketrans("", "", "()[]{}")

    # Libble allows so many downloads in 24 hours, and its refusal says when the
    # next one is due: "Next new torrent in 9 h 43 min". This is the wait for a
    # refusal that does not say. Shorter than an hour, so that an hourly retry
    # always gets to ask.
    _refused_download_wait = 30 * 60.0
    _next_download = re.compile(r"Next new torrent in (?:(\d+) h)? ?(?:(\d+) min)?")

    _no_download_before = 0.0

    def __init__(
        self,
        server: str,
        spec: TrackerSpec,
        api_key: str | None = None,
        cookies: SimpleCookie | None = None,
        session: ClientSession | None = None,
    ) -> None:
        if api_key:
            api_key = f"token {api_key.strip().removeprefix('token ')}"
        super().__init__(server, spec, api_key=api_key, session=session)

    @_auth_retry
    async def auth(self) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Check the token. The API never sends an authkey or a passkey.

        Raises:
            InvalidCredentialsException: If the token is refused.
            RequestException: If the check fails for other reasons.
        """
        response = await self.api(self._auth_action)
        if response.get("status") != "success":
            error = response.get(self.spec.error_key, "unknown error")
            if error == "Invalid API token":
                raise InvalidCredentialsException(f"Invalid credentials: {error}")
            raise RequestException(f"Authentication failed: {error}")

    async def search_torrent_by_filename(
        self, filename: str
    ) -> list[TorrentSearchResult]:
        """Search by filename, without the brackets that Libble trips over.

        Args:
            filename: Filename to search for.

        Returns:
            List of search results.
        """
        return await super().search_torrent_by_filename(
            filename.translate(self._query_brackets)
        )

    def _wait_after(self, refusal: RateLimitedException) -> float:
        """Read from a refused download how long to wait before the next one.

        Args:
            refusal: The error, which quotes the site's answer.

        Returns:
            Seconds to wait.
        """
        due = self._next_download.search(str(refusal))
        if due is None or not any(due.groups()):
            return self._refused_download_wait
        hours, minutes = (int(part or 0) for part in due.groups())
        # The time is given in whole minutes, so go one past it.
        return (hours * 60 + minutes + 1) * 60.0

    async def download_torrent(self, torrent_id: int | str) -> Torrent:
        """Download a torrent, and learn the passkey from its announce URL.

        With the passkey known, later hash matches are built from the local
        torrent and do not count towards the site's download limit.

        Args:
            torrent_id: The ID of the torrent to download.

        Returns:
            The parsed torrent object.

        Raises:
            RateLimitedException: If the site refuses, or did so recently.
        """
        if anyio.current_time() < self._no_download_before:
            wait = self._no_download_before - anyio.current_time()
            raise RateLimitedException(
                f"Libble refused a download, not asking for {wait / 60:.0f} min"
            )
        try:
            torrent = await super().download_torrent(torrent_id)
        except RateLimitedException as e:
            self._no_download_before = anyio.current_time() + self._wait_after(e)
            raise
        if self.passkey is None:
            prefix = f"{self.spec.tracker_url}/"
            for announce in torrent.trackers.flat:
                parts = urlparse(announce).path.split("/")
                if announce.startswith(prefix) and len(parts) == 3:
                    self.passkey = parts[1]
                    break
        return torrent
