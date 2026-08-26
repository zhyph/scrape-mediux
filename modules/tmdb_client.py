"""
TMDB API client for Mediux Scraper.

This module handles all interactions with The Movie Database (TMDB) API,
including ID resolution, title similarity calculations, and external ID lookups.
"""

import logging
import math
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple
from urllib.parse import quote

import requests

from modules.base import HttpConstants
from modules.http_client import get_global_session
from modules.intelligent_cache import get_cache_manager

logger = logging.getLogger(__name__)

# Bounded handling for TMDB 429 responses. The generic urllib3 retry policy
# already backs off, but TMDB sends an explicit Retry-After that is worth
# honoring for a short, capped window before giving up on the request.
_TMDB_MAX_RATE_LIMIT_RETRIES = 2
_TMDB_MAX_RETRY_AFTER_SECONDS = 10


class DirectTMDBLookup(NamedTuple):
    """Outcome of probing the TMDB /tv and /movie endpoints for one id.

    `lookup_failed` is True when at least one probe was inconclusive (network
    error, 5xx, auth failure, or an exhausted rate limit) rather than a clean
    404. An inconclusive probe must never be recorded as "this id does not
    exist", because that answer would then be cached for 24 hours.
    """

    tv_exists: bool
    movie_exists: bool
    tv_response: requests.Response | None
    movie_response: requests.Response | None
    lookup_failed: bool


class TitleSimilarityCalculator:
    """Handles title similarity calculations for media matching."""

    def calculate_similarity(self, title1: str, title2: str) -> float:
        """
        Calculate similarity score between two titles using Jaccard similarity.

        Args:
            title1: First title to compare
            title2: Second title to compare

        Returns:
            Similarity score between 0.0 and 1.0
        """
        if not title1 or not title2:
            return 0.0

        # Normalize titles: remove punctuation and convert to lowercase
        title1 = re.sub(r"[^\w\s]", "", title1.lower())
        title2 = re.sub(r"[^\w\s]", "", title2.lower())

        # Create word sets
        words1 = set(title1.split())
        words2 = set(title2.split())

        # Calculate Jaccard similarity
        intersection = len(words1.intersection(words2))
        union = len(words1.union(words2))

        if union == 0:
            return 0.0

        return intersection / union


