"""Regression tests for SonarrClient/PlexClient HTTP and logging behavior."""

from unittest.mock import MagicMock

import requests

import modules.external_services as external_services_module
from modules.base import HttpConstants
from modules.external_services import PlexClient, SonarrClient
from modules.intelligent_cache import CacheManager


def test_check_series_status_passes_timeout(mocker):
    mock_session = MagicMock()
    response = MagicMock()
    response.json.return_value = []
    response.raise_for_status = MagicMock()
    mock_session.get.return_value = response
    mocker.patch.object(
        external_services_module, "get_global_session", return_value=mock_session
    )

    mock_cache_manager = MagicMock()
    mock_cache_manager.get_sonarr_status.return_value = None
    mocker.patch.object(
        external_services_module, "get_cache_manager", return_value=mock_cache_manager
    )

    client = SonarrClient(api_key="key", endpoint="http://sonarr.local")
    client.check_series_status("Some Show")

    _, kwargs = mock_session.get.call_args
    # A real, finite, non-zero budget: `is not None` would also accept
    # timeout=0, which requests treats as "fail immediately".
    assert kwargs.get("timeout") == HttpConstants.REQUEST_TIMEOUT
    assert HttpConstants.REQUEST_TIMEOUT > 0


def test_check_series_status_does_not_interpolate_raw_name_into_url(mocker):
    """media_name must be passed via `params=`, not interpolated directly
    into the URL string, so requests can URL-encode special characters like
    '&' instead of corrupting the query string."""
    mock_session = MagicMock()
    response = MagicMock()
    response.json.return_value = []
    response.raise_for_status = MagicMock()
    mock_session.get.return_value = response
    mocker.patch.object(
        external_services_module, "get_global_session", return_value=mock_session
    )

    mock_cache_manager = MagicMock()
    mock_cache_manager.get_sonarr_status.return_value = None
    mocker.patch.object(
        external_services_module, "get_cache_manager", return_value=mock_cache_manager
    )

    client = SonarrClient(api_key="key", endpoint="http://sonarr.local")
    client.check_series_status("Foo & Bar")

    call_args = mock_session.get.call_args
    url = call_args.args[0] if call_args.args else call_args.kwargs.get("url")
    assert "Foo & Bar" not in url
    assert call_args.kwargs.get("params") == {"term": "Foo & Bar"}


def test_get_media_ids_from_plex_does_not_log_full_item_dict(mocker, caplog):
    """Plex items carry a back-reference to the PlexServer/session, which
    holds the auth token. Logging item.__dict__ wholesale risks leaking it
    into logs when debug logging is enabled."""
    fake_guid = MagicMock()
    fake_guid.id = "tmdb://603"

    fake_item = MagicMock()
    fake_item.title = "The Matrix"
    fake_item.guids = [fake_guid]
    fake_item.guid = "plex://movie/abc"

    fake_library = MagicMock()
    fake_library.type = "movie"
    fake_library.all.return_value = [fake_item]

    fake_plex = MagicMock()
    fake_plex.library.section.return_value = fake_library

    client = PlexClient(url="http://plex.local", token="super-secret-token")
    mocker.patch.object(client, "_get_plex_server", return_value=fake_plex)

    with caplog.at_level("DEBUG"):
        client.get_media_ids_from_plex(["Movies"])

    assert not any("Item details" in record.getMessage() for record in caplog.records)


