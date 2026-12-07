"""File linking system for nemorosa.

This module provides file linking functionality similar to cross-seed,
allowing files to be linked instead of copied to avoid duplicate storage.
"""

import errno
import posixpath
import shutil
import uuid
from pathlib import Path

from reflink_copy import reflink, reflink_or_copy
from torf import Torrent

from . import config, logger
from .config import LinkType

# How libtorrent 2.1 rewrites a path element when it parses a .torrent file
# (sanitize_append_path_element() with filter_path_character() and
# valid_path_character() in src/torrent_info.cpp, branch RC_2_1; e.g. qBittorrent
# 5.3.1 ships libtorrent 2.1.3). Non-Windows builds:
#
# - dropped: U+061C, U+200B-U+200F, U+202A-U+202E, U+2060-U+2064,
#   U+2066-U+2069, U+FEFF (invisible / bidi formatting), and '/', '\\', NUL;
# - replaced with "_": C0 controls (< U+0020), DEL (U+007F) and
#   C1 controls (U+0080-U+009F);
# - everything else (accents, combining marks, U+00AD SOFT HYPHEN, ...) is kept.
#
# libtorrent 2.0 (RC_2_0) differs: it drops only U+200E, U+200F and
# U+202A-U+202E (plus '/', '\\'), replaces only C0 controls (including NUL)
# with "_", and keeps DEL, C1 controls and the other format characters above.
# Not modelled: Windows-only invalid characters, all-dot or empty elements, and
# the 240-byte element truncation.
_LIBTORRENT_PATH_TABLE: dict[int, str | None] = {
    **dict.fromkeys((*range(0x20), 0x7F, *range(0x80, 0xA0)), "_"),
    **dict.fromkeys(
        (
            0x00,
            ord("/"),
            ord("\\"),
            0x061C,
            *range(0x200B, 0x2010),
            *range(0x202A, 0x202F),
            *range(0x2060, 0x2065),
            *range(0x2066, 0x206A),
            0xFEFF,
        ),
        None,
    ),
}


def sanitize_path_element(name: str) -> str:
    """Rewrite a single path element the way libtorrent 2.1 does on disk.

    Used as the fallback when the client cannot report the file paths it will
    use (see ``map_links_to_client_paths``): drops invisible/bidi formatting
    characters, replaces control characters with ``_`` and keeps everything
    else. See the comment on ``_LIBTORRENT_PATH_TABLE`` for the exact rules and
    how libtorrent 2.0 differs.
    """
    return name.translate(_LIBTORRENT_PATH_TABLE)


def _sanitize_rel_path(rel_path: str) -> str:
    """Sanitize each component of a relative path (see sanitize_path_element)."""
    return "/".join(sanitize_path_element(p) for p in rel_path.split("/"))


def map_links_to_client_paths(
    torrent_object: Torrent,
    file_mapping: dict[str, str],
    client_files: list[tuple[str, int]],
) -> dict[str, str] | None:
    """Point a link map at the file paths the torrent client reports.

    Args:
        torrent_object: The torrent that was added to the client.
        file_mapping: Local relative path -> torrent relative path (without the
            torrent's root folder), as produced by ``generate_link_map``.
        client_files: ``(path, size)`` of every file in torrent order, as the
            client reports it, relative to the torrent's save path. These paths
            already carry the client's own sanitization and content layout.

    Returns:
        Local relative path -> client-reported path, or None if the client's
        file list cannot be aligned with the torrent's (count or sizes differ).
    """
    info = torrent_object.metainfo["info"]
    if "files" in info:
        torrent_files = [
            ("/".join(f["path"]), f["length"])
            for f in info["files"]
            # BEP 47 padding files are hidden from client file lists
            if "p" not in f.get("attr", "")
        ]
    else:
        torrent_files = [("", torrent_object.size)]

    if len(torrent_files) != len(client_files):
        return None
    client_paths: dict[str, str] = {}
    for (torrent_path, torrent_size), (client_path, client_size) in zip(
        torrent_files, client_files, strict=True
    ):
        if torrent_size != client_size:
            return None
        client_paths[torrent_path] = client_path

    if not all(remote in client_paths for remote in file_mapping.values()):
        return None
    return {local: client_paths[remote] for local, remote in file_mapping.items()}


def _safe_stat_dev(path: Path) -> int | None:
    """Safely get st_dev for a path, return None on error."""
    try:
        return path.stat().st_dev
    except OSError:
        return None


