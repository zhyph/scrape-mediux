"""
External service integrations for Mediux Scraper.

This module handles integrations with external services like Sonarr,
Discord notifications, and Plex API for media discovery.
"""

import hashlib
import logging
import math
import time
from collections import defaultdict
from typing import Any

import requests

from modules.base import HttpConstants
from modules.http_client import build_retry_adapter, get_global_session
from modules.intelligent_cache import get_cache_manager

logger = logging.getLogger(__name__)

_DISCORD_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 300  # 5 minutes

# Upper bound on how long the main thread may block waiting out a Discord
# rate limit. Notifications are not worth stalling an entire scrape for, so a
# longer requested wait causes the notification to be skipped instead.
_DISCORD_MAX_RATE_LIMIT_WAIT_SECONDS = 30


class DiscordNotifier:
    """Handles Discord webhook notifications."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    def send_notification(
        self, webhook_url: str | None, message: str
    ) -> tuple[bool, int | None]:
        """
        Send a notification to Discord webhook.

        Args:
            webhook_url: Discord webhook URL
            message: Message to send

        Returns:
            bool: True if sent successfully, False if rate limited
        """
        if not webhook_url:
            self.logger.debug(
                "Discord webhook URL not configured. Skipping notification."
            )
            return (True, None)

        if not message:
            self.logger.debug(
                "No message content to send to Discord. Skipping notification."
            )
            return (True, None)

        self.logger.debug(f"Sending notification to Discord: {message[:100]}...")
        payload = {"content": message}
        try:
            session = get_global_session()
            response = session.post(
                webhook_url,
                json=payload,
                timeout=HttpConstants.REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            self.logger.debug("Discord notification sent successfully.")
            return (True, None)
        except requests.exceptions.HTTPError as e:
            # "is not None": a Response is falsy for any 4xx/5xx status.
            status = e.response.status_code if e.response is not None else None
            if status == 429:
                # Rate limit exceeded
                retry_after = e.response.headers.get(
                    "Retry-After", str(_DISCORD_RATE_LIMIT_DEFAULT_WAIT_SECONDS)
                )
                # Discord sends Retry-After in (possibly fractional) seconds.
                try:
                    wait_time = max(0, math.ceil(float(retry_after)))
                except (TypeError, ValueError):
                    wait_time = _DISCORD_RATE_LIMIT_DEFAULT_WAIT_SECONDS
                self.logger.warning(
                    f"Discord rate limit hit! Waiting {wait_time} seconds until retry."
                )
                return (False, wait_time)
            else:
                # The exception text contains the webhook URL, which is a secret.
                self.logger.error(f"HTTP error {status} sending Discord notification")
                return (True, None)  # Return True to avoid stopping the whole process
        except requests.exceptions.RequestException as e:
            self.logger.error(
                f"Failed to send Discord notification: {type(e).__name__}"
            )
            return (True, None)  # Return True to avoid stopping the whole process

    @staticmethod
    def send_rate_limited_message(
        webhook_url: str | None,
        total_titles: int,
        wait_time: int = _DISCORD_MAX_RATE_LIMIT_WAIT_SECONDS,
    ) -> None:
        """
        Send a final message when the report was too long and got rate limited.

        Waits for the specified time before sending, but never longer than
        _DISCORD_MAX_RATE_LIMIT_WAIT_SECONDS. If the rate limit asks for a
        longer wait the notification is skipped, because blocking the run on a
        notification costs far more than the notification is worth.

        Args:
            webhook_url: Discord webhook URL
            total_titles: Total number of titles that were being reported
            wait_time: Time to wait in seconds before sending
        """
        if not webhook_url:
            return

        try:
            wait_seconds = max(0, int(wait_time))
        except (TypeError, ValueError):
            wait_seconds = _DISCORD_MAX_RATE_LIMIT_WAIT_SECONDS

        if wait_seconds > _DISCORD_MAX_RATE_LIMIT_WAIT_SECONDS:
            logger.warning(
                f"Discord rate limit requires a {wait_seconds}s wait, which exceeds the "
                f"{_DISCORD_MAX_RATE_LIMIT_WAIT_SECONDS}s cap. Skipping the final "
                f"report notification for {total_titles} titles instead of blocking the run."
            )
            return

        if wait_seconds:
            logger.info(
                f"Waiting {wait_seconds} seconds for Discord rate limit to expire..."
            )
            time.sleep(wait_seconds)

        message = (
            f"🔥 Final report length was too much for Discord!\n"
            f"📊 Processed {total_titles} titles total.\n"
            f"📋 Check the logs for the complete report."
        )
        discord_notifier = DiscordNotifier()
        # Try to send the final message, but if rate limited again, just log it
        success, _ = discord_notifier.send_notification(webhook_url, message)
        if not success:
            logger.warning(
                "Final rate limit message was also rate limited - the report summary couldn't be sent."
            )


class SonarrClient:
    """Client for interacting with Sonarr API."""

    def __init__(self, api_key: str, endpoint: str):
        self.api_key = api_key
        self.endpoint = endpoint.rstrip("/")
        self.headers = {
            "X-Api-Key": api_key,
            "accept": "application/json",
        }
        self.logger = logging.getLogger(__name__)

    def check_series_status(
        self, media_name: str, tmdb_id: str | None = None
    ) -> tuple[str | None, bool | None]:
        """
        Check series status in Sonarr.

        Args:
            media_name: Name of the series to check
            tmdb_id: Optional TMDB ID for precise matching

        Returns:
            Tuple of (tvdb_id, ended_status) or (None, None) if not found or
            if the lookup could not be completed
        """
        self.logger.info(f"Checking series status for {media_name}...")

        # Try intelligent cache first. A cached negative result is stored as
        # (None, None), which is falsy, so presence must be tested explicitly.
        cache_manager = get_cache_manager()
        cached_result = cache_manager.get_sonarr_status(media_name, tmdb_id)

        if cached_result is not None:
            self.logger.debug(f"Using cached Sonarr status for {media_name}.")
            return cached_result

        url = f"{self.endpoint}/api/v3/series/lookup"
        session = get_global_session()
        try:
            response = session.get(
                url,
                headers=self.headers,
                params={"term": media_name},
                timeout=HttpConstants.REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
        except requests.exceptions.RequestException as e:
            # A Sonarr outage must never be recorded as "this series does not
            # exist", so return the unknown result without touching the cache.
            self.logger.error(
                f"Sonarr lookup failed for '{media_name}': {e}. "
                f"Treating series status as unknown."
            )
            return None, None
        except ValueError as e:
            self.logger.error(
                f"Sonarr returned an invalid JSON response for '{media_name}': {e}. "
                f"Treating series status as unknown."
            )
            return None, None

        if data and isinstance(data, list):
            if tmdb_id:
                self.logger.debug(f"Searching for series with TMDB ID: {tmdb_id}")
                for series in data:
                    series_tmdb_id = series.get("tmdbId")
                    if series_tmdb_id and str(series_tmdb_id) == str(tmdb_id):
                        self.logger.info(
                            f"Found matching series for '{media_name}' by TMDB ID: {tmdb_id}"
                        )
                        tvdb_id = series.get("tvdbId")
                        ended = series.get("ended")
                        self.logger.info(
                            f"Series status for {media_name}: TVDB ID={tvdb_id}, Ended={ended}."
                        )

                        # Cache the result
                        result = (str(tvdb_id) if tvdb_id else None, ended)
                        cache_manager.set_sonarr_status(
                            media_name, tmdb_id, result[0], result[1]
                        )
                        return result
                self.logger.warning(
                    f"No series with TMDB ID {tmdb_id} found for '{media_name}'. Falling back to first result."
                )

            series_info = data[0]
            tvdb_id = series_info.get("tvdbId")
            ended = series_info.get("ended")
            self.logger.info(
                f"Series status for {media_name} (from first result): TVDB ID={tvdb_id}, Ended={ended}."
            )

            # Cache the result
            result = (str(tvdb_id) if tvdb_id else None, ended)
            cache_manager.set_sonarr_status(media_name, tmdb_id, result[0], result[1])
            return result

        self.logger.warning(f"No series information found for {media_name}.")
        # Cache the negative result to avoid repeated API calls
        cache_manager.set_sonarr_status(media_name, tmdb_id, None, None)
        return None, None


# SHA-1 of the "This Poster Art has been removed" image MediUX serves in place of
# taken-down artwork. Plex names uploads by content hash.
# ponytail: one known image; add hashes here if MediUX ships another variant.
REMOVED_POSTER_SHA1 = "0218f757115c3c1fb9b60a7127870debacb9f215"


class PlexClient:
    """Client for interacting with Plex API."""

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token
        self.logger = logging.getLogger(__name__)
        self._plex_server = None
        self._plex_session: requests.Session | None = None

    def _build_plex_session(self) -> requests.Session:
        """
        Build a dedicated requests session for plexapi.

        plexapi mutates the session it is handed (it sets its own X-Plex-*
        headers on it), so it must not share the global session used for TMDB,
        Sonarr and Discord. SSL verification is copied from the global session
        so the disable_ssl_verification setting is still honored, and the same
        retry/backoff adapter is mounted: without it a single transient 503
        part-way through library.all() aborts the whole run.
        """
        session = requests.Session()
        session.verify = get_global_session().verify
        session.mount("http://", build_retry_adapter())
        session.mount("https://", build_retry_adapter())
        return session

    def _get_plex_server(self):
        """Get or create the PlexServer instance (lazy loading)."""
        if self._plex_server is None:
            try:
                from plexapi.server import PlexServer
            except ImportError:
                self.logger.error(
                    "plexapi is not installed. Please add 'plexapi' to requirements.txt."
                )
                raise
            self._plex_session = self._build_plex_session()
            self._plex_server = PlexServer(
                self.url,
                self.token,
                session=self._plex_session,
                timeout=HttpConstants.LIBRARY_SCAN_TIMEOUT,
            )
        return self._plex_server

    def _parse_guids(self, item_guids: list, media_name: str) -> dict[str, str]:
        """
        Parse a Plex item's GUIDs into a {agent: id} mapping.

        A GUID that does not follow the '<agent>://<id>' shape is logged and
        skipped instead of raising, so one malformed GUID cannot make the whole
        item disappear silently.

        Args:
            item_guids: The item's guid objects as returned by plexapi
            media_name: Item title, used for logging

        Returns:
            Mapping of normalized agent name to external id
        """
        guids: dict[str, str] = {}

        for guid in item_guids:
            guid_id = getattr(guid, "id", None)
            if not isinstance(guid_id, str) or "://" not in guid_id:
                self.logger.warning(
                    f"Unparseable GUID for '{media_name}': {guid_id!r}. Skipping it."
                )
                continue

            agent, _, external_id = guid_id.partition("://")
            agent = agent.replace("themoviedb", "tmdb").replace("thetvdb", "tvdb")
            external_id = external_id.split("?")[0]

            if not external_id:
                self.logger.warning(
                    f"GUID for '{media_name}' has no id part: {guid_id!r}. Skipping it."
                )
                continue

            guids[agent] = external_id

        return guids

    def reset_removed_posters(self, libraries: list[str]) -> dict[str, set[str]]:
        """
        Replace MediUX "removed" notice posters with a Plex-supplied poster.

        Checks every movie, show and season in the libraries.

        Returns:
            Mapping of library name to the external ids of affected titles, so
            their Kometa entries can be dropped and scraped again.
        """
        plex = self._get_plex_server()
        affected: dict[str, set[str]] = defaultdict(set)

        for lib_name in libraries:
            try:
                library = plex.library.section(lib_name)
                items = library.all()
            except Exception as e:
                self.logger.error(f"Could not check library '{lib_name}': {e}")
                continue

            for item in items:
                try:
                    targets = [item]
                    if library.type == "show":
                        targets += item.seasons()
                    for target in targets:
                        if self._reset_if_removed(target, item.title):
                            guids = self._parse_guids(item.guids, item.title)
                            # One id only: TMDB and TVDB numbers overlap, so a
                            # show's TMDB id can be another show's YAML key.
                            key = guids.get("tmdb")
                            if library.type == "show":
                                key = guids.get("tvdb") or key
                            if key:
                                affected[lib_name].add(key)
                except Exception as e:
                    self.logger.warning(
                        f"Could not check posters of '{item.title}': {e}"
                    )

        return dict(affected)

    def _thumb_sha1(self, thumb: str) -> str:
        assert self._plex_session is not None  # set by _get_plex_server
        response = self._plex_session.get(
            f"{self.url}{thumb}",
            headers={"X-Plex-Token": self.token},
            timeout=HttpConstants.LIBRARY_SCAN_TIMEOUT,
        )
        response.raise_for_status()
        return hashlib.sha1(response.content, usedforsecurity=False).hexdigest()

    def _reset_if_removed(self, target: Any, title: str) -> bool:
        """Swap out the selected poster if it is the notice. True if it was."""
        # Hashing the thumbnail is far cheaper than listing posters, which is
        # then only needed to confirm a match.
        if not target.thumb or self._thumb_sha1(target.thumb) != REMOVED_POSTER_SHA1:
            return False
        posters = target.posters()
        if not any(
            p.selected
            and p.ratingKey.startswith("upload://")
            and p.ratingKey.rsplit("/", 1)[-1] == REMOVED_POSTER_SHA1
            for p in posters
        ):
            return False

        label = title if target.title == title else f"{title} - {target.title}"
        # Skip other uploads: they came from the same tools that put this one there.
        replacement = next(
            (p for p in posters if not p.ratingKey.startswith("upload://")), None
        )
        if replacement is None:
            self.logger.warning(
                f"'{label}' shows a removed-poster notice and Plex has no other "
                "poster to switch to."
            )
        else:
            replacement.select()
            target.unlockPoster()
            self.logger.info(f"Replaced removed-poster notice on '{label}'.")
        return True

    def get_media_ids_from_plex(
        self, libraries: list[str]
    ) -> tuple[list[tuple[str, str, str, str]], dict[str, list[tuple[str, str]]]]:
        """
        Fetch media IDs from Plex libraries.

        Args:
            libraries: List of library names to scan

        Returns:
            Tuple of (media_ids_list, folder_map) where media_ids_list holds
            (external_id, media_name, source, media_type) tuples de-duplicated
            by (external_id, source), and folder_map maps each external id to
            the list of (library_name, media_type) pairs it was found in. An
            item present in two libraries appears once in media_ids_list and
            twice in its folder_map entry.
        """
        self.logger.info("Fetching media IDs from Plex API...")

        plex = self._get_plex_server()
        media_ids: list[tuple[str, str, str, str]] = []
        folder_map: dict[str, list[tuple[str, str]]] = defaultdict(list)
        seen_media_ids: set[tuple[str, str]] = set()

        for lib_name in libraries:
            self.logger.info(f"Scanning Plex library: {lib_name}")
            try:
                library = plex.library.section(lib_name)
            except Exception as e:
                self.logger.error(f"Invalid Plex library section: {lib_name} ({e})")
                continue

            try:
                items = library.all()
            except Exception as e:
                self.logger.error(f"Error scanning library '{lib_name}': {e}")
                continue

            for item in items:
                try:
                    media_name = item.title
                    media_type = "tv" if library.type == "show" else library.type
                    id_to_use, source = None, None

                    self.logger.debug(f"Processing item: {media_name} ({media_type})")
                    self.logger.debug(
                        f"GUIDs for '{media_name}': {[g.id for g in item.guids]}"
                    )
                    self.logger.debug(f"Item GUID: {getattr(item, 'guid', 'N/A')}")

                    # Primary: Check item.guids
                    if item.guids:
                        guids = self._parse_guids(item.guids, media_name)
                        if "tmdb" in guids:
                            id_to_use, source = guids["tmdb"], "tmdb_id"
                        elif "imdb" in guids:
                            id_to_use, source = guids["imdb"], "imdb_id"
                        elif "tvdb" in guids:
                            id_to_use, source = guids["tvdb"], "tvdb_id"

                    # Fallback: Check item.guid for Hama agent format
                    if not id_to_use and hasattr(item, "guid") and "hama" in item.guid:
                        try:
                            if "tvdb-" in item.guid:
                                id_to_use = item.guid.split("tvdb-")[1].split("?")[0]
                                source = "tvdb_id"
                        except IndexError:
                            self.logger.debug(
                                f"Could not parse TVDB ID from Hama GUID: {item.guid}"
                            )

                    if id_to_use and source:
                        dedupe_key = (id_to_use, source)
                        if dedupe_key in seen_media_ids:
                            self.logger.debug(
                                f"Duplicate {source} {id_to_use} for '{media_name}' "
                                f"in library '{lib_name}'. Keeping the first entry."
                            )
                        else:
                            seen_media_ids.add(dedupe_key)
                            media_ids.append(
                                (id_to_use, media_name, source, media_type)
                            )

                        # An item that legitimately lives in several libraries
                        # keeps one folder_map entry per library.
                        folder_entry = (lib_name, media_type)
                        if folder_entry not in folder_map[id_to_use]:
                            folder_map[id_to_use].append(folder_entry)
                    else:
                        self.logger.warning(
                            f"No usable ID found for '{media_name}'. "
                            f"Run in debug mode to see all GUIDs."
                        )
                        self.logger.debug(
                            f"Supported IDs: TVDB, TMDB, IMDB. Found: {[g.id for g in item.guids]}. "
                            f"Consider changing the agent or opening an issue on GitHub."
                        )
                except Exception as e:
                    self.logger.error(
                        f"Error processing item in library '{lib_name}': {e}"
                    )
                    continue

        self.logger.info(f"Found {len(media_ids)} media IDs from Plex.")
        result = (media_ids, folder_map)

        return result

    def list_available_libraries(self) -> list[str]:
        """
        List all available Plex libraries.

        Returns:
            List of library names
        """
        plex = self._get_plex_server()
        available = [section.title for section in plex.library.sections()]

        self.logger.info("Available Plex libraries:")
        for lib in available:
            self.logger.info(f"  - {lib}")

        return available
