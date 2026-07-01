"""Regression tests for YAML filtering correctness in media_processing.py."""

from modules.data_processor import DataComparisonEngine
from modules.media_processing import MediaProcessingPipeline


def test_perform_yaml_filtering_handles_fully_filtered_media():
    """When remove_paths strips every field, the pipeline must route through
    the filtered-empty handler (not silently treat the marker as real
    comparable content)."""
    pipeline = MediaProcessingPipeline()
    comparison_engine = DataComparisonEngine()
    parsed_yaml = {"613": {"title": "Show Name"}}

    final_yaml_data, new_comparable_content = pipeline._perform_yaml_filtering(
        parsed_yaml=parsed_yaml,
        media_name="Show Name",
        tmdb_id="613",
        new_raw_yaml="613:\n  title: Show Name\n",
        comparison_engine=comparison_engine,
        media_type="movie",
        tvdb_id_for_tv=None,
        remove_paths=["title"],
    )

    assert new_comparable_content is None
    assert "Filtered empty by remove_paths" in final_yaml_data
