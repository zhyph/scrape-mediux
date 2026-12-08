"""
Orchestrator module for Mediux Scraper.

This module coordinates the main execution flow of the Mediux scraper,
including setup, media processing, and cleanup.

The run is split into five phases, in this order:

1. Setup and configuration (:func:`_setup_phase`)
2. Media discovery (:func:`_discover_media_phase`)
3. Browser initialization (inline in :func:`run`)
4. Media processing (:func:`_process_media_phase`)
5. Cleanup and summary (:func:`_cleanup_phase`)
"""

import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import Any

from selenium.common.exceptions import TimeoutException, WebDriverException
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm
from urllib3.exceptions import ReadTimeoutError

from modules.base import (
    FileSystemConstants,
    MediuxConfig,
    ScraperContext,
    _exit_with_error,
    safe_library_name,
)
from modules.intelligent_cache import (
    CacheManager,
    create_cache_manager_from_config,
    set_global_cache_manager,
)

logger = logging.getLogger(__name__)

# How many extra attempts a single media item gets after the WebDriver has been
# recovered. Bounded so a permanently failing item cannot loop forever.
MAX_ITEM_RETRIES = 1

# How many driver recoveries are tolerated without a single item succeeding in
# between. Past this point the browser is treated as unusable and the rest of
# the batch is skipped instead of being burned through one crash at a time.
MAX_CONSECUTIVE_DRIVER_RECOVERIES = 3

# Maximum number of updated titles listed in a single Discord message.
MAX_TITLES_PER_DISCORD_MESSAGE = 15


def _is_interactive() -> bool:
    """Return True when both stdout and stderr are attached to a terminal.

    Evaluated on every call rather than once at import time, so a stream that
    is redirected after this module is imported (a test harness, a wrapper that
    captures output, a service manager) is still honoured by the progress bar.
    """
    for stream in (sys.stdout, sys.stderr):
        isatty = getattr(stream, "isatty", None)
        if not callable(isatty):
            return False
        try:
            if not isatty():
                return False
        except ValueError:
            # Stream already closed.
            return False
    return True


@dataclass
class MediaProcessingResult:
    """Outcome of the media processing phase.

    Attributes:
        processed: Items that completed without a WebDriver failure.
        failed: Items that were given up on. Individual failures do not make
            the run a failure: the remaining items are still processed and
            written, so they are reported as a count instead.
        aborted: True when the remaining items were skipped deliberately.
        abort_reason: Human-readable reason, set when the phase was aborted.
    """

    processed: int = 0
    failed: int = 0
    aborted: bool = False
    abort_reason: str | None = None

    @property
    def succeeded(self) -> bool:
        """True unless the phase gave up and left items unprocessed.

        A run that skipped a handful of items but walked the whole list is a
        complete run, not a failed one - flagging it as failed would label a
        1999-of-2000 run an error.
        """
        return not self.aborted


class _DisabledCacheManager(CacheManager):
    """Cache manager that never stores or returns anything.

    ``--disable_cache`` is documented as "fresh start every run". A plain
    CacheManager with ``disable_cache=True`` only skips loading and saving the
    cache file, so a lookup made early in a run was still served from memory
    later in that same run. This subclass makes the flag mean what it says:
    every read is a miss and every write is a no-op.
    """

    def get_tmdb_id(
        self, media_id: str, external_source: str
    ) -> tuple[str, str] | None:
        """Always report a cache miss."""
        return None

    def set_tmdb_id(
        self, media_id: str, external_source: str, tmdb_id: str, media_type: str
    ) -> None:
        """Discard the value instead of caching it."""

    def set_tmdb_id_not_found(self, media_id: str, external_source: str) -> None:
        """Discard the negative lookup instead of caching it."""

    def get_sonarr_status(
        self, media_name: str, tmdb_id: str | None
    ) -> tuple[str, bool] | None:
        """Always report a cache miss."""
        return None

    def set_sonarr_status(
        self,
        media_name: str,
        tmdb_id: str | None,
        tvdb_id: str | None,
        ended: bool | None,
    ) -> None:
        """Discard the value instead of caching it."""

    def get_tvdb_id_for_tmdb(self, tmdb_id: str) -> tuple[str | None] | None:
        """Always report a cache miss."""
        return None

    def set_tvdb_id_for_tmdb(self, tmdb_id: str, tvdb_id: str | None) -> None:
        """Discard the value instead of caching it."""

    def load_cache(self) -> None:
        """Never load a cache file."""

    def get_cache_stats(self) -> dict[str, Any]:
        """Report no statistics, since nothing is cached."""
        return {}


