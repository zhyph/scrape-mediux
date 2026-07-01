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


def test_scrape_and_process_mediux_data_skips_wrong_title_content(mocker, caplog):
    """MediUX has been observed serving a completely different title's poster
    set on a media item's page (e.g. Mufasa: The Lion King's set showing up
    on The Lion King's page). This must be rejected (returns None) rather
    than written to Kometa under the wrong title's label."""
    from modules.scraper import MediuxScraper

    wrong_title_yaml = (
        "  762509: # Mufasa: The Lion King (2024) Poster by someone on MediUX.\n"
        "    url_poster: https://example.com/poster.jpg\n"
    )
    mocker.patch.object(
        MediuxScraper, "scrape_mediux", return_value=wrong_title_yaml
    )

    pipeline = MediaProcessingPipeline()

    with caplog.at_level("ERROR"):
        result = pipeline._scrape_and_process_mediux_data(
            tmdb_id="420818",
            media_type="movie",
            media_name="The Lion King",
            retry_on_yaml_failure=False,
            preferred_users=None,
            excluded_users=None,
            disable_season_fix=False,
            tvdb_id_for_tv=None,
            fixed_titles_list=[],
            config=mocker.MagicMock(mediux_url=None),
        )

    assert result is None
    assert any("762509" in record.getMessage() for record in caplog.records)
