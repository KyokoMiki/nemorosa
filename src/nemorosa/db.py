"""
Database operation module.

Provides SQLite storage for torrent scan history, result mapping,
URL records and other data.
"""

from collections.abc import Collection, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

import anyio
import msgspec
from platformdirs import user_config_dir
from sqlalchemy import (
    Boolean,
    ForeignKeyConstraint,
    Index,
    Integer,
    Row,
    String,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from . import config

if TYPE_CHECKING:
    from .clients.client_common import ClientTorrentInfo


# Define declarative base using SQLAlchemy 2.0 style
class Base(DeclarativeBase):
    """Base class for all ORM models."""


# ORM Models using SQLAlchemy 2.0 Mapped and mapped_column
class ScanResult(Base):
    """Scan results table - merges scan_history, torrent_mapping, results."""

    __tablename__ = "scan_results"

    client_key: Mapped[str] = mapped_column(String, primary_key=True)
    local_torrent_hash: Mapped[str] = mapped_column(String, primary_key=True)
    site_host: Mapped[str] = mapped_column(
        String, primary_key=True, server_default="default"
    )
    local_torrent_name: Mapped[str | None] = mapped_column(String)
    matched_torrent_id: Mapped[str | None] = mapped_column(String)
    matched_torrent_hash: Mapped[str | None] = mapped_column(String)
    checked: Mapped[bool] = mapped_column(Boolean, server_default="0")
    scanned_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        Index("idx_scan_results_matched_checked", "matched_torrent_hash", "checked"),
    )


class JobLog(Base):
    """Job log table - for scheduler job tracking."""

    __tablename__ = "job_log"

    job_name: Mapped[str] = mapped_column(String, primary_key=True)
    last_run: Mapped[datetime | None] = mapped_column()
    next_run: Mapped[datetime | None] = mapped_column()
    run_count: Mapped[int] = mapped_column(Integer, server_default="1")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ClientTorrent(Base):
    """Client torrents cache table - cache static torrent information from client."""

    __tablename__ = "client_torrents"

    client_key: Mapped[str] = mapped_column(String, primary_key=True)
    hash: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    total_size: Mapped[int] = mapped_column(Integer, nullable=False)
    download_dir: Mapped[str | None] = mapped_column(String)
    trackers: Mapped[str | None] = mapped_column(String)  # JSON array

    # Relationship to files with cascade delete-orphan
    files: Mapped[list["TorrentFile"]] = relationship(
        "TorrentFile", back_populates="torrent", cascade="all, delete-orphan"
    )

    @classmethod
    def from_client_info(
        cls, info: "ClientTorrentInfo", client_key: str
    ) -> "ClientTorrent":
        """Alternative constructor: Create ClientTorrent from ClientTorrentInfo.

        Args:
            info: ClientTorrentInfo object from torrent client.
            client_key: Client key that owns this torrent.

        Returns:
            ClientTorrent ORM object ready for database persistence.
        """
        return cls(
            client_key=client_key,
            hash=info.hash,
            name=info.name,
            total_size=info.total_size,
            download_dir=info.download_dir or None,
            trackers=msgspec.json.encode(info.trackers).decode()
            if info.trackers
            else None,
            # Add files through relationship
            files=[
                TorrentFile(
                    client_key=client_key,
                    torrent_hash=info.hash,
                    file_path=file_obj.name,
                    file_size=file_obj.size,
                )
                for file_obj in info.files
            ],
        )


class TorrentFile(Base):
    """Torrent files table - file index for fast searching."""

    __tablename__ = "torrent_files"

    client_key: Mapped[str] = mapped_column(String, primary_key=True)
    torrent_hash: Mapped[str] = mapped_column(String, primary_key=True)
    file_path: Mapped[str] = mapped_column(String, primary_key=True)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)

    # Back reference to parent torrent
    torrent: Mapped["ClientTorrent"] = relationship(
        "ClientTorrent", back_populates="files"
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["client_key", "torrent_hash"],
            ["client_torrents.client_key", "client_torrents.hash"],
            ondelete="CASCADE",
        ),
        Index("idx_torrent_files_size", "file_size"),
    )


class Metadata(Base):
    """Metadata table - stores key-value pairs for application metadata."""

    __tablename__ = "metadata"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str | None] = mapped_column(String)


