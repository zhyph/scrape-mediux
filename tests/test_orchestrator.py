"""Regression tests for orchestrator.py error-reporting consistency."""

import types

import pytest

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
            duration=1.0,
        )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert any("Movie A" in record.getMessage() for record in caplog.records)


def _failure_context():
    return types.SimpleNamespace(
        updated_titles_list=[("Undone", "TVDB: 357847", "80752", "tv")],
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
            duration=12.5,
            success=False,
            failure_reason="MediuxAPIError: tab crashed",
        )

    messages = [record.getMessage() for record in caplog.records]
    assert not any("completed successfully" in message for message in messages)
    assert any(
        record.levelname == "ERROR"
        and "did not complete successfully" in record.getMessage()
        and "tab crashed" in record.getMessage()
        for record in caplog.records
    )

    # The title list does not repeat the failure; run() sends that on its own.
    notifier.send_notification.assert_called_once()
    sent_message = notifier.send_notification.call_args.kwargs["message"]
    assert sent_message.startswith("Titles updated before the run stopped:")
    assert "tab crashed" not in sent_message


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
            duration=12.5,
        )

    assert any(
        "completed successfully" in record.getMessage() for record in caplog.records
    )
    sent_message = notifier.send_notification.call_args.kwargs["message"]
    assert sent_message.startswith("Newly processed/updated titles:")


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
        abort_reason="3 consecutive items failed",
    )

    assert result.succeeded is False
    assert result.abort_reason


@pytest.mark.parametrize(
    "url",
    ["https://mediux.io/sets/33055", "https://mediux.io/boxsets/1", "https://x.io/a"],
)
def test_only_title_urls_are_accepted_as_a_direct_url(url):
    """A set id read as a TMDB id would fetch an unrelated title."""
    with pytest.raises(ValueError):
        orchestrator_module.parse_mediux_url(url)


def test_direct_url_media_types():
    assert orchestrator_module.parse_mediux_url("https://mediux.pro/movies/5")[3] == (
        "movie"
    )
    assert orchestrator_module.parse_mediux_url("https://mediux.io/shows/5")[3] == "tv"


def test_rate_limited_failure_notification_is_resent(mocker):
    sleep = mocker.patch("modules.orchestrator.time.sleep")
    send = mocker.patch(
        "modules.external_services.DiscordNotifier.send_notification",
        side_effect=[(False, 3), (True, None)],
    )

    orchestrator_module._notify_problem("https://discord.com/api/webhooks/1/a", "x")

    sleep.assert_called_once_with(3)
    assert send.call_count == 2
