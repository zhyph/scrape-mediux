from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from modules.base import FileSystemConstants
from modules.external_services import REMOVED_POSTER_SHA1, PlexClient
from modules.file_manager import FileWriter

NOTICE = f"upload://posters/seasons/1/{REMOVED_POSTER_SHA1}"
AGENT = "metadata://posters/tv.plex.agents.series_abc"


def _poster(key: str, selected: bool = False) -> MagicMock:
    return MagicMock(ratingKey=key, selected=selected)


def _item(posters: list, seasons: list | None = None) -> MagicMock:
    item = MagicMock(title="Code Geass")
    selected = next((p.ratingKey for p in posters if p.selected), "")
    item.thumb = "/notice" if selected.endswith(REMOVED_POSTER_SHA1) else "/other"
    item.posters.return_value = posters
    item.seasons.return_value = seasons or []
    item.guids = [
        SimpleNamespace(id="tmdb://31724"),
        SimpleNamespace(id="tvdb://79525"),
    ]
    return item


def _client(items: list) -> PlexClient:
    client = PlexClient("http://plex", "token")
    library = MagicMock(type="show")
    library.all.return_value = items
    client._plex_server = MagicMock()
    client._plex_server.library.section.return_value = library
    client._plex_session = MagicMock()
    client._thumb_sha1 = lambda thumb: (  # type: ignore[method-assign]
        REMOVED_POSTER_SHA1 if thumb == "/notice" else "somethingelse"
    )
    return client


def test_resets_notice_on_season_to_agent_poster() -> None:
    old_upload = _poster("upload://posters/otherhash")
    agent = _poster(AGENT)
    season = _item([_poster(NOTICE, selected=True), old_upload, agent])
    clean = _poster(AGENT, selected=True)
    show = _item([clean], seasons=[season])

    result = _client([show]).reset_removed_posters(["Anime"])

    agent.select.assert_called_once()
    old_upload.select.assert_not_called()
    season.unlockPoster.assert_called_once()
    show.unlockPoster.assert_not_called()
    assert result == {"Anime": {"79525"}}


def test_unselected_notice_is_left_alone() -> None:
    agent = _poster(AGENT, selected=True)
    show = _item([_poster(NOTICE), agent])

    assert _client([show]).reset_removed_posters(["Anime"]) == {}
    agent.select.assert_not_called()


def test_other_uploaded_poster_is_never_touched() -> None:
    agent = _poster(AGENT)
    show = _item([_poster("upload://posters/somegoodhash", selected=True), agent])

    assert _client([show]).reset_removed_posters(["Anime"]) == {}
    agent.select.assert_not_called()
    show.unlockPoster.assert_not_called()


def test_prune_entries_removes_only_matching_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path))
    data_file = tmp_path / "anime_data.yml"
    data_file.write_text(
        "metadata:\n  79525:\n    url_poster: a\n  76885:\n    url_poster: b\n"
    )

    FileWriter().prune_entries("Anime", {"79525"})

    content = data_file.read_text()
    assert "79525" not in content
    assert "76885" in content