def _build_cache_manager(
    *,
    disable_cache: bool,
    clear_cache: bool,
    cache_dir: str,
    max_cache_size: int,
    default_cache_ttl: int,
    max_cache_memory_mb: float,
    memory_check_interval: int,
    namespace_configs: dict | None,
) -> CacheManager:
    """Build the cache manager used for this run.

    Returns:
        A :class:`_DisabledCacheManager` when caching is disabled, otherwise a
        normally configured CacheManager.
    """
    if disable_cache:
        return _DisabledCacheManager(
            default_max_size=max_cache_size,
            default_ttl=default_cache_ttl,
            max_memory_mb=max_cache_memory_mb,
            memory_check_interval=memory_check_interval,
            namespace_configs=namespace_configs,
            disable_cache=True,
            clear_cache=clear_cache,
            cache_dir=cache_dir,
        )

    return create_cache_manager_from_config(
        disable_cache=False,
        clear_cache=clear_cache,
        cache_dir=cache_dir,
        max_cache_size=max_cache_size,
        default_cache_ttl=default_cache_ttl,
        max_cache_memory_mb=max_cache_memory_mb,
        memory_check_interval=memory_check_interval,
        namespace_configs=namespace_configs,
    )


def parse_mediux_url(mediux_url: str) -> tuple[str, str, str, str]:
    """
    Parse a Mediux URL and extract media information.

    Args:
        mediux_url: Mediux URL in format https://mediux.pro/shows|movies/id

    Returns:
        Tuple of (media_id, media_name, source, media_type) or raises ValueError

    Raises:
        ValueError: If URL format is invalid
    """
    from urllib.parse import urlparse

    parsed_url = urlparse(mediux_url)
    path_parts = parsed_url.path.strip("/").split("/")

    # Mediux URL structure: /shows|movies/id
    if len(path_parts) != 2:
        raise ValueError(
            f"Invalid Mediux URL format: {mediux_url}. Expected: https://mediux.pro/movies/12345 or https://mediux.pro/shows/67890"
        )

    media_type_from_url = path_parts[0]
    media_id = path_parts[1]

    # Map to standardized media type
    if "tv" in media_type_from_url.lower() or "show" in media_type_from_url.lower():
        media_type = "tv"
    else:
        media_type = "movie"

    # Use placeholder title - will be resolved during processing
    media_name = f"Mediux {media_type.title()} ID {media_id}"

    return (media_id, media_name, "tmdb_id", media_type)


