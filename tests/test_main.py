"""Regression test ensuring --copy_only mode doesn't require Mediux/Plex credentials."""

import json
import sys

import pytest

import main as main_module
from modules.config import ConfigManager
from modules.file_manager import FileWriter


def test_copy_only_mode_skips_credential_validation(tmp_path, monkeypatch, mocker):
    """--copy_only only copies existing local output files and needs no
    Mediux/Plex credentials, so validate_config (which requires api_key,
    username, password, nickname) must not run for this mode."""
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({}))
    output_dir = tmp_path / "out"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            "--config_path",
            str(config_file),
            "--copy_only",
            "--output_dir",
            str(output_dir),
        ],
    )

    validate_mock = mocker.patch.object(ConfigManager, "validate_config")
    mocker.patch.object(FileWriter, "_copy_to_output_dir")

    with pytest.raises(SystemExit) as exc_info:
        main_module.main()

    assert exc_info.value.code == 0
    validate_mock.assert_not_called()


def test_one_shot_run_propagates_a_failure_exit_code(tmp_path, monkeypatch, mocker):
    """A one-shot (non-cron) run must exit non-zero when the run bailed out.
    orchestrator._exit_with_error raises SystemExit; swallowing or rewriting
    it in main() would make a failed run look like a clean success to Docker
    restart policies, cron wrappers and CI."""
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "api_key": "tmdb-key",
                "username": "user",
                "password": "pass",
                "nickname": "nick",
            }
        )
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            "--config_path",
            str(config_file),
            "--output_dir",
            str(tmp_path / "out"),
            "--cache_dir",
            str(tmp_path / "cache"),
        ],
    )
    (tmp_path / "cache").mkdir()

    mocker.patch.object(ConfigManager, "setup_logging")
    mocker.patch.object(ConfigManager, "validate_config")
    run_mock = mocker.patch.object(main_module, "run", side_effect=SystemExit(3))

    with pytest.raises(SystemExit) as exc_info:
        main_module.main()

    # The exact code is preserved, not flattened to a generic 1 (or to 0).
    assert exc_info.value.code == 3
    run_mock.assert_called_once()


def test_one_shot_run_exits_zero_on_success(tmp_path, monkeypatch, mocker):
    """Counterpart to the test above: a clean run must still exit 0."""
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "api_key": "tmdb-key",
                "username": "user",
                "password": "pass",
                "nickname": "nick",
            }
        )
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            "--config_path",
            str(config_file),
            "--output_dir",
            str(tmp_path / "out"),
            "--cache_dir",
            str(tmp_path / "cache"),
        ],
    )
    (tmp_path / "cache").mkdir()

    mocker.patch.object(ConfigManager, "setup_logging")
    mocker.patch.object(ConfigManager, "validate_config")
    mocker.patch.object(main_module, "run")

    main_module.main()


def test_one_shot_run_installs_shutdown_handlers(mocker):
    """
    A one-shot (non-cron) run had no signal handling, so SIGTERM killed the
    process outright: run()'s finally never executed, nothing reached
    out/kometa, and chromedriver was orphaned holding the profile's
    SingletonLock, breaking the next launch. Observed live on 2026-08-25.
    """
    import main as main_module

    installed = mocker.patch(
        "modules.scheduler._install_shutdown_handlers", return_value={}
    )
    restored = mocker.patch("modules.scheduler._restore_shutdown_handlers")
    mocker.patch.object(main_module, "run")
    mocker.patch.object(main_module, "schedule_run")

    cm = mocker.patch.object(main_module, "ConfigManager").return_value
    cm.parse_arguments_and_load_config.return_value = _settings_without_cron()

    main_module.main()

    assert installed.called, "one-shot runs must install SIGINT/SIGTERM handlers"
    assert restored.called, "handlers must be restored afterwards"


def _settings_without_cron():
    """Minimal settings for a one-shot run."""
    keys = [
        "api_key",
        "username",
        "password",
        "profile_path",
        "nickname",
        "sonarr_api_key",
        "sonarr_endpoint",
        "config_path",
        "output_dir",
        "headless",
        "process_all",
        "chromedriver_path",
        "reset_removed_posters",
        "retry_on_yaml_failure",
        "preferred_users",
        "excluded_users",
        "disable_season_fix",
        "remove_paths",
    ]
    settings = dict.fromkeys(keys, "x")
    settings["cron_expression"] = None
    settings["copy_only"] = False
    settings["output_dir"] = None
    settings["tz"] = None
    return settings
