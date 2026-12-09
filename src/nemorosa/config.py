"""Nemorosa configuration processing module."""

import sys
from enum import StrEnum
from pathlib import Path
from secrets import token_urlsafe

import msgspec
from humanfriendly import parse_timespan
from platformdirs import user_config_dir

from . import logger

APPNAME = "nemorosa"


class ClientType(StrEnum):
    """Torrent client type enumeration."""

    DELUGE = "deluge"
    TRANSMISSION = "transmission"
    QBITTORRENT = "qbittorrent"
    RTORRENT = "rtorrent"


class LinkType(StrEnum):
    """Link type enumeration."""

    SYMLINK = "symlink"
    HARDLINK = "hardlink"
    REFLINK = "reflink"
    REFLINK_OR_COPY = "reflink_or_copy"


class LogLevel(StrEnum):
    """Log level enumeration."""

    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


def validate_string_list(value: list[str] | None, field_name: str) -> None:
    """Validate string list field.

    Args:
        value: String list to validate or None
        field_name: Field name for error messages

    Raises:
        ValueError: Raised when validation fails
    """
    if value is not None:
        if len(value) == 0:
            raise ValueError(f"{field_name} cannot be an empty list")
        for item in value:
            if not item.strip():
                raise ValueError(f"{field_name} cannot contain empty strings")


class LinkingConfig(msgspec.Struct):
    """File linking configuration."""

    enable_linking: bool = False
    link_dirs: list[str] = msgspec.field(default_factory=list)
    link_type: LinkType = LinkType.HARDLINK

    def __post_init__(self):
        # Validate link_dirs when linking is enabled
        if self.enable_linking:
            if not self.link_dirs:
                raise ValueError("link_dirs must be specified when linking is enabled")

            for item in self.link_dirs:
                if not item.strip():
                    raise ValueError("link_dirs cannot contain empty strings")


class GlobalConfig(msgspec.Struct):
    """Global configuration."""

    loglevel: LogLevel = LogLevel.INFO
    no_download: bool = False
    exclude_mp3: bool = True
    check_trackers: list[str] | None = msgspec.field(
        default_factory=lambda: ["flacsfor.me", "home.opsfet.ch", "52dic.vip"]
    )
    check_music_only: bool = True
    auto_start_torrents: bool = True
    notification_urls: list[str] = msgspec.field(default_factory=list)

    def __post_init__(self):
        # Validate check_trackers
        validate_string_list(self.check_trackers, "check_trackers")

        for item in self.notification_urls:
            if not item.strip():
                raise ValueError("notification_urls cannot contain empty strings")


class DownloaderConfig(msgspec.Struct):
    """Downloader configuration."""

    type: ClientType
    url: str
    username: str = ""
    password: str = ""
    api_key: str = ""
    torrents_dir: str = ""
    label: str | None = "nemorosa"
    tags: list[str] | None = None
    use_unified_labels: bool = True
    duplicate_categories: bool = False
    sanitize_paths: bool | None = None

    def __post_init__(self):
        if not self.url or not self.url.strip():
            raise ValueError("Downloader URL is required")

        # Validate URL format based on client type
        if self.type == ClientType.DELUGE:
            if not self.url.startswith("deluge://"):
                raise ValueError("URL must start with deluge:// for deluge client")
        elif self.type == ClientType.RTORRENT:
            if not self.url.startswith(("http://", "https://", "scgi://")):
                raise ValueError(
                    "URL must start with http://, https://, or scgi:// "
                    "for rtorrent client"
                )
        elif not self.url.startswith(("http://", "https://")):
            raise ValueError(
                f"URL must start with http:// or https:// for {self.type} client"
            )

        # Validate tags content
        validate_string_list(self.tags, "tags")

        if self.label is not None and not self.label.strip():
            self.label = None

    @property
    def client_key(self) -> str:
        """Unique client identifier for database cache isolation."""
        return f"{self.type.value}+{self.url}"

    @property
    def effective_sanitize_paths(self) -> bool:
        """Whether to sanitize link-path elements to match the client's on-disk names.

        libtorrent-based clients (qBittorrent, Deluge) drop invisible/bidi
        characters (e.g. U+200E LEFT-TO-RIGHT MARK) and replace control characters
        with "_" in filenames, so a link built from the raw torrent name won't match
        where the client looks. Used when the client's own file paths are not
        available. Defaults per client engine; ``sanitize_paths`` overrides when set.
        """
        if self.sanitize_paths is not None:
            return self.sanitize_paths
        return self.type in (ClientType.QBITTORRENT, ClientType.DELUGE)


