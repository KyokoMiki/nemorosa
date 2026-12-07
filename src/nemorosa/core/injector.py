"""Torrent injection logic for nemorosa."""

import posixpath
from collections.abc import Callable
from pathlib import Path
from typing import Any

from asyncer import asyncify
from torf import Torrent

from nemorosa import config, logger
from nemorosa.clients import ClientTorrentInfo, TorrentClient
from nemorosa.filecompare import generate_link_map, generate_rename_map
from nemorosa.filelinking import (
    create_file_links_at_paths,
    create_file_links_for_torrent,
    get_link_target_dir,
    map_links_to_client_paths,
    sanitize_path_element,
    sanitize_rel_path,
)

# Type alias for the link function signature
LinkFn = Callable[[Torrent, Path, str, dict[str, Any], str, bool], Path | None]


def _client_source_root(info: ClientTorrentInfo) -> tuple[str, dict[str, int], str]:
    """Where a local torrent's files are, as the client reports them.

    The client's file list (torrents/files for qBittorrent) carries the on-disk
    root folder, which can differ from the torrent's name: libtorrent drops
    characters such as U+200B when it parses a torrent, and a name can have been
    changed since. When every reported file sits under one top-level folder,
    that folder is used as is. Only when the client reports no such folder is
    the name run through the libtorrent 2.1 rules for the rename target.

    Returns:
        (source root folder, file dictionary relative to it, rename target for
        the cross-seed's root folder).
    """
    roots = {f.name.split("/", 1)[0] for f in info.files if "/" in f.name}
    if len(roots) == 1 and all("/" in f.name for f in info.files):
        root = roots.pop()
        fdict = {posixpath.relpath(f.name, root): f.size for f in info.files}
        return root, fdict, root
    return info.name, info.fdict, sanitize_path_element(info.name)


