"""Regression tests for ConfigManager's multi-source config resolution."""

import json

from modules.config import ConfigManager, sanitize_for_logging


def test_create_argument_parser_defaults_bool_flags_to_none():
    """Flags resolved via _resolve_config_value's CLI > env > file > default
    priority must default to None (not False) when omitted from the command
    line. A False default is indistinguishable from "explicitly passed
    --flag=false", so env var / config.json values for these flags would be
    silently ignored otherwise."""
    config_manager = ConfigManager()
    parser = config_manager.create_argument_parser()
    args = parser.parse_args([])

    assert args.copy_only is None
    assert args.disable_season_fix is None
    assert args.disable_cache is None
    assert args.clear_cache is None


def test_resolve_config_value_falls_through_to_default_when_nothing_is_set(
    monkeypatch,
):
    """With no CLI flag, no env var and no config.json entry, the hardcoded
    default is what must come back."""
    monkeypatch.delenv("CLEAR_CACHE", raising=False)
    config_manager = ConfigManager()
    parser = config_manager.create_argument_parser()
    args = parser.parse_args([])

    result = config_manager._resolve_config_value(
        arg_val=args.clear_cache,
        env_var_name="CLEAR_CACHE",
        config_key="clear_cache",
        file_config={},
        default_val=False,
        is_bool=True,
    )

    assert result is False


def test_resolve_config_value_env_var_used_when_cli_flag_omitted(monkeypatch):
    """The documented precedence is CLI > env > config.json > default. With
    the flag absent from the command line, the env var must win over both the
    config file value and the default."""
    monkeypatch.setenv("CLEAR_CACHE", "true")
    config_manager = ConfigManager()
    parser = config_manager.create_argument_parser()
    args = parser.parse_args([])

    result = config_manager._resolve_config_value(
        arg_val=args.clear_cache,
        env_var_name="CLEAR_CACHE",
        config_key="clear_cache",
        file_config={"clear_cache": False},
        default_val=False,
        is_bool=True,
    )

    assert result is True


def test_resolve_config_value_cli_flag_beats_env_var(monkeypatch):
    """And an explicit CLI flag must still beat the env var."""
    monkeypatch.setenv("HEADLESS", "false")
    config_manager = ConfigManager()

    result = config_manager._resolve_config_value(
        arg_val=True,
        env_var_name="HEADLESS",
        config_key="headless",
        file_config={"headless": False},
        default_val=False,
        is_bool=True,
    )

    assert result is True


def test_resolve_config_value_ignores_an_unparseable_bool_env_var(monkeypatch, caplog):
    """An env var that is not a recognised boolean spelling used to be read as
    False, silently overriding a config.json value with the opposite of what
    the file says. It must warn and fall through instead."""
    monkeypatch.setenv("HEADLESS", "maybe")
    config_manager = ConfigManager()

    with caplog.at_level("WARNING"):
        result = config_manager._resolve_config_value(
            arg_val=None,
            env_var_name="HEADLESS",
            config_key="headless",
            file_config={"headless": True},
            default_val=False,
            is_bool=True,
        )

    assert result is True
    assert any("maybe" in record.getMessage() for record in caplog.records)


def test_resolve_config_value_parses_json_env_var(monkeypatch):
    """namespace_configs is documented as a JSON string when sourced from an
    env var, but downstream code (CacheManager) expects a dict. Without
    parsing, a dict-typed call like `.get()` on the raw string raises
    AttributeError."""
    monkeypatch.setenv("NAMESPACE_CONFIGS", json.dumps({"tmdb": {"ttl": 60}}))
    config_manager = ConfigManager()

    result = config_manager._resolve_config_value(
        arg_val=None,
        env_var_name="NAMESPACE_CONFIGS",
        config_key="namespace_configs",
        file_config={},
        default_val=None,
        is_json=True,
    )

    assert result == {"tmdb": {"ttl": 60}}


def test_sanitize_for_logging_redacts_a_webhook_under_an_unexpected_key():
    """The sanitizer used to match a fixed list of exact key names, so a
    renamed or "disabled" copy of a secret - the real-world case being
    `discord_webhook_url_a` - was written to the console and to
    scrape-mediux.log verbatim."""
    webhook = "https://discord.com/api/webhooks/1234567890/AbCdEfGhIjKlMnOpQrStUvWx"
    sanitized = sanitize_for_logging(
        {
            "discord_webhook_url_a": webhook,
            "some_unrelated_field": webhook,
            "output_dir": "/out",
            "headless": True,
            "max_cache_size": 1000,
        }
    )

    assert sanitized["discord_webhook_url_a"] == "[REDACTED]"
    # Redacted on the value's shape alone, whatever the key is called.
    assert sanitized["some_unrelated_field"] == "[REDACTED]"
    # Benign values must survive, or the debug dump becomes useless.
    assert sanitized["output_dir"] == "/out"
    assert sanitized["headless"] is True
    assert sanitized["max_cache_size"] == 1000


