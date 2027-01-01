"""Gazelle API package for nemorosa."""

from .api_common import (
    AuthMethod,
    ConnectionFailedException,
    GazelleBase,
    InvalidCredentialsException,
    RateLimitedException,
    RequestException,
    TorrentSearchResult,
    TrackerSpec,
)
from .gazelle_games import GazelleGamesNet
from .gazelle_html import GazelleParser
from .gazelle_json import GazelleJSONAPI
from .registry import (
    TRACKER_REGISTRY,
    GazelleAPI,
    UnsupportedTrackerError,
    cleanup_api,
    find_api_by_site_host,
    find_api_by_tracker,
    get_api_instance,
    get_target_apis,
    init_api,
)

__all__ = [
    "AuthMethod",
    "ConnectionFailedException",
    "GazelleAPI",
    "GazelleBase",
    "GazelleGamesNet",
    "GazelleJSONAPI",
    "GazelleParser",
    "InvalidCredentialsException",
    "RateLimitedException",
    "RequestException",
    "TRACKER_REGISTRY",
    "TorrentSearchResult",
    "TrackerSpec",
    "UnsupportedTrackerError",
    "cleanup_api",
    "find_api_by_site_host",
    "find_api_by_tracker",
    "get_api_instance",
    "get_target_apis",
    "init_api",
]
