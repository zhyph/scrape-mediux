"""What gets fetched: the state file and the change feed."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from mediux_fake import FakeResponse, FakeSession, feed

from modules.mediux_api import MediuxClient
from modules.sync_state import SyncState

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
TODAY = NOW.date()


def _day(back: int) -> str:
    return (TODAY - timedelta(days=back)).isoformat()


def _write(path, titles: dict, synced_back: int = 1) -> None:
    path.write_text(json.dumps({"synced": _day(synced_back), "titles": titles}))


def _record(found: bool, ids=("show:1",), checked_back: int = 1) -> dict:
    return {
        "found": found,
        "ids": list(ids),
        "checked": _day(checked_back),
        "key": "9",
    }


def _load(path, routes=None, *, process_all=False, now=NOW) -> SyncState:
    if routes is None:
        routes = {f"/feeds/media-sets/{_day(n)}": feed() for n in range(14)}
    client = MediuxClient(FakeSession(routes))
    client.MIN_INTERVAL = 0
    state = SyncState(str(path), now)
    state.load(client, process_all)
    return state


@pytest.mark.parametrize(
    ("found", "present", "skipped"),
    [
        (True, [True], True),
        (False, [False], True),
        (True, [False], False),
        (False, [True], False),
        (True, [True, True], True),
        (True, [True, False], False),
        (False, [False, False], True),
        (False, [False, True], False),
        (True, [], False),
    ],
)
def test_found_must_agree_with_the_yaml(tmp_path, found, present, skipped):
    _write(tmp_path / "s.json", {"tv:1": _record(found)})

    assert _load(tmp_path / "s.json").should_skip("tv:1", present) is skipped


def test_title_without_a_record_is_fetched(tmp_path):
    _write(tmp_path / "s.json", {})

    assert not _load(tmp_path / "s.json").should_skip("tv:1", [False])


@pytest.mark.parametrize("changed_day", [0, 1, 3])
def test_a_feed_change_since_the_last_sync_refetches(tmp_path, changed_day):
    _write(
        tmp_path / "s.json",
        {"movie:2": _record(True, ("movie:2", "collection:5"))},
        synced_back=3,
    )
    routes = {f"/feeds/media-sets/{_day(n)}": feed() for n in range(4)}
    routes[f"/feeds/media-sets/{_day(changed_day)}"] = feed("collection:5")

    state = _load(tmp_path / "s.json", routes)

    assert not state.should_skip("movie:2", [True])


def test_changes_to_other_titles_do_not_refetch(tmp_path):
    _write(tmp_path / "s.json", {"tv:1": _record(True)})
    routes = {
        f"/feeds/media-sets/{_day(0)}": feed("show:2", "movie:1", "collection:1"),
        f"/feeds/media-sets/{_day(1)}": feed(),
    }

    assert _load(tmp_path / "s.json", routes).should_skip("tv:1", [True])


@pytest.mark.parametrize(("synced_back", "skipped"), [(13, True), (14, False)])
def test_a_sync_older_than_the_feed_ignores_every_record(
    tmp_path, synced_back, skipped
):
    _write(tmp_path / "s.json", {"tv:1": _record(True)}, synced_back=synced_back)

    assert _load(tmp_path / "s.json").should_skip("tv:1", [True]) is skipped


@pytest.mark.parametrize(
    "bad",
    [
        feed(truncated=True),
        FakeResponse(404),
        FakeResponse(500),
        {"data": [], "meta": None},
    ],
)
def test_an_incomplete_feed_ignores_every_record(tmp_path, bad):
    _write(tmp_path / "s.json", {"tv:1": _record(True)})
    routes = {
        f"/feeds/media-sets/{_day(0)}": feed(),
        f"/feeds/media-sets/{_day(1)}": bad,
    }

    assert not _load(tmp_path / "s.json", routes).should_skip("tv:1", [True])


@pytest.mark.parametrize(("checked_back", "skipped"), [(6, True), (7, False)])
def test_unknown_titles_expire_after_a_week(tmp_path, checked_back, skipped):
    _write(
        tmp_path / "s.json",
        {"tv:1": _record(False, ids=(), checked_back=checked_back)},
    )

    assert _load(tmp_path / "s.json").should_skip("tv:1", [False]) is skipped


def test_process_all_ignores_records(tmp_path):
    _write(tmp_path / "s.json", {"tv:1": _record(True)})

    state = _load(tmp_path / "s.json", process_all=True)

    assert not state.should_skip("tv:1", [True])


@pytest.mark.parametrize("content", ["{", "[]", '{"synced": 3, "titles": 1}'])
def test_a_damaged_state_file_is_ignored(tmp_path, content):
    (tmp_path / "s.json").write_text(content)

    assert not _load(tmp_path / "s.json").should_skip("tv:1", [True])


def test_save_keeps_only_what_this_run_confirmed(tmp_path):
    path = tmp_path / "s.json"
    _write(path, {"tv:1": _record(True), "tv:2": _record(True)})
    state = _load(path)

    assert state.should_skip("tv:1", [True])
    state.remember("tv:3", found=False, ids=[], key="3")
    state.save()

    saved = json.loads(path.read_text())
    # tv:2 was not looked at, so the new sync date must not vouch for it.
    assert sorted(saved["titles"]) == ["tv:1", "tv:3"]
    assert saved["synced"] == _day(0)
    assert saved["titles"]["tv:1"]["checked"] == _day(1)
    assert saved["titles"]["tv:3"] == {
        "found": False,
        "ids": [],
        "checked": _day(0),
        "key": "3",
    }


def test_sync_date_allows_for_the_feed_running_behind(tmp_path):
    state = _load(tmp_path / "s.json", now=datetime(2026, 12, 8, 0, 30, tzinfo=UTC))

    state.save()

    assert json.loads((tmp_path / "s.json").read_text())["synced"] == "2026-12-07"


def test_without_a_path_nothing_is_read_or_written(tmp_path):
    session = FakeSession()
    state = SyncState(None, NOW)

    state.load(MediuxClient(session), process_all=False)
    state.remember("tv:1", found=True, ids=["show:1"], key="1")
    state.save()

    assert not state.should_skip("tv:1", [True])
    assert session.calls == []
    assert list(tmp_path.iterdir()) == []
