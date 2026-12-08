from pathlib import Path

import pytest
from mediux_fake import FakeResponse, FakeSession

from modules.config import yaml_parser
from modules.link_migration import migrate_links
from modules.mediux_api import MediuxClient

SHOW_POSTER = "502a52c4-a362-4ba5-b978-e39dcbc5bba8"
SEASON_POSTER = "c4a1f0b2-1111-4c3d-9e10-7b2f5a4d1c88"
MOVIE_POSTER = "8b2989d0-7a6c-4feb-be24-0f0b8037db1e"
STRAY = "9f3c2d61-7a45-4b8e-8d21-3c6f0a9b4e52"

# The layout Kometa files on disk actually have: wrapped URLs, trailing spaces.
FILE = f"""\
metadata:
  421069: # TVDB id for Oshi no Ko. Set by DBMEN on MediUX. https://mediux.pro/sets/29153
    url_poster:
      https://api.mediux.pro/assets/{SHOW_POSTER}
    seasons:
      1:
        url_poster:
          https://api.mediux.pro/assets/{SEASON_POSTER}
  170: # 28 Days Later (2002) Poster by Hikari on MediUX. https://mediux.pro/sets/28080
    url_poster:
      https://api.mediux.pro/assets/{MOVIE_POSTER}
"""


def _new(image_id: str, extension: str = "jpg") -> str:
    return f"https://img.mediux.io/assets/original/{image_id}.{extension}"


def _set(*images: tuple[str, str]) -> dict:
    return {
        "data": {"items": [{"poster": {"id": i, "extension": e}} for i, e in images]}
    }


def _routes() -> dict:
    return {
        "/show-set/29153": _set((SHOW_POSTER, "png"), (SEASON_POSTER, "jpg")),
        # No movie-set/28080: it is a collection set.
        "/collection-set/28080": _set((MOVIE_POSTER, "jpg")),
    }


@pytest.fixture
def data_file(tmp_path: Path) -> Path:
    path = tmp_path / "anime_data.yml"
    path.write_text(FILE)
    return path


def _migrate(tmp_path: Path, routes: dict) -> FakeSession:
    session = FakeSession(routes)
    client = MediuxClient(session)
    client.MIN_INTERVAL = 0
    migrate_links(client, str(tmp_path))
    return session


def _metadata(path: Path) -> dict:
    return yaml_parser.load(path.read_text())["metadata"]


def test_links_move_to_the_original_file_with_one_request_per_set(data_file):
    session = _migrate(data_file.parent, _routes())

    data = _metadata(data_file)
    assert data[421069]["url_poster"] == _new(SHOW_POSTER, "png")
    assert data[421069]["seasons"][1]["url_poster"] == _new(SEASON_POSTER)
    assert data[170]["url_poster"] == _new(MOVIE_POSTER)
    assert session.calls == [
        "/show-set/29153",
        "/movie-set/28080",
        "/collection-set/28080",
    ]
    text = data_file.read_text()
    assert "https://mediux.io/sets/29153" in text
    assert "mediux.pro" not in text


def test_a_second_run_asks_nothing(data_file):
    _migrate(data_file.parent, _routes())

    assert _migrate(data_file.parent, _routes()).calls == []


def test_image_missing_from_its_set_is_looked_up_by_itself(data_file):
    data_file.write_text(FILE.replace(SEASON_POSTER, STRAY))
    routes = _routes() | {f"/assets/{STRAY}": {"data": {"extension": "webp"}}}

    _migrate(data_file.parent, routes)

    assert _metadata(data_file)[421069]["seasons"][1]["url_poster"] == _new(
        STRAY, "webp"
    )


def test_deleted_image_is_dropped_along_with_what_it_leaves_empty(data_file):
    data_file.write_text(FILE.replace(SEASON_POSTER, STRAY))

    _migrate(data_file.parent, _routes() | {f"/assets/{STRAY}": FakeResponse(410)})

    entry = _metadata(data_file)[421069]
    assert entry["url_poster"] == _new(SHOW_POSTER, "png")
    assert "seasons" not in entry


def test_entry_with_nothing_left_is_removed_so_it_is_fetched_again(data_file):
    routes = _routes()
    del routes["/collection-set/28080"]

    _migrate(data_file.parent, routes)

    assert list(_metadata(data_file)) == [421069]


def test_an_api_failure_keeps_the_old_link_for_next_time(data_file):
    routes = _routes() | {"/movie-set/28080": FakeResponse(500)}

    _migrate(data_file.parent, routes)

    data = _metadata(data_file)
    assert data[421069]["url_poster"] == _new(SHOW_POSTER, "png")
    assert data[170]["url_poster"].startswith("https://api.mediux.pro/")

    _migrate(data_file.parent, _routes())
    assert _metadata(data_file)[170]["url_poster"] == _new(MOVIE_POSTER)


def test_repeated_failures_stop_instead_of_hammering_the_api(tmp_path):
    entries = "".join(
        f"  {n}: # Film {n} Poster by x on MediUX. https://mediux.pro/sets/{n}\n"
        f"    url_poster: https://api.mediux.pro/assets/{MOVIE_POSTER[:-2]}{n}\n"
        for n in range(10, 20)
    )
    (tmp_path / "movies_data.yml").write_text("metadata:\n" + entries)

    session = _migrate(
        tmp_path, {f"/movie-set/{n}": FakeResponse(500) for n in range(10, 20)}
    )

    assert len(session.calls) == 3
