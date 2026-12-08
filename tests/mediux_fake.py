"""A stand-in for the MediUX HTTP session, answering from recorded responses."""

import json
from pathlib import Path
from typing import Any

import requests

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(
        self, status: int = 200, body: Any = None, headers: dict | None = None
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self._body = body

    def json(self) -> Any:
        if isinstance(self._body, str):
            raise requests.exceptions.JSONDecodeError("not json", self._body, 0)
        return self._body


class FakeSession:
    """Routes are path -> body dict, FakeResponse, exception, or a list queue."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = routes or {}
        self.calls: list[str] = []

    def get(self, url: str) -> FakeResponse:
        path = url.removeprefix("https://api.mediux.io")
        self.calls.append(path)
        answer = self.routes.get(path, FakeResponse(404))
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, FakeResponse):
            return answer
        return FakeResponse(200, answer)


def summary(
    set_id: int,
    user: str,
    downloads: int = 0,
    updated: str = "2025-01-01T00:00:00.000Z",
) -> dict:
    return {
        "id": set_id,
        "title": f"Set #{set_id}",
        "creator": {"username": user},
        "language": "en",
        "downloadCount": downloads,
        "updatedAt": updated,
    }


def feed(*entities: str, truncated: bool = False) -> dict:
    data = []
    for entity in entities:
        kind, _, number = entity.partition(":")
        data.append(
            {"kind": f"{kind}Set", "id": 1, "entity": {"kind": kind, "id": int(number)}}
        )
    return {"data": data, "meta": {"truncated": truncated}}


def library_routes() -> dict[str, Any]:
    """Three real titles: a movie set, a collection set and a show set."""
    return {
        "/movies/tmdb/12244": {"data": {"id": 12244, "collection": None}},
        "/movies/12244/sets": {"data": [summary(33055, "Wikid82", 8)]},
        "/movie-set/33055": fixture("movie-set_33055"),
        "/movies/tmdb/1562": {"data": {"id": 1562, "collection": {"id": 1565}}},
        "/movies/1562/sets": {"data": [summary(34585, "Rogue", 0)]},
        "/collections/1565/sets": {"data": [summary(28080, "Hikari", 589)]},
        "/collection-set/28080": fixture("collection-set_28080"),
        "/shows/tmdb/108545": {
            "data": {"id": 108545, "externalIds": {"tvdb": "411959"}}
        },
        "/shows/108545/sets": {"data": [summary(15914, "willtong93", 900)]},
        "/show-set/15914": fixture("show-set_15914"),
    }
