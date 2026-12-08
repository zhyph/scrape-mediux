"""Whole runs against a fake API and fake Plex discovery, writing real YAML."""

import copy
import json
from datetime import UTC, datetime

import pytest
from mediux_fake import FakeResponse, FakeSession, feed, library_routes, summary

from modules.base import FileSystemConstants
from modules.config import yaml_parser
from modules.orchestrator import run

WEBHOOK = "https://discord.com/api/webhooks/1234/sEcReT-hook"
ITEMS = [
    ("12244", "9", "tmdb_id", "movie"),
    ("1562", "28 Weeks Later", "tmdb_id", "movie"),
    ("108545", "3 Body Problem", "tmdb_id", "tv"),
    ("424242", "Unknown To MediUX", "tmdb_id", "movie"),
]
LIBRARY = {"movie": "Movies", "tv": "TV Shows"}


class World:
    """A temporary install: output folders, fake API, fake Plex, fake Discord."""

    def __init__(self, tmp_path, monkeypatch, mocker) -> None:
        self.root = tmp_path
        self.items = list(ITEMS)
        self.changed: list[str] = []
        self.routes = library_routes()
        self.session = FakeSession()
        self.messages: list[str] = []

        for name, value in (
            ("OUTPUT_DIR_DEFAULT", str(tmp_path)),
            ("KOMETA_DIR", str(tmp_path / "kometa")),
            ("BULK_FILE_PATH", str(tmp_path / "ppsh-bulk.txt")),
        ):
            monkeypatch.setattr(FileSystemConstants, name, value)
        monkeypatch.setattr("modules.mediux_api.MediuxClient.MIN_INTERVAL", 0)
        monkeypatch.setattr("modules.mediux_api.time.sleep", lambda _s: None)
        mocker.patch("modules.mediux_api.build_session", lambda: self.session)
        mocker.patch("modules.media_discovery.get_media_ids", self._discover)
        mocker.patch(
            "modules.tmdb_client.TMDBClient.fetch_tvdb_id_for_tv",
            return_value=("411959", True),
        )
        mocker.patch(
            "modules.external_services.DiscordNotifier.send_notification",
            lambda _self, webhook_url, message: (
                self.messages.append(message) or (True, None)
            ),
        )

    def _discover(self, **_kwargs):
        folder_map = {i[0]: [(LIBRARY[i[3]], i[3])] for i in self.items}
        return self.items, folder_map

    def run(self, **overrides) -> list[str]:
        """Run once and return the API paths requested (feeds excluded)."""
        today = datetime.now(UTC).date().toordinal()
        feeds = {
            f"/feeds/media-sets/{datetime.fromordinal(today - n).date()}": feed(
                *self.changed
            )
            for n in range(14)
        }
        self.session = FakeSession(feeds | self.routes)
        run(
            **{
                "api_key": "tmdb-key",
                "sonarr_api_key": None,
                "sonarr_endpoint": None,
                "plex_url": "http://plex.local:32400",
                "plex_token": "plex-sEcReT",
                "plex_libraries": ["Movies", "TV Shows"],
                "cache_dir": str(self.root),
                "discord_webhook_url_global": WEBHOOK,
            }
            | overrides
        )
        return [p for p in self.session.calls if not p.startswith("/feeds/")]

    def metadata(self, library: str) -> dict:
        path = self.root / "kometa" / f"{library}_data.yml"
        return yaml_parser.load(path.read_text())["metadata"]

    def state(self) -> dict:
        return json.loads((self.root / "sync_state.json").read_text())


@pytest.fixture
def world(tmp_path, monkeypatch, mocker) -> World:
    return World(tmp_path, monkeypatch, mocker)


def test_first_run_writes_yaml_and_the_next_run_fetches_nothing(world):
    world.run()

    assert sorted(world.metadata("movies")) == [170, 1562, 12244, 1100988, 1272837]
    assert list(world.metadata("tv_shows")) == [411959]
    assert len(world.metadata("tv_shows")[411959]["seasons"][1]["episodes"]) == 8
    text = (world.root / "kometa" / "movies_data.yml").read_text()
    assert "12244: # 9 (2009) Poster by Wikid82 on MediUX." in text
    assert (world.root / "ppsh-bulk.txt").read_text().splitlines() == [
        "https://mediux.io/sets/15914",
        "https://mediux.io/sets/28080",
        "https://mediux.io/sets/33055",
    ]
    assert world.state()["titles"]["movie:424242"]["found"] is False

    assert world.run() == []
    assert world.run() == []