def _setup_phase(context, cache_manager, plex_libraries):
    """Phase 1: Create output dirs, init cache, load Plex library bulk data.

    Returns:
        The active intelligent cache manager. When caching is disabled this is
        the disabled cache manager itself, so reads and writes are no-ops
        rather than merely unsaved.
    """
    separator = "=" * 60
    logger.info(f"\n{separator}\n🔧 SETUP & CONFIGURATION\n{separator}")

    # Ensure the directories this run writes to exist. cache_dir is included so
    # a user-supplied --cache_dir outside ./out is created before the cache is
    # written into it. The YAML output paths stay on the shared
    # FileSystemConstants values because file_manager reads and writes them
    # from there; moving only one side would split reads from writes.
    for dir_path in (
        FileSystemConstants.OUTPUT_DIR_DEFAULT,
        FileSystemConstants.KOMETA_DIR,
        cache_manager.cache_dir,
    ):
        if dir_path and not os.path.exists(dir_path):
            os.makedirs(dir_path, exist_ok=True)
            logger.debug(f"Created directory: {dir_path}")

    # Handle optional cache clearing
    if cache_manager.clear_cache_on_startup:
        logger.info("🧹 Clearing existing cache files...")
        cache_file = cache_manager.get_cache_file_path(
            FileSystemConstants.INTELLIGENT_CACHE_FILENAME
        )
        if os.path.exists(cache_file):
            os.remove(cache_file)
            logger.info(f"✅ Removed cache file: {cache_file}")

    # Load (or bypass) the intelligent cache
    if cache_manager.disable_cache:
        logger.info(
            "🚫 Caching disabled - nothing is loaded, reused, or saved for this run"
        )
        intelligent_cache_manager = cache_manager
    else:
        logger.info("👤 Loading intelligent cache...")
        from modules.intelligent_cache import get_cache_manager

        intelligent_cache_manager = get_cache_manager()
        intelligent_cache_manager.load_cache()

    # Pre-load existing YAML data for each configured Plex library
    if plex_libraries:
        logger.log(25, f"Loading {len(plex_libraries)} Plex libraries...")
        from modules.file_manager import BulkDataManager

        for lib_name in plex_libraries:
            safe_lib = safe_library_name(lib_name)
            context.folder_bulk_data[lib_name] = BulkDataManager().load_bulk_data(
                bulk_data_file=(
                    f"{FileSystemConstants.KOMETA_DIR}/{safe_lib}"
                    f"{FileSystemConstants.DATA_FILE_SUFFIX}"
                )
            )

    return intelligent_cache_manager


def _discover_media_phase(mediux_url, plex_url, plex_token, plex_libraries):
    """Phase 2: Discover media items via Plex or a direct Mediux URL.

    Returns:
        Tuple of (media_ids_to_process, folder_map_for_media).
    """
    separator = "=" * 60
    logger.info(f"\n{separator}\n🔍 MEDIA DISCOVERY\n{separator}")

    if mediux_url:
        logger.info("🎯 Direct Mediux URL provided - bypassing Plex library discovery")
        logger.info(f"📌 Target URL: {mediux_url}")
        try:
            media_id, title, source, media_type = parse_mediux_url(mediux_url)
        except ValueError as e:
            _exit_with_error(str(e), logger)
        media_ids_to_process = [(media_id, title, source, media_type)]
        folder_map_for_media = {media_id: [("Direct URL", media_type)]}
        logger.info(f"📋 Created media item: ID={media_id}, Type={media_type}")
        logger.info(f"📋 Will navigate directly to: {mediux_url}")
        return media_ids_to_process, folder_map_for_media

    logger.info("👤 Scanning for media IDs...")
    from modules.media_discovery import get_media_ids

    try:
        media_ids_to_process, folder_map_for_media = get_media_ids(
            plex_url=plex_url,
            plex_token=plex_token,
            plex_libraries=plex_libraries,
        )
    except ValueError as e:
        _exit_with_error(f"Configuration error: {e}", logger)
    except Exception as e:  # noqa: BLE001 - any discovery failure is fatal for this run
        # Media discovery raised: this is a failure to talk to Plex, not an
        # empty library, and the message below must not be confused with the
        # "Plex returned zero items" case handled after this block.
        _exit_with_error(
            f"Media discovery failed while querying Plex ({type(e).__name__}: {e}). "
            "Check that 'plex_url' and 'plex_token' are correct and that the "
            "Plex server is reachable.",
            logger,
            code=1,
        )

    if not media_ids_to_process:
        # Discovery succeeded but matched nothing. Either the configured
        # libraries are empty, or no library was configured at all.
        _exit_with_error(
            "Plex returned zero media items for the configured libraries "
            f"({', '.join(plex_libraries) if plex_libraries else 'none configured'}). "
            "Ensure 'plex_url', 'plex_token', and 'plex_libraries' are correct "
            "and that the libraries contain media.",
            logger,
        )

    logger.info(f"✅ Found {len(media_ids_to_process)} media items to process")
    return media_ids_to_process, folder_map_for_media


