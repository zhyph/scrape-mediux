"""
Main application entry point for Mediux Scraper.

This module provides a simple entry point that imports and orchestrates
the various modules of the Mediux scraper application.
"""

import logging
import os
import sys
import time
import uuid

from modules.base import FileSystemConstants, configure_output_paths
from modules.config import ConfigManager
from modules.orchestrator import run
from modules.scheduler import schedule_run

logger = logging.getLogger(__name__)

# Conventional shell exit code for a process terminated by SIGINT (128 + 2).
# Supervisors, Docker restart policies and CI all read a zero exit code as a
# clean success, so an interrupted run must not report one.
KEYBOARD_INTERRUPT_EXIT_CODE = 130

# Name of the file used to persist this install's Plex client identifier.
PLEX_CLIENT_ID_FILENAME = ".plex_client_id"

# Device name reported to Plex.
PLEX_DEVICE_NAME = "Scrape-Mediux"


def _resolve_plex_client_identifier(state_dir: str) -> str:
    """Return a client identifier that is stable for this install.

    Plex treats the client identifier as the identity of a device. Deriving it
    from the literal product name would give every user of every install the
    same identity, so instead it is generated once and persisted in
    ``state_dir``. When the file cannot be read or written, the value falls
    back to a deterministic per-machine identifier so it still stays stable
    across runs on the same host.

    Args:
        state_dir: Directory in which the identifier is persisted. This is the
            cache directory, which is already expected to survive between runs.

    Returns:
        A hex identifier string.
    """
    id_file = os.path.join(state_dir, PLEX_CLIENT_ID_FILENAME)

    try:
        with open(id_file, encoding="utf-8") as handle:
            existing = handle.read().strip()
        if existing:
            return existing
    except OSError:
        # No identifier stored yet (or it is unreadable): generate one below.
        pass

    # uuid.getnode() is the host's MAC address where one is available, which is
    # also what plexapi itself uses for its default identifier.
    identifier = uuid.uuid5(
        uuid.NAMESPACE_DNS, f"{PLEX_DEVICE_NAME}-{uuid.getnode()}"
    ).hex

    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(id_file, "w", encoding="utf-8") as handle:
            handle.write(identifier)
    except OSError as e:
        logger.debug(
            f"Could not persist the Plex client identifier to {id_file}: {e}. "
            "Falling back to the machine-derived value for this run."
        )

    return identifier


def _configure_plex_headers(state_dir: str) -> None:
    """Set the ``X-Plex-*`` headers plexapi reads from the environment.

    plexapi reads these variables when it is first imported. It is imported
    lazily inside modules.external_services, so setting them here (rather than
    as an import-time side effect of this module) is still early enough, and
    it keeps importing ``main`` free of side effects.

    Args:
        state_dir: Directory used to persist the client identifier.
    """
    os.environ["PLEXAPI_HEADER_IDENTIFIER"] = _resolve_plex_client_identifier(state_dir)
    os.environ["PLEXAPI_HEADER_DEVICE_NAME"] = PLEX_DEVICE_NAME
    os.environ["PLEXAPI_HEADER_PROVIDES"] = ""


def _apply_timezone(tz: str) -> None:
    """Apply a timezone to this process.

    Setting ``TZ`` alone has no effect once the C library has cached the
    timezone, which happens before this point, so ``time.tzset()`` must be
    called for ``datetime.now()`` (and therefore the cron scheduler) to observe
    the new value.

    Args:
        tz: Timezone name, for example ``"Europe/Warsaw"``.
    """
    os.environ["TZ"] = tz
    tzset = getattr(time, "tzset", None)
    if tzset is None:
        # tzset() does not exist on Windows.
        logger.warning(
            f"TZ was set to {tz}, but time.tzset() is unavailable on this "
            "platform, so the process timezone is unchanged."
        )
        return
    tzset()
    logger.debug(
        f"Process timezone set to {tz} (local time is now {time.strftime('%Z %z')})"
    )