def test_a_feed_change_refetches_only_that_ongoing_show(world):
    world.run()
    world.changed = ["show:108545", "movie:12244"]

    calls = world.run()

    # The movie is already in YAML, so a change to it is not followed.
    assert calls == ["/shows/tmdb/108545", "/shows/108545/sets", "/show-set/15914"]


def test_a_pruned_entry_is_fetched_again(world):
    world.run()
    from modules.file_manager import FileWriter

    FileWriter().prune_entries("TV Shows", {"411959"})

    assert "/show-set/15914" in world.run()
    assert list(world.metadata("tv_shows")) == [411959]


def test_show_keyed_by_the_mediux_tvdb_id_is_recognised_next_run(world, mocker):
    mocker.patch(
        "modules.tmdb_client.TMDBClient.fetch_tvdb_id_for_tv",
        return_value=(None, True),
    )
    world.run()
    assert list(world.metadata("tv_shows")) == [411959]

    assert world.run() == []


def test_process_all_and_disable_cache_ignore_records(world):
    world.run()
    before = (world.root / "sync_state.json").read_text()

    assert "/movie-set/33055" in world.run(process_all=True)
    assert "/movies/tmdb/424242" in world.run(disable_cache=True)
    (world.root / "sync_state.json").write_text(before)
    world.run(disable_cache=True)
    assert (world.root / "sync_state.json").read_text() == before


def test_clear_cache_deletes_the_state(world):
    world.run()

    assert "/movies/tmdb/424242" in world.run(clear_cache=True)


def test_direct_url_run_leaves_the_state_alone(world):
    world.run()
    before = (world.root / "sync_state.json").read_text()

    calls = world.run(mediux_url="https://mediux.io/shows/108545")

    assert "/show-set/15914" in calls
    assert (world.root / "sync_state.json").read_text() == before
    assert list(world.metadata("direct_url")) == [411959]


def test_one_failing_title_is_counted_and_retried_next_run(world):
    world.routes["/movie-set/33055"] = FakeResponse(500)

    world.run()

    assert 1562 in world.metadata("movies")
    assert 12244 not in world.metadata("movies")
    assert "movie:12244" not in world.state()["titles"]
    assert [m for m in world.messages if "1 of 4" in m]

    world.routes.update(library_routes())
    assert "/movie-set/33055" in world.run()
    assert 12244 in world.metadata("movies")


def test_a_failed_refetch_drops_the_record_so_the_change_is_not_lost(world):
    world.run()
    world.changed = ["show:108545"]
    world.routes["/shows/108545/sets"] = FakeResponse(500)
    world.run()
    world.changed = []
    world.routes.update(library_routes())

    assert "/show-set/15914" in world.run()


def test_repeated_failures_abort_the_run_and_keep_the_old_state(world):
    world.run()
    before = (world.root / "sync_state.json").read_text()
    world.items = [(str(n), f"Movie {n}", "tmdb_id", "movie") for n in range(1, 8)]
    world.routes = {f"/movies/tmdb/{n}": FakeResponse(500) for n in range(1, 8)}
    world.messages.clear()

    with pytest.raises(SystemExit):
        world.run()

    assert [p for p in world.session.calls if p.startswith("/movies/")] == [
        "/movies/tmdb/1",
        "/movies/tmdb/2",
        "/movies/tmdb/3",
    ]
    assert (world.root / "sync_state.json").read_text() == before
    assert len(world.messages) == 1


def test_skipped_titles_do_not_reset_the_failure_streak(world):
    world.run()
    failing = [(str(n), f"Movie {n}", "tmdb_id", "movie") for n in range(1, 5)]
    skipped = ITEMS[0]  # already in YAML
    world.items = [x for item in failing for x in (item, skipped)]
    world.routes = {f"/movies/tmdb/{n}": FakeResponse(500) for n in range(1, 5)}

    with pytest.raises(SystemExit):
        world.run()

    assert "/movies/tmdb/4" not in world.session.calls


