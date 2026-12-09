"""File linking system for nemorosa.

This module provides file linking functionality similar to cross-seed,
allowing files to be linked instead of copied to avoid duplicate storage.
"""

import errno
import os
import posixpath
import shutil
import uuid
from pathlib import Path

from reflink_copy import reflink, reflink_or_copy
from torf import Torrent

from . import config, logger
from .config import LinkType

# Rule tables for how libtorrent rewrites a path element when it parses a
# .torrent file: sanitize_append_path_element() with filter_path_character()
# and valid_path_character() in src/torrent_info.cpp. They are str.translate()
# tables: a code point maps to None (dropped) or "_" (replaced); everything else
# is kept. Non-Windows builds only. Not modelled: Windows-only invalid
# characters, all-dot or empty elements, and the 240-byte element truncation.
PathRules = dict[int, str | None]

# libtorrent 2.0 (branch RC_2_0):
# - dropped: U+200E, U+200F, U+202A-U+202E (bidi marks/overrides), '/', '\\';
# - replaced with "_": C0 controls (< U+0020, including NUL);
# - kept: DEL, C1 controls and every other format character.
LIBTORRENT_2_0_RULES: PathRules = {
    **dict.fromkeys(range(0x20), "_"),
    **dict.fromkeys(
        (ord("/"), ord("\\"), 0x200E, 0x200F, *range(0x202A, 0x202F)), None
    ),
}

