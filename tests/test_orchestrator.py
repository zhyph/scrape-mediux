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
    passed_logger = (
        kwargs.get("log") if "log" in kwargs else (args[1] if len(args) > 1 else None)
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
    driver-reinit/relogin recovery used for timeouts and move on.

    The item that crashed the browser is retried once after the recovery
    (three process calls for two items: the crash, the retry, then item two),
    because the crash says nothing about that item and dropping it silently
    loses a title from the run."""
    process_mock = mocker.patch(
        "modules.media_processing.process_single_media_item",
        side_effect=[WebDriverException("tab crashed"), None, None],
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

    assert process_mock.call_count == 3
    # The retry must re-run the item that crashed, not skip ahead.
    assert process_mock.call_args_list[0] == process_mock.call_args_list[1]
    webdriver_manager.safe_quit_driver.assert_called_once()
    webdriver_manager.init_driver.assert_called_once()
    login_manager.login.assert_called_once()


def _failure_context():
    return types.SimpleNamespace(
        updated_titles_list=[("Undone", "TVDB: 357847", "80752", "tv")],
        fixed_titles_list=[],
        new_data={},
    )


def test_cleanup_phase_does_not_claim_success_when_the_run_failed(mocker, caplog):
    """_cleanup_phase runs from a finally block, so it executes on the failure
    path too. Logging "completed successfully" and sending the normal Discord
    summary there tells the user a run that died halfway through was fine,
    and the partial Kometa output looks authoritative."""
    mocker.patch("modules.file_manager.FileWriter.write_data_to_files")
    notifier = mocker.MagicMock()
    notifier.send_notification.return_value = (True, None)
    mocker.patch("modules.external_services.DiscordNotifier", return_value=notifier)

    with caplog.at_level("INFO"):
        orchestrator_module._cleanup_phase(
            context=_failure_context(),
            cache_manager=mocker.MagicMock(),
            intelligent_cache_manager=None,
            output_dir_global=None,
            discord_webhook_url_global="https://discord.com/api/webhooks/1/abc",
            media_ids_to_process=[("80752", "Undone", "tmdb_id", "tv")],
            webdriver_manager=mocker.MagicMock(),
            duration=12.5,
            success=False,
            failure_reason="WebDriverException: tab crashed",
        )

    messages = [record.getMessage() for record in caplog.records]
    assert not any("completed successfully" in message for message in messages)
    assert any(
        record.levelname == "ERROR"
        and "did not complete successfully" in record.getMessage()
        and "tab crashed" in record.getMessage()
        for record in caplog.records
    )

    notifier.send_notification.assert_called_once()
    sent_message = notifier.send_notification.call_args.kwargs["message"]
    assert "did not complete successfully" in sent_message
    assert "tab crashed" in sent_message


def test_cleanup_phase_still_reports_success_on_a_clean_run(mocker, caplog):
    """The counterpart to the test above: a run that completed must still get
    the success banner and the plain Discord summary."""
    mocker.patch("modules.file_manager.FileWriter.write_data_to_files")
    notifier = mocker.MagicMock()
    notifier.send_notification.return_value = (True, None)
    mocker.patch("modules.external_services.DiscordNotifier", return_value=notifier)

    with caplog.at_level("INFO"):
        orchestrator_module._cleanup_phase(
            context=_failure_context(),
            cache_manager=mocker.MagicMock(),
            intelligent_cache_manager=None,
            output_dir_global=None,
            discord_webhook_url_global="https://discord.com/api/webhooks/1/abc",
            media_ids_to_process=[("80752", "Undone", "tmdb_id", "tv")],
            webdriver_manager=mocker.MagicMock(),
            duration=12.5,
        )

    assert any(
        "completed successfully" in record.getMessage() for record in caplog.records
    )
    sent_message = notifier.send_notification.call_args.kwargs["message"]
    assert "did not complete successfully" not in sent_message


def test_cleanup_phase_writes_collected_data_even_when_the_run_failed(mocker):
    """Reporting the failure must not come at the cost of throwing away the
    items that were already scraped before it."""
    write_mock = mocker.patch("modules.file_manager.FileWriter.write_data_to_files")
    mocker.patch("modules.external_services.DiscordNotifier")

    orchestrator_module._cleanup_phase(
        context=_failure_context(),
        cache_manager=mocker.MagicMock(),
        intelligent_cache_manager=None,
        output_dir_global=None,
        discord_webhook_url_global=None,
        media_ids_to_process=[],
        webdriver_manager=mocker.MagicMock(),
        duration=1.0,
        success=False,
        failure_reason="RuntimeError: boom",
    )

    write_mock.assert_called_once()


def test_a_few_dropped_items_do_not_mark_the_whole_run_as_failed():
    """A 2000-title run where one page crashes the tab twice is a complete run,
    not a failed one. Deriving `succeeded` from `failed == 0` gave it an ERROR
    banner and a "did not complete successfully" Discord message while 1999
    titles had been scraped and written normally."""
    result = orchestrator_module.MediaProcessingResult(
        processed=1999, failed=1, aborted=False
    )

    assert result.succeeded is True


def test_an_aborted_phase_is_still_a_failed_run():
    """Giving up on the remaining items is the case the failure banner exists
    for, and it must keep reporting failure."""
    result = orchestrator_module.MediaProcessingResult(
        processed=12,
        failed=1,
        aborted=True,
        abort_reason="the WebDriver could not be recovered",
    )

    assert result.succeeded is False
    assert result.abort_reason


def test_unverified_key_shows_are_surfaced_in_the_run_summary(mocker, caplog):
    """A TV show scraped without a TVDB ID skips the mismatched-key rejection
    entirely, so a foreign poster set would be accepted silently. The summary
    has to say so, otherwise a user without Sonarr never learns the check is
    off."""
    mocker.patch("modules.file_manager.FileWriter.write_data_to_files")
    context = types.SimpleNamespace(
        updated_titles_list=[],
        fixed_titles_list=[],
        new_data={},
        unverified_key_titles_list=[("Undone", "80752")],
    )

    with caplog.at_level("WARNING"):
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

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "without top-level key verification" in messages
    assert "Undone" in messages
    assert "80752" in messages


def test_cleanup_phase_tolerates_a_context_without_the_unverified_list(mocker):
    """The summary must not explode on a context that predates the attribute."""
    mocker.patch("modules.file_manager.FileWriter.write_data_to_files")
    context = types.SimpleNamespace(
        updated_titles_list=[], fixed_titles_list=[], new_data={}
    )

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
