"""
qBittorrent client implementation.
Provides integration with qBittorrent via its Web API.
"""

import os
import posixpath
import time
from typing import TYPE_CHECKING

import anyio
import qbittorrentapi
from anyio import Path
from asyncer import asyncify
from qbittorrentapi.torrents import TorrentsAddedMetadata
from torf import Torrent

from nemorosa import config, logger

from .client_common import (
    TORRENT_CLIENT_TIMEOUT,
    ClientTorrentFile,
    ClientTorrentInfo,
    FieldSpec,
    TorrentClient,
    TorrentConflictError,
    TorrentState,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from typing import Any

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from nemorosa.config import DownloaderConfig
    from nemorosa.db import NemorosaDatabase
    from nemorosa.notifier import Notifier

# Category suffix for duplicate categories feature
CATEGORY_SUFFIX = ".nemorosa"

# State mapping for qBittorrent torrent client
QBITTORRENT_STATE_MAPPING = {
    "error": TorrentState.ERROR,
    "missingFiles": TorrentState.ERROR,
    "uploading": TorrentState.SEEDING,
    "pausedUP": TorrentState.PAUSED,
    "stoppedUP": TorrentState.PAUSED,
    "queuedUP": TorrentState.QUEUED,
    "stalledUP": TorrentState.SEEDING,
    "checkingUP": TorrentState.CHECKING,
    "forcedUP": TorrentState.SEEDING,
    "allocating": TorrentState.ALLOCATING,
    "downloading": TorrentState.DOWNLOADING,
    "metaDL": TorrentState.METADATA_DOWNLOADING,
    "forcedMetaDL": TorrentState.METADATA_DOWNLOADING,
    "pausedDL": TorrentState.PAUSED,
    "stoppedDL": TorrentState.PAUSED,
    "queuedDL": TorrentState.QUEUED,
    "forcedDL": TorrentState.DOWNLOADING,
    "stalledDL": TorrentState.DOWNLOADING,
    "checkingDL": TorrentState.CHECKING,
    "checkingResumeData": TorrentState.CHECKING,
    "moving": TorrentState.MOVING,
    "unknown": TorrentState.UNKNOWN,
}

# Field extractors for qBittorrent torrent client
_QBITTORRENT_FIELD_SPECS = {
    "hash": FieldSpec(_request_arguments=None, extractor=lambda t: t.hash),
    "name": FieldSpec(_request_arguments=None, extractor=lambda t: t.name),
    "progress": FieldSpec(_request_arguments=None, extractor=lambda t: t.progress),
    "total_size": FieldSpec(_request_arguments=None, extractor=lambda t: t.size),
    "files": FieldSpec(
        _request_arguments=None,
        extractor=lambda t: [
            ClientTorrentFile(name=f.name, size=f.size, progress=f.progress)
            for f in t.files
        ],
    ),
    "trackers": FieldSpec(
        _request_arguments=None,
        extractor=lambda t: (
            [t.tracker]
            if t.trackers_count == 1
            else [
                tracker.url
                for tracker in t.trackers
                if tracker.url not in ("** [DHT] **", "** [PeX] **", "** [LSD] **")
            ]
        ),
    ),
    "download_dir": FieldSpec(_request_arguments=None, extractor=lambda t: t.save_path),
    "state": FieldSpec(
        _request_arguments=None,
        extractor=lambda t: QBITTORRENT_STATE_MAPPING.get(
            t.state, TorrentState.UNKNOWN
        ),
    ),
    "piece_progress": FieldSpec(
        _request_arguments=None,
        extractor=lambda t: (
            [piece == 2 for piece in t.pieceStates] if t.pieceStates else []
        ),
    ),
}


class SyncSnapshot:
    """What sync/maindata has said about the torrents in the client so far.

    The first answer holds every torrent and the ones after it only what changed,
    down to the single field. So each answer is merged into what is already known,
    and a field that an answer leaves out has kept its value.
    """

    def __init__(self) -> None:
        self.rid = 0
        self.names: dict[str, str] = {}
        self.states: dict[str, TorrentState] = {}
        # Tracker URL to the hashes of the torrents that announce to it
        self.trackers: dict[str, set[str]] = {}

    def apply(self, maindata: "Mapping[str, Any]") -> None:
        """Merge one answer from sync/maindata.

        Args:
            maindata: The answer, holding every torrent or only the changes.
        """
        # A restarted client or a dropped session starts over with everything.
        if maindata.get("full_update"):
            self.names.clear()
            self.states.clear()
            self.trackers.clear()
            logger.debug(
                "qBittorrent sent its full list, %s torrents",
                len(maindata.get("torrents", {})),
            )

        for torrent_hash in maindata.get("torrents_removed", ()):
            self.names.pop(torrent_hash, None)
            self.states.pop(torrent_hash, None)
        for torrent_hash, changed in maindata.get("torrents", {}).items():
            if "name" in changed:
                self.names[torrent_hash] = changed["name"]
            if "state" in changed:
                self.states[torrent_hash] = QBITTORRENT_STATE_MAPPING.get(
                    changed["state"], TorrentState.UNKNOWN
                )

        for url in maindata.get("trackers_removed", ()):
            self.trackers.pop(url, None)
        for url, torrent_hashes in maindata.get("trackers", {}).items():
            self.trackers[url] = set(torrent_hashes)

        self.rid = int(maindata.get("rid", self.rid))

    def trackers_holding(
        self, name: str, target_trackers: "Collection[str]"
    ) -> set[str]:
        """Return the target trackers that have a torrent with this name.

        Args:
            name: Content name to look for.
            target_trackers: Target tracker names, each part of a tracker URL.

        Returns:
            The target trackers that hold it.
        """
        same_name = {h for h, known in self.names.items() if known == name}
        return {
            target
            for url, torrent_hashes in self.trackers.items()
            if not same_name.isdisjoint(torrent_hashes)
            for target in target_trackers
            if target in url
        }


class QBittorrentClient(TorrentClient):
    """qBittorrent torrent client implementation."""

    def __init__(
        self,
        downloader_config: "DownloaderConfig",
        database: "NemorosaDatabase",
        scheduler: "AsyncIOScheduler",
        notifier: "Notifier | None" = None,
    ):
        super().__init__(
            downloader_config=downloader_config,
            database=database,
            scheduler=scheduler,
            notifier=notifier,
        )
        self.torrents_dir = downloader_config.torrents_dir
        self.client = qbittorrentapi.Client(
            host=downloader_config.url or "http://localhost:8080",
            username=downloader_config.username or None,
            password=downloader_config.password or None,
            api_key=downloader_config.api_key or None,
            REQUESTS_ARGS={"timeout": TORRENT_CLIENT_TIMEOUT},
        )
        # Authenticate with qBittorrent
        if downloader_config.api_key or (
            downloader_config.username and downloader_config.password
        ):
            self.client.auth_log_in()

        # qBittorrent counts the answers per session, and this client is one
        # session. Everything that syncs therefore shares one snapshot, and takes
        # turns: two counts would each make the other start over with a full list.
        self._snapshot = SyncSnapshot()
        self._sync_lock = anyio.Lock()

        # Use the field specifications constant
        self.field_config = _QBITTORRENT_FIELD_SPECS

    # region Abstract Methods - Public Operations

    async def get_torrents(
        self, torrent_hashes: list[str] | None = None, fields: list[str] | None = None
    ) -> list[ClientTorrentInfo]:
        """Get all torrents from qBittorrent.

        Args:
            torrent_hashes (list[str] | None): Optional list of torrent hashes
                to filter. If None, all torrents will be returned.
            fields (list[str] | None): List of field names to include in the
                result.
                If None, all available fields will be included.

        Returns:
            list[ClientTorrentInfo]: List of torrent information.
        """
        try:
            # Get field configuration and required arguments
            field_config, _ = self._get_field_config_and_arguments(fields)

            # Get torrents from qBittorrent
            torrents = await asyncify(self.client.torrents_info)(
                torrent_hashes=torrent_hashes
            )

            # Build ClientTorrentInfo objects
            return [
                ClientTorrentInfo(
                    **{
                        field_name: spec.extractor(torrent)
                        for field_name, spec in field_config.items()
                    }
                )
                for torrent in torrents
            ]

        except Exception as e:
            logger.error("Error retrieving torrents from qBittorrent: %s", e)
            return []

    async def get_torrent_info(
        self, torrent_hash: str, fields: list[str] | None
    ) -> ClientTorrentInfo | None:
        """Get torrent information.

        Args:
            torrent_hash (str): Torrent hash.
            fields (list[str] | None): List of field names to include in the result.

        Returns:
            ClientTorrentInfo | None: Torrent information, or None if not found.
        """
        try:
            torrent_info = await asyncify(self.client.torrents_info)(
                torrent_hashes=torrent_hash
            )
            if not torrent_info:
                return None

            torrent = torrent_info[0]

            # Get field configuration and required arguments
            field_config, _ = self._get_field_config_and_arguments(fields)

            # Build ClientTorrentInfo using field_config
            return ClientTorrentInfo(
                **{
                    field_name: spec.extractor(torrent)
                    for field_name, spec in field_config.items()
                }
            )
        except Exception as e:
            logger.error("Error retrieving torrent info from qBittorrent: %s", e)
            return None

    async def get_torrents_for_monitoring(
        self, torrent_hashes: set[str]
    ) -> dict[str, TorrentState]:
        """Get torrent states for monitoring (optimized for qBittorrent).

        Uses qBittorrent's efficient sync/maindata API to get only the required
        state information for monitoring specific torrents. This method implements
        incremental sync using RID (Response ID) to only fetch changes since last call.

        Args:
            torrent_hashes (set[str]): Set of torrent hashes to monitor.

        Returns:
            dict[str, TorrentState]: Mapping of torrent hash to current state.
        """
        if not torrent_hashes:
            return {}

        states = (await self._sync()).states
        return {h: states[h] for h in torrent_hashes if h in states}

    async def get_existing_trackers(
        self, name: str, target_trackers: set[str]
    ) -> set[str]:
        """Return the target trackers that have a torrent with this name.

        qBittorrent builds a full torrent list on the thread that also serves its
        WebUI, so with a large library each one blocks every other request for
        seconds. This asks only for what changed since the last time.

        Args:
            name (str): Content name to look for.
            target_trackers (set[str]): Target tracker names.

        Returns:
            set[str]: The target trackers that hold it.
        """
        return (await self._sync()).trackers_holding(name, target_trackers)

    async def _sync(self) -> SyncSnapshot:
        """Bring the snapshot up to date and return it.

        Returns:
            SyncSnapshot: The snapshot, as last known if qBittorrent did not answer.
        """
        async with self._sync_lock:
            try:
                self._snapshot.apply(
                    await asyncify(self.client.sync_maindata)(rid=self._snapshot.rid)
                )
            except Exception as e:
                logger.error("Error syncing torrents from qBittorrent: %s", e)
            return self._snapshot

    # endregion

    # region Abstract Methods - Internal Operations

    async def _get_local_torrent_info(
        self, local_torrent_hash: str
    ) -> tuple[str, bool]:
        """Get category and autoTMM setting of the local torrent.

        Args:
            local_torrent_hash: Hash of the local torrent.

        Returns:
            tuple[str, bool]: (category, auto_tmm) of the local torrent.
        """
        if not local_torrent_hash:
            return "", False
        try:
            torrent_info = await asyncify(self.client.torrents_info)(
                torrent_hashes=local_torrent_hash
            )
            if torrent_info:
                return torrent_info[0].category or "", torrent_info[0].auto_tmm
        except Exception as e:
            logger.debug("Failed to get local torrent info: %s", e)
        return "", False

    async def _ensure_category_exists(self, category: str, save_path: str) -> None:
        """Ensure category exists with correct save path for autoTMM.

        Args:
            category: Category name to create/update.
            save_path: Save path to set for the category.
        """
        try:
            # Get all categories
            categories = await asyncify(self.client.torrents_categories)()
            if category in categories:
                # Category exists, check if save path matches
                cat_info = categories[category]
                # qbittorrent-api returns Category object with savePath attribute
                existing_path = getattr(cat_info, "savePath", "") or ""
                # Normalize paths before comparison to avoid trailing-slash mismatches
                normalized_existing = (
                    os.path.normpath(existing_path) if existing_path else ""
                )
                normalized_save = os.path.normpath(save_path) if save_path else ""
                if normalized_existing != normalized_save:
                    # Update category save path
                    await asyncify(self.client.torrents_edit_category)(
                        name=category,
                        save_path=normalized_save,
                    )
                    logger.debug(
                        "Updated category '%s' save path to '%s'",
                        category,
                        normalized_save,
                    )
            else:
                # Create new category
                await asyncify(self.client.torrents_create_category)(
                    name=category,
                    save_path=save_path,
                )
                logger.debug(
                    "Created category '%s' with save path '%s'", category, save_path
                )
        except Exception as e:
            logger.warning("Failed to ensure category '%s' exists: %s", category, e)

    def _calculate_category_and_tags(
        self, local_torrent_category: str, is_linking: bool
    ) -> tuple[str, list[str] | None]:
        """Calculate category and tags for the new torrent.

        Follows cross-seed's logic:
        - Linking mode: use default label as category, optionally add dupe tag
        - Non-linking mode: inherit original category, optionally add suffix

        Args:
            local_torrent_category: Category of the original local torrent.
            is_linking: Whether linking mode is enabled.

        Returns:
            tuple[str, list[str] | None]: (category, tags) to use for the new torrent.
        """
        dl_cfg = self.downloader_config
        default_label = dl_cfg.label or ""
        default_tags = dl_cfg.tags

        # Short-circuit: use unified labels directly
        if dl_cfg.use_unified_labels:
            return default_label, default_tags

        if is_linking:
            # Linking mode: always use default label as category
            # If duplicate_categories is enabled, add dupe category to tags
            if (
                dl_cfg.duplicate_categories
                and local_torrent_category
                and local_torrent_category != default_label
            ):
                dupe_category = (
                    local_torrent_category
                    if local_torrent_category.endswith(CATEGORY_SUFFIX)
                    else f"{local_torrent_category}{CATEGORY_SUFFIX}"
                )
                tags = list(default_tags) if default_tags else []
                if dupe_category not in tags:
                    tags.append(dupe_category)
                return default_label, tags
            return default_label, default_tags

        # Non-linking mode: inherit original category
        if not dl_cfg.duplicate_categories:
            # duplicate_categories disabled: use original category as-is
            return local_torrent_category or default_label, default_tags

        # duplicate_categories enabled: add suffix to category
        if not local_torrent_category or local_torrent_category == default_label:
            return default_label, default_tags

        dupe_category = (
            local_torrent_category
            if local_torrent_category.endswith(CATEGORY_SUFFIX)
            else f"{local_torrent_category}{CATEGORY_SUFFIX}"
        )
        return dupe_category, default_tags

    def _add_succeeded(
        self, result: str | TorrentsAddedMetadata, info_hash: str
    ) -> bool:
        """Whether a torrents/add response indicates the torrent was added.

        qBittorrent < 5.2 returns the string ``"Ok."`` on success; 5.2+ returns
        a TorrentsAddedMetadata object with added_torrent_ids list.
        """
        if result == "Ok.":
            return True
        if isinstance(result, TorrentsAddedMetadata):
            return info_hash.lower() in {h.lower() for h in result.added_torrent_ids}
        return False

    async def _add_torrent(
        self,
        torrent_data: bytes,
        download_dir: str,
        hash_match: bool,
        local_torrent_hash: str = "",
    ) -> str:
        """Add torrent to qBittorrent.

        Args:
            torrent_data (bytes): Torrent file data.
            download_dir (str): Download directory.
            hash_match (bool): Whether this is a hash match, if True, skip verification.
            local_torrent_hash (str): Hash of the original local torrent.
                Used for duplicate_categories and autoTMM features.

        Returns:
            str: Torrent hash.
        """
        # Get local torrent info only when needed:
        # - local_torrent_category: needed only if not using unified labels
        # - local_torrent_auto_tmm: needed only if not linking (to inherit autoTMM)
        local_torrent_category = ""
        local_torrent_auto_tmm = False
        need_local_info = local_torrent_hash and (
            not self.downloader_config.use_unified_labels
            or not config.cfg.linking.enable_linking
        )
        if need_local_info:
            (
                local_torrent_category,
                local_torrent_auto_tmm,
            ) = await self._get_local_torrent_info(local_torrent_hash)

        # Determine autoTMM setting:
        # - If linking is enabled, always disable autoTMM (need specific path)
        # - Otherwise, inherit from local torrent
        use_auto_tmm = (
            False if config.cfg.linking.enable_linking else local_torrent_auto_tmm
        )

        # Calculate category and tags based on duplicate_categories and linking settings
        category, tags = self._calculate_category_and_tags(
            local_torrent_category, config.cfg.linking.enable_linking
        )

        # If autoTMM is enabled and we're using a new duplicated category (not default),
        # ensure the category exists with correct save path
        default_label = self.downloader_config.label or ""
        if (
            use_auto_tmm
            and self.downloader_config.duplicate_categories
            and category
            and category != default_label
        ):
            await self._ensure_category_exists(category, download_dir)

        current_time = time.time()

        # qBittorrent doesn't return the hash directly, we need to decode it
        torrent_obj = Torrent.read_stream(torrent_data)
        info_hash = torrent_obj.infohash

        try:
            result = await asyncify(self.client.torrents_add)(
                torrent_files=torrent_data,
                save_path=download_dir if not use_auto_tmm else None,
                is_paused=True,
                category=category,
                tags=tags,
                use_auto_torrent_management=use_auto_tmm,
                is_skip_checking=hash_match,
            )
        except qbittorrentapi.Conflict409Error as e:
            # qBittorrent 5.2+ returns HTTP 409 when the torrent already exists
            # (older versions returned "Fails." instead).
            raise TorrentConflictError(info_hash) from e

        if not self._add_succeeded(result, info_hash):
            # Check if torrent already exists by comparing add time
            try:
                torrent_info = await asyncify(self.client.torrents_info)(
                    torrent_hashes=info_hash
                )
                if torrent_info:
                    # Get the first (and should be only) torrent with this hash
                    existing_torrent = torrent_info[0]
                    # Convert add time to unix timestamp
                    add_time = existing_torrent.added_on
                    if add_time < current_time:
                        raise TorrentConflictError(existing_torrent.hash)
                    # Check if tracker is correct
                    target_tracker = (
                        torrent_obj.trackers.flat[0] if torrent_obj.trackers else ""
                    )
                    if existing_torrent.tracker != target_tracker:
                        raise TorrentConflictError(existing_torrent.hash)

            except TorrentConflictError as e:
                error_msg = (
                    f"The torrent to be injected cannot coexist with local torrent {e}"
                )
                logger.error(error_msg)
                raise TorrentConflictError(error_msg) from e
            except Exception as e:
                raise ValueError(f"Failed to add torrent to qBittorrent: {e}") from e

        return info_hash

    async def _remove_torrent(self, torrent_hash: str) -> None:
        """Remove torrent from qBittorrent.

        Args:
            torrent_hash (str): Torrent hash.
        """
        await asyncify(self.client.torrents_delete)(
            torrent_hashes=torrent_hash, delete_files=False
        )

    async def _rename_torrent(
        self, torrent_hash: str, old_name: str, new_name: str
    ) -> None:
        """Rename entire torrent.

        Args:
            torrent_hash (str): Torrent hash.
            old_name (str): Old torrent name.
            new_name (str): New torrent name.
        """
        try:
            await asyncify(self.client.torrents_rename)(
                torrent_hash=torrent_hash,
                new_torrent_name=new_name,
            )
            await asyncify(self.client.torrents_rename_folder)(
                torrent_hash=torrent_hash,
                old_path=old_name,
                new_path=new_name,
            )
        except qbittorrentapi.Conflict409Error:
            pass

    async def _rename_file(
        self, torrent_hash: str, old_path: str, new_name: str
    ) -> None:
        """Rename file within torrent.

        Args:
            torrent_hash (str): Torrent hash.
            old_path (str): Old file path.
            new_name (str): New file name.
        """
        await asyncify(self.client.torrents_rename_file)(
            torrent_hash=torrent_hash,
            old_path=old_path,
            new_path=new_name,
        )

    async def _verify_torrent(self, torrent_hash: str) -> None:
        """Verify torrent integrity.

        Args:
            torrent_hash (str): Torrent hash.
        """
        await asyncify(self.client.torrents_recheck)(torrent_hashes=torrent_hash)

    async def _process_rename_map(
        self, torrent_hash: str, base_path: str, rename_map: dict
    ) -> dict:
        """Process rename mapping to adapt to qBittorrent.

        qBittorrent needs to prepend the root directory.

        Args:
            torrent_hash (str): Torrent hash.
            base_path (str): Base path for files.
            rename_map (dict): Original rename mapping.

        Returns:
            dict: Processed rename mapping with full paths.
        """
        return {
            posixpath.join(base_path, key): posixpath.join(base_path, value)
            for key, value in rename_map.items()
        }

    async def _get_torrent_data(self, torrent_hash: str) -> bytes | None:
        """Get torrent data from qBittorrent.

        Args:
            torrent_hash (str): Torrent hash.

        Returns:
            bytes | None: Torrent file data, or None if not available.
        """
        try:
            torrent_data = await asyncify(self.client.torrents_export)(
                torrent_hash=torrent_hash
            )
            if torrent_data is None:
                torrent_path = Path(self.torrents_dir) / f"{torrent_hash}.torrent"
                return await torrent_path.read_bytes()
            return torrent_data
        except Exception as e:
            logger.error("Error getting torrent data from qBittorrent: %s", e)
            return None

    async def _resume_torrent(self, torrent_hash: str) -> bool:
        """Resume downloading a torrent in qBittorrent.

        Args:
            torrent_hash (str): Torrent hash.

        Returns:
            bool: True if successful, False otherwise.
        """
        try:
            await asyncify(self.client.torrents_resume)(torrent_hashes=torrent_hash)
            return True
        except Exception as e:
            logger.error("Failed to resume torrent %s: %s", torrent_hash, e)
            return False

    # endregion

    # region Monitoring Methods

    def reset_sync_state(self) -> None:
        """Reset sync state for incremental updates.

        This will cause the next sync request to return all data instead of
        just changes. Useful when the sync state gets out of sync or when
        starting fresh monitoring.
        """
        self._snapshot = SyncSnapshot()
        logger.debug("Reset qBittorrent sync state")

    # endregion