class NemorosaDatabase:
    """Nemorosa database management class using SQLAlchemy async API."""

    def __init__(self, db_path: str | None = None):
        """Initialize database connection.

        Args:
            db_path: Database file path, if None uses config directory.
        """
        self.db_path = (
            Path(db_path).resolve()
            if db_path
            else Path(user_config_dir(config.APPNAME)) / "nemorosa.db"
        )

        # Ensure database directory exists
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Create async engine with SQLAlchemy 2.0 style
        self.engine: AsyncEngine = create_async_engine(
            f"sqlite+aiosqlite:///{self.db_path}",
            echo=False,
            future=True,
        )

        # Create async session factory
        self.async_session_maker: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def init_database(self):
        """Initialize database table structure asynchronously."""
        async with self.engine.begin() as conn:
            # Create all tables defined in Base metadata
            await conn.run_sync(Base.metadata.create_all)

    # region Scan results

    async def add_scan_result(
        self,
        client_key: str,
        local_torrent_hash: str,
        site_host: str,
        local_torrent_name: str | None = None,
        matched_torrent_id: str | None = None,
        matched_torrent_hash: str | None = None,
    ):
        """Add scan result record.

        Args:
            client_key: Client key that owns this torrent.
            local_torrent_hash: Local torrent hash.
            local_torrent_name: Local torrent name.
            matched_torrent_id: Matched torrent ID (can be None to indicate not found).
            site_host: Site hostname.
            matched_torrent_hash: Matched torrent hash.
        """
        async with self.async_session_maker.begin() as session:
            # Use merge to insert or update
            scan_result = ScanResult(
                client_key=client_key,
                local_torrent_hash=local_torrent_hash,
                site_host=site_host,
                local_torrent_name=local_torrent_name,
                matched_torrent_id=matched_torrent_id,
                matched_torrent_hash=matched_torrent_hash,
            )
            await session.merge(scan_result)

    async def is_hash_scanned(
        self, client_key: str, local_torrent_hash: str, site_host: str
    ) -> bool:
        """Check if specified local torrent hash has been scanned on specific site.

        Args:
            client_key: Client key that owns this torrent.
            local_torrent_hash: Local torrent hash.
            site_host: Site hostname.

        Returns:
            True if scanned on the specific site, False otherwise.
        """
        async with self.async_session_maker() as session:
            stmt = select(ScanResult).where(
                ScanResult.client_key == client_key,
                ScanResult.local_torrent_hash == local_torrent_hash,
                ScanResult.site_host == site_host,
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none() is not None

    # endregion

    # region Undownloaded

    async def load_undownloaded_torrents(self) -> Sequence[ScanResult]:
        """Load all undownloaded torrent information from scan_results.

        Returns undownloaded torrents as scan results where:
        - matched_torrent_id is not NULL (found a match)
        - matched_torrent_hash is NULL (download failed)
        - checked is False (not yet processed)

        Returns:
            List of ScanResult ORM objects representing undownloaded torrents.
        """
        async with self.async_session_maker() as session:
            stmt = select(ScanResult).where(
                ScanResult.matched_torrent_id.is_not(None),
                ScanResult.matched_torrent_hash.is_(None),
                ScanResult.checked.is_(False),
            )
            result_set = await session.execute(stmt)
            return result_set.scalars().all()

    async def mark_torrent_downloaded(
        self,
        client_key: str,
        local_torrent_hash: str,
        site_host: str,
        matched_torrent_hash: str,
    ):
        """Mark a torrent as downloaded by updating its matched_torrent_hash.

        Args:
            client_key: Client key that owns this torrent.
            local_torrent_hash: Local torrent hash.
            site_host: Site hostname.
            matched_torrent_hash: Hash of the successfully downloaded matched torrent.
        """
        async with self.async_session_maker.begin() as session:
            stmt = (
                update(ScanResult)
                .where(
                    ScanResult.client_key == client_key,
                    ScanResult.local_torrent_hash == local_torrent_hash,
                    ScanResult.site_host == site_host,
                )
                .values(matched_torrent_hash=matched_torrent_hash)
            )
            await session.execute(stmt)

    async def delete_scan_result(
        self, client_key: str, local_torrent_hash: str, site_host: str
    ):
        """Delete a scan result from the database.

        Args:
            client_key: Client key that owns this torrent.
            local_torrent_hash: Local torrent hash.
            site_host: Site hostname.
        """
        async with self.async_session_maker.begin() as session:
            stmt = delete(ScanResult).where(
                ScanResult.client_key == client_key,
                ScanResult.local_torrent_hash == local_torrent_hash,
                ScanResult.site_host == site_host,
            )
            await session.execute(stmt)

    # endregion

    # region Post-processing

    async def get_unchecked_matched_hashes(
        self,
    ) -> Sequence[tuple[str, str]]:
        """Get (client_key, matched_torrent_hash) pairs that haven't been checked.

        Returns:
            List of (client_key, matched_torrent_hash) tuples.
        """
        async with self.async_session_maker() as session:
            stmt = (
                select(ScanResult.client_key, ScanResult.matched_torrent_hash)
                .where(
                    ScanResult.matched_torrent_hash.is_not(None),
                    ScanResult.checked.is_(False),
                )
                .distinct()
            )
            result_set = await session.execute(stmt)
            return cast("Sequence[tuple[str, str]]", result_set.all())

    async def update_scan_result_checked(
        self, client_key: str, matched_torrent_hash: str, checked: bool
    ):
        """Update checked status for a scan result.

        Args:
            client_key: Client key that owns this torrent.
            matched_torrent_hash: Matched torrent hash.
            checked: Checked status.
        """
        async with self.async_session_maker.begin() as session:
            stmt = (
                update(ScanResult)
                .where(
                    ScanResult.client_key == client_key,
                    ScanResult.matched_torrent_hash == matched_torrent_hash,
                )
                .values(checked=checked)
            )
            await session.execute(stmt)

    async def clear_matched_torrent_info(
        self, client_key: str, matched_torrent_hash: str
    ):
        """Clear matched torrent information for a scan result.

        Args:
            client_key: Client key that owns this torrent.
            matched_torrent_hash: Matched torrent hash.
        """
        async with self.async_session_maker.begin() as session:
            stmt = (
                update(ScanResult)
                .where(
                    ScanResult.client_key == client_key,
                    ScanResult.matched_torrent_hash == matched_torrent_hash,
                )
                .values(matched_torrent_id=None, matched_torrent_hash=None)
            )
            await session.execute(stmt)

    # endregion

    # region Job log

    async def get_job_last_run(self, job_name: str) -> datetime | None:
        """Get last run datetime for a job.

        Args:
            job_name: Name of the job.

        Returns:
            Last run datetime, or None if never run.
        """
        async with self.async_session_maker() as session:
            stmt = select(JobLog.last_run).where(JobLog.job_name == job_name)
            result = await session.execute(stmt)
            last_run = result.scalar_one_or_none()
            return last_run

    async def update_job_run(
        self, job_name: str, last_run: datetime, next_run: datetime | None = None
    ):
        """Update job run information.

        Args:
            job_name: Name of the job.
            last_run: Last run datetime.
            next_run: Next run datetime, or None.
        """
        async with self.async_session_maker.begin() as session:
            stmt = insert(JobLog).values(
                job_name=job_name,
                last_run=last_run,
                next_run=next_run,
                run_count=1,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["job_name"],
                set_={
                    "last_run": stmt.excluded.last_run,
                    "next_run": stmt.excluded.next_run,
                    "run_count": JobLog.run_count + 1,
                },
            )
            await session.execute(stmt)

    async def get_job_run_count(self, job_name: str) -> int:
        """Get run count for a job.

        Args:
            job_name: Name of the job.

        Returns:
            Number of times the job has run.
        """
        async with self.async_session_maker() as session:
            stmt = select(JobLog.run_count).where(JobLog.job_name == job_name)
            result = await session.execute(stmt)
            run_count = result.scalar_one_or_none()
            return run_count if run_count is not None else 0

    # endregion

    # region Client torrents cache

    async def save_client_torrent_info(
        self, torrent_info: "ClientTorrentInfo", client_key: str
    ):
        """Save ClientTorrentInfo to database.

        Args:
            torrent_info: ClientTorrentInfo object from clients.client_common.
            client_key: Client key that owns this torrent.
        """
        async with self.async_session_maker.begin() as session:
            # Create ORM object from ClientTorrentInfo
            client_torrent = ClientTorrent.from_client_info(torrent_info, client_key)
            await session.merge(client_torrent)

    async def get_cached_client_keys(self) -> set[str]:
        """Get all distinct client keys present in the cache.

        Returns:
            Set of client keys that have cached torrents.
        """
        async with self.async_session_maker() as session:
            stmt = select(ClientTorrent.client_key).distinct()
            result = await session.execute(stmt)
            return set(result.scalars())

    async def get_all_cached_torrent_hashes(self, client_key: str) -> set[str]:
        """Get all cached torrent hashes for a specific client.

        Args:
            client_key: Client key to filter by.

        Returns:
            Set of all torrent hashes in cache for this client.
        """
        async with self.async_session_maker() as session:
            stmt = select(ClientTorrent.hash).where(
                ClientTorrent.client_key == client_key
            )
            result = await session.execute(stmt)
            return set(result.scalars())

    async def delete_client_torrents(
        self, torrent_hashes: str | Collection[str], client_key: str
    ):
        """Delete torrent(s) and their files from cache for a specific client.

        Args:
            torrent_hashes: Torrent hash or collection of hashes to delete.
            client_key: Client key that owns these torrents.
        """
        if isinstance(torrent_hashes, str):
            condition = (
                ClientTorrent.hash == torrent_hashes,
                ClientTorrent.client_key == client_key,
            )
        else:
            if not torrent_hashes:
                return
            condition = (
                ClientTorrent.hash.in_(torrent_hashes),
                ClientTorrent.client_key == client_key,
            )

        async with self.async_session_maker.begin() as session:
            # Files will be cascade deleted due to foreign key constraint
            stmt = delete(ClientTorrent).where(*condition)
            await session.execute(stmt)

    async def clear_client_torrents_cache(self, client_key: str):
        """Clear all cached client torrent information for a specific client.

        Args:
            client_key: Client key whose cache should be cleared.
        """
        async with self.async_session_maker.begin() as session:
            # Delete files first (or rely on cascade)
            await session.execute(
                delete(TorrentFile).where(TorrentFile.client_key == client_key)
            )
            await session.execute(
                delete(ClientTorrent).where(ClientTorrent.client_key == client_key)
            )

    async def batch_save_client_torrents(
        self, torrents: list["ClientTorrentInfo"], client_key: str
    ):
        """Batch save multiple torrents to database for a specific client.

        Args:
            torrents: List of ClientTorrentInfo objects.
            client_key: Client key that owns these torrents.
        """
        if not torrents:
            return

        # SQLite has a limit on number of SQL variables:
        # - after 3.32.0 (2020-05-22): 32766 variables
        TORRENT_BATCH_SIZE = 5460  # 32765 // 6
        FILE_BATCH_SIZE = 8191  # 32765 // 4

        async with self.async_session_maker.begin() as session:
            # Process torrents in batches
            for i in range(0, len(torrents), TORRENT_BATCH_SIZE):
                batch = torrents[i : i + TORRENT_BATCH_SIZE]

                # Prepare data for batch insert
                torrent_data = [
                    {
                        "client_key": client_key,
                        "hash": t.hash,
                        "name": t.name,
                        "total_size": t.total_size,
                        "download_dir": t.download_dir or None,
                        "trackers": msgspec.json.encode(t.trackers).decode()
                        if t.trackers
                        else None,
                    }
                    for t in batch
                ]

                # Batch upsert torrents using INSERT ... ON CONFLICT
                stmt = insert(ClientTorrent).values(torrent_data)
                # On conflict (duplicate client_key + hash), update all fields
                stmt = stmt.on_conflict_do_update(
                    index_elements=["client_key", "hash"],
                    set_={
                        "name": stmt.excluded.name,
                        "total_size": stmt.excluded.total_size,
                        "download_dir": stmt.excluded.download_dir,
                        "trackers": stmt.excluded.trackers,
                    },
                )
                await session.execute(stmt)

            # Delete old files for all torrents in batches
            all_hashes = [t.hash for t in torrents]
            for i in range(0, len(all_hashes), TORRENT_BATCH_SIZE):
                batch_hashes = all_hashes[i : i + TORRENT_BATCH_SIZE]
                delete_stmt = delete(TorrentFile).where(
                    TorrentFile.client_key == client_key,
                    TorrentFile.torrent_hash.in_(batch_hashes),
                )
                await session.execute(delete_stmt)

            # Prepare file data for batch insert
            file_data = [
                {
                    "client_key": client_key,
                    "torrent_hash": t.hash,
                    "file_path": file.name,
                    "file_size": file.size,
                }
                for t in torrents
                if t.files
                for file in t.files
            ]

            # Batch insert files in chunks to avoid SQL variable limit
            for i in range(0, len(file_data), FILE_BATCH_SIZE):
                batch = file_data[i : i + FILE_BATCH_SIZE]
                file_stmt = insert(TorrentFile).values(batch)
                await session.execute(file_stmt)

    async def get_all_client_torrents_basic(
        self, client_key: str
    ) -> dict[str, tuple[str, str | None]]:
        """Get basic info (name, download_dir) for all cached torrents of a client.

        Args:
            client_key: Client key to filter by.

        Returns:
            Mapping from hash to (name, download_dir).
        """
        async with self.async_session_maker() as session:
            stmt = select(
                ClientTorrent.hash, ClientTorrent.name, ClientTorrent.download_dir
            ).where(ClientTorrent.client_key == client_key)
            result = await session.execute(stmt)
            return {
                hash_val: (name, download_dir)
                for hash_val, name, download_dir in result
            }

    async def search_torrent_by_file_match(
        self, target_file_size: int, fname_keywords: list[str]
    ) -> Sequence[Row]:
        """Search torrents by file size and name keywords across all clients.

        This searches across ALL clients (merged mode) to find cross-seed candidates.

        Args:
            target_file_size: Target file size to match.
            fname_keywords: List of keywords that should appear in file path.

        Returns:
            List of Row objects containing torrent and file information.
        """
        async with self.async_session_maker() as session:
            # Build conditions for matching files
            conditions = [TorrentFile.file_size == target_file_size]
            for keyword in fname_keywords:
                conditions.append(
                    func.lower(TorrentFile.file_path).like(f"%{keyword.lower()}%")
                )

            # Subquery to find matching (client_key, torrent_hash) pairs
            matching_files = (
                select(TorrentFile.client_key, TorrentFile.torrent_hash)
                .where(*conditions)
                .distinct()
                .subquery()
            )

            # Main query: join against matching pairs via composite key
            stmt = (
                select(
                    ClientTorrent.client_key,
                    ClientTorrent.hash,
                    ClientTorrent.name,
                    ClientTorrent.download_dir,
                    ClientTorrent.total_size,
                    ClientTorrent.trackers,
                    TorrentFile.file_path,
                    TorrentFile.file_size,
                )
                .join(
                    matching_files,
                    (ClientTorrent.client_key == matching_files.c.client_key)
                    & (ClientTorrent.hash == matching_files.c.torrent_hash),
                )
                .join(
                    TorrentFile,
                    (ClientTorrent.client_key == TorrentFile.client_key)
                    & (ClientTorrent.hash == TorrentFile.torrent_hash),
                )
                .order_by(ClientTorrent.client_key, ClientTorrent.hash)
            )

            result = await session.execute(stmt)
            return result.all()

    async def search_torrent_by_album_name(self, album_keywords: list[str]) -> bool:
        """Search torrents by album name keywords in torrent name.

        Args:
            album_keywords: List of keywords that should appear in torrent name.

        Returns:
            bool: True if at least one matching torrent is found, False otherwise.
        """
        async with self.async_session_maker() as session:
            # Build conditions for matching album name in torrent name
            conditions = []
            for keyword in album_keywords:
                conditions.append(
                    func.lower(ClientTorrent.name).like(f"%{keyword.lower()}%")
                )

            # Main query to check if any matching torrents exist
            stmt = select(func.count(ClientTorrent.hash)).where(*conditions)

            result = await session.execute(stmt)
            count = result.scalar_one_or_none() or 0
            return count > 0

    # endregion

    # region Metadata

    async def get_metadata(self, key: str) -> str | None:
        """Get metadata value by key.

        Args:
            key: Metadata key.

        Returns:
            Metadata value, or None if key doesn't exist.
        """
        async with self.async_session_maker() as session:
            stmt = select(Metadata.value).where(Metadata.key == key)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def set_metadata(self, key: str, value: str | None):
        """Set metadata value by key.

        Args:
            key: Metadata key.
            value: Metadata value.
        """
        async with self.async_session_maker.begin() as session:
            metadata = Metadata(key=key, value=value)
            await session.merge(metadata)

    async def delete_metadata(self, key: str):
        """Delete metadata by key.

        Args:
            key: Metadata key to delete.
        """
        async with self.async_session_maker.begin() as session:
            stmt = delete(Metadata).where(Metadata.key == key)
            await session.execute(stmt)

    # endregion

    async def close(self):
        """Close database connection."""
        await self.engine.dispose()


# Global database instance
_db_instance: NemorosaDatabase | None = None
_db_lock = anyio.Lock()


async def init_database(db_path: str | None = None) -> None:
    """Initialize global database instance.

    Should be called once during application startup.

    Args:
        db_path: Database file path, if None uses config directory.

    Raises:
        RuntimeError: If already initialized.
    """
    global _db_instance
    async with _db_lock:
        if _db_instance is not None:
            raise RuntimeError("Database already initialized.")

        _db_instance = NemorosaDatabase(db_path)
        await _db_instance.init_database()


def get_database() -> NemorosaDatabase:
    """Get global database instance.

    Must be called after init_database() has been invoked.

    Returns:
        NemorosaDatabase: Database instance.

    Raises:
        RuntimeError: If database has not been initialized.
    """
    if _db_instance is None:
        raise RuntimeError("Database not initialized. Call init_database() first.")
    return _db_instance


async def cleanup_database():
    """Cleanup global database instance."""
    global _db_instance
    async with _db_lock:
        if _db_instance is not None:
            await _db_instance.close()
            _db_instance = None
