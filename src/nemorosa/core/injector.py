"""Torrent injection logic for nemorosa."""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asyncer import asyncify
from torf import Torrent

from nemorosa import config, logger
from nemorosa.clients import ClientTorrentInfo, TorrentClient
from nemorosa.clients.client_common import InjectionAbortedError
from nemorosa.filecompare import generate_link_map, generate_rename_map
from nemorosa.filelinking import (
    PathRules,
    create_file_links_at_paths,
    create_file_links_for_torrent,
    get_link_target_dir,
    remove_created_paths,
    sanitize_rel_path,
    torrent_link_path,
)

# Type alias for the link function signature
LinkFn = Callable[
    [Torrent, Path, str, dict[str, Any], str, PathRules | None], Path | None
]


def torrent_fdict(torrent: Torrent) -> dict[str, int]:
    """File dictionary of a torrent: path below the root folder -> size."""
    return {"/".join(f.parts[1:]): f.size for f in torrent.files}


def _torrent_rel_files(torrent: Torrent) -> list[tuple[str, int]]:
    """(path below the root folder, size) of a multi-file torrent's files.

    BEP 47 padding files are left out, as clients do not list them.
    """
    info = torrent.metainfo["info"]
    return [
        ("/".join(f["path"]), f["length"])
        for f in info.get("files", [])
        if "p" not in f.get("attr", "")
    ]


async def _source_root(client: TorrentClient, info: ClientTorrentInfo) -> str | None:
    """The source torrent's root folder exactly as the client reports it.

    A top-level folder shared by every reported file is the root only if
    stripping it leaves exactly the .torrent's own relative paths (as the
    client names them: count, sorted paths and sizes). Otherwise, e.g. a
    source added with "No subfolder" whose only folder is CD1/, there is no
    root, and the cross-seed's root must not be renamed.

    Returns:
        The client-reported root folder, or None if there is none (or the
        source's .torrent cannot be read to verify it).
    """
    names = [f.name for f in info.files]
    tops = {n.split("/", 1)[0] for n in names}
    if len(tops) != 1 or not all("/" in n for n in names):
        return None
    source = await client.get_torrent_object(info.hash)
    if source is None:
        return None
    rules = client.libtorrent_path_rules
    expected = sorted(
        (sanitize_rel_path(path, rules), size)
        for path, size in _torrent_rel_files(source)
    )
    stripped = sorted((f.name.split("/", 1)[1], f.size) for f in info.files)
    return tops.pop() if stripped == expected else None