def main():
    """Main entry point."""

    # Setup logging
    config_manager = ConfigManager()
    config_manager.setup_logging()

    # Parse configuration
    app_settings = config_manager.parse_arguments_and_load_config()

    # Point the working-directory constants at the configured base before
    # anything reads them. A run that never sets out_dir keeps the historical
    # ./out layout untouched.
    configure_output_paths(app_settings.get("out_dir"))

    # Handle copy-only mode (needs no Mediux/Plex credentials, so it runs
    # before validate_config). It reads KOMETA_DIR, so the working-directory
    # constants must already point at the configured out_dir.
    if app_settings.get("copy_only"):
        if not app_settings["output_dir"]:
            logger.error("No output_dir specified for --copy_only mode.")
            sys.exit(1)
        from modules.file_manager import FileWriter

        file_writer = FileWriter()
        file_writer.copy_to_output_dir(app_settings["output_dir"])
        logger.info("Copy-only mode complete. Exiting.")
        sys.exit(0)

    # Validate configuration (raises ValueError with a clear message on failure)
    try:
        config_manager.validate_config(app_settings)
    except ValueError as e:
        logger.error(str(e))
        sys.exit(1)

    # Configure global HTTP session
    from modules.http_client import configure_global_session

    configure_global_session(
        disable_ssl_verification=app_settings.get("disable_ssl_verification", False)
    )

    cache_dir = app_settings.get("cache_dir") or FileSystemConstants.OUTPUT_DIR_DEFAULT

    # Set timezone if provided. This must happen before the scheduler computes
    # any cron times.
    if app_settings.get("tz"):
        _apply_timezone(app_settings["tz"])

    _configure_plex_headers(cache_dir)

    try:
        run_args = {
            "api_key": app_settings["api_key"],
            "username": app_settings["username"],
            "password": app_settings["password"],
            "profile_path": app_settings["profile_path"],
            "nickname": app_settings["nickname"],
            "sonarr_api_key": app_settings["sonarr_api_key"],
            "sonarr_endpoint": app_settings["sonarr_endpoint"],
            "config_path": app_settings["config_path"],
            "output_dir_global": app_settings["output_dir"],
            "discord_webhook_url_global": app_settings.get("discord_webhook_url"),
            "headless": app_settings["headless"],
            "process_all": app_settings["process_all"],
            "chromedriver_path": app_settings["chromedriver_path"],
            "reset_removed_posters": app_settings["reset_removed_posters"],
            "retry_on_yaml_failure": app_settings["retry_on_yaml_failure"],
            "preferred_users": app_settings["preferred_users"],
            "excluded_users": app_settings["excluded_users"],
            "disable_season_fix": app_settings["disable_season_fix"],
            "remove_paths": app_settings["remove_paths"],
            "plex_url": app_settings.get("plex_url"),
            "plex_token": app_settings.get("plex_token"),
            "plex_libraries": app_settings.get("plex_libraries"),
            "mediux_url": app_settings.get("mediux_url"),
            "disable_cache": app_settings.get("disable_cache", False),
            "clear_cache": app_settings.get("clear_cache", False),
            "cache_dir": cache_dir,
            "max_cache_size": app_settings.get("max_cache_size"),
            "default_cache_ttl": app_settings.get("default_cache_ttl"),
            "max_cache_memory_mb": app_settings.get("max_cache_memory_mb"),
            "memory_check_interval": app_settings.get("memory_check_interval"),
            "namespace_configs": app_settings.get("namespace_configs"),
        }

        if app_settings["cron_expression"]:
            schedule_run(
                cron_expression=app_settings["cron_expression"],
                args_dict=run_args,
            )
        else:
            # A one-shot run had no signal handling at all, so SIGTERM killed
            # the process outright: run()'s finally never executed, nothing
            # was written to out/kometa, and chromedriver was left orphaned
            # holding the profile's SingletonLock, which then broke the next
            # launch. Observed live on 2026-08-25. Reuse the scheduler's
            # handlers so a signal unwinds through the normal cleanup path.
            from modules.scheduler import (
                _install_shutdown_handlers,
                _restore_shutdown_handlers,
                _ShutdownRequested,
                _ShutdownState,
            )

            shutdown_state = _ShutdownState()
            previous_handlers = _install_shutdown_handlers(shutdown_state)
            try:
                run(**run_args)
            except _ShutdownRequested:
                logger.info(
                    "Shutdown signal received; the run was stopped after cleanup."
                )
                sys.exit(KEYBOARD_INTERRUPT_EXIT_CODE)
            finally:
                _restore_shutdown_handlers(previous_handlers)

    except KeyboardInterrupt:
        # Includes Ctrl-C during a scheduled run: the scheduler re-raises
        # KeyboardInterrupt after shutting down cleanly so the exit code still
        # reflects an interrupted process rather than a successful one.
        logger.info("Script interrupted by user (KeyboardInterrupt).")
        sys.exit(KEYBOARD_INTERRUPT_EXIT_CODE)
    except Exception:
        logger.exception("Unhandled error in __main__")
        sys.exit(1)


if __name__ == "__main__":
    main()
