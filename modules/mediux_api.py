"""
Client for the MediUX public API (https://docs.mediux.io/api/).

Chooses one poster set per title and renders it as the Kometa YAML the rest of
the pipeline filters, compares and writes.
"""

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from io import StringIO
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from ruamel.yaml.comments import CommentedMap
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from modules.config import yaml_parser
from modules.http_client import TimeoutSession, get_global_session

logger = logging.getLogger(__name__)

API_URL = "https://api.mediux.io"
IMAGE_URL = "https://img.mediux.io/assets/original"
SET_URL = "https://mediux.io/sets"
USER_AGENT = "scrape-mediux (Kometa metadata sync)"


class MediuxAPIError(Exception):
    """The API could not answer. Never the same thing as "there is nothing"."""


def build_session() -> requests.Session:
    """Build the session for api.mediux.io.

    Not the shared session: that one retries 429 and 503 inside urllib3, and
    MediUX wants specific waits for both, applied by MediuxClient.get.
    """
    session = TimeoutSession()
    session.verify = get_global_session().verify
    session.headers["User-Agent"] = USER_AGENT
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[500, 502, 504],
        allowed_methods=["GET"],
        respect_retry_after_header=False,
        raise_on_status=False,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


class MediuxClient:
    """Sequential, spaced GETs, memoized for the lifetime of one run."""

    MIN_INTERVAL = 0.5
    MAX_RETRIES = 2
    RATE_LIMIT_WAIT = 600
    UNAVAILABLE_WAIT = 60

    def __init__(self, session: Any = None) -> None:
        self._session = session or build_session()
        self._memo: dict[str, dict[str, Any] | None] = {}
        self._last_request: float | None = None

    def get(self, path: str) -> dict[str, Any] | None:
        """Return the response body, or None for 404 and 410.

        Raises:
            MediuxAPIError: For every other outcome.
        """
        if path not in self._memo:
            self._memo[path] = self._fetch(path)
        return self._memo[path]

    def _fetch(self, path: str) -> dict[str, Any] | None:
        for attempt in range(self.MAX_RETRIES + 1):
            response = self._send(path)
            status = response.status_code
            if status not in (429, 503) or attempt == self.MAX_RETRIES:
                break
            wait = self._retry_after(response)
            logger.warning(f"MediUX answered {status}; waiting {wait}s before retrying")
            time.sleep(wait)

        if status in (404, 410):
            return None
        if status != 200:
            raise MediuxAPIError(f"MediUX answered {status} for {path}")
        try:
            body = response.json()
        except ValueError as e:
            raise MediuxAPIError(f"MediUX sent invalid JSON for {path}") from e
        if not isinstance(body, dict) or body.get("data") is None:
            raise MediuxAPIError(f"MediUX sent no data for {path}")
        return body

    def _send(self, path: str) -> Any:
        if self._last_request is not None:
            remaining = self._last_request + self.MIN_INTERVAL - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        try:
            return self._session.get(f"{API_URL}{path}")
        except requests.RequestException as e:
            raise MediuxAPIError(f"Could not reach MediUX for {path}: {e}") from e
        finally:
            self._last_request = time.monotonic()

    def _retry_after(self, response: Any) -> float:
        fallback = (
            self.RATE_LIMIT_WAIT
            if response.status_code == 429
            else self.UNAVAILABLE_WAIT
        )
        header = response.headers.get("Retry-After")
        if not header:
            return fallback
        try:
            return Retry().parse_retry_after(header)
        except InvalidHeader:
            return fallback

    def changed_ids(self, since: date, today: date) -> set[str] | None:
        """Entities ("show:1", "collection:5") with Sets changed in a date range.

        Returns:
            None when the answer would be incomplete.
        """
        changed: set[str] = set()
        try:
            for offset in range((today - since).days + 1):
                body = self.get(f"/feeds/media-sets/{since + timedelta(days=offset)}")
                if body is None or body["meta"]["truncated"]:
                    return None
                changed.update(
                    f"{item['entity']['kind']}:{item['entity']['id']}"
                    for item in body["data"]
                )
        except (MediuxAPIError, KeyError, TypeError) as e:
            logger.warning(f"Could not read the MediUX change feed: {e}")
            return None
        return changed


@dataclass
class TitleArtwork:
    """What MediUX has for one requested title."""

    text: str | None  # Kometa YAML, or None when no set has artwork for it
    ids: list[str]  # feed entities to watch; empty when MediUX lacks the title
    key: str  # top-level YAML key of the requested title


