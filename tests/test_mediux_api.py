"""MediUX API client: request rules, set choice and the YAML it produces."""

import pytest
import requests
from mediux_fake import (
    FakeResponse,
    FakeSession,
    fixture,
    library_routes,
    summary,
)

from modules.config import yaml_parser
from modules.data_processor import SetURLExtractor
from modules.mediux_api import (
    MediuxAPIError,
    MediuxClient,
    build_session,
    fetch_title,
    rank_sets,
)

IMG = "https://img.mediux.io/assets/original/"


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr("modules.mediux_api.time.sleep", recorded.append)
    return recorded


def _client(routes: dict) -> tuple[MediuxClient, FakeSession]:
    session = FakeSession(routes)
    client = MediuxClient(session)
    client.MIN_INTERVAL = 0
    return client, session


# --- request rules ----------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "headers", "wait"),
    [
        (429, {"Retry-After": "7"}, 7),
        (429, {}, 600),
        (429, {"Retry-After": "soon"}, 600),
        (503, {"Retry-After": "11"}, 11),
        (503, {}, 60),
    ],
)
def test_waits_as_told_then_retries(sleeps, status, headers, wait):
    client, session = _client(
        {"/a": [FakeResponse(status, headers=headers), FakeResponse(200, {"data": 1})]}
    )

    assert client.get("/a") == {"data": 1}
    assert sleeps == [wait]
    assert len(session.calls) == 2


def test_gives_up_after_bounded_retries(sleeps):
    client, session = _client({"/a": FakeResponse(429, headers={"Retry-After": "1"})})

    with pytest.raises(MediuxAPIError):
        client.get("/a")

    assert len(session.calls) == 1 + MediuxClient.MAX_RETRIES
    assert sleeps == [1] * MediuxClient.MAX_RETRIES


def test_the_transport_does_not_retry_rate_limits_itself():
    """urllib3 would otherwise retry a 429 on its own, ahead of the rules above."""
    retries = build_session().get_adapter("https://api.mediux.io").max_retries

    for status in (429, 503):
        assert not retries.is_retry("GET", status, has_retry_after=True)
    assert retries.is_retry("GET", 502)
    assert "scrape-mediux" in build_session().headers["User-Agent"]


@pytest.mark.parametrize("status", [404, 410])
def test_missing_and_removed_mean_nothing_there(status):
    client, _ = _client({"/a": FakeResponse(status)})

    assert client.get("/a") is None


@pytest.mark.parametrize(
    "answer",
    [
        FakeResponse(500),
        FakeResponse(400),
        FakeResponse(200, "<html>"),
        FakeResponse(200, {"nope": 1}),
        requests.ConnectionError("down"),
    ],
)
def test_failures_raise_and_are_never_read_as_empty(answer):
    client, _ = _client({"/a": answer})

    with pytest.raises(MediuxAPIError):
        client.get("/a")


def test_responses_are_memoized_for_the_run():
    client, session = _client({"/a": {"data": 1}})

    client.get("/a")
    client.get("/a")
    client.get("/missing")
    client.get("/missing")

    assert session.calls == ["/a", "/missing"]


def test_requests_are_spaced(monkeypatch, sleeps):
    monkeypatch.setattr("modules.mediux_api.time.monotonic", lambda: 100.0)
    client = MediuxClient(FakeSession({"/a": {"data": 1}, "/b": {"data": 2}}))

    client.get("/a")
    client.get("/b")

    assert sleeps == [0.5]


# --- set choice ---------------------------------------------------------------


def _ids(ranked: list) -> list[int]:
    return [item["id"] for _, item in ranked]


CANDIDATES = [
    ("movie-set", summary(1, "Alpha", 10, "2025-01-01T00:00:00.000Z")),
    ("movie-set", summary(2, "Beta", 50, "2024-01-01T00:00:00.000Z")),
    ("collection-set", summary(3, "gamma", 50, "2025-06-01T00:00:00.000Z")),
    ("movie-set", summary(4, "alpha", 30, "2023-01-01T00:00:00.000Z")),
]


def test_most_downloaded_first_and_ties_go_to_the_newest():
    assert _ids(rank_sets(CANDIDATES, [], [])) == [3, 2, 4, 1]


