"""Regression tests for file_manager.py data merge/write behavior."""

import pytest

from modules import file_manager
from modules.base import FileSystemConstants, YAMLService
from modules.file_manager import FileWriter
from modules.media_processing import MediaProcessingPipeline


def test_update_data_file_warns_on_metadata_key_collision(
    tmp_path, monkeypatch, caplog
):
    """When two items being merged into the same Kometa YAML file share a
    top-level metadata key, the second silently overwrote the first with no
    warning. Collisions should at least be logged so data loss is visible."""
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path))

    writer = FileWriter()
    data_to_write = {
        "item1": "613:\n  title: Movie One\n",
        "item2": "613:\n  title: Movie Two (overwrites item1)\n",
    }
    existing_urls = set()

    with caplog.at_level("WARNING"):
        writer._update_data_file("Movies", data_to_write, existing_urls)

    assert any("613" in record.getMessage() for record in caplog.records)


def test_update_data_file_does_not_warn_when_refreshing_existing_entry(
    tmp_path, monkeypatch, caplog
):
    """Re-scraping an item already present in the on-disk file (the normal
    case on every re-run) must not be flagged as a collision - only two
    different items in the *same* run mapping to the same key should warn."""
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path))

    writer = FileWriter()
    existing_urls = set()

    # First run: write an entry for key 613, simulating a prior scrape.
    writer._update_data_file(
        "Movies", {"item1": "613:\n  title: Movie One\n"}, existing_urls
    )

    with caplog.at_level("WARNING"):
        # Second run: refresh the same key with new content.
        writer._update_data_file(
            "Movies", {"item1": "613:\n  title: Movie One Updated\n"}, existing_urls
        )

    assert not any("613" in record.getMessage() for record in caplog.records)


def test_atomic_write_leaves_existing_file_intact_when_the_write_fails(tmp_path):
    """A truncate-then-write (`open(path, "w")`) destroys the file the moment
    it opens: if the write then fails - full disk, an encoding error, a crash -
    the accumulated Kometa metadata is gone and has to be rebuilt by a full
    re-scrape. The write must go to a temporary file and only be moved into
    place once it has fully succeeded."""
    target = tmp_path / "movies_data.yml"
    original = (
        "metadata:\n"
        "  603:\n"
        "    url_poster: https://api.mediux.pro/assets/aa11bb22\n"
        "  604:\n"
        "    url_poster: https://api.mediux.pro/assets/bb22cc33\n"
    )
    target.write_text(original, encoding="utf-8")

    # A lone surrogate cannot be encoded as UTF-8, so the write fails *after*
    # the destination would already have been truncated by the old code path.
    with pytest.raises(UnicodeEncodeError):
        file_manager._atomic_write_text(str(target), "metadata:\n  603: '\ud800'\n")

    assert target.read_text(encoding="utf-8") == original
    # The failed attempt must not leave its scratch file behind either.
    assert [p.name for p in tmp_path.iterdir()] == ["movies_data.yml"]


def test_update_data_file_does_not_destroy_existing_data_on_write_failure(
    tmp_path, monkeypatch, mocker
):
    """The same guarantee through the real merge path: a serialization/write
    failure must leave the previous _data.yml exactly as it was."""
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path))

    writer = FileWriter()
    writer._update_data_file(
        "Movies",
        {"item1": "603:\n  url_poster: https://api.mediux.pro/assets/aa11bb22\n"},
        set(),
    )
    data_file = tmp_path / "movies_data.yml"
    original = data_file.read_text(encoding="utf-8")
    assert "aa11bb22" in original

    mocker.patch.object(
        writer.yaml_service,
        "dump_to_string",
        return_value="metadata:\n  603: '\ud800'\n",
    )

    with pytest.raises(UnicodeEncodeError):
        writer._update_data_file(
            "Movies",
            {"item1": "603:\n  url_poster: https://api.mediux.pro/assets/cc33dd44\n"},
            set(),
        )

    assert data_file.read_text(encoding="utf-8") == original


def test_update_data_file_does_not_write_a_null_over_existing_metadata(
    tmp_path, monkeypatch
):
    """The filtered-empty placeholder is merged straight into the metadata
    mapping. A bare `<id>:` parses as {id: None}, so dict.update() writes a
    null over the entry - which both loses that title's data and makes Kometa
    reject the whole file. It must merge as an empty mapping instead."""
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path))

    writer = FileWriter()
    writer._update_data_file(
        "Shows",
        {
            "item1": (
                "80752:\n"
                "  url_poster: https://api.mediux.pro/assets/8c7d0b6e\n"
                "  seasons:\n"
                "    1:\n"
                "      url_poster: https://api.mediux.pro/assets/9f3c2d61\n"
            ),
            "item2": "95396:\n  url_poster: https://api.mediux.pro/assets/aa11bb22\n",
        },
        set(),
    )

    pipeline = MediaProcessingPipeline()
    filtered_empty_yaml, _ = pipeline._handle_filtered_empty_case(
        parsed_yaml={"80752": {"url_poster": "https://api.mediux.pro/assets/8c7d0b6e"}},
        media_name="Undone",
        tmdb_id="80752",
    )

    writer._update_data_file("Shows", {"item1": filtered_empty_yaml}, set())

    written = YAMLService().load_from_string(
        (tmp_path / "shows_data.yml").read_text(encoding="utf-8")
    )
    assert written["metadata"][80752] is not None
    assert written["metadata"][80752] == {}
    # The unrelated entry must survive the merge untouched.
    assert (
        written["metadata"][95396]["url_poster"]
        == "https://api.mediux.pro/assets/aa11bb22"
    )