# libtorrent 2.1 (branch RC_2_1; e.g. qBittorrent 5.3.1 ships 2.1.3):
# - dropped: U+061C, U+200B-U+200F, U+202A-U+202E, U+2060-U+2064,
#   U+2066-U+2069, U+FEFF (invisible / bidi formatting), '/', '\\', NUL;
# - replaced with "_": C0 controls, DEL (U+007F), C1 controls (U+0080-U+009F);
# - kept: everything else (accents, combining marks, U+00AD SOFT HYPHEN, ...).
LIBTORRENT_2_1_RULES: PathRules = {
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


def libtorrent_path_rules(version: str | None) -> PathRules:
    """Rule table for a libtorrent version string such as ``"2.0.10.0"``.

    2.1 and later get the 2.1 rules; anything older or unparsable gets 2.0's.
    """
    try:
        major, minor = (int(p) for p in (version or "").split(".")[:2])
    except ValueError:
        return LIBTORRENT_2_0_RULES
    return LIBTORRENT_2_1_RULES if (major, minor) >= (2, 1) else LIBTORRENT_2_0_RULES


def sanitize_path_element(name: str, rules: PathRules = LIBTORRENT_2_1_RULES) -> str:
    """Rewrite a single path element the way libtorrent does on disk.

    Used when the client cannot report the file paths it will use.

    Args:
        name: One path element (no separators expected).
        rules: LIBTORRENT_2_1_RULES (default) or LIBTORRENT_2_0_RULES.
    """
    return name.translate(rules)


# Path elements libtorrent never writes: sanitize_append_path_element() in
# src/torrent_info.cpp (v2.0.11 and v2.1.3) skips a "." element and reverts an
# element that is "." or ".." (or nothing) after its characters are filtered.
# For a file name, 2.1 writes "_" instead; nemorosa refuses such a link.
_SKIPPED_ELEMENTS = frozenset({"", ".", ".."})


def sanitize_rel_path(rel_path: str, rules: PathRules = LIBTORRENT_2_1_RULES) -> str:
    """Sanitize each component of a relative path (see sanitize_path_element).

    Components that end up empty, "." or ".." are dropped, as libtorrent does.
    The result can be "" if nothing is left.
    """
    parts = (sanitize_path_element(p, rules) for p in rel_path.split("/"))
    return "/".join(p for p in parts if p not in _SKIPPED_ELEMENTS)


def sanitize_root_name(name: str, rules: PathRules, infohash: str) -> str:
    """Sanitize a torrent's name (root folder) the way libtorrent does.

    libtorrent names a torrent whose name sanitizes to nothing (or to "." or
    "..") after its hex v1 info-hash (torrent_info.cpp, v2.0.11 and v2.1.3),
    and an empty name "_".
    """
    if not name:
        return "_"
    clean = sanitize_path_element(name, rules)
    return infohash if clean in _SKIPPED_ELEMENTS else clean


def torrent_link_path(
    root: str,
    rel_path: str,
    rules: PathRules | None,
    infohash: str,
    sanitize_root: bool = True,
) -> str:
    """Link path ``<root>/<rel_path>`` as a libtorrent client would name it.

    Args:
        root: The torrent's root folder name (raw unless sanitize_root is False).
        rel_path: File path below the root; "" for a single-file torrent.
        rules: libtorrent rules, or None to use the names as they are.
        infohash: Hex v1 info-hash (libtorrent's name for a nameless torrent).
        sanitize_root: Whether root still needs the rules applied.

    Returns:
        The link path, or "" if the file has no valid path left (refused).
    """
    if rules is not None:
        if sanitize_root:
            root = sanitize_root_name(root, rules, infohash)
        if rel_path:
            rel_path = sanitize_rel_path(rel_path, rules)
            if not rel_path:
                return ""
    return posixpath.join(root, rel_path) if rel_path else root


def safe_link_destination(dest_dir: Path, link_path: str) -> Path | None:
    """Resolve a link path under dest_dir, or None if it would leave dest_dir.

    Refuses empty and absolute paths, a final element of "..", and any path
    whose parent resolves (following ".." and existing symlinks) outside
    dest_dir. The final element is not resolved: a symlink already there, such
    as one a symlink-mode attempt made earlier, is returned as the link path.
    """
    if not link_path or link_path.startswith("/") or Path(link_path).is_absolute():
        return None
    base = dest_dir.resolve()
    joined = dest_dir / link_path
    if joined.name in ("", ".", ".."):
        return None
    parent = joined.parent.resolve()
    if not parent.is_relative_to(base):
        return None
    return parent / joined.name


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


def _make_dirs(path: Path, created: list[Path] | None) -> None:
    """Create path and its missing parents, recording in created each one made here."""
    if created is None:
        path.mkdir(parents=True, exist_ok=True)
        return
    missing: list[Path] = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            continue  # made by someone else in the meantime; not ours to undo
        created.append(directory)


def _existing_link_ok(source_path: Path, dest_path: Path) -> bool | None:
    """Judge what is at dest_path: True to keep, False to refuse, None if nothing.

    A symlink is kept only if it points at the source (an earlier symlink-mode
    attempt); one pointing elsewhere is refused, so nothing writes through it.
    """
    if dest_path.is_symlink():
        if dest_path.resolve() == source_path.resolve():
            logger.debug("Link already exists: %s", dest_path)
            return True
        logger.error(
            "Refusing to link %s: %s is a symlink to something else",
            source_path,
            dest_path,
        )
        return False
    if dest_path.exists():
        logger.debug("Link already exists: %s", dest_path)
        return True
    return None


def _make_link(link_type: LinkType, resolved_source: Path, dest_path: Path) -> None:
    """Create one link of link_type; raises OSError as the call it makes does."""
    if link_type == LinkType.HARDLINK:
        dest_path.hardlink_to(resolved_source)
    elif link_type == LinkType.SYMLINK:
        # Use absolute path for symlinks
        dest_path.symlink_to(resolved_source)
    elif link_type in (LinkType.REFLINK, LinkType.REFLINK_OR_COPY):
        _copy_then_publish(link_type, resolved_source, dest_path)


def _copy_then_publish(
    link_type: LinkType, resolved_source: Path, dest_path: Path
) -> None:
    """Reflink (or copy) into a staging file, then link it into place.

    A copy that fails partway leaves a partial file; it is the staging file,
    which is always removed, so dest_path never holds one to be taken for a
    finished link later. Publishing never replaces a file someone else made
    meanwhile: it raises FileExistsError instead.
    """
    staging = dest_path.with_name(f".nemorosa-{uuid.uuid4().hex}.tmp")
    try:
        if link_type == LinkType.REFLINK:
            # Strict reflink: raise if not supported
            reflink(resolved_source, staging)
        else:
            # Reflink with fallback to copy
            reflink_or_copy(resolved_source, staging)
        try:
            dest_path.hardlink_to(staging)
        except FileExistsError:
            raise
        except OSError:
            # No hard links on this filesystem: move it, if still free
            if os.path.lexists(dest_path):
                raise FileExistsError(errno.EEXIST, "exists", str(dest_path)) from None
            staging.rename(dest_path)
    finally:
        staging.unlink(missing_ok=True)


def create_file_link(
    source_path: Path,
    dest_path: Path,
    link_type: LinkType | None = None,
    created: list[Path] | None = None,
) -> bool:
    """Create a file link from source to destination.

    Args:
        source_path: Path to the source file.
        dest_path: Path to the destination link.
        link_type: Type of link to create (uses config default if None).
        created: If given, the link and each directory this call creates are
            appended to it; paths that already existed, or that another
            process created meanwhile, are not.

    Returns:
        True if link was created successfully, False otherwise.
    """
    if link_type is None:
        link_type = config.cfg.linking.link_type

    try:
        # Ensure destination directory exists
        _make_dirs(dest_path.parent, created)

        existing = _existing_link_ok(source_path, dest_path)
        if existing is not None:
            return existing

        # Resolve source path (unwind symlinks)
        _make_link(link_type, source_path.resolve(), dest_path)

        if created is not None:
            created.append(dest_path)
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
    source_dir: Path,
    dest_dir: Path,
    file_mapping: dict[str, str],
    created: list[Path] | None = None,
) -> dict[str, bool]:
    """Create links for multiple files in a directory structure.

    Args:
        source_dir: Source directory path.
        dest_dir: Destination directory path.
        file_mapping: Mapping of relative file paths to new names.
        created: Passed to create_file_link (see there).

    Returns:
        Dictionary mapping file paths to success status.
    """
    results = {}

    for rel_path, new_name in file_mapping.items():
        source_path = source_dir / rel_path
        dest_path = safe_link_destination(dest_dir, new_name)

        if dest_path is None:
            logger.error(
                "Refusing to link %s: %r is not a path inside %s",
                source_path,
                new_name,
                dest_dir,
            )
            results[rel_path] = False
        elif source_path.exists():
            success = create_file_link(source_path, dest_path, created=created)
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
    created: list[Path] | None = None,
) -> Path | None:
    """Link files into a target directory and report the outcome.

    Args:
        source_dir: Directory holding the local files (keys of file_mapping).
        target_dir: Directory the link paths (values of file_mapping) are
            relative to.
        file_mapping: Local relative path -> link path relative to target_dir.
        torrent_name: Name used in log messages.
        created: If given, every link and directory this call creates is
            appended to it (paths that already existed, or that another
            injection created meanwhile, are not), so a failed attempt can be
            undone with remove_created_paths.

    Returns:
        target_dir if at least one link was created, otherwise None.
    """
    return _link_and_report(source_dir, target_dir, file_mapping, torrent_name, created)