class ServerConfig(msgspec.Struct):
    """Server configuration."""

    host: str | None = None
    port: int = 8256
    api_key: str | None = None
    search_cadence: str | None = "1 day"  # Will be parsed to seconds
    cleanup_cadence: str = "1 day"  # Will be parsed to seconds

    def __post_init__(self):
        # Validate port range
        if not isinstance(self.port, int) or not (1 <= self.port <= 65535):
            raise ValueError(
                f"Server port must be an integer between 1 and 65535, got: {self.port}"
            )

        # Validate search_cadence
        if self.search_cadence is not None:
            try:
                search_seconds = int(parse_timespan(self.search_cadence))
                if search_seconds <= 0:
                    raise ValueError(
                        f"search_cadence must be greater than 0, "
                        f"got: {search_seconds} seconds"
                    )
                self.search_cadence = str(search_seconds)
            except Exception as e:
                raise ValueError(
                    f"Invalid search_cadence '{self.search_cadence}': {e}"
                ) from e

        # Validate cleanup_cadence
        try:
            cleanup_seconds = int(parse_timespan(self.cleanup_cadence))
            if cleanup_seconds <= 0:
                raise ValueError(
                    f"cleanup_cadence must be greater than 0, "
                    f"got: {cleanup_seconds} seconds"
                )
            self.cleanup_cadence = str(cleanup_seconds)
        except Exception as e:
            raise ValueError(
                f"Invalid cleanup_cadence '{self.cleanup_cadence}': {e}"
            ) from e


class TargetSiteConfig(msgspec.Struct):
    """Target site configuration."""

    server: str = ""
    api_key: str | None = None
    cookie: str | None = None
    link_dir_override: str | None = None

    def __post_init__(self):
        if not self.server:
            raise ValueError("Target site server URL is required")

        # Validate server URL format
        if not self.server.startswith(("http://", "https://")):
            raise ValueError(f"Invalid server URL format: {self.server}")

        # At least one of api_key or cookie is required
        if not self.api_key and not self.cookie:
            raise ValueError(
                f"Target site '{self.server}' must have either api_key or cookie"
            )

        self.server = self.server.rstrip("/")

        if self.link_dir_override is not None and not self.link_dir_override.strip():
            raise ValueError("link_dir_override cannot be an empty string")


class NemorosaConfig(msgspec.Struct):
    """Nemorosa main configuration class."""

    global_config: GlobalConfig = msgspec.field(
        name="global", default_factory=GlobalConfig
    )
    downloaders: list[DownloaderConfig] = msgspec.field(
        name="downloader", default_factory=list
    )
    server: ServerConfig = msgspec.field(default_factory=ServerConfig)
    target_sites: list[TargetSiteConfig] = msgspec.field(
        name="target_site", default_factory=list
    )
    linking: LinkingConfig = msgspec.field(default_factory=LinkingConfig)

    def __post_init__(self):
        # Validate downloaders
        if not isinstance(self.downloaders, list) or len(self.downloaders) == 0:
            raise ValueError("downloader must be a non-empty list")

        # Validate target_sites
        if not isinstance(self.target_sites, list):
            raise ValueError("target_site must be a list")

        # Validate each target_site configuration
        for i, site in enumerate(self.target_sites):
            if not isinstance(site, TargetSiteConfig):
                raise ValueError(
                    f"Error in target_site[{i}]: must be TargetSiteConfig instance"
                )

        # Validate rtorrent client requires enable_linking
        for dl in self.downloaders:
            if dl.type == ClientType.RTORRENT and not self.linking.enable_linking:
                raise ValueError("rtorrent client requires enable linking")


def get_user_config_path() -> Path:
    """Get configuration file path in user config directory.

    Returns:
        Path: Configuration file path.
    """
    config_dir = user_config_dir(APPNAME)
    return Path(config_dir) / "config.yml"


def find_config_path(config_path: str | None = None) -> Path:
    """Find configuration file path.

    Args:
        config_path: Config file path, if None uses user config directory.

    Returns:
        Absolute path of the configuration file.
    """
    # Determine the path to check
    path_to_check = Path(config_path) if config_path else get_user_config_path()

    # Check if the path exists and return absolute path
    if path_to_check.exists():
        return path_to_check
    else:
        logger.warning(
            "Configuration file not found. Creating default configuration..."
        )

        # Create default configuration file
        created_path = create_default_config(path_to_check)
        logger.success("Default configuration created at: %s", created_path)
        logger.info(
            "Please edit the configuration file with your settings "
            "and run nemorosa again."
        )
        logger.info(
            "You can specify a custom config path with: "
            "nemorosa --config /path/to/config.yml"
        )

        # Exit program
        sys.exit(0)


def setup_config(config_path: Path) -> NemorosaConfig:
    """Set up and load configuration.

    Args:
        config_path: Configuration file path.

    Returns:
        NemorosaConfig instance.

    Raises:
        ValueError: Raised when configuration loading or validation fails.
    """
    try:
        # Parse configuration file directly to NemorosaConfig using msgspec
        config = msgspec.yaml.decode(config_path.read_bytes(), type=NemorosaConfig)

        logger.info("Configuration loaded successfully from: %s", config_path)

        return config

    except msgspec.ValidationError as e:
        raise ValueError(
            f"Configuration validation error in '{config_path}': {e}"
        ) from e
    except Exception as e:
        raise ValueError(f"Error reading config file '{config_path}': {e}") from e