def _recover_driver(
    webdriver_manager,
    login_manager,
    headless,
    profile_path,
    chromedriver_path,
    username,
    password,
    nickname,
) -> bool:
    """Rebuild the WebDriver and log back into Mediux.

    Returns:
        True when the browser is usable again, False when the recovery itself
        failed. A failed recovery is reported here instead of escaping as a raw
        exception that would abort the whole run from inside an error handler.
    """
    try:
        webdriver_manager.safe_quit_driver()
        webdriver_manager.init_driver(
            headless=headless,
            profile_path=profile_path,
            chromedriver_path=chromedriver_path,
        )
        login_manager.login(
            username=username,
            password=password,
            nickname=nickname,
        )
    except Exception as e:  # noqa: BLE001 - recovery must not raise into the batch loop
        logger.error(f"❌ WebDriver recovery failed: {e}")
        return False
    return True


def _process_media_phase(
    media_ids_to_process,
    folder_map_for_media,
    config,
    context,
    webdriver_manager,
    login_manager,
    headless,
    profile_path,
    chromedriver_path,
    username,
    password,
    nickname,
) -> MediaProcessingResult:
    """Phase 4: Iterate over media items, recovering from WebDriver failures.

    A WebDriver-level failure (read timeout, dead session, crashed tab) rebuilds
    the driver, logs back in, and then retries the item that failed, so the item
    is not silently dropped. Both the per-item retries and the number of
    consecutive recoveries are bounded, and a recovery that itself fails ends
    the phase deliberately instead of escaping as a raw exception.

    Returns:
        A :class:`MediaProcessingResult` describing what happened.
    """
    separator = "=" * 60
    logger.info(f"\n{separator}\n⚙️  MEDIA PROCESSING\n{separator}")
    logger.info(f"👤 Processing {len(media_ids_to_process)} media items...")

    from modules.media_processing import process_single_media_item

    result = MediaProcessingResult()
    consecutive_recoveries = 0

    with logging_redirect_tqdm():
        for (
            media_id_from_folder,
            media_name,
            external_source_type,
            media_type_from_plex,
        ) in tqdm(
            media_ids_to_process,
            desc="Processing media",
            disable=not _is_interactive(),
        ):
            retries = 0
            while True:
                try:
                    process_single_media_item(
                        media_id_from_folder=media_id_from_folder,
                        media_name=media_name,
                        external_source_type=external_source_type,
                        folder_map_for_media=folder_map_for_media,
                        config=config,
                        media_type_from_plex=media_type_from_plex,
                        context=context,
                    )
                except (ReadTimeoutError, TimeoutException, WebDriverException) as e:
                    logger.error(
                        f"A WebDriver error occurred while processing "
                        f"'{media_name}': {e}"
                    )

                    if consecutive_recoveries >= MAX_CONSECUTIVE_DRIVER_RECOVERIES:
                        result.failed += 1
                        result.aborted = True
                        result.abort_reason = (
                            "the WebDriver kept failing after "
                            f"{MAX_CONSECUTIVE_DRIVER_RECOVERIES} consecutive "
                            "recoveries, so the remaining media items were skipped"
                        )
                        logger.error(
                            f"❌ Aborting media processing: {result.abort_reason}."
                        )
                        return result

                    consecutive_recoveries += 1
                    logger.info(
                        "🔄 Re-initializing WebDriver and logging in again "
                        f"(recovery {consecutive_recoveries}/"
                        f"{MAX_CONSECUTIVE_DRIVER_RECOVERIES})."
                    )
                    if not _recover_driver(
                        webdriver_manager=webdriver_manager,
                        login_manager=login_manager,
                        headless=headless,
                        profile_path=profile_path,
                        chromedriver_path=chromedriver_path,
                        username=username,
                        password=password,
                        nickname=nickname,
                    ):
                        result.failed += 1
                        result.aborted = True
                        result.abort_reason = (
                            "the WebDriver could not be recovered, so the "
                            "remaining media items were skipped"
                        )
                        logger.error(
                            f"❌ Aborting media processing: {result.abort_reason}."
                        )
                        return result

                    if retries >= MAX_ITEM_RETRIES:
                        result.failed += 1
                        logger.error(
                            f"⏭️  Giving up on '{media_name}' after "
                            f"{retries + 1} WebDriver failures; continuing with "
                            "the remaining items."
                        )
                        break

                    retries += 1
                    logger.info(
                        f"🔁 Retrying '{media_name}' now that the WebDriver has "
                        "been recovered."
                    )
                else:
                    result.processed += 1
                    consecutive_recoveries = 0
                    break

    return result