def remove_created_paths(paths: list[Path]) -> None:
    """Undo a linking attempt: remove the links and directories it created.

    Only meant for paths recorded by create_file_links_at_paths. Directories
    are removed only if empty, deepest first; nothing else is touched.

    Args:
        paths: Paths recorded in create_file_links_at_paths' ``created``.
    """
    for path in sorted(set(paths), key=lambda p: len(p.parts), reverse=True):
        try:
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        except OSError as e:
            logger.warning("Could not remove %s: %s", path, e)


def _link_and_report(
    source_dir: Path,
    target_dir: Path,
    file_mapping: dict[str, str],
    torrent_name: str,
    created: list[Path] | None = None,
) -> Path | None:
    """Create the links and log how many succeeded (see create_file_links_at_paths)."""
    results = create_directory_links(source_dir, target_dir, file_mapping, created)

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
    path_rules: PathRules | None = None,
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
        path_rules: If given, rewrite each link path element with these
            libtorrent rules (see sanitize_path_element).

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
        infohash = torrent_object.infohash
        link_paths = {
            rel_path: torrent_link_path(
                torrent_object.name, new_name, path_rules, infohash
            )
            for rel_path, new_name in file_mapping.items()
        }

        return create_file_links_at_paths(
            local_download_dir / local_torrent_name,
            final_download_dir,
            link_paths,
            local_torrent_name,
        )

    except Exception as e:
        logger.error("Error creating file links for %s: %s", local_torrent_name, e)
        return None