def test_failed_yaml_write_leaves_no_state(world, mocker):
    mocker.patch(
        "modules.file_manager.FileWriter.write_data_to_files",
        side_effect=OSError("disk full"),
    )

    with pytest.raises(OSError):
        world.run()

    assert not (world.root / "sync_state.json").exists()


def test_unserializable_output_fails_the_run_and_leaves_no_state(world, mocker):
    mocker.patch("modules.base.YAMLService.dump_to_string", return_value=None)

    with pytest.raises(RuntimeError):
        world.run()

    assert not (world.root / "sync_state.json").exists()


def test_collection_set_filtering_never_writes_the_internal_marker(world):
    # 1272837 has only a poster, so removing posters empties that sibling.
    world.run(remove_paths=["url_poster"])

    assert (
        "_filtered_empty_"
        not in (world.root / "kometa" / "movies_data.yml").read_text()
    )
    assert 1272837 not in world.metadata("movies")


def test_requested_title_emptied_by_filtering_is_kept_as_empty(world):
    world.items = [("1272837", "Bone Temple", "tmdb_id", "movie")]
    world.routes["/movies/tmdb/1272837"] = {
        "data": {"id": 1272837, "collection": {"id": 1565}}
    }
    world.routes["/movies/1272837/sets"] = {"data": [summary(1, "x")]}

    world.run(remove_paths=["url_poster"])

    assert world.metadata("movies")[1272837] == {}
    assert (
        "_filtered_empty_"
        not in (world.root / "kometa" / "movies_data.yml").read_text()
    )


# --- failure notifications ----------------------------------------------------


def _only_message(world) -> str:
    assert len(world.messages) == 1, world.messages
    message = world.messages[0]
    for secret in ("plex-sEcReT", "sEcReT-hook", "tmdb-key", "://"):
        assert secret not in message
    return message


def test_discovery_failure_notifies_once_without_secrets(world, mocker):
    mocker.patch(
        "modules.media_discovery.get_media_ids",
        side_effect=ConnectionError(
            "GET http://plex.local:32400/library?X-Plex-Token=plex-sEcReT failed; "
            "Max retries exceeded with url: /api/webhooks/1234/sEcReT-hook?k=tmdb-key"
        ),
    )

    with pytest.raises(SystemExit):
        world.run()

    message = _only_message(world)
    assert "run failed" in message
    assert "Media discovery failed" in message


def test_zero_plex_items_notifies(world):
    world.items = []

    with pytest.raises(SystemExit):
        world.run()

    assert "zero media items" in _only_message(world)


def test_setup_failure_notifies(world, mocker):
    mocker.patch(
        "modules.orchestrator._setup_phase", side_effect=PermissionError("read-only")
    )

    with pytest.raises(PermissionError):
        world.run()

    assert "PermissionError: read-only" in _only_message(world)


