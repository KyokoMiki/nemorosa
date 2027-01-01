"""Libble implementations for nemorosa: the JSON API and the HTML pages."""

from http.cookies import SimpleCookie
from urllib.parse import urlparse

from aiohttp import ClientSession
from torf import Torrent

from .api_common import (
    InvalidCredentialsException,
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

    async def download_torrent(self, torrent_id: int | str) -> Torrent:
        """Download a torrent, and learn the passkey from its announce URL.

        With the passkey known, later hash matches are built from the local
        torrent and do not count towards the site's download limit.

        Args:
            torrent_id: The ID of the torrent to download.

        Returns:
            The parsed torrent object.
        """
        torrent = await super().download_torrent(torrent_id)
        if self.passkey is None:
            prefix = f"{self.spec.tracker_url}/"
            for announce in torrent.trackers.flat:
                parts = urlparse(announce).path.split("/")
                if announce.startswith(prefix) and len(parts) == 3:
                    self.passkey = parts[1]
                    break
        return torrent
