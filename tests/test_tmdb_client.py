"""Regression tests for TMDBClient HTTP behaviour and negative caching."""

from unittest.mock import MagicMock

import requests

import modules.tmdb_client as tmdb_client_module
from modules.base import HttpConstants
from modules.intelligent_cache import CacheManager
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
        # A real, finite, non-zero budget: `is not None` would also accept
        # timeout=0, which requests treats as "fail immediately".
        assert call.kwargs.get("timeout") == HttpConstants.REQUEST_TIMEOUT
        assert HttpConstants.REQUEST_TIMEOUT > 0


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
    assert kwargs.get("timeout") == HttpConstants.REQUEST_TIMEOUT
    assert HttpConstants.REQUEST_TIMEOUT > 0


def test_fetch_tmdb_id_caches_negative_result_on_lookup_failure(mocker):
    """A failed lookup (not found as movie or TV) must be cached as a
    negative result so repeated runs don't re-query TMDB every time."""
    mock_cache_manager = MagicMock()
    mock_cache_manager.get_tmdb_id.return_value = None
    mocker.patch.object(
        tmdb_client_module, "get_cache_manager", return_value=mock_cache_manager
    )

    client = TMDBClient(api_key="key")
    mocker.patch.object(client, "_query_external_id", return_value=([], []))

    tmdb_id, media_type = client.fetch_tmdb_id("tt123", "imdb_id")

    assert (tmdb_id, media_type) == (None, None)
    mock_cache_manager.set_tmdb_id_not_found.assert_called_once_with("tt123", "imdb_id")
    mock_cache_manager.set_tmdb_id.assert_not_called()


def test_fetch_tmdb_id_treats_cached_negative_result_as_a_hit(mocker):
    """A cached "not found" is stored as (None, None), which is falsy. Testing
    it with `if cached_result:` makes every negative entry look like a cache
    miss, so the 24h negative TTL never takes effect and TMDB is re-queried
    for the same dead ID on every single run."""
    cache_manager = CacheManager()
    cache_manager.set_tmdb_id_not_found("tt0000001", "imdb_id")
    mocker.patch.object(
        tmdb_client_module, "get_cache_manager", return_value=cache_manager
    )

    client = TMDBClient(api_key="key")
    query_mock = mocker.patch.object(client, "_query_external_id")
    direct_mock = mocker.patch.object(client, "_check_direct_tmdb_api")

    result = client.fetch_tmdb_id("tt0000001", "imdb_id")

    assert result == (None, None)
    query_mock.assert_not_called()
    direct_mock.assert_not_called()


def test_fetch_tmdb_id_does_not_negative_cache_a_server_error(mocker):
    """TMDB returning 500 (or the request failing outright) says nothing about
    whether the ID exists. Recording it as "not found" suppresses a real title
    for the whole 24h negative TTL, so an inconclusive lookup must not be
    cached."""
    mock_session = MagicMock()
    mock_session.get.return_value = _make_response(status_code=500)
    mocker.patch.object(
        tmdb_client_module, "get_global_session", return_value=mock_session
    )

    cache_manager = MagicMock()
    cache_manager.get_tmdb_id.return_value = None
    mocker.patch.object(
        tmdb_client_module, "get_cache_manager", return_value=cache_manager
    )

    client = TMDBClient(api_key="key")
    result = client.fetch_tmdb_id("603", "tmdb_id")

    assert result == (None, None)
    cache_manager.set_tmdb_id_not_found.assert_not_called()
    cache_manager.set_tmdb_id.assert_not_called()


def test_fetch_tmdb_id_does_not_negative_cache_a_connection_error(mocker):
    """Same rule for a transport-level failure: a dropped connection is not
    evidence that the ID does not exist."""
    mock_session = MagicMock()
    mock_session.get.side_effect = requests.exceptions.ConnectionError("no route")
    mocker.patch.object(
        tmdb_client_module, "get_global_session", return_value=mock_session
    )

    cache_manager = MagicMock()
    cache_manager.get_tmdb_id.return_value = None
    mocker.patch.object(
        tmdb_client_module, "get_cache_manager", return_value=cache_manager
    )

    client = TMDBClient(api_key="key")
    result = client.fetch_tmdb_id("603", "tmdb_id")

    assert result == (None, None)
    cache_manager.set_tmdb_id_not_found.assert_not_called()


def test_fetch_tmdb_id_does_negative_cache_a_genuine_404(mocker):
    """The counterpart to the two tests above: a 404 from both endpoints IS
    evidence the ID does not exist, and must still be cached so the lookup is
    not repeated every run."""
    mock_session = MagicMock()
    mock_session.get.return_value = _make_response(status_code=404)
    mocker.patch.object(
        tmdb_client_module, "get_global_session", return_value=mock_session
    )

    cache_manager = MagicMock()
    cache_manager.get_tmdb_id.return_value = None
    mocker.patch.object(
        tmdb_client_module, "get_cache_manager", return_value=cache_manager
    )

    client = TMDBClient(api_key="key")
    result = client.fetch_tmdb_id("603", "tmdb_id")

    assert result == (None, None)
    cache_manager.set_tmdb_id_not_found.assert_called_once_with("603", "tmdb_id")
