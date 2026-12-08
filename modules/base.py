"""
Base classes and utilities for Mediux Scraper.

This module provides common base classes and utilities used across the scraper.
"""

import logging
import os
import re
import sys
from collections import defaultdict
from typing import TYPE_CHECKING, NoReturn, Optional

logger = logging.getLogger(__name__)

# Fallback text used when _exit_with_error is called without a real message.
_DEFAULT_EXIT_MESSAGE = "Fatal error, exiting."


def safe_library_name(library_name: str) -> str:
    """Convert a library or folder name into its filename-safe slug.

    This is the single source of truth for the slug used in kometa data
    filenames (``./out/kometa/<slug>_data.yml``). Both the readers that
    pre-load existing bulk data and the writers that persist it must call
    this function so the two always agree.

    Changing this algorithm invalidates existing ./out/kometa files: they
    would no longer resolve to the same name and previously collected data
    would silently stop being found.

    Args:
        library_name: Raw Plex library or folder name.

    Returns:
        Lowercased name with every character outside [A-Za-z0-9_-] replaced
        by an underscore.
    """
    return re.sub(r"[^\w\-]", "_", library_name.lower())


def _exit_with_error(
    message: str,
    log: logging.Logger | None = None,
    code: int = 1,
) -> NoReturn:
    """Log an error and exit.

    This function never returns: it always raises SystemExit, with the message
    attached as ``reason`` so the run's failure notification can quote it.

    Args:
        message: Error message to display. Blank or whitespace-only messages
            are replaced by a generic fallback so no empty ERROR line is
            emitted.
        log: Logger to use. Falls back to stderr if None.
        code: Exit code (default 1).
    """
    text = message.strip() if message else ""
    if not text:
        text = _DEFAULT_EXIT_MESSAGE
    if log:
        log.error(text)
    else:
        print(text, file=sys.stderr)
    error = SystemExit(code)
    error.reason = text
    raise error


if TYPE_CHECKING:
    from modules.intelligent_cache import CacheManager


class CachedService:
    """Base class for services that need cache access.

    This class provides a standardized way to access the intelligent cache
    manager across all service classes, reducing code duplication.
    """

    def __init__(self, cache_manager: Optional["CacheManager"] = None):
        """Initialize cached service.

        Args:
            cache_manager: Optional cache manager to use. If None, gets global instance.
        """
        if cache_manager is not None:
            self.cache_manager = cache_manager
        else:
            from modules.intelligent_cache import get_cache_manager

            self.cache_manager = get_cache_manager()

        self.logger = logging.getLogger(self.__class__.__module__)


class ScraperContext:
    """Centralized context class for managing scraper state.

    This class encapsulates all global state variables and provides centralized
    access and management for the scraper components, eliminating scattered
    global variables across modules.
    """

    def __init__(self):
        """Initialize scraper context with default empty state."""
        self.new_data = defaultdict(dict)  # Stores new data collected during scraping
        self.cache = {}  # TMDB cache for API responses
        self.folder_bulk_data = {}  # Bulk data loaded from YAML files
        self.updated_titles_list = []  # List of titles that were updated
        self.mediux = None  # MediuxClient for this run
        self.state = None  # SyncState for this run

    def clear_new_data(self) -> None:
        """Clear all new data."""
        self.new_data.clear()

    def clear_cache(self) -> None:
        """Clear all cache data."""
        self.cache.clear()

    def clear_folder_bulk_data(self) -> None:
        """Clear all folder bulk data."""
        self.folder_bulk_data.clear()

    def clear_all(self) -> None:
        """Clear all state data."""
        self.clear_new_data()
        self.clear_cache()
        self.clear_folder_bulk_data()
        self.updated_titles_list.clear()


class YAMLService:
    """Centralized service for YAML operations.

    This class provides a unified interface for all YAML operations across the scraper,
    replacing scattered yaml_parser.load/dump calls with consistent service methods.
    """

    def __init__(self, yaml_parser=None):
        """Initialize YAML service.

        Args:
            yaml_parser: Optional YAML parser instance. If None, imports from config.
        """
        if yaml_parser is not None:
            self.yaml_parser = yaml_parser
        else:
            from modules.config import yaml_parser

            self.yaml_parser = yaml_parser

    def load_from_string(self, yaml_string: str) -> dict | None:
        """Load YAML from string.

        Args:
            yaml_string: YAML content as string

        Returns:
            Parsed YAML as dictionary or None if parsing fails
        """
        try:
            return self.yaml_parser.load(yaml_string)
        except Exception as e:
            logger.error(f"Failed to parse YAML string: {e}")
            return None

    def dump_to_string(self, data: dict) -> str | None:
        """Dump data to YAML string.

        Args:
            data: Data to serialize

        Returns:
            YAML string or None if serialization fails
        """
        try:
            from io import StringIO

            string_stream = StringIO()
            self.yaml_parser.dump(data, string_stream)
            return string_stream.getvalue()
        except Exception as e:
            logger.error(f"Failed to dump data to YAML string: {e}")
            return None