def _reset_removed_posters_phase(plex_url, plex_token, plex_libraries) -> None:
    """Swap MediUX removed-poster notices out of Plex before YAML is loaded."""
    from modules.external_services import PlexClient
    from modules.file_manager import FileWriter

    logger.info("🖼️  Checking Plex for removed-poster notices...")
    try:
        affected = PlexClient(plex_url, plex_token).reset_removed_posters(
            plex_libraries
        )
        for lib_name, keys in affected.items():
            FileWriter().prune_entries(lib_name, keys)
    except Exception as e:  # noqa: BLE001 - an optional repair must not stop the run
        logger.error(f"❌ Removed-poster check failed: {e}")


def _cleanup_phase(
    context,
    cache_manager,
    intelligent_cache_manager,
    output_dir_global,
    discord_webhook_url_global,
    media_ids_to_process,
    webdriver_manager,
    duration,
    success: bool = True,
    failure_reason: str | None = None,
):
    """Phase 5: Save cache, write output files, log summary, send notifications.

    This runs on both the success and the failure path, because data already
    scraped must not be thrown away when a later step fails. What it must not
    do on the failure path is claim the run succeeded, so the closing banner
    and the Discord message both reflect ``success``.

    Args:
        success: Whether the run completed without a fatal problem.
        failure_reason: Short description of what went wrong, used in the
            closing banner and in the Discord message when ``success`` is False.
    """
    separator = "=" * 60
    logger.info(f"\n{separator}\n🧹 CLEANUP & SUMMARY\n{separator}")

    # Persist intelligent cache
    if not cache_manager.disable_cache and intelligent_cache_manager is not None:
        logger.info("🧠 Saving intelligent cache...")
        try:
            filepath = cache_manager.get_cache_file_path(
                FileSystemConstants.INTELLIGENT_CACHE_FILENAME
            )
            if hasattr(intelligent_cache_manager, "cache"):
                intelligent_cache_manager.cache.save_to_file(filepath)
            else:
                logger.debug(
                    "Cache manager has no store - skipping intelligent cache save"
                )
            logger.info("✅ Intelligent cache saved successfully.")
        except Exception as e:  # noqa: BLE001 - a cache write must not mask the run's outcome
            logger.error(f"❌ Failed to save intelligent cache: {e}")

    # Write YAML output files
    logger.info("👤 Saving data to files...")
    from modules.file_manager import FileWriter

    FileWriter().write_data_to_files(
        new_data=context.new_data,
        output_dir_global=output_dir_global,
    )

    logger.info("👤 Shutting down...")
    webdriver_manager.safe_quit_driver()

    # Final results summary
    logger.info(f"\n{separator}\n📊 FINAL RESULTS\n{separator}")

    if context.updated_titles_list:
        logger.info(f"✅ {len(context.updated_titles_list)} titles were updated:")
        for media_name, log_id_str, tmdb_id, media_type in context.updated_titles_list:
            url = (
                MediuxConfig.get_movie_url(tmdb_id)
                if media_type == "movie"
                else MediuxConfig.get_show_url(tmdb_id)
            )
            logger.info(f"   • {media_name} ({log_id_str}) - {url}")
    else:
        logger.info("📋 No titles were updated - all content was up to date")

    # Titles that were both fixed and updated. Cross-referencing is done on the
    # structured identity (TMDB id + media type), not on the rendered
    # "Name (id)" string, so neither a change to the display format nor two
    # titles sharing a display name can mis-bucket an entry.
    updated_identities = {
        (tmdb_id, media_type)
        for _, _, tmdb_id, media_type in context.updated_titles_list
    }
    truly_fixed_and_updated = [
        f"{fixed_name} ({fixed_id_str})"
        for fixed_name, fixed_id_str, fixed_tmdb_id, fixed_media_type in (
            context.fixed_titles_list
        )
        if (fixed_tmdb_id, fixed_media_type) in updated_identities
    ]

    if truly_fixed_and_updated:
        logger.info(
            f"🔧 {len(truly_fixed_and_updated)} titles had YAML structure fixed:"
        )
        for title in truly_fixed_and_updated:
            logger.info(f"   • {title}")

    # Shows whose scraped top-level key could not be verified. Without a TVDB
    # ID there is nothing trustworthy to compare the key against, so a poster
    # set belonging to another title would have been accepted silently.
    unverified = getattr(context, "unverified_key_titles_list", None) or []
    if unverified:
        logger.warning(
            f"⚠️  {len(unverified)} TV show(s) were scraped without top-level key "
            "verification because no TVDB ID was available. Configure Sonarr to "
            "re-enable the check:"
        )
        for media_name, tmdb_id in unverified:
            logger.warning(f"   • {media_name} (TMDB: {tmdb_id})")

    # Performance summary
    logger.info(f"⏱️  Total processing time: {duration:.1f} seconds")
    if media_ids_to_process:
        avg_time = duration / len(media_ids_to_process)
        logger.info(f"📈 Average time per item: {avg_time:.1f} seconds")

    # Cache performance summary
    if intelligent_cache_manager and hasattr(
        intelligent_cache_manager, "get_cache_stats"
    ):
        try:
            cache_stats = intelligent_cache_manager.get_cache_stats()
            if cache_stats:
                logger.debug("📊 Cache Performance:")
                for namespace, stats in cache_stats.items():
                    hits = stats.get("hits", 0)
                    misses = stats.get("misses", 0)
                    if hits > 0 or misses > 0:
                        total = hits + misses
                        hit_rate = (hits / total * 100) if total > 0 else 0
                        logger.debug(
                            f"      • {namespace}: {hit_rate:.1f}% hit rate "
                            f"({hits} hits, {misses} misses)"
                        )
                logger.debug(
                    f"   • Cache file: "
                    f"{cache_manager.get_cache_file_path(FileSystemConstants.INTELLIGENT_CACHE_FILENAME)}"
                )
        except Exception as e:  # noqa: BLE001 - stats are diagnostic only
            logger.debug(f"Could not retrieve cache stats: {e}")

    # Discord notifications
    from modules.external_services import DiscordNotifier

    discord_notifier = DiscordNotifier()

    if context.updated_titles_list and discord_webhook_url_global:
        logger.info("👤 Sending Discord notifications...")
        max_titles_per_message = MAX_TITLES_PER_DISCORD_MESSAGE
        num_titles = len(context.updated_titles_list)
        rate_limited = False
        wait_time = None

        if success:
            header = "Newly processed/updated titles:"
        else:
            header = (
                "⚠️ The Mediux scraper run did not complete successfully "
                f"({failure_reason or 'unknown error'}). "
                "Partial results collected before the failure:"
            )

        for i in range(0, num_titles, max_titles_per_message):
            chunk = context.updated_titles_list[i : i + max_titles_per_message]
            display_strings = []
            for media_name, log_id_str, tmdb_id, media_type in chunk:
                url = (
                    MediuxConfig.get_movie_url(tmdb_id)
                    if media_type == "movie"
                    else MediuxConfig.get_show_url(tmdb_id)
                )
                display_strings.append(f"{media_name} ({log_id_str}) - <{url}>")

            message_content = header + "\n- " + "\n- ".join(display_strings)
            if (
                num_titles > max_titles_per_message
                and i + max_titles_per_message < num_titles
            ):
                message_content += (
                    f"\n...and {num_titles - (i + max_titles_per_message)} more titles."
                )

            success_sending, wait_time_value = discord_notifier.send_notification(
                webhook_url=discord_webhook_url_global, message=message_content
            )
            if not success_sending:
                rate_limited = True
                wait_time = wait_time_value
                break

        if rate_limited and wait_time:
            DiscordNotifier.send_rate_limited_message(
                discord_webhook_url_global, num_titles, wait_time
            )
        elif rate_limited:
            DiscordNotifier.send_rate_limited_message(
                discord_webhook_url_global, num_titles
            )

    if truly_fixed_and_updated and discord_webhook_url_global:
        message_content = (
            "The following TV shows had their YAML structure automatically fixed "
            "and may require manual review:\n- " + "\n- ".join(truly_fixed_and_updated)
        )
        # One message - rate limiting unlikely
        discord_notifier.send_notification(
            webhook_url=discord_webhook_url_global, message=message_content
        )

    if success:
        logger.info("🎉 Mediux scraper completed successfully!")
    else:
        detail = f": {failure_reason}." if failure_reason else "."
        logger.error(f"⚠️  Mediux scraper did not complete successfully{detail}")
        logger.info("Everything collected before the failure has been written to disk.")