def create_default_config(target_path: Path) -> Path:
    """Create default configuration file.

    Args:
        target_path: Target path for the configuration file.

    Returns:
        Created configuration file path.
    """
    # Create parent directory if it doesn't exist
    target_path.parent.mkdir(parents=True, exist_ok=True)

    # Default configuration content
    default_config = f"""# Nemorosa Configuration File

global:
  # Global settings
  loglevel: info # Log level: debug, info, warning, error, critical
  no_download: false # Whether to only check without downloading
  exclude_mp3: true # Whether to exclude MP3 format files
  check_trackers: # List of trackers to check, set to null to check all
    - "flacsfor.me"
    - "home.opsfet.ch"
    - "52dic.vip"
  check_music_only: true # Whether to check music files only
  # Whether to automatically start torrents after successful injection
  auto_start_torrents: true
  # Apprise notification URLs
  # See: https://appriseit.com/services
  notification_urls: []

linking:
  # File linking configuration
  enable_linking: false # Whether to enable file linking
  link_dirs: [] # List of directories to create links in
  link_type: "hardlink" # Type of link: symlink, hardlink, reflink, reflink_or_copy

server:
  # Web server settings
  host: null # Server host address, null means listen on all interfaces
  port: 8256 # Server port
  api_key: "{token_urlsafe(32)}" # API key for accessing web interface
  # Scheduled job settings (optional, set to null to disable)
  # e.g., "1 day", "6 hours", "30 minutes"
  search_cadence: "1 day" # How often to run search job
  cleanup_cadence: "1 day" # How often to run cleanup job

downloader:
  # Downloader settings (list of torrent clients)
  # Supported client types: deluge, transmission, qbittorrent, rtorrent

  # URL format examples:
  # transmission: http://host:port/transmission/rpc
  # deluge: deluge://host:port
  # qbittorrent: http://host:port
  # rtorrent: http://host:port/plugins/rpc/rpc.php

  # Client type: deluge, transmission, qbittorrent, rtorrent
  - type: "qbittorrent"
    url: "" # Client connection URL
    username: "" # Client username
    password: "" # Client password
    # qBittorrent 5.2.0+ supports API key authentication as an alternative
    # to username/password. When api_key is set, it takes priority over
    # username/password. Generate via qBittorrent Preferences > Web UI.
    api_key: ""
    # The directory where your torrent client stores its .torrent files.
    # For qBittorrent 4.5.0+, torrents_dir is not needed.
    # For Windows: Use forward slashes (/) in path
    # Example: C:/Users/username/AppData/Local/qBittorrent/BT_backup
    torrents_dir: ""
    label: "nemorosa" # Download label
    # Optional tags list, only for qBittorrent and Transmission.
    # For qBittorrent, tags work with label
    # For Transmission, default to use tags, if tags is null, use [label] as fallback
    tags: null
    # Use unified label and tags from config file. Default to true.
    # When enabled, injected torrents will always use the label/tags specified above.
    # When disabled, falls back to duplicate_categories behavior.
    # Note: This setting only affects qBittorrent and Deluge.
    # Transmission and rTorrent always use unified labels regardless of this setting.
    use_unified_labels: true
    # qBittorrent/Deluge specific (only takes effect when use_unified_labels is false).
    # Whether to inject using the same labels/categories as the original torrent.
    # - Without linking: category will be set to "{{original_category}}.nemorosa"
    # - With linking enabled: category stays as label,
    #   but "{{original_category}}.nemorosa" is added as tag
    # Example: original category "Music" -> injected to "Music.nemorosa"
    duplicate_categories: false
    # Whether to sanitize link-path names to match how the client writes files.
    # libtorrent-based clients (qBittorrent, Deluge) drop invisible characters
    # (e.g. U+200E) and replace control characters with "_" in filenames, so a link
    # built from the raw torrent name won't match and the injected torrent stalls
    # at 0%. qBittorrent normally reports its exact file paths and only falls back
    # to this. Leave unset to default per client (qBittorrent/Deluge = true,
    # Transmission/rTorrent = false); set explicitly to override. Only affects
    # linking mode.
    # sanitize_paths: true

target_site:
  # Target site settings
  - server: "https://redacted.sh"
    api_key: "your_api_key_here"
  - server: "https://orpheus.network"
    api_key: "your_api_key_here"
  - server: "https://dicmusic.com"
    cookie: "your_cookie_here" # For sites that don't support API, use cookie instead
    # Optional: override link directory name (default: tracker URL hostname)
    # link_dir_override: "custom_name"
"""

    target_path.write_text(default_config, encoding="utf-8")

    return target_path


# Global configuration object
cfg: NemorosaConfig


def init_config(config_path: str | None = None) -> None:
    """Initialize global configuration object.

    Args:
        config_path: Configuration file path, if None auto-detect.

    Raises:
        ValueError: Raised when configuration loading or validation fails.
    """
    global cfg

    actual_config_path = find_config_path(config_path)
    cfg = setup_config(actual_config_path)
