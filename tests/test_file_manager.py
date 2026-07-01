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