def _find_link_dir_by_device(source_dev: int, link_dirs: list[str]) -> Path | None:
    """Find link directory by matching device ID.

    On Windows, st_dev always returns 0, so this method will not find a match.
    If duplicate devices are found among link directories, returns None.

    Args:
        source_dev: Device ID of the source path.
        link_dirs: List of link directories to check.

    Returns:
        Matching link directory path, or None if no match found.
    """
    if source_dev == 0:
        return None

    # Build device to directory mapping, abort if duplicates found
    dev_to_dir: dict[int, Path] = {}
    for link_dir in link_dirs:
        path = Path(link_dir)
        if st_dev := _safe_stat_dev(path):
            if st_dev in dev_to_dir:
                # Duplicate device found, cannot use device matching
                return None
            dev_to_dir[st_dev] = path

    return dev_to_dir.get(source_dev)


def get_link_directory(source_path: Path) -> Path | None:
    """Get the appropriate link directory for a source path.

    Uses a strategy similar to cross-seed:
    1. Try device-based matching first (if st_dev is meaningful)
    2. Fall back to testing actual linking capability in each directory

    Args:
        source_path: Path to the source file.

    Returns:
        Link directory path or None if no suitable directory found.
    """
    # If linking is not enabled, return None
    if not config.cfg.linking.enable_linking:
        return None

    try:
        source_dev = source_path.stat().st_dev

        # Strategy 1: Try device-based matching (like cross-seed)
        if link_dir := _find_link_dir_by_device(
            source_dev, config.cfg.linking.link_dirs
        ):
            return link_dir

        # Strategy 2: Test actual linking capability in each directory
        # This works for Docker mounts, Windows, and other cases where
        # st_dev is not reliable
        for link_dir_str in config.cfg.linking.link_dirs:
            link_dir_path = Path(link_dir_str)
            if _test_linking_in_directory(source_path, link_dir_path):
                return link_dir_path

        # If symlinks are allowed, we can use any directory
        if (
            config.cfg.linking.link_type == LinkType.SYMLINK
            and config.cfg.linking.link_dirs
        ):
            return Path(config.cfg.linking.link_dirs[0])

        logger.warning(
            "No suitable link directory found for %s. Linking may fail for %s",
            source_path,
            config.cfg.linking.link_type,
        )
        return None

    except OSError as e:
        logger.error("Error determining link directory for %s: %s", source_path, e)
        return None


def _test_linking_in_directory(source_path: Path, link_dir: Path) -> bool:
    """Test if linking is possible between source and link directory.

    Args:
        source_path: Path to the source file.
        link_dir: Link directory to test.

    Returns:
        True if linking is possible, False otherwise.
    """
    try:
        test_file = link_dir / f"test_linking_{uuid.uuid4()}.tmp"

        # Try to create a link (hardlink for testing)
        if create_file_link(source_path, test_file, LinkType.HARDLINK):
            test_file.unlink()
            return True
        return False
    except Exception:
        return False


def create_file_link(
    source_path: Path, dest_path: Path, link_type: LinkType | None = None
) -> bool:
    """Create a file link from source to destination.

    Args:
        source_path: Path to the source file.
        dest_path: Path to the destination link.
        link_type: Type of link to create (uses config default if None).

    Returns:
        True if link was created successfully, False otherwise.
    """
    if link_type is None:
        link_type = config.cfg.linking.link_type

    try:
        # Ensure destination directory exists
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        # Check if destination already exists
        if dest_path.exists():
            logger.debug("Link already exists: %s", dest_path)
            return True

        # Resolve source path (unwind symlinks)
        resolved_source = source_path.resolve()

        # Create the appropriate type of link
        if link_type == LinkType.HARDLINK:
            dest_path.hardlink_to(resolved_source)
        elif link_type == LinkType.SYMLINK:
            # Use absolute path for symlinks
            dest_path.symlink_to(resolved_source)
        elif link_type == LinkType.REFLINK:
            # Strict reflink: raise if not supported
            reflink(resolved_source, dest_path)
        elif link_type == LinkType.REFLINK_OR_COPY:
            # Reflink with fallback to copy
            reflink_or_copy(resolved_source, dest_path)

        logger.debug("Created %s link: %s -> %s", link_type, source_path, dest_path)
        return True

    except OSError as e:
        if e.errno == errno.EEXIST:
            return True  # File already exists
        logger.error(
            "Failed to create %s link %s -> %s: %s",
            link_type,
            source_path,
            dest_path,
            e,
        )
        return False
    except Exception as e:
        logger.error(
            "Unexpected error creating link %s -> %s: %s", source_path, dest_path, e
        )
        return False


