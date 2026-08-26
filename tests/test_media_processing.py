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
    mocker.patch.object(MediuxScraper, "scrape_mediux", return_value=wrong_title_yaml)

    pipeline = MediaProcessingPipeline()

    with caplog.at_level("WARNING"):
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
    # Mediux content is user-submitted: a set attached to the wrong title is
    # bad upstream data, not a script failure, so it must not log at ERROR.
    assert [r.levelname for r in caplog.records if "762509" in r.getMessage()] == [
        "WARNING"
    ]


def test_scrape_and_process_keeps_tv_show_when_no_tvdb_id_is_available(
    mocker, caplog, mediux_tv_yaml_tvdb_keyed
):
    """MediUX keys TV poster sets by TVDB ID, but the scraper only has a TVDB
    ID when Sonarr is configured AND knows the show. With no TVDB ID the
    expected key fell back to the TMDB ID, so the mismatch check compared a
    TVDB-keyed document against a TMDB ID and rejected EVERY TV show - the
    whole TV half of the run silently produced nothing.

    With no trustworthy ID to verify against, the key check must be skipped
    and the content kept."""
    from modules.scraper import MediuxScraper

    mocker.patch.object(
        MediuxScraper, "scrape_mediux", return_value=mediux_tv_yaml_tvdb_keyed
    )

    pipeline = MediaProcessingPipeline()

    with caplog.at_level("INFO"):
        result = pipeline._scrape_and_process_mediux_data(
            tmdb_id="80752",  # TMDB ID for Undone; MediUX keyed it 357847 (TVDB)
            media_type="tv",
            media_name="Undone",
            retry_on_yaml_failure=False,
            preferred_users=None,
            excluded_users=None,
            disable_season_fix=False,
            tvdb_id_for_tv=None,  # Sonarr unconfigured / did not know the show
            fixed_titles_list=[],
            config=mocker.MagicMock(mediux_url=None),
        )

    assert result is not None
    assert "357847:" in result
    assert "https://mediux.pro/sets/28373" in result
    assert any(
        "skipping the top-level key verification" in record.getMessage()
        for record in caplog.records
    )


def test_scrape_and_process_still_rejects_wrong_tv_show_when_tvdb_id_is_known(
    mocker, caplog, mediux_tv_yaml_tvdb_keyed
):
    """The relaxation above must not weaken the real check: when a TVDB ID IS
    available it is trustworthy, so a document keyed for a different show is
    still rejected."""
    from modules.scraper import MediuxScraper

    mocker.patch.object(
        MediuxScraper, "scrape_mediux", return_value=mediux_tv_yaml_tvdb_keyed
    )

    pipeline = MediaProcessingPipeline()

    with caplog.at_level("WARNING"):
        result = pipeline._scrape_and_process_mediux_data(
            tmdb_id="80752",
            media_type="tv",
            media_name="Undone",
            retry_on_yaml_failure=False,
            preferred_users=None,
            excluded_users=None,
            disable_season_fix=False,
            tvdb_id_for_tv="999999",  # Sonarr says this show is TVDB 999999
            fixed_titles_list=[],
            config=mocker.MagicMock(mediux_url=None),
        )

    assert result is None
    assert any("357847" in record.getMessage() for record in caplog.records)
    assert [r.levelname for r in caplog.records if "357847" in r.getMessage()] == [
        "WARNING"
    ]


def test_filtered_empty_marker_is_written_as_an_empty_mapping_not_a_null():
    """The filtered-empty placeholder is merged straight into the Kometa
    metadata mapping. Emitting a bare `<id>:` re-parses as {id: None}, and
    dict.update() then writes that null over whatever good metadata the file
    already held for that ID. It must serialize as an explicit empty
    mapping."""
    from modules.config import yaml_parser

    pipeline = MediaProcessingPipeline()

    final_yaml_data, comparable = pipeline._handle_filtered_empty_case(
        parsed_yaml={"80752": {"url_poster": "https://api.mediux.pro/assets/a"}},
        media_name="Undone",
        tmdb_id="80752",
    )

    assert comparable is None
    # The key round-trips as an int, which is what file_manager merges into
    # the metadata mapping.
    reparsed = yaml_parser.load(final_yaml_data)
    assert reparsed[80752] is not None
    assert reparsed[80752] == {}