class TMDBClient:
    """Client for interacting with TMDB API."""

    BASE_URL = "https://api.themoviedb.org/3"

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "accept": "application/json",
        }
        self.similarity_calculator = TitleSimilarityCalculator()
        self.logger = logging.getLogger(__name__)

    @staticmethod
    def _parse_retry_after(response: requests.Response) -> int:
        """Read a bounded Retry-After delay (in seconds) from a 429 response."""
        header = response.headers.get("Retry-After") if response.headers else None
        try:
            wait_seconds = max(0, math.ceil(float(header)))
        except (TypeError, ValueError):
            wait_seconds = 1

        return min(wait_seconds, _TMDB_MAX_RETRY_AFTER_SECONDS)

    def _get(self, url: str, params: dict[str, str] | None = None) -> requests.Response:
        """
        Perform a GET against TMDB, honoring a bounded Retry-After on 429.

        Args:
            url: Fully qualified TMDB URL
            params: Optional query parameters

        Returns:
            The final response, which may still be a 429 if the retries were
            exhausted.

        Raises:
            requests.RequestException: If the request could not be completed.
        """
        session = get_global_session()

        for attempt in range(_TMDB_MAX_RATE_LIMIT_RETRIES + 1):
            response = session.get(
                url,
                headers=self.headers,
                params=params,
                timeout=HttpConstants.REQUEST_TIMEOUT,
            )

            if response.status_code != 429 or attempt == _TMDB_MAX_RATE_LIMIT_RETRIES:
                return response

            wait_seconds = self._parse_retry_after(response)
            self.logger.warning(
                f"TMDB rate limit hit for {url}. Waiting {wait_seconds}s before retry "
                f"{attempt + 1}/{_TMDB_MAX_RATE_LIMIT_RETRIES}."
            )
            if wait_seconds:
                time.sleep(wait_seconds)

        return response

    def _probe_tmdb_endpoint(
        self, url: str, label: str, media_id: str
    ) -> tuple[bool, requests.Response | None, bool]:
        """
        Probe a single TMDB detail endpoint for an id.

        Args:
            url: Detail endpoint URL to probe
            label: Human readable endpoint name, used for logging
            media_id: TMDB ID being probed, used for logging

        Returns:
            Tuple of (exists, response, inconclusive). `exists` is only True on
            a 200. `inconclusive` is True for anything that is neither a 200
            nor a 404, so the caller can avoid caching a false negative.
        """
        try:
            response = self._get(url)
        except requests.RequestException as e:
            self.logger.warning(
                f"Error checking {label} endpoint for TMDB ID {media_id}: {e}. "
                f"Treating the result as unknown."
            )
            return False, None, True

        if response.status_code == 200:
            return True, response, False

        if response.status_code == 404:
            self.logger.debug(f"TMDB ID {media_id} is not a {label}.")
            return False, response, False

        self.logger.warning(
            f"TMDB {label} endpoint returned HTTP {response.status_code} for ID "
            f"{media_id}. Treating the result as unknown."
        )
        return False, response, True

    def _check_direct_tmdb_api(
        self, media_id: str, media_type_hint: str | None = None
    ) -> DirectTMDBLookup:
        """
        Check if a TMDB ID exists as either movie or TV show.

        TMDB numbers movies and TV shows in separate namespaces, so the same id
        is frequently valid for both. Without a hint both endpoints must be
        probed to detect that conflict. When the caller already knows the media
        type (Plex reports it per library), the matching endpoint is probed
        first and the second request is skipped once it answers.

        Args:
            media_id: TMDB ID to check
            media_type_hint: Optional "tv" or "movie" known by the caller

        Returns:
            DirectTMDBLookup describing what was found.
        """
        self.logger.debug(f"Using TMDB ID {media_id} directly.")

        quoted_id = quote(str(media_id), safe="")
        tv_url = f"{self.BASE_URL}/tv/{quoted_id}"
        movie_url = f"{self.BASE_URL}/movie/{quoted_id}"
        hint = media_type_hint if media_type_hint in ("tv", "movie") else None

        if hint == "tv":
            tv_exists, tv_response, tv_failed = self._probe_tmdb_endpoint(
                tv_url, "TV", media_id
            )
            if tv_exists or tv_failed:
                return DirectTMDBLookup(tv_exists, False, tv_response, None, tv_failed)

            movie_exists, movie_response, movie_failed = self._probe_tmdb_endpoint(
                movie_url, "movie", media_id
            )
            return DirectTMDBLookup(
                False, movie_exists, None, movie_response, movie_failed
            )

        if hint == "movie":
            movie_exists, movie_response, movie_failed = self._probe_tmdb_endpoint(
                movie_url, "movie", media_id
            )
            if movie_exists or movie_failed:
                return DirectTMDBLookup(
                    False, movie_exists, None, movie_response, movie_failed
                )

            tv_exists, tv_response, tv_failed = self._probe_tmdb_endpoint(
                tv_url, "TV", media_id
            )
            return DirectTMDBLookup(tv_exists, False, tv_response, None, tv_failed)

        tv_exists, tv_response, tv_failed = self._probe_tmdb_endpoint(
            tv_url, "TV", media_id
        )
        movie_exists, movie_response, movie_failed = self._probe_tmdb_endpoint(
            movie_url, "movie", media_id
        )

        return DirectTMDBLookup(
            tv_exists,
            movie_exists,
            tv_response,
            movie_response,
            tv_failed or movie_failed,
        )

    def _resolve_direct_tmdb_conflict(
        self,
        media_id: str,
        media_name: str | None,
        tv_response: requests.Response,
        movie_response: requests.Response,
    ) -> tuple[str, str]:
        """
        Resolve conflict when TMDB ID exists as both movie and TV show.

        Args:
            media_id: TMDB ID with conflict
            media_name: Media name for similarity comparison
            tv_response: TV show API response
            movie_response: Movie API response

        Returns:
            Tuple of (resolved_media_id, media_type)
        """
        self.logger.warning(
            f"TMDB ID {media_id} exists as both movie and TV show. Using media name to decide."
        )

        if not media_name:
            self.logger.info("No media name provided. Defaulting to TV show.")
            return str(media_id), "tv"

        tv_data = tv_response.json()
        movie_data = movie_response.json()

        tv_title = tv_data.get("name", "")
        movie_title = movie_data.get("title", "")

        tv_score = self.similarity_calculator.calculate_similarity(media_name, tv_title)
        movie_score = self.similarity_calculator.calculate_similarity(
            media_name, movie_title
        )

        if tv_score > movie_score:
            self.logger.info(f"Selected TV show '{tv_title}' based on title similarity")
            return str(media_id), "tv"
        else:
            self.logger.info(
                f"Selected movie '{movie_title}' based on title similarity"
            )
            return str(media_id), "movie"

    def _query_external_id(
        self, media_id: str, external_source: str
    ) -> tuple[list[dict], list[dict]]:
        """
        Query TMDB API for external ID to get TMDB ID.

        Args:
            media_id: External media ID (IMDB, TVDB, etc.)
            external_source: Type of external source

        Returns:
            Tuple of (movie_results, tv_results)
        """
        self.logger.debug(
            f"Fetching TMDB ID for {external_source} {media_id} from TMDB API..."
        )
        # The id is a path segment and must be escaped: a Plex GUID containing
        # '?' or '&' would otherwise corrupt the query string.
        url = f"{self.BASE_URL}/find/{quote(str(media_id), safe='')}"

        response = self._get(url, params={"external_source": external_source})
        response.raise_for_status()
        data = response.json()

        return data.get("movie_results", []), data.get("tv_results", [])

    def _resolve_external_id_conflict(
        self,
        media_id: str,
        external_source: str,
        media_name: str | None,
        movie_result: dict,
        tv_result: dict,
    ) -> tuple[str, str]:
        """
        Resolve conflict when external ID matches both movie and TV show.

        Args:
            media_id: External media ID
            external_source: Type of external source
            media_name: Media name for similarity comparison
            movie_result: Movie result from API
            tv_result: TV result from API

        Returns:
            Tuple of (tmdb_id, media_type)
        """
        self.logger.warning(
            f"{external_source} {media_id} matches both movie and TV show."
        )

        if media_name:
            tv_title = tv_result.get("name", "")
            movie_title = movie_result.get("title", "")

            tv_score = self.similarity_calculator.calculate_similarity(
                media_name, tv_title
            )
            movie_score = self.similarity_calculator.calculate_similarity(
                media_name, movie_title
            )

            if tv_score > movie_score:
                self.logger.info(
                    f"Selected TV show '{tv_title}' based on title similarity"
                )
                return str(tv_result["id"]), "tv"
            else:
                self.logger.info(
                    f"Selected movie '{movie_title}' based on title similarity"
                )
                return str(movie_result["id"]), "movie"
        else:
            # Use confidence scoring based on vote count and popularity
            movie_confidence = movie_result.get("vote_count", 0) * 2 + movie_result.get(
                "popularity", 0
            )
            tv_confidence = tv_result.get("vote_count", 0) * 2 + tv_result.get(
                "popularity", 0
            )

            if tv_confidence > movie_confidence:
                return str(tv_result["id"]), "tv"
            else:
                return str(movie_result["id"]), "movie"

    def fetch_tvdb_id_for_tv(self, tmdb_id: str) -> tuple[str | None, bool]:
        """
        Resolve a TV show's TVDB ID from TMDB, independently of Sonarr.

        Mediux keys TV poster sets by TVDB ID, so without one there is nothing
        to verify a scraped set against and the "wrong title's poster set"
        check has to be skipped. Sonarr is the usual source, but it is
        optional, so this provides a second one and keeps the check armed for
        installs that do not run Sonarr.

        Args:
            tmdb_id: TMDB ID of the TV show.

        Returns:
            Tuple of (tvdb_id, conclusive). ``conclusive`` is False when the
            lookup could not be completed (network error, 5xx, exhausted rate
            limit), so the caller can tell "TMDB lists no TVDB ID" apart from
            "we could not find out", and nothing is cached in the latter case.
        """
        media_id = str(tmdb_id)
        cache_manager = get_cache_manager()

        cached = cache_manager.get_tvdb_id_for_tmdb(media_id)
        if cached is not None:
            return cached[0], True

        url = f"{self.BASE_URL}/tv/{quote(media_id, safe='')}/external_ids"
        exists, response, inconclusive = self._probe_tmdb_endpoint(
            url, "tv external_ids", media_id
        )

        if inconclusive:
            return None, False

        if not exists or response is None:
            # A 404 means TMDB has no such TV show; that is a real answer.
            cache_manager.set_tvdb_id_for_tmdb(media_id, None)
            return None, True

        try:
            payload = response.json()
        except ValueError as e:
            self.logger.warning(
                f"TMDB external_ids for {media_id} was not valid JSON: {e}. "
                f"Treating the result as unknown."
            )
            return None, False

        raw_tvdb_id = payload.get("tvdb_id")
        tvdb_id = str(raw_tvdb_id) if raw_tvdb_id else None
        cache_manager.set_tvdb_id_for_tmdb(media_id, tvdb_id)
        if tvdb_id:
            self.logger.info(
                f"Resolved TVDB ID {tvdb_id} for TMDB {media_id} via TMDB "
                f"external_ids (no Sonarr result)."
            )
        return tvdb_id, True

    def fetch_tmdb_id(
        self,
        media_id: str,
        external_source: str,
        media_name: str | None = None,
        media_type_hint: str | None = None,
    ) -> tuple[str | None, str | None]:
        """
        Fetch TMDB ID for a given media ID from external source.

        Args:
            media_id: Media ID to look up
            external_source: Type of external source (imdb_id, tvdb_id, tmdb_id)
            media_name: Optional media name for conflict resolution
            media_type_hint: Optional "tv" or "movie" already known by the
                caller, used to avoid a second TMDB request on the direct path

        Returns:
            Tuple of (tmdb_id, media_type) or (None, None) if not found or if
            the lookup could not be completed
        """
        # Use intelligent cache. A cached negative lookup is stored as
        # (None, None), which is falsy, so presence must be tested explicitly
        # or the negative TTL never takes effect.
        cache_manager = get_cache_manager()
        cached_result = cache_manager.get_tmdb_id(media_id, external_source)

        if cached_result is not None:
            self.logger.info(
                f"Fetching TMDB ID for {external_source} {media_id} from intelligent cache."
            )
            return cached_result

        lookup_failed = False

        if external_source == "tmdb_id":
            lookup = self._check_direct_tmdb_api(
                media_id, media_type_hint=media_type_hint
            )
            lookup_failed = lookup.lookup_failed
            tv_response = lookup.tv_response
            movie_response = lookup.movie_response

            if (
                lookup.tv_exists
                and lookup.movie_exists
                and tv_response
                and movie_response
            ):
                tmdb_id, media_type = self._resolve_direct_tmdb_conflict(
                    media_id=media_id,
                    media_name=media_name,
                    tv_response=tv_response,
                    movie_response=movie_response,
                )
            elif lookup.tv_exists:
                self.logger.info(f"TMDB ID {media_id} identified as TV show.")
                tmdb_id, media_type = str(media_id), "tv"
            elif lookup.movie_exists:
                self.logger.info(f"TMDB ID {media_id} identified as movie.")
                tmdb_id, media_type = str(media_id), "movie"
            elif lookup_failed:
                self.logger.error(
                    f"Could not determine whether TMDB ID {media_id} is a movie or a "
                    f"TV show: the lookup was inconclusive."
                )
                tmdb_id, media_type = None, None
            else:
                self.logger.error(f"TMDB ID {media_id} not found as movie or TV show.")
                tmdb_id, media_type = None, None

        else:
            movie_results, tv_results = self._query_external_id(
                media_id, external_source
            )

            if movie_results and tv_results:
                tmdb_id, media_type = self._resolve_external_id_conflict(
                    media_id=media_id,
                    external_source=external_source,
                    media_name=media_name,
                    movie_result=movie_results[0],
                    tv_result=tv_results[0],
                )
            elif movie_results:
                tmdb_id = str(movie_results[0]["id"])
                media_type = "movie"
            elif tv_results:
                tmdb_id = str(tv_results[0]["id"])
                media_type = "tv"
            else:
                tmdb_id, media_type = None, None

        # Store in intelligent cache. An inconclusive lookup must not be cached
        # as a negative result, or a transient outage would suppress the item
        # for the whole negative TTL.
        if tmdb_id and media_type:
            cache_manager.set_tmdb_id(media_id, external_source, tmdb_id, media_type)
        elif lookup_failed:
            self.logger.debug(
                f"Not caching a negative result for {external_source} {media_id}: "
                f"the lookup was inconclusive."
            )
        else:
            cache_manager.set_tmdb_id_not_found(media_id, external_source)

        self.logger.debug(
            f"TMDB ID for {external_source} {media_id}: {tmdb_id}, Media Type: {media_type}"
        )
        return tmdb_id, media_type


def to_standard_dict(item: Any) -> Any:
    """
    Convert collections (like CommentedMap from ruamel.yaml) to standard Python dict/list.

    Args:
        item: Item to convert

    Returns:
        Converted item with standard Python types
    """
    if isinstance(item, Mapping):
        return {k: to_standard_dict(v) for k, v in item.items()}
    elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
        return [to_standard_dict(x) for x in item]
    else:
        return item