def test_sanitize_for_logging_redacts_nested_and_listed_secrets():
    """Recursion matters: namespace_configs and similar nested structures are
    dumped whole, so a secret one level down must not escape."""
    sanitized = sanitize_for_logging(
        {
            "plex": {
                "plex_token": "sk-9f3c2d617a454b8e8d213c6f0a9b4e52",  # gitleaks:allow
                "plex_libraries": ["Movies", "TV Shows"],
            },
            "webhooks": [
                "https://discord.com/api/webhooks/42/ZzYyXxWwVvUuTtSsRrQqPpOoNn"
            ],
            "notes": [
                "nothing secret here",
                "https://discord.com/api/webhooks/43/QqWwEeRrTtYyUuIiOoPpAaSsDd",
            ],
        }
    )

    assert sanitized["plex"]["plex_token"] == "[REDACTED]"
    # A sensitive key name redacts its whole subtree.
    assert sanitized["webhooks"] == "[REDACTED]"
    # A list under a benign key is walked item by item.
    assert sanitized["notes"] == ["nothing secret here", "[REDACTED]"]
    # Non-secret nested values stay readable.
    assert sanitized["plex"]["plex_libraries"] == ["Movies", "TV Shows"]


def test_load_config_file_does_not_log_a_webhook_url(tmp_path, caplog):
    """End-to-end through the actual call site: nothing that reaches the log
    handlers may contain the live webhook."""
    webhook = "https://discord.com/api/webhooks/1234567890/AbCdEfGhIjKlMnOpQrStUvWx"
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "discord_webhook_url_a": webhook,
                "plex_token": "sk-9f3c2d617a454b8e8d213c6f0a9b4e52",  # gitleaks:allow
                "output_dir": "/out",
            }
        )
    )

    config_manager = ConfigManager()
    with caplog.at_level("DEBUG"):
        loaded = config_manager.load_config_file(str(config_file))

    # The value itself is returned untouched - only the log is redacted.
    assert loaded["discord_webhook_url_a"] == webhook
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert webhook not in logged
    assert "9f3c2d617a454b8e8d213c6f0a9b4e52" not in logged
    assert "[REDACTED]" in logged


def test_blank_profile_path_in_config_file_does_not_become_slash_profile(monkeypatch):
    """config.example.json ships `"profile_path": ""`. Treating an empty string
    as "not provided" made the resolver fall through to a hardcoded "/profile"
    default, so a local (non-Docker) install launched Chrome with
    --user-data-dir=/profile - a path an unprivileged user cannot create at the
    filesystem root. The container gets /profile from PROFILE_PATH in the
    Dockerfile instead, so the resolved value here must stay empty."""
    monkeypatch.delenv("PROFILE_PATH", raising=False)
    config_manager = ConfigManager()

    result = config_manager._resolve_config_value(
        arg_val=None,
        env_var_name="PROFILE_PATH",
        config_key="profile_path",
        file_config={"profile_path": ""},
    )

    assert result is None
    # scraper.setup_chrome_options gates --user-data-dir on truthiness.
    assert not result


def test_profile_path_still_honours_the_container_env_var(monkeypatch):
    """The Docker image sets PROFILE_PATH=/profile, which must still win over
    the blank placeholder in the bundled config.example.json."""
    monkeypatch.setenv("PROFILE_PATH", "/profile")
    config_manager = ConfigManager()

    result = config_manager._resolve_config_value(
        arg_val=None,
        env_var_name="PROFILE_PATH",
        config_key="profile_path",
        file_config={"profile_path": ""},
    )

    assert result == "/profile"


def _resolve_profile_path(tmp_path, monkeypatch, file_config, argv_extra=()):
    """Resolve profile_path the way main.py does, from a given config.json."""
    import json

    from modules.config import ConfigManager

    base = {
        "api_key": "k",
        "username": "u",
        "password": "p",
        "nickname": "n",
        "plex_url": "http://x",
        "plex_token": "t",
        "plex_libraries": ["Movies"],
    }
    base.update(file_config)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(base))
    monkeypatch.delenv("PROFILE_PATH", raising=False)
    monkeypatch.setattr("sys.argv", ["main.py", "--config_path", str(cfg), *argv_extra])
    return ConfigManager().parse_arguments_and_load_config()["profile_path"]