def test_no_tvdb_id_records_the_show_for_the_run_summary(mocker, caplog):
    """With no TVDB ID both the mismatch gate and the comparison engine's
    expected-key check are off, so a foreign poster set is accepted and stored
    under that foreign key - and because key_for_log is None for such a show,
    _get_existing_yaml_data can never find the bogus entry again. The user has
    to be told the check was skipped, not just at INFO in the middle of the
    log."""
    from modules.scraper import MediuxScraper

    mocker.patch.object(
        MediuxScraper,
        "scrape_mediux",
        return_value="123456: # https://mediux.pro/sets/28373\n  url_poster: https://api.mediux.pro/assets/8c7d0b6e\n",
    )

    pipeline = MediaProcessingPipeline()
    unverified: list[tuple[str, str]] = []

    with caplog.at_level("WARNING"):
        result = pipeline._scrape_and_process_mediux_data(
            tmdb_id="999",
            media_type="tv",
            media_name="Foo",
            retry_on_yaml_failure=False,
            preferred_users=None,
            excluded_users=None,
            disable_season_fix=False,
            tvdb_id_for_tv=None,
            fixed_titles_list=[],
            config=mocker.MagicMock(mediux_url=None),
            unverified_titles_list=unverified,
        )

    assert result is not None
    assert unverified == [("Foo", "999")]
    assert any(record.levelname == "WARNING" for record in caplog.records)


def test_tvdb_id_is_resolved_from_tmdb_when_sonarr_has_none(mocker):
    """
    Mediux keys TV sets by TVDB ID. Sonarr is optional, and without a TVDB ID
    the "wrong title's poster set" check has to be skipped entirely, so a
    foreign set would be accepted for every user not running Sonarr. TMDB's
    external_ids endpoint is a second source. It must be resolved in
    _check_sonarr_status so the scrape gate, the comparison gate and the log
    labels all receive the same value.
    """
    from modules.media_processing import MediaProcessingPipeline, ServiceFactory

    tmdb_client = mocker.MagicMock()
    tmdb_client.fetch_tvdb_id_for_tv.return_value = ("421069", True)
    mocker.patch.object(ServiceFactory, "get_tmdb_client", return_value=tmdb_client)

    tvdb_id, ended = MediaProcessingPipeline()._check_sonarr_status(
        media_type="tv",
        media_name="OSHI NO KO",
        tmdb_id="203737",
        sonarr_api_key=None,
        sonarr_endpoint=None,
        api_key="k",
    )

    tmdb_client.fetch_tvdb_id_for_tv.assert_called_once_with("203737")
    assert tvdb_id == "421069"
    assert ended is None


def test_tmdb_is_not_queried_when_sonarr_already_supplied_a_tvdb_id(mocker):
    """Sonarr stays the primary source; no redundant TMDB call."""
    from modules.media_processing import MediaProcessingPipeline, ServiceFactory

    sonarr = mocker.MagicMock()
    sonarr.check_series_status.return_value = ("999999", True)
    mocker.patch("modules.external_services.SonarrClient", return_value=sonarr)
    tmdb_client = mocker.MagicMock()
    mocker.patch.object(ServiceFactory, "get_tmdb_client", return_value=tmdb_client)

    tvdb_id, ended = MediaProcessingPipeline()._check_sonarr_status(
        media_type="tv",
        media_name="OSHI NO KO",
        tmdb_id="203737",
        sonarr_api_key="key",
        sonarr_endpoint="http://sonarr",
        api_key="k",
    )

    assert tvdb_id == "999999"
    assert ended is True
    tmdb_client.fetch_tvdb_id_for_tv.assert_not_called()


