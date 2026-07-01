"""Regression tests for SonarrClient/PlexClient HTTP and logging behavior."""

from unittest.mock import MagicMock

import modules.external_services as external_services_module
from modules.external_services import PlexClient, SonarrClient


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
    assert kwargs.get("timeout") is not None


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