class HttpConstants:
    """Timeouts for outbound HTTP requests (in seconds).

    Use REQUEST_TIMEOUT for ordinary API calls, and LIBRARY_SCAN_TIMEOUT for
    responses that grow with library size, such as Plex library enumeration.
    """

    # Connect timeout for a single HTTP request.
    CONNECT_TIMEOUT = 10

    # Read timeout for an ordinary API response.
    READ_TIMEOUT = 15

    # Default timeout for ordinary API calls. Usable directly as the
    # requests `timeout` argument.
    REQUEST_TIMEOUT = 15

    # Longer timeout for endpoints that return large payloads, such as a
    # full Plex library listing.
    LIBRARY_SCAN_TIMEOUT = 30

    # (connect, read) tuple form for callers that want separate budgets.
    REQUEST_TIMEOUT_TUPLE = (CONNECT_TIMEOUT, READ_TIMEOUT)
    LIBRARY_SCAN_TIMEOUT_TUPLE = (CONNECT_TIMEOUT, LIBRARY_SCAN_TIMEOUT)


class MediuxConfig:
    """Configuration constants for Mediux interactions.

    Centralizes all Mediux-specific URLs, API endpoints, and configuration values.
    """

    BASE_URL = "https://mediux.io"

    @classmethod
    def get_movie_url(cls, tmdb_id: str) -> str:
        """Get movie URL for given TMDB ID."""
        return f"{cls.BASE_URL}/movies/{tmdb_id}"

    @classmethod
    def get_show_url(cls, tmdb_id: str) -> str:
        """Get TV show URL for given TMDB ID."""
        return f"{cls.BASE_URL}/shows/{tmdb_id}"

    @classmethod
    def get_set_url_pattern(cls) -> str:
        """Get regex pattern for Mediux set URLs, old and new domain."""
        return r"https://mediux\.(?:pro|io)/sets/\d+"


class FileSystemConstants:
    """File system related constants and default paths.

    Centralizes common file system paths and directories used across the project.
    """

    # Working ("staging") directory. The Kometa YAML, ppsh-bulk.txt and the
    # cache all live under this base; output_dir is a separate destination that
    # the finished Kometa files are copied to. The base is configurable via
    # --out_dir / OUT_DIR / "out_dir", applied by configure_output_paths(); the
    # values below are the defaults and must stay "./out"-relative so an
    # existing install keeps finding the data it already has.
    OUTPUT_DIR_DEFAULT = "./out"
    KOMETA_DIR = "./out/kometa"
    CONFIG_FILE_DEFAULT = "./config.json"

    # File extensions and patterns
    DATA_FILE_SUFFIX = "_data.yml"
    BULK_FILE_PATH = "./out/ppsh-bulk.txt"

    # Names of the entries derived from the base directory.
    KOMETA_SUBDIR = "kometa"
    BULK_FILENAME = "ppsh-bulk.txt"

    # Cache filenames
    INTELLIGENT_CACHE_FILENAME = "intelligent_cache.pkl"
    SYNC_STATE_FILENAME = "sync_state.json"


class MediaProcessingConfig:
    """Configuration class for media processing parameters.

    This class encapsulates all configuration parameters needed for processing
    individual media items, reducing the number of parameters passed to functions.
    """

    def __init__(
        self,
        api_key: str,
        sonarr_api_key: str | None = None,
        sonarr_endpoint: str | None = None,
        process_all: bool = False,
        preferred_users: list | None = None,
        keep_current_set: bool = False,
        excluded_users: list | None = None,
        remove_paths: list | None = None,
    ):
        """Initialize media processing configuration.

        Args:
            api_key: TMDB API key
            sonarr_api_key: Sonarr API key (optional)
            sonarr_endpoint: Sonarr endpoint URL (optional)
            process_all: Whether to process all items regardless of existing YAML
            preferred_users: List of preferred user names
            keep_current_set: Stay on a title's set instead of following popularity
            excluded_users: List of excluded user names
            remove_paths: List of YAML paths to remove during filtering
        """
        self.api_key = api_key
        self.sonarr_api_key = sonarr_api_key
        self.sonarr_endpoint = sonarr_endpoint
        self.process_all = process_all
        self.preferred_users = preferred_users or []
        self.keep_current_set = keep_current_set
        self.excluded_users = excluded_users or []
        self.remove_paths = remove_paths or []
        self.logger = logging.getLogger(self.__class__.__module__)


def configure_output_paths(out_dir: str | None) -> None:
    """Point the working directory constants at a user-supplied base.

    The Kometa YAML, ppsh-bulk.txt and the cache are all written beneath one
    base directory, which was hardcoded to "./out". This applies a configured
    base instead, deriving the rest from it, and is called once from main()
    before any run begins.

    Passing None or an empty value leaves the defaults untouched, so an
    install that never sets out_dir keeps writing exactly where it always has.

    Args:
        out_dir: Base working directory, or None to keep the default.
    """
    if not out_dir:
        return

    base = os.path.normpath(os.path.expanduser(out_dir))
    FileSystemConstants.OUTPUT_DIR_DEFAULT = base
    FileSystemConstants.KOMETA_DIR = os.path.join(
        base, FileSystemConstants.KOMETA_SUBDIR
    )
    FileSystemConstants.BULK_FILE_PATH = os.path.join(
        base, FileSystemConstants.BULK_FILENAME
    )
    logger.debug(
        f"Working directory set to {base} "
        f"(kometa: {FileSystemConstants.KOMETA_DIR}, "
        f"bulk: {FileSystemConstants.BULK_FILE_PATH})"
    )
