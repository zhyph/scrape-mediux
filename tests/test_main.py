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
