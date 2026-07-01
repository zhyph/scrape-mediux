"""Regression tests for orchestrator.py error-reporting consistency."""

import types

import pytest
from selenium.common.exceptions import WebDriverException

import modules.orchestrator as orchestrator_module


def test_discover_media_phase_routes_generic_error_through_logger(mocker):
    """All error paths in _discover_media_phase should report through the
    module logger, not fall back to a bare stderr print with no message."""
    mocker.patch(
        "modules.media_discovery.get_media_ids",
        side_effect=RuntimeError("boom"),
    )
    exit_mock = mocker.patch(
        "modules.orchestrator._exit_with_error", side_effect=SystemExit(1)
    )

    with pytest.raises(SystemExit):
        orchestrator_module._discover_media_phase(
            mediux_url=None,
            plex_url="http://plex.local",
            plex_token="token",
            plex_libraries=["Movies"],
        )

    exit_mock.assert_called_once()
    args, kwargs = exit_mock.call_args
    passed_logger = kwargs.get("log") if "log" in kwargs else (
        args[1] if len(args) > 1 else None
    )
    assert passed_logger is orchestrator_module.logger


def test_cleanup_phase_summary_uses_logger_not_print(mocker, caplog, capsys):
    """The final-results summary mixed bare print() with logger.info() for no
    apparent reason, inconsistent with the rest of the module's logging."""
    mocker.patch("modules.file_manager.FileWriter.write_data_to_files")
    context = types.SimpleNamespace(
        updated_titles_list=[("Movie A", "613", "613", "movie")],
        fixed_titles_list=[],
        new_data={},
    )

    with caplog.at_level("INFO"):
        orchestrator_module._cleanup_phase(
            context=context,
            cache_manager=mocker.MagicMock(),
            intelligent_cache_manager=None,
            output_dir_global=None,
            discord_webhook_url_global=None,
            media_ids_to_process=[],
            webdriver_manager=mocker.MagicMock(),
            duration=1.0,
        )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert any("Movie A" in record.getMessage() for record in caplog.records)


def test_process_media_phase_recovers_from_webdriver_crash_and_continues(mocker):
    """A browser-level crash (e.g. Chrome's 'tab crashed') on one item must not
    abort the remaining items in the batch - it should trigger the same
    driver-reinit/relogin recovery used for timeouts and move on."""
    process_mock = mocker.patch(
        "modules.media_processing.process_single_media_item",
        side_effect=[WebDriverException("tab crashed"), None],
    )
    webdriver_manager = mocker.MagicMock()
    login_manager = mocker.MagicMock()

    orchestrator_module._process_media_phase(
        media_ids_to_process=[
            ("111", "Show A", "tmdb_id", "tv"),
            ("222", "Show B", "tmdb_id", "tv"),
        ],
        folder_map_for_media={},
        config=mocker.MagicMock(),
        context=mocker.MagicMock(),
        webdriver_manager=webdriver_manager,
        login_manager=login_manager,
        headless=True,
        profile_path=None,
        chromedriver_path=None,
        username="user",
        password="pass",
        nickname="nick",
    )

    assert process_mock.call_count == 2
    webdriver_manager.safe_quit_driver.assert_called_once()
    webdriver_manager.init_driver.assert_called_once()
    login_manager.login.assert_called_once()
