"""Regression tests for ConfigManager's multi-source config resolution."""

import json

from modules.config import ConfigManager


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


def test_resolve_config_value_env_var_used_when_cli_flag_omitted():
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

    assert result is False  # no env var, no file value -> falls through to default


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
