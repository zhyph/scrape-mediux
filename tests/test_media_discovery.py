"""Tests for Plex media discovery.

media_discovery.py had no test file at all despite being the step that decides
whether a run has anything to process. Its failure modes are all "returns an
empty result that looks exactly like an empty library", which is precisely the
kind of bug that hides in an untested module.
"""

import pytest

from modules.media_discovery import get_media_ids


def test_missing_credentials_raise_rather_than_return_empty():
    """No credentials is a configuration error, not an empty library."""
    with pytest.raises(ValueError, match="Missing required Plex configuration"):
        get_media_ids(plex_url=None, plex_token=None, plex_libraries=["Movies"])


def test_missing_token_alone_still_raises():
    with pytest.raises(ValueError):
        get_media_ids(plex_url="http://plex:32400", plex_token=None)


def test_fully_configured_plex_returns_the_client_result(mocker):
    """The happy path passes the library list through and returns both maps."""
    expected = (
        [("348", "Alien", "tmdb_id", "movie")],
        {"348": [("Movies", "movie")]},
    )
    client = mocker.MagicMock()
    client.get_media_ids_from_plex.return_value = expected
    mocker.patch("modules.external_services.PlexClient", return_value=client)

    result = get_media_ids(
        plex_url="http://plex:32400",
        plex_token="tok",
        plex_libraries=["Movies"],
    )

    assert result == expected
    client.get_media_ids_from_plex.assert_called_once_with(["Movies"])


def test_plex_failure_propagates_instead_of_looking_like_an_empty_library(mocker):
    """
    A configured-but-unreachable Plex used to be swallowed into ([], {}), which
    the orchestrator reported as "No media items found. Please check your Plex
    configuration." - hiding the real connection error and sending the user to
    inspect a config that was fine.
    """
    client = mocker.MagicMock()
    client.get_media_ids_from_plex.side_effect = ConnectionError("connection refused")
    mocker.patch("modules.external_services.PlexClient", return_value=client)

    with pytest.raises(ConnectionError, match="connection refused"):
        get_media_ids(
            plex_url="http://plex:32400",
            plex_token="tok",
            plex_libraries=["Movies"],
        )


def test_empty_library_list_is_not_confused_with_a_failure(mocker):
    """A genuinely empty library must return empty, not raise."""
    client = mocker.MagicMock()
    client.get_media_ids_from_plex.return_value = ([], {})
    mocker.patch("modules.external_services.PlexClient", return_value=client)

    assert get_media_ids(
        plex_url="http://plex:32400", plex_token="tok", plex_libraries=["Movies"]
    ) == ([], {})


def test_no_libraries_configured_lists_what_is_available(mocker, caplog):
    """With credentials but no library names, help the user configure them."""
    client = mocker.MagicMock()
    client.list_available_libraries.return_value = ["Movies", "TV Shows", "Anime"]
    mocker.patch("modules.external_services.PlexClient", return_value=client)

    with caplog.at_level("INFO"):
        result = get_media_ids(
            plex_url="http://plex:32400", plex_token="tok", plex_libraries=[]
        )

    assert result == ([], {})
    messages = " ".join(r.getMessage() for r in caplog.records)
    for library in ("Movies", "TV Shows", "Anime"):
        assert library in messages
    assert "plex_libraries" in messages


def test_library_listing_failure_does_not_mask_the_missing_config(mocker, caplog):
    """If listing also fails, the user still gets an actionable message."""
    client = mocker.MagicMock()
    client.list_available_libraries.side_effect = ConnectionError("refused")
    mocker.patch("modules.external_services.PlexClient", return_value=client)

    with caplog.at_level("ERROR"):
        result = get_media_ids(
            plex_url="http://plex:32400", plex_token="tok", plex_libraries=[]
        )

    assert result == ([], {})
    assert any("Could not connect to Plex" in r.getMessage() for r in caplog.records)