def test_untouched_existing_entries_are_not_reported_as_removable(
    tmp_path, monkeypatch, caplog
):
    """The pipeline deliberately skips every movie already present in the
    Kometa file, so those items never reach `new_data`. Diffing the on-disk
    keys against the keys written this run therefore reports almost the whole
    library as "not seen in this run", and telling the user to delete them
    destroys good data. It must not be a WARNING and must not recommend
    removal."""
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path))

    writer = FileWriter()
    # A realistically sized pre-existing library.
    existing = {
        1000 + i: {
            "url_poster": f"https://api.mediux.pro/assets/{1000 + i:08x}",
        }
        for i in range(500)
    }
    (tmp_path / "movies_data.yml").write_text(
        YAMLService().dump_to_string({"metadata": existing}), encoding="utf-8"
    )

    with caplog.at_level("WARNING"):
        writer._update_data_file(
            "Movies",
            {
                "9999": (
                    "9999:\n"
                    "  url_poster: https://api.mediux.pro/assets/deadbeef "
                    "# https://mediux.pro/sets/99\n"
                )
            },
            set(),
        )

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "Remove them manually" not in messages
    assert "not seen in this run" not in messages

    # The pre-existing entries are still on disk, untouched.
    written = YAMLService().load_from_string(
        (tmp_path / "movies_data.yml").read_text(encoding="utf-8")
    )
    assert len(written["metadata"]) == 501
    assert (
        written["metadata"][1000]["url_poster"]
        == "https://api.mediux.pro/assets/000003e8"
    )


def test_identical_collection_set_content_is_not_a_collision(tmp_path, mocker):
    """
    A Mediux collection set lists every media ID it covers, so two items in
    one run legitimately carry the same keys with identical content. The
    2026-08-25 live run produced 232 warnings for exactly this. Only
    differing content is a real collision.
    """
    from modules.base import FileSystemConstants
    from modules.file_manager import FileWriter

    shared = (
        "70981: # Prometheus\n"
        "  url_poster: https://example.invalid/a.jpg\n"
        "126889: # Alien Covenant\n"
        "  url_poster: https://example.invalid/b.jpg\n"
    )
    mocker.patch.object(FileSystemConstants, "KOMETA_DIR", str(tmp_path))
    writer = FileWriter()
    warn = mocker.patch.object(writer.logger, "warning")

    writer._update_data_file(
        folder_name="Movies",
        data_to_write={"126889": shared, "70981": shared},
        existing_urls_set=set(),
    )

    collisions = [
        c for c in warn.call_args_list if "Overwriting metadata key" in str(c)
    ]
    assert collisions == [], f"identical content must not warn, got: {collisions}"


def test_differing_content_for_the_same_key_still_warns(tmp_path, mocker):
    """The genuine collision - same key, different data - must still be loud."""
    from modules.base import FileSystemConstants
    from modules.file_manager import FileWriter

    first = "70981: # Prometheus\n  url_poster: https://example.invalid/a.jpg\n"
    second = (
        "70981: # Prometheus\n  url_poster: https://example.invalid/DIFFERENT.jpg\n"
    )
    mocker.patch.object(FileSystemConstants, "KOMETA_DIR", str(tmp_path))
    writer = FileWriter()
    warn = mocker.patch.object(writer.logger, "warning")

    writer._update_data_file(
        folder_name="Movies",
        data_to_write={"126889": first, "70981": second},
        existing_urls_set=set(),
    )

    collisions = [
        c for c in warn.call_args_list if "Overwriting metadata key" in str(c)
    ]
    assert collisions, "a real content collision must still warn"


def test_a_refused_file_does_not_stop_the_others(tmp_path, monkeypatch, mocker):
    monkeypatch.setattr(FileSystemConstants, "KOMETA_DIR", str(tmp_path / "kometa"))
    monkeypatch.setattr(
        FileSystemConstants, "BULK_FILE_PATH", str(tmp_path / "ppsh-bulk.txt")
    )
    dump = YAMLService.dump_to_string
    mocker.patch.object(
        YAMLService,
        "dump_to_string",
        lambda self, data: None if 1 in data["metadata"] else dump(self, data),
    )

    with pytest.raises(RuntimeError, match="first_data.yml"):
        FileWriter().write_data_to_files(
            {"First": {"1": "1:\n  a: b\n"}, "Second": {"2": "2:\n  a: b\n"}}, None
        )

    assert (tmp_path / "kometa" / "second_data.yml").exists()
    assert (tmp_path / "ppsh-bulk.txt").exists()