def test_legacy_install_without_profile_path_keeps_the_old_default(
    tmp_path, monkeypatch
):
    """
    The profile directory holds the user's logged-in Mediux session. An install
    that never set profile_path has always resolved to '/profile'; resolving to
    None instead silently drops the session and forces a login every run.
    """
    assert _resolve_profile_path(tmp_path, monkeypatch, {}) == "/profile"


def test_blank_profile_path_does_not_promote_to_the_default(tmp_path, monkeypatch):
    """
    config.example.json ships `"profile_path": ""`, which has always meant "no
    profile directory". Treating it as unset would point an unprivileged local
    install at /profile, which it cannot create.
    """
    result = _resolve_profile_path(tmp_path, monkeypatch, {"profile_path": ""})
    assert result == ""
    assert not result, "must be falsy so no --user-data-dir flag is added"


def test_explicit_profile_path_still_wins(tmp_path, monkeypatch):
    """A configured path must be used verbatim."""
    assert (
        _resolve_profile_path(tmp_path, monkeypatch, {"profile_path": "./profile"})
        == "./profile"
    )


def _resolve(tmp_path, monkeypatch, file_config, argv_extra=(), env=None):
    import json

    from modules.config import ConfigManager

    base = {
        "api_key": "k",
        "username": "u",
        "password": "p",
        "nickname": "n",
        "plex_url": "http://x",
        "plex_token": "t",
        "plex_libraries": ["Movies"],
    }
    base.update(file_config)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(base))
    for var in ("OUT_DIR", "CACHE_DIR"):
        monkeypatch.delenv(var, raising=False)
    for k, v in (env or {}).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("sys.argv", ["main.py", "--config_path", str(cfg), *argv_extra])
    return ConfigManager().parse_arguments_and_load_config()


def test_out_dir_defaults_to_the_historical_location(tmp_path, monkeypatch):
    """An install that never sets out_dir must keep writing to ./out."""
    settings = _resolve(tmp_path, monkeypatch, {})
    assert settings["out_dir"] == "./out"
    assert settings["cache_dir"] == "./out"


def test_cache_dir_defaults_to_out_dir(tmp_path, monkeypatch):
    """The cache lives under the working directory unless told otherwise."""
    settings = _resolve(tmp_path, monkeypatch, {"out_dir": "/srv/mediux"})
    assert settings["cache_dir"] == "/srv/mediux"


def test_explicit_cache_dir_still_overrides_out_dir(tmp_path, monkeypatch):
    """A separately configured cache location must still win."""
    settings = _resolve(
        tmp_path, monkeypatch, {"out_dir": "/srv/mediux", "cache_dir": "/var/cache/m"}
    )
    assert settings["cache_dir"] == "/var/cache/m"


def test_configure_output_paths_derives_every_working_path():
    """Kometa dir and the bulk file must follow the configured base."""
    import os

    from modules.base import FileSystemConstants, configure_output_paths

    original = (
        FileSystemConstants.OUTPUT_DIR_DEFAULT,
        FileSystemConstants.KOMETA_DIR,
        FileSystemConstants.BULK_FILE_PATH,
    )
    try:
        configure_output_paths("/srv/mediux")
        assert FileSystemConstants.OUTPUT_DIR_DEFAULT == "/srv/mediux"
        assert os.path.join("/srv/mediux", "kometa") == FileSystemConstants.KOMETA_DIR
        assert (
            os.path.join("/srv/mediux", "ppsh-bulk.txt")
            == FileSystemConstants.BULK_FILE_PATH
        )
    finally:
        (
            FileSystemConstants.OUTPUT_DIR_DEFAULT,
            FileSystemConstants.KOMETA_DIR,
            FileSystemConstants.BULK_FILE_PATH,
        ) = original


def test_configure_output_paths_is_a_noop_without_a_value():
    """Not setting out_dir must leave the historical paths untouched."""
    from modules.base import FileSystemConstants, configure_output_paths

    before = FileSystemConstants.KOMETA_DIR
    configure_output_paths(None)
    configure_output_paths("")
    assert before == FileSystemConstants.KOMETA_DIR