def test_unreachable_tmdb_leaves_the_tvdb_id_unresolved(mocker, caplog):
    """An inconclusive lookup must not invent an ID, and must say so."""
    from modules.media_processing import MediaProcessingPipeline, ServiceFactory

    tmdb_client = mocker.MagicMock()
    tmdb_client.fetch_tvdb_id_for_tv.return_value = (None, False)
    mocker.patch.object(ServiceFactory, "get_tmdb_client", return_value=tmdb_client)

    with caplog.at_level("WARNING"):
        tvdb_id, _ = MediaProcessingPipeline()._check_sonarr_status(
            media_type="tv",
            media_name="OSHI NO KO",
            tmdb_id="203737",
            sonarr_api_key=None,
            sonarr_endpoint=None,
            api_key="k",
        )

    assert tvdb_id is None
    assert any("Could not reach TMDB" in r.getMessage() for r in caplog.records)


def test_movies_never_trigger_a_tvdb_lookup(mocker):
    """Movies are keyed by TMDB ID; no external_ids call belongs here."""
    from modules.media_processing import MediaProcessingPipeline, ServiceFactory

    tmdb_client = mocker.MagicMock()
    mocker.patch.object(ServiceFactory, "get_tmdb_client", return_value=tmdb_client)

    tvdb_id, _ = MediaProcessingPipeline()._check_sonarr_status(
        media_type="movie",
        media_name="Alien",
        tmdb_id="348",
        sonarr_api_key=None,
        sonarr_endpoint=None,
        api_key="k",
    )

    assert tvdb_id is None
    tmdb_client.fetch_tvdb_id_for_tv.assert_not_called()


def test_legacy_tmdb_keyed_tv_entry_is_still_found_after_the_tvdb_upgrade():
    """
    Installs without Sonarr stored TV entries under the TMDB ID, because no
    TVDB ID was available. Now that TMDB's external_ids supplies one, looking
    only under the TVDB ID would miss every pre-existing entry: each show would
    be re-scraped and re-written under a new key while the old TMDB-keyed entry
    lingered forever, since the writer merges and never removes.
    """
    from modules.media_processing import MediaProcessingPipeline

    folder_bulk_data = {"TV Shows": {"metadata": {"203737": "legacy: entry\n"}}}
    old, found, key = MediaProcessingPipeline()._get_existing_yaml_data(
        media_type="tv",
        tvdb_id_for_tv="421069",  # newly resolved via TMDB
        tmdb_id="203737",  # what the entry was stored under
        media_id_from_folder="203737",
        folder_map_for_media={"203737": [("TV Shows", "tv")]},
        folder_bulk_data=folder_bulk_data,
    )

    assert found is True, "the legacy TMDB-keyed entry must still be found"
    assert old == "legacy: entry\n"
    assert key == "421069", "the canonical key stays the TVDB ID"


def test_tvdb_keyed_entry_is_preferred_over_a_legacy_tmdb_one():
    """When both exist, the canonical TVDB-keyed entry wins."""
    from modules.media_processing import MediaProcessingPipeline

    folder_bulk_data = {
        "TV Shows": {
            "metadata": {"203737": "legacy: entry\n", "421069": "current: entry\n"}
        }
    }
    old, found, _ = MediaProcessingPipeline()._get_existing_yaml_data(
        media_type="tv",
        tvdb_id_for_tv="421069",
        tmdb_id="203737",
        media_id_from_folder="203737",
        folder_map_for_media={"203737": [("TV Shows", "tv")]},
        folder_bulk_data=folder_bulk_data,
    )

    assert found is True
    assert old == "current: entry\n"


def test_movies_are_not_looked_up_under_a_tvdb_key():
    """Movies are TMDB-keyed only; no legacy fallback applies."""
    from modules.media_processing import MediaProcessingPipeline

    folder_bulk_data = {"Movies": {"metadata": {"348": "alien: entry\n"}}}
    old, found, key = MediaProcessingPipeline()._get_existing_yaml_data(
        media_type="movie",
        tvdb_id_for_tv=None,
        tmdb_id="348",
        media_id_from_folder="348",
        folder_map_for_media={"348": [("Movies", "movie")]},
        folder_bulk_data=folder_bulk_data,
    )
    assert found is True
    assert old == "alien: entry\n"
    assert key == "348"