def test_first_preferred_user_with_a_set_wins_with_their_most_downloaded():
    ranked = rank_sets(CANDIDATES, ["nobody", "ALPHA", "Beta"], [])

    assert _ids(ranked) == [4, 1, 2, 3]


def test_excluded_users_are_dropped_case_insensitively():
    ranked = rank_sets(CANDIDATES, ["alpha"], ["ALPHA", "Gamma"])

    assert _ids(ranked) == [2]


def test_collection_set_without_the_movie_is_passed_over():
    routes = library_routes()
    routes["/movies/tmdb/999"] = {"data": {"id": 999, "collection": {"id": 1565}}}
    routes["/movies/999/sets"] = {"data": [summary(5, "Solo", 1)]}
    routes["/movie-set/5"] = {
        "data": {
            "movie": {
                "id": 999,
                "title": "Later Sequel",
                "year": 2030,
                "poster": {"id": "p", "extension": "png"},
                "backdrop": None,
            }
        }
    }
    client, session = _client(routes)

    result = fetch_title(client, "movie", "999")

    assert "/collection-set/28080" in session.calls
    assert list(yaml_parser.load(result.text)) == [999]


def test_a_removed_set_falls_through_to_the_next():
    routes = library_routes()
    routes["/movies/12244/sets"] = {
        "data": [summary(1, "Gone", 500), summary(33055, "Wikid82", 8)]
    }
    routes["/movie-set/1"] = FakeResponse(410)
    client, _ = _client(routes)

    assert "sets/33055" in fetch_title(client, "movie", "12244").text


# --- YAML shape ---------------------------------------------------------------


def test_movie_set_matches_the_shape_of_existing_files():
    client, _ = _client(library_routes())

    result = fetch_title(client, "movie", "12244")

    assert result.text.splitlines()[0] == (
        "12244: # 9 (2009) Poster by Wikid82 on MediUX. https://mediux.io/sets/33055"
    )
    assert yaml_parser.load(result.text) == {
        12244: {
            "url_poster": f"{IMG}ec1423c2-5f8e-4760-b2cb-d4933e951a85.jpg",
            "url_background": f"{IMG}9324947e-0a38-4058-8419-a329828e2757.jpg",
        }
    }
    assert result.ids == ["movie:12244"]
    assert result.key == "12244"


def test_collection_set_emits_every_movie_with_the_requested_one_first():
    client, _ = _client(library_routes())

    result = fetch_title(client, "movie", "1562")
    parsed = yaml_parser.load(result.text)

    assert list(parsed) == [1562, 170, 1100988, 1272837]
    assert "url_background" not in parsed[1272837]
    assert result.ids == ["movie:1562", "collection:1565"]
    assert SetURLExtractor().extract_set_urls(result.text) == {
        "https://mediux.io/sets/28080"
    }
    assert result.text.count("# ") == 4


def test_show_set_nests_seasons_and_episodes_under_the_tvdb_id():
    client, _ = _client(library_routes())

    result = fetch_title(client, "tv", "108545", tvdb_id="411959")
    parsed = yaml_parser.load(result.text)

    assert result.text.startswith(
        "411959: # TVDB id for 3 Body Problem. Set by willtong93 on MediUX. "
        "https://mediux.io/sets/15914"
    )
    season = parsed[411959]["seasons"][1]
    assert season["url_poster"] == f"{IMG}ad66dc95-0c81-4a45-afae-4a5bf91344f1.jpg"
    assert list(season["episodes"]) == list(range(1, 9))
    assert season["episodes"][1] == {
        "url_poster": f"{IMG}64ba0b05-78ad-4866-b20c-0af80062a6b3.jpg"
    }
    assert result.ids == ["show:108545"]


def test_absent_images_and_empty_seasons_are_omitted():
    detail = fixture("show-set_15914")
    show = detail["data"]["show"]
    image = show["seasons"][0]["poster"]
    show["poster"] = show["backdrop"] = None
    show["seasons"] = [
        {"seasonNumber": 0, "poster": None, "episodes": []},
        {
            "seasonNumber": 1,
            "poster": None,
            "episodes": [
                {"episodeNumber": 1, "titlecard": None},
                {"episodeNumber": 2, "titlecard": image},
            ],
        },
        {"seasonNumber": 2, "poster": image, "episodes": []},
    ]
    client, _ = _client(library_routes() | {"/show-set/15914": detail})

    parsed = yaml_parser.load(fetch_title(client, "tv", "108545").text)

    assert list(parsed[411959]) == ["seasons"]
    seasons = parsed[411959]["seasons"]
    assert list(seasons) == [1, 2]
    assert list(seasons[1]) == ["episodes"]
    assert list(seasons[1]["episodes"]) == [2]
    assert list(seasons[2]) == ["url_poster"]