def test_fatal_api_error_before_processing_notifies(world, mocker):
    mocker.patch("modules.sync_state.SyncState.load", side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        world.run()

    assert "RuntimeError: boom" in _only_message(world)


def test_state_write_failure_notifies(world, mocker):
    mocker.patch("modules.sync_state.SyncState.save", side_effect=OSError("ro"))

    with pytest.raises(OSError):
        world.run()

    failures = [m for m in world.messages if "run failed" in m]
    assert len(failures) == 1


def test_abort_with_no_updates_notifies_once(world):
    world.routes = {
        path: FakeResponse(500)
        for path in ("/movies/tmdb/12244", "/movies/tmdb/1562", "/shows/tmdb/108545")
    }

    with pytest.raises(SystemExit):
        world.run()

    assert "consecutive" in _only_message(world)


def test_abort_with_updates_sends_the_titles_and_one_failure(world):
    world.items = [ITEMS[0]] + [
        (str(n), f"Movie {n}", "tmdb_id", "movie") for n in range(1, 4)
    ]
    world.routes |= {f"/movies/tmdb/{n}": FakeResponse(500) for n in range(1, 4)}

    with pytest.raises(SystemExit):
        world.run()

    assert len(world.messages) == 2
    assert len([m for m in world.messages if "run failed" in m]) == 1
    assert len([m for m in world.messages if "- 9 (TMDB: 12244)" in m]) == 1
    assert len([m for m in world.messages if "consecutive" in m]) == 1


def test_output_write_failure_notifies(world, mocker):
    mocker.patch(
        "modules.file_manager.FileWriter.write_data_to_files",
        side_effect=OSError("disk full"),
    )

    with pytest.raises(OSError):
        world.run()

    assert "OSError: disk full" in _only_message(world)


def test_a_clean_run_sends_no_failure_message(world):
    world.run()

    assert len(world.messages) == 1
    assert "failed" not in world.messages[0]


@pytest.mark.parametrize("signal_name", ["ctrl_c", "shutdown"])
@pytest.mark.parametrize("during", ["discovery", "processing"])
def test_interrupts_send_nothing(world, mocker, signal_name, during):
    from modules.scheduler import _ShutdownRequested

    interrupt = (
        KeyboardInterrupt() if signal_name == "ctrl_c" else _ShutdownRequested(15)
    )
    if during == "discovery":
        mocker.patch("modules.media_discovery.get_media_ids", side_effect=interrupt)
    else:
        # The first title is collected before the signal arrives.
        world.routes["/movies/tmdb/1562"] = interrupt

    with pytest.raises(type(interrupt)):
        world.run()

    assert world.messages == []
    assert not (world.root / "sync_state.json").exists()


def test_a_failing_notification_does_not_mask_the_error(world, mocker):
    mocker.patch(
        "modules.external_services.DiscordNotifier.send_notification",
        side_effect=ValueError("discord broke"),
    )
    mocker.patch(
        "modules.orchestrator._setup_phase", side_effect=PermissionError("read-only")
    )

    with pytest.raises(PermissionError):
        world.run()


def _entry(world, key: int) -> str:
    text = (world.root / "kometa" / "movies_data.yml").read_text()
    return text.split(f"  {key}:", 1)[1].split("\n  1", 1)[0]


@pytest.mark.parametrize("keep", [False, True])
def test_keep_current_set_decides_whether_an_entry_follows_popularity(world, keep):
    world.run()
    poster = world.metadata("movies")[12244]["url_poster"]
    image = poster.rsplit("/", 1)[-1].split(".")[0]
    newer = copy.deepcopy(world.routes["/movie-set/33055"])
    newer["data"]["id"] = 999
    newer["data"]["movie"]["poster"] = {"id": "newer-image", "extension": "jpg"}
    world.routes["/movie-set/999"] = newer
    world.routes["/movies/12244/sets"] = {
        "data": [summary(33055, "Wikid82", 8), summary(999, "star", 900)]
    }
    world.routes[f"/assets/{image}"] = {"data": {"set": {"id": 33055}}}

    world.run(process_all=True, keep_current_set=keep)

    winner = "33055" if keep else "999"
    assert ("newer-image" in world.metadata("movies")[12244]["url_poster"]) != keep
    # The comment must name the set the images now come from.
    assert f"/sets/{winner}" in _entry(world, 12244)


@pytest.mark.parametrize("keep", [False, True])
def test_keep_current_set_leaves_existing_collection_siblings(world, keep):
    world.run()
    path = world.root / "kometa" / "movies_data.yml"
    data = yaml_parser.load(path.read_text())
    data["metadata"][170]["url_poster"] = "https://example.invalid/hand-picked.jpg"
    del data["metadata"][1562]
    with path.open("w") as handle:
        yaml_parser.dump(data, handle)
    world.items = [i for i in world.items if i[0] == "1562"]

    world.run(keep_current_set=keep)

    sibling = world.metadata("movies")[170]["url_poster"]
    assert ("hand-picked" in sibling) == keep
    assert 1562 in world.metadata("movies")


def test_a_run_moves_old_links_before_deciding_what_to_skip(world):
    kometa = world.root / "kometa"
    kometa.mkdir(parents=True, exist_ok=True)
    image = "ec1423c2-5f8e-4760-b2cb-d4933e951a85"
    (kometa / "movies_data.yml").write_text(
        "metadata:\n  12244: # 9 (2009) Poster by Wikid82 on MediUX. "
        f"https://mediux.pro/sets/33055\n    url_poster: https://api.mediux.pro/assets/{image}\n"
    )

    world.run()

    # The movie was already in the file, so only the migration can have done this.
    assert world.metadata("movies")[12244]["url_poster"].startswith(
        "https://img.mediux.io/assets/original/"
    )