def test_get_media_ids_from_plex_one_bad_item_does_not_abort_library(mocker):
    """A single malformed item (e.g. a GUID missing the '://' separator,
    raising IndexError) should be skipped, not abort processing of every
    other item remaining in that library."""
    bad_guid = MagicMock()
    bad_guid.id = "malformed-guid-no-scheme"
    bad_item = MagicMock()
    bad_item.title = "Bad Item"
    bad_item.guids = [bad_guid]
    bad_item.guid = "plex://movie/bad"

    good_guid = MagicMock()
    good_guid.id = "tmdb://603"
    good_item = MagicMock()
    good_item.title = "Good Movie"
    good_item.guids = [good_guid]
    good_item.guid = "plex://movie/good"

    fake_library = MagicMock()
    fake_library.type = "movie"
    fake_library.all.return_value = [bad_item, good_item]

    fake_plex = MagicMock()
    fake_plex.library.section.return_value = fake_library

    client = PlexClient(url="http://plex.local", token="token")
    mocker.patch.object(client, "_get_plex_server", return_value=fake_plex)

    media_ids, _ = client.get_media_ids_from_plex(["Movies"])

    assert ("603", "Good Movie", "tmdb_id", "movie") in media_ids


def test_check_series_status_treats_cached_negative_result_as_a_hit(mocker):
    """A cached "Sonarr does not know this series" is stored as (None, None),
    which is falsy. Testing it with `if cached_result:` makes every negative
    entry read as a cache miss, so Sonarr is re-queried for the same unknown
    show on every run and the cache does nothing."""
    cache_manager = CacheManager()
    cache_manager.set_sonarr_status("Unknown Show", None, None, None)
    mocker.patch.object(
        external_services_module, "get_cache_manager", return_value=cache_manager
    )

    mock_session = MagicMock()
    mocker.patch.object(
        external_services_module, "get_global_session", return_value=mock_session
    )

    client = SonarrClient(api_key="key", endpoint="http://sonarr.local")
    result = client.check_series_status("Unknown Show")

    assert result == (None, None)
    mock_session.get.assert_not_called()


def test_check_series_status_does_not_cache_a_sonarr_outage_as_not_found(
    mocker, caplog
):
    """A Sonarr 500 (or an unreachable Sonarr) must not be recorded as "this
    series does not exist": that negative entry would suppress the show's TVDB
    ID - and therefore its whole scrape - for the rest of the cached TTL."""
    mock_session = MagicMock()
    response = MagicMock()
    response.raise_for_status.side_effect = requests.exceptions.HTTPError(
        "500 Server Error"
    )
    mock_session.get.return_value = response
    mocker.patch.object(
        external_services_module, "get_global_session", return_value=mock_session
    )

    cache_manager = MagicMock()
    cache_manager.get_sonarr_status.return_value = None
    mocker.patch.object(
        external_services_module, "get_cache_manager", return_value=cache_manager
    )

    client = SonarrClient(api_key="key", endpoint="http://sonarr.local")

    with caplog.at_level("ERROR"):
        result = client.check_series_status("Undone")

    assert result == (None, None)
    cache_manager.set_sonarr_status.assert_not_called()
    assert any("Undone" in record.getMessage() for record in caplog.records)


def test_plex_session_carries_the_shared_retry_adapter():
    """plexapi mutates the session it is handed, so Plex gets its own Session.
    Handing it a bare requests.Session dropped the retry/backoff adapter, and a
    single transient 503 part-way through library.all() then propagated -
    media_discovery re-raises it and the orchestrator turns that into
    SystemExit(1), so one blip aborted an entire run."""
    from modules.external_services import PlexClient

    session = PlexClient("http://plex.local:32400", "token")._build_plex_session()

    for scheme in ("http://", "https://"):
        adapter = session.get_adapter(scheme + "plex.local")
        retries = adapter.max_retries
        assert retries.total == 3
        assert retries.backoff_factor == 0.3
        assert 503 in retries.status_forcelist
        assert 429 in retries.status_forcelist


def test_plex_session_does_not_share_the_global_session_object():
    """The retry policy must be copied, not the session: plexapi sets its own
    X-Plex-* headers on whatever session it is given, which would bleed into
    every TMDB, Sonarr and Discord request if the global one were reused."""
    from modules.external_services import PlexClient
    from modules.http_client import get_global_session

    session = PlexClient("http://plex.local:32400", "token")._build_plex_session()

    assert session is not get_global_session()