@pytest.mark.parametrize(
    ("pipeline_tvdb", "mediux_tvdb", "key"),
    [("5", "411959", "5"), (None, "411959", "411959"), (None, None, "108545")],
)
def test_show_key_prefers_tvdb_and_falls_back_to_tmdb(pipeline_tvdb, mediux_tvdb, key):
    routes = library_routes()
    routes["/shows/tmdb/108545"] = {
        "data": {"id": 108545, "externalIds": {"tvdb": mediux_tvdb}}
    }
    client, _ = _client(routes)

    result = fetch_title(client, "tv", "108545", tvdb_id=pipeline_tvdb)

    assert result.key == key
    assert list(yaml_parser.load(result.text)) == [int(key)]
    label = "TMDB" if key == "108545" else "TVDB"
    assert f"# {label} id for 3 Body Problem." in result.text


def test_user_supplied_text_cannot_break_out_of_the_comment():
    detail = fixture("movie-set_33055")
    detail["data"]["movie"]["title"] = "9\nevil: true"
    detail["data"]["creator"]["username"] = "a\r\nb"
    client, _ = _client(library_routes() | {"/movie-set/33055": detail})

    text = fetch_title(client, "movie", "12244").text

    assert list(yaml_parser.load(text)) == [12244]
    assert "9 evil: true (2009) Poster by a b on MediUX." in text.splitlines()[0]


# --- error vs no sets -------------------------------------------------------


def test_unknown_title_has_no_text_and_nothing_to_watch():
    client, _ = _client({})

    result = fetch_title(client, "movie", "1")

    assert (result.text, result.ids) == (None, [])


def test_known_title_without_sets_is_still_watched():
    client, _ = _client(library_routes() | {"/movies/12244/sets": {"data": []}})

    result = fetch_title(client, "movie", "12244")

    assert (result.text, result.ids) == (None, ["movie:12244"])


@pytest.mark.parametrize(
    "path",
    [
        "/movies/tmdb/1562",
        "/movies/1562/sets",
        "/collections/1565/sets",
        "/collection-set/28080",
    ],
)
def test_a_failing_request_raises_instead_of_meaning_no_sets(path):
    client, _ = _client(library_routes() | {path: FakeResponse(500)})

    with pytest.raises(MediuxAPIError):
        fetch_title(client, "movie", "1562")


@pytest.mark.parametrize("domain", ["pro", "io"])
def test_set_urls_are_found_on_both_domains(domain):
    text = f"1: # x https://mediux.{domain}/sets/7\n"

    assert SetURLExtractor().extract_set_urls(text) == {
        f"https://mediux.{domain}/sets/7"
    }


def test_big_title_card_set_does_not_beat_a_better_liked_poster_set() -> None:
    # Real Family Guy figures: the card set wins on total only by having 423 images.
    cards = {"id": 20282, "downloadCount": 38687, "downloadAverage": 92}
    posters = {"id": 12456, "downloadCount": 4015, "downloadAverage": 161}

    ranked = rank_sets([("show-set", cards), ("show-set", posters)], [], [])

    assert _ids(ranked) == [12456, 20282]


def test_current_set_beats_popularity_but_not_a_preferred_user() -> None:
    popular = {"id": 1, "creator": {"username": "star"}, "downloadAverage": 900}
    current = {"id": 2, "creator": {"username": "mine"}, "downloadAverage": 1}
    candidates = [("show-set", popular), ("show-set", current)]

    assert _ids(rank_sets(candidates, [], [])) == [1, 2]
    assert _ids(rank_sets(candidates, [], [], current_set=2)) == [2, 1]
    assert _ids(rank_sets(candidates, ["star"], [], current_set=2)) == [1, 2]