def rank_sets(
    candidates: Iterable[tuple[str, dict[str, Any]]],
    preferred_users: Iterable[str],
    excluded_users: Iterable[str],
    current_set: int | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Order (route, summary) pairs: preferred users, current set, popularity, newest.

    Popularity is downloads per image. The set total grows with the number of
    images, so a title card set would beat any poster set and the entry would
    lose its posters.
    """
    preferred = [user.casefold() for user in preferred_users]
    excluded = {user.casefold() for user in excluded_users}

    def username(item: tuple[str, dict[str, Any]]) -> str:
        return ((item[1].get("creator") or {}).get("username") or "").casefold()

    def score(item: tuple[str, dict[str, Any]]) -> tuple[int, bool, int, int, str]:
        name = username(item)
        place = preferred.index(name) if name in preferred else len(preferred)
        summary = item[1]
        return (
            -place,
            current_set is not None and summary.get("id") == current_set,
            summary.get("downloadAverage") or 0,
            summary.get("downloadCount") or 0,
            summary.get("updatedAt") or "",
        )

    allowed = [item for item in candidates if username(item) not in excluded]
    return sorted(allowed, key=score, reverse=True)


def _images(node: dict[str, Any]) -> dict[str, str]:
    return {
        field: f"{IMAGE_URL}/{image['id']}.{image['extension']}"
        for field, name in (("url_poster", "poster"), ("url_background", "backdrop"))
        if (image := node.get(name))
    }


def _show_body(show: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = _images(show)
    seasons = {}
    for season in sorted(
        show.get("seasons") or [], key=lambda item: item["seasonNumber"]
    ):
        entry: dict[str, Any] = _images({"poster": season.get("poster")})
        episodes = {
            episode["episodeNumber"]: _images({"poster": episode["titlecard"]})
            for episode in sorted(
                season.get("episodes") or [], key=lambda item: item["episodeNumber"]
            )
            if episode.get("titlecard")
        }
        if episodes:
            entry["episodes"] = episodes
        if entry:
            seasons[season["seasonNumber"]] = entry
    if seasons:
        body["seasons"] = seasons
    return body


def _entries(
    route: str, detail: dict[str, Any], mediux_id: int, tmdb_id: str, key: str
) -> list[tuple[str, str, dict[str, Any]]]:
    """(key, comment, body) per title in a set, the requested one first.

    Empty when the set holds no artwork for the requested title.
    """
    user = (detail.get("creator") or {}).get("username")
    url = f"{SET_URL}/{detail.get('id')}"

    if route == "show-set":
        show = detail["show"]
        body = _show_body(show)
        label = "TMDB" if key == tmdb_id else "TVDB"
        comment = f"{label} id for {show['title']}. Set by {user} on MediUX. {url}"
        return [(key, comment, body)] if show["id"] == mediux_id and body else []

    movies = (
        [detail["movie"]] if route == "movie-set" else detail["collection"]["movies"]
    )
    with_art = [(movie, body) for movie in movies if (body := _images(movie))]
    if all(movie["id"] != mediux_id for movie, _ in with_art):
        return []
    entries = []
    for movie, body in sorted(with_art, key=lambda item: item[0]["id"] != mediux_id):
        year = f" ({movie['year']})" if movie.get("year") else ""
        comment = f"{movie['title']}{year} Poster by {user} on MediUX. {url}"
        # Sibling movies of a collection set carry only their MediUX id, which
        # is the TMDB id for titles imported from TMDB.
        movie_key = key if movie["id"] == mediux_id else str(movie["id"])
        entries.append((movie_key, comment, body))
    return entries


def _render(entries: list[tuple[str, str, dict[str, Any]]]) -> str:
    document = CommentedMap()
    for key, comment, body in entries:
        number = int(key)
        document[number] = body
        # Titles and usernames are user input: a newline would end the comment.
        document.yaml_add_eol_comment(" ".join(comment.split()), number, column=0)
    stream = StringIO()
    yaml_parser.dump(document, stream)
    return stream.getvalue()


def _set_of(client: MediuxClient, image_ids: Iterable[str]) -> int | None:
    """The set the images already in use came from."""
    # A replaced image gets a new id, so try more than one before giving up.
    for image_id in list(image_ids)[:3]:
        body = client.get(f"/assets/{image_id}")
        if body and (found := body["data"].get("set")):
            return found["id"]
    return None


def fetch_title(
    client: MediuxClient,
    media_type: str,
    tmdb_id: str,
    tvdb_id: str | None = None,
    preferred_users: Iterable[str] = (),
    excluded_users: Iterable[str] = (),
    current_images: Iterable[str] = (),
    keep_keys: Iterable[str] = (),
) -> TitleArtwork:
    """Pick the best set for a title and render it.

    Args:
        client: API client for this run.
        media_type: "movie" or "tv".
        tmdb_id: TMDB id of the title.
        tvdb_id: TVDB id of a show, when already known.
        preferred_users: Creators to prefer, in order.
        excluded_users: Creators to ignore.
        current_images: Image ids the title uses now; their set stays chosen.
        keep_keys: YAML keys a collection set must not overwrite.

    Raises:
        MediuxAPIError: When MediUX could not be queried.
    """
    tmdb_id = str(tmdb_id)
    kind = "movie" if media_type == "movie" else "show"
    found = client.get(f"/{kind}s/tmdb/{tmdb_id}")
    title = found["data"] if found else None

    key = tmdb_id
    if kind == "show":
        external = ((title or {}).get("externalIds") or {}).get("tvdb")
        key = str(tvdb_id or external or tmdb_id)

    if title is None:
        return TitleArtwork(None, [], key)

    sources = [(f"{kind}s", f"{kind}-set", title["id"])]
    ids = [f"{kind}:{title['id']}"]
    collection = (title.get("collection") or {}).get("id")
    if kind == "movie" and collection:
        sources.append(("collections", "collection-set", collection))
        ids.append(f"collection:{collection}")

    candidates = []
    for family, route, entity_id in sources:
        listing = client.get(f"/{family}/{entity_id}/sets")
        candidates += [(route, item) for item in (listing or {}).get("data", [])]

    current_set = _set_of(client, current_images)
    ranked = rank_sets(candidates, preferred_users, excluded_users, current_set)
    for route, summary in ranked:
        detail = client.get(f"/{route}/{summary['id']}")
        if detail is None:
            continue
        entries = _entries(route, detail["data"], title["id"], tmdb_id, key)
        if entries:
            # The requested title is first and is always written.
            kept = set(keep_keys)
            entries = entries[:1] + [e for e in entries[1:] if e[0] not in kept]
            return TitleArtwork(_render(entries), ids, key)

    return TitleArtwork(None, ids, key)