def create_directory_links(
    source_dir: Path, dest_dir: Path, file_mapping: dict[str, str]
) -> dict[str, bool]:
    """Create links for multiple files in a directory structure.

    Args:
        source_dir: Source directory path.
        dest_dir: Destination directory path.
        file_mapping: Mapping of relative file paths to new names.

    Returns:
        Dictionary mapping file paths to success status.
    """
    results = {}

    for rel_path, new_name in file_mapping.items():
        source_path = source_dir / rel_path
        dest_path = dest_dir / new_name

        if source_path.exists():
            success = create_file_link(source_path, dest_path)
            results[rel_path] = success
        else:
            logger.warning("Source file not found: %s", source_path)
            results[rel_path] = False

    return results


def remove_links(link_dir: Path, torrent_name: str) -> bool:
    """Remove all links for a specific torrent.

    Args:
        link_dir: Directory containing the links.
        torrent_name: Name of the torrent to remove links for.

    Returns:
        True if removal was successful, False otherwise.
    """
    try:
        torrent_link_path = link_dir / torrent_name
        if torrent_link_path.exists():
            if torrent_link_path.is_dir():
                shutil.rmtree(torrent_link_path)
            else:
                torrent_link_path.unlink()
            logger.debug("Removed links for torrent: %s", torrent_name)
            return True
        return False
    except OSError as e:
        logger.error("Failed to remove links for %s: %s", torrent_name, e)
        return False


def get_link_target_dir(
    local_download_dir: Path, local_torrent_name: str, link_dir: str
) -> Path | None:
    """Directory a cross-seed of a local torrent is linked into.

    Args:
        local_download_dir: Download directory of the local torrent.
        local_torrent_name: Name of the local torrent.
        link_dir: Subdirectory name under the link root directory.

    Returns:
        ``link_root/link_dir`` (the cross-seed's save path), or None if no
        link directory can link the local data.
    """
    original_download_dir = local_download_dir / local_torrent_name
    link_root_dir = get_link_directory(original_download_dir)
    if not link_root_dir:
        logger.warning("No suitable link directory found for %s", original_download_dir)
        return None
    return link_root_dir / link_dir


def create_file_links_at_paths(
    source_dir: Path,
    target_dir: Path,
    file_mapping: dict[str, str],
    torrent_name: str,
) -> Path | None:
    """Link files into a target directory and report the outcome.

    Args:
        source_dir: Directory holding the local files (keys of file_mapping).
        target_dir: Directory the link paths (values of file_mapping) are
            relative to.
        file_mapping: Local relative path -> link path relative to target_dir.
        torrent_name: Name used in log messages.

    Returns:
        target_dir if at least one link was created, otherwise None.
    """
    results = create_directory_links(source_dir, target_dir, file_mapping)

    successful_links = sum(1 for success in results.values() if success)
    total_files = len(results)

    if successful_links == total_files:
        logger.info(
            "Successfully created all %s file links for %s", total_files, torrent_name
        )
        return target_dir
    if successful_links > 0:
        logger.warning(
            "Partially created file links: %s/%s for %s",
            successful_links,
            total_files,
            torrent_name,
        )
        return target_dir
    logger.error("Failed to create any file links for %s", torrent_name)
    return None


def create_file_links_for_torrent(
    torrent_object: Torrent,
    local_download_dir: Path,
    local_torrent_name: str,
    file_mapping: dict,
    link_dir: str,
    sanitize: bool = False,
) -> Path | None:
    """Create file links for a torrent instead of renaming files.

    Links are placed at ``<torrent name>/<file path>`` from the torrent's own
    metadata, which is where a client using the "Original" content layout
    looks for them.

    Args:
        torrent_object: Parsed torrent object.
        local_download_dir: Download directory.
        local_torrent_name: Torrent name.
        file_mapping: File mapping for linking operations.
        link_dir: Subdirectory name under the link root directory.
        sanitize: If True, rewrite each link path element the way libtorrent
            2.1 does (see sanitize_path_element).

    Returns:
        Parent directory of the linked torrent (link_root/link_dir), or
        None if failed.
    """
    try:
        final_download_dir = get_link_target_dir(
            local_download_dir, local_torrent_name, link_dir
        )
        if final_download_dir is None:
            return None

        if torrent_object.name is None:
            logger.warning("No torrent name found")
            return None

        # Following cross-seed's structure: link_root/link_dir/<torrent name>/...
        link_paths = {
            rel_path: posixpath.join(torrent_object.name, new_name)
            for rel_path, new_name in file_mapping.items()
        }
        if sanitize:
            link_paths = {k: _sanitize_rel_path(v) for k, v in link_paths.items()}

        return create_file_links_at_paths(
            local_download_dir / local_torrent_name,
            final_download_dir,
            link_paths,
            local_torrent_name,
        )

    except Exception as e:
        logger.error("Error creating file links for %s: %s", local_torrent_name, e)
        return None