@dataclass
class _ClientPathLinker:
    """One attempt at linking a just-added torrent at the client's file paths.

    ``on_added`` is the inject_torrent hook; it records what it created so a
    failed attempt can be undone.
    """

    torrent_client: TorrentClient
    torrent_object: Torrent
    local_name: str
    # Local files as the client reports them, relative to source_dir
    local_files: dict[str, int]
    source_dir: Path
    target_dir: Path
    # Cross-seed's root folder after the rename, or None if not renamed
    rename_to: str | None
    created: list[Path] = field(default_factory=list)
    torrent_hash: str | None = None
    failure: str | None = None

    async def on_added(self, torrent_hash: str) -> None:
        """Link the files; turn any failure into InjectionAbortedError."""
        self.torrent_hash = torrent_hash
        try:
            await self._create_links(torrent_hash)
        except Exception as e:
            self.failure = str(e)
            raise InjectionAbortedError(self.failure) from e

    async def _create_links(self, torrent_hash: str) -> None:
        client_files = await self.torrent_client.get_client_file_paths(torrent_hash)
        if client_files:
            # Both the matching and the link paths use the client's list
            link_paths = generate_link_map(self.local_files, dict(client_files))
        else:
            rules = self.torrent_client.link_path_rules
            logger.warning(
                "Could not read the client's file list for %s; "
                "linking at the torrent's own paths (sanitize_paths=%s)",
                self.local_name,
                rules is not None,
            )
            torrent_files = torrent_fdict(self.torrent_object)
            infohash = self.torrent_object.infohash
            link_paths = {
                local: torrent_link_path(
                    self.rename_to or str(self.torrent_object.name),
                    remote,
                    rules,
                    infohash,
                    # A rename target is the client's own name already
                    sanitize_root=self.rename_to is None,
                )
                for local, remote in generate_link_map(
                    self.local_files, torrent_files
                ).items()
            }
        if not link_paths:
            raise RuntimeError("no local file matches the torrent's files")
        linked = await asyncify(create_file_links_at_paths)(
            self.source_dir, self.target_dir, link_paths, self.local_name, self.created
        )
        if linked is None:
            raise RuntimeError("no file link could be created")

    async def undo(self) -> None:
        """Remove the torrent (data kept) and the paths this attempt created."""
        logger.error(
            "Linking failed for %s (%s); removing the torrent from the client "
            "(data kept) and the %s paths this attempt created",
            self.local_name,
            self.failure,
            len(self.created),
        )
        if self.torrent_hash is not None:
            try:
                await self.torrent_client.remove_torrent(self.torrent_hash)
            except Exception as e:
                logger.error("Failed to remove torrent %s: %s", self.torrent_hash, e)
        await asyncify(remove_created_paths)(self.created)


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
        path_rules: PathRules | None = None,
    ) -> str:
        """Prepare download directory with file linking if enabled.

        Args:
            torrent_object: Torrent object to create links for.
            local_fdict: Local file dictionary.
            matched_fdict: Matched torrent file dictionary.
            download_dir: Original download directory.
            torrent_name: Name of the torrent.
            link_dir: Override directory name under the link directory.
            path_rules: If given, libtorrent rules to rewrite link-path elements
                with, so they match the client's on-disk names.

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
            path_rules,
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
        matched_fdict = torrent_fdict(matched_torrent)
        rename_map = generate_rename_map(local_torrent_info.fdict, matched_fdict)

        linked = await self.link_at_client_paths(
            torrent_client, matched_torrent, local_torrent_info, rename_map, link_dir
        )
        if linked is not None:
            return linked

        final_download_dir = await self.prepare_linked_download_dir(
            matched_torrent,
            local_torrent_info.fdict,
            matched_fdict,
            local_torrent_info.download_dir,
            local_torrent_info.name,
            link_dir,
            torrent_client.link_path_rules,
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

    async def link_at_client_paths(
        self,
        torrent_client: TorrentClient,
        torrent_object: Torrent,
        local_torrent_info: ClientTorrentInfo,
        rename_map: dict[str, str],
        link_dir: str,
    ) -> bool | None:
        """Inject a cross-seed and link its files where the client says.

        For clients that report their file paths (``supports_client_file_paths``)
        in linking mode: add the torrent stopped into the link directory, rename
        its root folder to the source's folder, read the client's file list,
        match the local files against it, create the links at exactly those
        paths, then recheck. The client, not nemorosa, decides the on-disk names
        (libtorrent's filename sanitization differs between versions, and the
        content layout setting can drop or add the root folder). If the file
        list cannot be read, links fall back to the torrent's own paths under
        the rename target, sanitized per ``sanitize_paths``. If no link can be
        made, the torrent is removed again (data kept) along with any links
        and directories this attempt created.

        Args:
            torrent_client: Client to inject into.
            torrent_object: The cross-seed torrent.
            local_torrent_info: The local torrent whose data is linked.
            rename_map: File rename mapping (only decides whether to recheck).
            link_dir: Subdirectory name under the link root directory.

        Returns:
            Whether injection succeeded, or None if this path does not apply
            (linking disabled, client cannot report paths, or no link
            directory), in which case the caller links before adding instead.
        """
        if not (
            config.cfg.linking.enable_linking
            and torrent_client.supports_client_file_paths
        ):
            return None

        # The source's files exactly as the client reports them, relative to
        # its save path; no name is derived from the torrent's own metadata
        local_files = {f.name: f.size for f in local_torrent_info.files}
        if not local_files:
            return None
        rename_to = await _source_root(torrent_client, local_torrent_info)
        download_dir = Path(local_torrent_info.download_dir)
        target_dir = await asyncify(get_link_target_dir)(
            download_dir, rename_to or next(iter(local_files)), link_dir
        )
        if target_dir is None:
            return None

        local_name = local_torrent_info.name
        linker = _ClientPathLinker(
            torrent_client=torrent_client,
            torrent_object=torrent_object,
            local_name=local_name,
            local_files=local_files,
            source_dir=download_dir,
            target_dir=target_dir,
            rename_to=rename_to,
        )

        logger.debug("Attempting to inject torrent: %s", local_name)
        logger.debug("Download directory: %s", target_dir)
        logger.debug("Rename map: %s", rename_map)

        # The files only appear after the add, so the client must check them:
        # never add with skip-checking, even for a hash match. Without a
        # source root, keep the cross-seed's own name (no rename).
        success, _ = await torrent_client.inject_torrent(
            torrent_object,
            str(target_dir),
            rename_to or str(torrent_object.name),
            rename_map,
            False,
            local_torrent_info.hash,
            on_added=linker.on_added,
        )
        if not success and linker.failure is not None:
            await linker.undo()
        return success