class TorrentInjector:
    """Handles torrent injection into client with file linking and renaming.

    Args:
        link_fn: Optional file linking function. Defaults to
            create_file_links_for_torrent. Accepts (torrent_object,
            download_dir, torrent_name, file_mapping, link_dir) and returns
            linked directory path or None.
    """

    def __init__(
        self,
        link_fn: LinkFn = create_file_links_for_torrent,
    ) -> None:
        """Initialize the torrent injector.

        Args:
            link_fn: File linking function. Defaults to
                create_file_links_for_torrent.
        """
        self.link_fn = link_fn

    async def prepare_linked_download_dir(
        self,
        torrent_object: Torrent,
        local_fdict: dict[str, int],
        matched_fdict: dict[str, int],
        download_dir: str,
        torrent_name: str,
        link_dir: str,
        sanitize: bool = False,
    ) -> str:
        """Prepare download directory with file linking if enabled.

        Args:
            torrent_object: Torrent object to create links for.
            local_fdict: Local file dictionary.
            matched_fdict: Matched torrent file dictionary.
            download_dir: Original download directory.
            torrent_name: Name of the torrent.
            link_dir: Override directory name under the link directory.
            sanitize: If True, sanitize link-path elements to match the client.

        Returns:
            Final download directory path (linked or original).
        """
        if not config.cfg.linking.enable_linking:
            return download_dir

        file_mapping = generate_link_map(local_fdict, matched_fdict)
        final_dir = await asyncify(self.link_fn)(
            torrent_object,
            Path(download_dir),
            torrent_name,
            file_mapping,
            link_dir,
            sanitize,
        )
        if final_dir is None:
            logger.error(
                "Failed to create file links, falling back to original directory"
            )
            return download_dir
        return str(final_dir)

    async def inject_matched_torrent(
        self,
        torrent_client: TorrentClient,
        matched_torrent: Torrent,
        local_torrent_info: ClientTorrentInfo,
        link_dir: str,
        hash_match: bool = False,
    ) -> bool:
        """Inject matched torrent into client with file linking and renaming.

        Args:
            torrent_client: TorrentClient instance to inject into.
            matched_torrent: The matched torrent to inject.
            local_torrent_info: Local torrent information.
            link_dir: Subdirectory name under the link root directory.
            hash_match: Whether this is a hash match (skip verification).

        Returns:
            True if injection was successful, False otherwise.
        """
        matched_fdict = {"/".join(f.parts[1:]): f.size for f in matched_torrent.files}
        rename_map = generate_rename_map(local_torrent_info.fdict, matched_fdict)

        if (
            config.cfg.linking.enable_linking
            and torrent_client.supports_client_file_paths
        ):
            source_root, local_fdict, rename_to = _client_source_root(
                local_torrent_info
            )
            target_dir = await asyncify(get_link_target_dir)(
                Path(local_torrent_info.download_dir), source_root, link_dir
            )
            if target_dir is not None:
                return await self._inject_linked_at_client_paths(
                    torrent_client,
                    matched_torrent,
                    local_torrent_info,
                    Path(local_torrent_info.download_dir) / source_root,
                    generate_link_map(local_fdict, matched_fdict),
                    rename_map,
                    target_dir,
                    rename_to,
                )

        final_download_dir = await self.prepare_linked_download_dir(
            matched_torrent,
            local_torrent_info.fdict,
            matched_fdict,
            local_torrent_info.download_dir,
            local_torrent_info.name,
            link_dir,
            torrent_client.should_sanitize_link_paths,
        )

        logger.debug("Attempting to inject torrent: %s", local_torrent_info.name)
        logger.debug("Download directory: %s", final_download_dir)
        logger.debug("Rename map: %s", rename_map)

        success, _ = await torrent_client.inject_torrent(
            matched_torrent,
            final_download_dir,
            local_torrent_info.name,
            rename_map,
            hash_match,
            local_torrent_info.hash,
        )
        return success

    async def _inject_linked_at_client_paths(
        self,
        torrent_client: TorrentClient,
        matched_torrent: Torrent,
        local_torrent_info: ClientTorrentInfo,
        source_dir: Path,
        file_mapping: dict[str, str],
        rename_map: dict[str, str],
        target_dir: Path,
        rename_to: str,
    ) -> bool:
        """Inject stopped, rename, then link files at the paths the client reports.

        The client, not nemorosa, decides the on-disk names (libtorrent's
        filename sanitization differs between versions, and the content layout
        setting can drop or add the root folder). So the torrent is added
        stopped into the link directory, renamed, its file list is read back,
        and the links are created at exactly those paths before the recheck.
        Falls back to computed paths if the file list cannot be read or aligned.

        Args:
            torrent_client: Client that supports reporting file paths.
            matched_torrent: The matched torrent to inject.
            local_torrent_info: Local torrent information.
            source_dir: Directory holding the local torrent's files.
            file_mapping: Local relative path -> torrent relative path.
            rename_map: File rename mapping.
            target_dir: Save path for the injected torrent (link_root/link_dir).
            rename_to: Root folder name for the cross-seed: the source's folder
                as the client reports it. libtorrent does not sanitize renames,
                so a raw torrent name here could put invisible characters back.

        Returns:
            True if injection was successful, False otherwise.
        """
        local_name = local_torrent_info.name
        sanitize = torrent_client.should_sanitize_link_paths

        async def link_files(torrent_hash: str) -> None:
            client_files = await torrent_client.get_client_file_paths(torrent_hash)
            link_paths = (
                map_links_to_client_paths(matched_torrent, file_mapping, client_files)
                if client_files is not None
                else None
            )
            if link_paths is None:
                logger.warning(
                    "Could not use the client's file list for %s; "
                    "linking at computed paths (sanitize_paths=%s)",
                    local_name,
                    sanitize,
                )
                link_paths = {
                    local: posixpath.join(
                        rename_to, sanitize_rel_path(remote) if sanitize else remote
                    )
                    for local, remote in file_mapping.items()
                }
            linked = await asyncify(create_file_links_at_paths)(
                source_dir, target_dir, link_paths, local_name
            )
            if linked is None:
                raise RuntimeError(f"Failed to create file links for {local_name}")

        logger.debug("Attempting to inject torrent: %s", local_name)
        logger.debug("Download directory: %s", target_dir)
        logger.debug("Rename map: %s", rename_map)

        # The files only appear after the add, so the client must check them:
        # never add with skip-checking, even for a hash match.
        success, _ = await torrent_client.inject_torrent(
            matched_torrent,
            str(target_dir),
            rename_to,
            rename_map,
            False,
            local_torrent_info.hash,
            on_added=link_files,
        )
        return success