def run(
    *,
    api_key,
    username,
    password,
    profile_path,
    nickname,
    sonarr_api_key,
    sonarr_endpoint,
    config_path=None,
    output_dir_global=None,
    discord_webhook_url_global=None,
    headless=True,
    process_all=False,
    chromedriver_path=None,
    retry_on_yaml_failure=False,
    preferred_users=None,
    excluded_users=None,
    disable_season_fix=False,
    remove_paths=None,
    plex_url=None,
    plex_token=None,
    plex_libraries=None,
    mediux_url=None,
    disable_cache=False,
    clear_cache=False,
    cache_dir=FileSystemConstants.OUTPUT_DIR_DEFAULT,
    max_cache_size=1000,
    default_cache_ttl=3600,
    max_cache_memory_mb=50.0,
    memory_check_interval=100,
    namespace_configs=None,
    reset_removed_posters=False,
):
    """Main execution function.

    Raises:
        SystemExit: When media discovery cannot produce anything to process.
            In scheduled (cron) mode the scheduler catches this so a single
            failed run does not terminate the daemon.
    """
    context = ScraperContext()

    # Drop services memoized by a previous run in this process (cron mode keeps
    # the interpreter alive), so none of them can hold a cache manager that is
    # about to be replaced by set_global_cache_manager below.
    from modules.media_processing import ServiceFactory

    ServiceFactory.reset()

    cache_manager = _build_cache_manager(
        disable_cache=disable_cache,
        clear_cache=clear_cache,
        cache_dir=cache_dir,
        max_cache_size=max_cache_size,
        default_cache_ttl=default_cache_ttl,
        max_cache_memory_mb=max_cache_memory_mb,
        memory_check_interval=memory_check_interval,
        namespace_configs=namespace_configs,
    )
    set_global_cache_manager(cache_manager)

    start_time = time.time()
    logger.info("🚀 MEDIUX SCRAPER STARTED")
    logger.info("📂 Processing media libraries")
    if preferred_users:
        logger.debug(f"Preferred users: {', '.join(preferred_users)}")
    if excluded_users:
        logger.debug(f"Excluded users: {', '.join(excluded_users)}")

    # Must run before setup, which loads the YAML this may prune.
    plex_ready = plex_url and plex_token and plex_libraries
    if reset_removed_posters and plex_ready and not mediux_url:
        _reset_removed_posters_phase(plex_url, plex_token, plex_libraries)

    # Phase 1: setup and configuration
    intelligent_cache_manager = _setup_phase(context, cache_manager, plex_libraries)

    # Phase 2: media discovery
    media_ids_to_process, folder_map_for_media = _discover_media_phase(
        mediux_url, plex_url, plex_token, plex_libraries
    )

    if remove_paths:
        logger.info(f"👤 YAML filtering enabled for {len(remove_paths)} path(s)")

    context.clear_new_data()

    from modules.base import MediaProcessingConfig

    config = MediaProcessingConfig(
        api_key=api_key,
        sonarr_api_key=sonarr_api_key,
        sonarr_endpoint=sonarr_endpoint,
        process_all=process_all,
        retry_on_yaml_failure=retry_on_yaml_failure,
        preferred_users=preferred_users,
        excluded_users=excluded_users,
        disable_season_fix=disable_season_fix,
        remove_paths=remove_paths,
        mediux_url=mediux_url,
    )

    # Phase 3: browser initialization
    separator = "=" * 60
    logger.info(f"\n{separator}\n🌐 BROWSER INITIALIZATION\n{separator}")
    logger.info("👤 Starting Chrome WebDriver...")
    from modules.scraper import MediuxLoginManager, WebDriverManager

    webdriver_manager = WebDriverManager(config_path)

    run_succeeded = False
    failure_reason: str | None = None

    try:
        webdriver_manager.init_driver(
            headless=headless,
            profile_path=profile_path,
            chromedriver_path=chromedriver_path,
        )
        login_manager = MediuxLoginManager(webdriver_manager)
        login_manager.login(username=username, password=password, nickname=nickname)
        logger.info("✅ Successfully logged into Mediux")

        # Phase 4: media processing
        processing_result = _process_media_phase(
            media_ids_to_process=media_ids_to_process,
            folder_map_for_media=folder_map_for_media,
            config=config,
            context=context,
            webdriver_manager=webdriver_manager,
            login_manager=login_manager,
            headless=headless,
            profile_path=profile_path,
            chromedriver_path=chromedriver_path,
            username=username,
            password=password,
            nickname=nickname,
        )
        run_succeeded = processing_result.succeeded
        if not run_succeeded:
            failure_reason = processing_result.abort_reason or (
                "media processing stopped before the list was finished"
            )
        elif processing_result.failed:
            # The run itself is complete; say how many items were dropped so
            # the count is not silently lost in the middle of the log.
            logger.warning(
                f"⚠️  {processing_result.failed} of "
                f"{processing_result.processed + processing_result.failed} media "
                "item(s) were skipped after repeated WebDriver failures. "
                "Everything else was processed and written normally."
            )
    except Exception as e:
        failure_reason = f"{type(e).__name__}: {e}"
        raise
    finally:
        # Phase 5: cleanup and summary. Always runs, so nothing already
        # scraped is lost, but it is told whether the run actually succeeded.
        _cleanup_phase(
            context=context,
            cache_manager=cache_manager,
            intelligent_cache_manager=intelligent_cache_manager,
            output_dir_global=output_dir_global,
            discord_webhook_url_global=discord_webhook_url_global,
            media_ids_to_process=media_ids_to_process,
            webdriver_manager=webdriver_manager,
            duration=time.time() - start_time,
            success=run_succeeded,
            failure_reason=failure_reason,
        )

    if not run_succeeded:
        # The log and the Discord summary already say the run did not complete.
        # Exit non-zero so `echo $?`, a systemd unit or a CI step agrees with
        # them. In cron mode schedule_run() catches SystemExit, so the daemon
        # survives and the next occurrence still fires.
        raise SystemExit(1)
