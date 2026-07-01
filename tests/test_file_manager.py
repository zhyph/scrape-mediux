"""Regression tests for file_manager.py data merge/write behavior."""

from modules.base import FileSystemConstants
from modules.file_manager import FileWriter


def test_update_data_file_warns_on_metadata_key_collision(tmp_path, monkeypatch, caplog):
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
