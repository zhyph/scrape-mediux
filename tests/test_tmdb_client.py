"""Regression tests ensuring TMDBClient HTTP calls always set a timeout."""

from unittest.mock import MagicMock

import modules.tmdb_client as tmdb_client_module
from modules.tmdb_client import TMDBClient


def _make_response(status_code=200, json_data=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = json_data or {}
    response.raise_for_status = MagicMock()
    return response


def test_check_direct_tmdb_api_passes_timeout(mocker):
    mock_session = MagicMock()
    mock_session.get.return_value = _make_response(status_code=404)
    mocker.patch.object(
        tmdb_client_module, "get_global_session", return_value=mock_session
    )

    client = TMDBClient(api_key="key")
    client._check_direct_tmdb_api("123")

    assert mock_session.get.call_count == 2
    for call in mock_session.get.call_args_list:
        assert call.kwargs.get("timeout") is not None


def test_query_external_id_passes_timeout(mocker):
    mock_session = MagicMock()
    mock_session.get.return_value = _make_response(
        json_data={"movie_results": [], "tv_results": []}
    )
    mocker.patch.object(
        tmdb_client_module, "get_global_session", return_value=mock_session
    )

    client = TMDBClient(api_key="key")
    client._query_external_id("tt123", "imdb_id")

    _, kwargs = mock_session.get.call_args
    assert kwargs.get("timeout") is not None


def test_fetch_tmdb_id_caches_negative_result_on_lookup_failure(mocker):
    """A failed lookup (not found as movie or TV) must be cached as a
    negative result so repeated runs don't re-query TMDB every time."""
    mock_cache_manager = MagicMock()
    mock_cache_manager.get_tmdb_id.return_value = None
    mocker.patch.object(
        tmdb_client_module, "get_cache_manager", return_value=mock_cache_manager
    )

    client = TMDBClient(api_key="key")
    mocker.patch.object(
        client, "_query_external_id", return_value=([], [])
    )

    tmdb_id, media_type = client.fetch_tmdb_id("tt123", "imdb_id")

    assert (tmdb_id, media_type) == (None, None)
    mock_cache_manager.set_tmdb_id_not_found.assert_called_once_with(
        "tt123", "imdb_id"
    )
    mock_cache_manager.set_tmdb_id.assert_not_called()
