"""Regression tests for YAML filtering correctness in data_processor.py."""

from modules.data_processor import (
    DataComparisonEngine,
    YAMLDataFilter,
    YAMLStructureProcessor,
)


def test_detect_mismatched_top_level_key_flags_wrong_title():
    """MediUX has been observed serving a completely different title's poster
    set on a media item's page (e.g. a sequel/prequel). A non-null top-level
    key that doesn't match the requested ID must be flagged so the caller can
    skip it instead of writing the wrong title's data to Kometa."""
    processor = YAMLStructureProcessor()
    yaml_string = (
        "  762509: # Mufasa: The Lion King (2024) Poster by someone on MediUX.\n"
        "    url_poster: https://example.com/poster.jpg\n"
    )

    result = processor.detect_mismatched_top_level_key(
        yaml_string=yaml_string, expected_id="420818"
    )

    assert result is not None
    actual_key, comment = result
    assert actual_key == "762509"
    assert "Mufasa" in comment


def test_detect_mismatched_top_level_key_ignores_matching_key():
    """A top-level key that matches the expected ID is correct data and must
    not be flagged."""
    processor = YAMLStructureProcessor()
    yaml_string = "420818:\n  url_poster: https://example.com/poster.jpg\n"

    result = processor.detect_mismatched_top_level_key(
        yaml_string=yaml_string, expected_id="420818"
    )

    assert result is None


def test_detect_mismatched_top_level_key_ignores_null_key():
    """A null top-level key is handled separately by remap_null_top_level_key
    (the content is legitimately correct, just missing a label) and must not
    be flagged as a mismatch here."""
    processor = YAMLStructureProcessor()
    yaml_string = "null:\n  url_poster: https://example.com/poster.jpg\n"

    result = processor.detect_mismatched_top_level_key(
        yaml_string=yaml_string, expected_id="420818"
    )

    assert result is None


def test_filter_yaml_data_by_paths_marks_fully_filtered_media_as_empty():
    """When remove_paths strips every field for a media ID, the result should
    carry the `_filtered_empty_` marker nested under that media ID's key."""
    filter_engine = YAMLDataFilter()
    yaml_data = {"613": {"title": "Show Name"}}

    result = filter_engine.filter_yaml_data_by_paths(
        yaml_data=yaml_data, remove_paths=["title"]
    )

    assert result == {"613": {"_filtered_empty_": True}}


def test_filter_yaml_data_by_paths_preserves_emptied_season_as_placeholder():
    """A season that survives in name but loses all its fields to filtering
    should remain in the output as an empty placeholder ({}), not vanish
    entirely, when sibling seasons still have content (matches the explicit
    'preserve it even if empty' comment in filter_recursive)."""
    filter_engine = YAMLDataFilter()
    yaml_data = {
        "613": {
            "seasons": {
                "1": {"title": "keep me"},
                "2": {"url_poster": "http://example.com/poster.jpg"},
            }
        }
    }

    result = filter_engine.filter_yaml_data_by_paths(
        yaml_data=yaml_data, remove_paths=["seasons.*.url_poster"]
    )

    assert result == {
        "613": {"seasons": {"1": {"title": "keep me"}, "2": {}}}
    }


def test_extract_comparable_content_returns_none_for_fully_filtered_media(caplog):
    """The comparison engine must detect the `_filtered_empty_` marker (nested
    one level under the media ID key) and return None instead of silently
    passing the marker dict through as if it were real comparable content."""
    raw_yaml = "613:\n  title: Show Name\n"
    engine = DataComparisonEngine()

    with caplog.at_level("INFO"):
        result = engine.extract_comparable_content_from_scraped_yaml(
            raw_yaml_data=raw_yaml,
            media_name="Show Name",
            media_type="movie",
            tmdb_id="613",
            tvdb_id_for_tv=None,
            remove_paths=["title"],
        )

    assert result is None
    assert any(
        "marked as filtered empty" in record.message for record in caplog.records
    )
