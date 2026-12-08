"""
Configuration management module for Mediux Scraper.

This module handles all configuration loading, validation, and argument parsing
for the Mediux scraper application.
"""

import argparse
import json
import logging
import logging.handlers
import math
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

from ruamel import yaml

from .base import FileSystemConstants, _exit_with_error

logger = logging.getLogger(__name__)

# Log file settings. The file lives next to the process working directory, as
# it always has, but it is now size-capped so a long-running container cannot
# grow it without bound.
LOG_FILENAME = "scrape-mediux.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# Long-standing default profile directory. It only exists inside the
# container, but it has always been the fallback, and the profile holds the
# user's logged-in Mediux session - so an existing install that never set
# profile_path must keep resolving to it.
PROFILE_PATH_DEFAULT = "/profile"

# Custom log levels. These are registered at import time (rather than at the
# end of setup_logging) so that any record created before logging is configured
# still resolves to the right level name, and so ColoredFormatter's "USER" and
# "DETAIL" branches are actually reachable.
USER_LEVEL = 25  # Between INFO (20) and WARNING (30)
DETAIL_LEVEL = 15  # Between DEBUG (10) and INFO (20)

logging.addLevelName(USER_LEVEL, "USER")
logging.addLevelName(DETAIL_LEVEL, "DETAIL")


def _log_user(self: logging.Logger, message: str, *args: Any, **kwargs: Any) -> None:
    """Log at the USER level (25): messages addressed to the person running the tool."""
    if self.isEnabledFor(USER_LEVEL):
        self._log(USER_LEVEL, message, args, **kwargs)


def _log_detail(self: logging.Logger, message: str, *args: Any, **kwargs: Any) -> None:
    """Log at the DETAIL level (15): verbose progress detail that sits below INFO."""
    if self.isEnabledFor(DETAIL_LEVEL):
        self._log(DETAIL_LEVEL, message, args, **kwargs)


if not hasattr(logging.Logger, "user"):
    logging.Logger.user = _log_user  # type: ignore[attr-defined]
if not hasattr(logging.Logger, "detail"):
    logging.Logger.detail = _log_detail  # type: ignore[attr-defined]


_REDACTED = "[REDACTED]"

# Key-name fragments that mark a value as sensitive. These are matched as
# case-insensitive substrings rather than exact names so that renamed, prefixed
# or suffixed keys (for example a "disabled" copy such as
# "discord_webhook_url_a") are still redacted instead of being written to the
# console and the log file verbatim.
_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "auth",
    "cookie",
    "credential",
    "email",
    "endpoint",
    "key",
    "nickname",
    "passwd",
    "password",
    "pwd",
    "secret",
    "session",
    "token",
    "url",
    "user",
    "webhook",
)

# Values matching any of these are redacted no matter which key holds them.
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"discord(?:app)?\.com/api/webhooks/", re.IGNORECASE),
    re.compile(r"hooks\.slack\.com/", re.IGNORECASE),
    # Credentials embedded in a URL, e.g. https://user:pass@host/path
    re.compile(r"://[^/\s:@]+:[^/\s:@]+@"),
)

# Shapes a bare credential usually takes: an opaque token or a base64 blob.
_TOKEN_SHAPE = re.compile(r"\A[A-Za-z0-9_\-]{20,}\Z")
_BASE64_SHAPE = re.compile(r"\A[A-Za-z0-9+/]{32,}={0,2}\Z")

# Minimum Shannon entropy (bits per character) for a token-shaped string to be
# treated as a secret. Ordinary words and paths score well below this.
_SECRET_ENTROPY_THRESHOLD = 3.0

# Accepted spellings for booleans coming from environment variables or from
# string values in config.json.
_TRUE_STRINGS = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALSE_STRINGS = frozenset({"0", "false", "f", "no", "n", "off"})

# Sentinel returned by ConfigManager._coerce_json when a JSON string could not
# be parsed, so that "parsed to None" stays distinguishable from "failed".
_JSON_PARSE_FAILED = object()


def _shannon_entropy(value: str) -> float:
    """Return the Shannon entropy of a string in bits per character."""
    if not value:
        return 0.0
    length = len(value)
    return -sum(
        (count / length) * math.log2(count / length)
        for count in Counter(value).values()
    )


def _looks_like_secret(value: str) -> bool:
    """Heuristically decide whether a string is a credential.

    Used so that a secret stored under an innocuous key name is still kept out
    of the logs. The heuristic errs towards redacting where it applies at all,
    but it only recognizes known webhook hosts, URLs with embedded credentials
    and high-entropy token-shaped strings; anything else returns False.
    """
    candidate = value.strip()
    if not candidate:
        return False
    if any(pattern.search(candidate) for pattern in _SECRET_VALUE_PATTERNS):
        return True
    if not (_TOKEN_SHAPE.match(candidate) or _BASE64_SHAPE.match(candidate)):
        return False
    has_digit = any(char.isdigit() for char in candidate)
    has_alpha = any(char.isalpha() for char in candidate)
    if not (has_digit and has_alpha):
        return False
    return _shannon_entropy(candidate) >= _SECRET_ENTROPY_THRESHOLD


def _is_sensitive_key(key: str) -> bool:
    """Return True if a configuration key name suggests a secret value."""
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def sanitize_for_logging(value: Any, key: str | None = None) -> Any:
    """Recursively redact secrets from a configuration structure.

    Redaction happens on two independent grounds:

    1. The key name contains a sensitive fragment (see
       ``_SENSITIVE_KEY_FRAGMENTS``). The whole value is replaced, including
       nested structures, so nothing underneath a sensitive key survives.
    2. The value itself looks like a secret (see ``_looks_like_secret``).

    This is best-effort, not a guarantee. A credential that is neither held
    under a recognized key name nor shaped like a token - a self-hosted webhook
    URL, or a short all-alphabetic password, for example - is returned
    unchanged. Do not rely on it as the only barrier between a secret and the
    log file.

    Args:
        value: Value to sanitize. Dicts and lists are traversed recursively.
        key: Name of the key holding ``value``, when there is one.

    Returns:
        A copy of the structure with sensitive values replaced by "[REDACTED]".
    """
    if key is not None and _is_sensitive_key(key):
        return _REDACTED
    if isinstance(value, dict):
        return {k: sanitize_for_logging(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize_for_logging(item) for item in value]
    if isinstance(value, str) and _looks_like_secret(value):
        return _REDACTED
    return value


def _parse_bool(raw: str) -> bool | None:
    """Parse a boolean spelled as a string.

    Args:
        raw: Raw string, for example "true", "on", "0" or "no".

    Returns:
        The parsed boolean, or None when the spelling is not recognized so the
        caller can warn instead of silently choosing False.
    """
    normalized = raw.strip().lower()
    if normalized in _TRUE_STRINGS:
        return True
    if normalized in _FALSE_STRINGS:
        return False
    return None


class ConfigManager:
    """Manages configuration loading from multiple sources with priority."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    def load_config_file(self, config_path: str) -> dict[str, Any]:
        """
        Load configuration from JSON file.

        Args:
            config_path: Path to the configuration file or directory containing config.json

        Returns:
            Dictionary containing configuration values

        Raises:
            FileNotFoundError: If config file doesn't exist
            json.JSONDecodeError: If config file is invalid JSON
        """
        # Handle both cases: config_path could be a file path or directory
        if config_path.endswith(".json"):
            # config_path is already the full file path
            full_config_path = config_path
        else:
            # config_path is a directory, append config.json
            full_config_path = os.path.join(config_path, "config.json")

        if not os.path.exists(full_config_path):
            raise FileNotFoundError(
                f"Configuration file not found at {full_config_path}"
            )

        self.logger.info(f"Loading configuration from {full_config_path}")

        with open(full_config_path, encoding="utf-8") as f:
            config = json.load(f)

        # Sanitize sensitive information before it reaches the console and the
        # log file. The redaction is best-effort, not exhaustive: it catches
        # known sensitive key names, known webhook hosts, embedded credentials
        # in URLs and high-entropy token-shaped values, but a secret that looks
        # like ordinary text under an unremarkable key name still gets logged.
        self.logger.debug(f"Configuration loaded: {sanitize_for_logging(config)}")
        return config

    def _coerce_json(self, value: Any, source: str) -> Any:
        """Parse a JSON string, passing already-structured values through.

        Args:
            value: Raw value from a CLI flag, env var or config file.
            source: Human readable source name, used in the warning message.

        Returns:
            The parsed structure, or ``_JSON_PARSE_FAILED`` when the string is
            not valid JSON.
        """
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except (TypeError, ValueError) as e:
            self.logger.warning(f"Failed to parse {source} as JSON: {e}")
            return _JSON_PARSE_FAILED

    def _resolve_bool(self, raw: Any, source: str) -> bool | None:
        """Coerce a value to a boolean, warning instead of guessing.

        Args:
            raw: Value from any configuration source.
            source: Human readable source name, used in the warning message.

        Returns:
            The boolean value, or None when the spelling is unrecognized so
            the caller can fall through to a lower priority source.
        """
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            parsed = _parse_bool(raw)
            if parsed is None:
                self.logger.warning(
                    f"Ignoring {source}: {raw!r} is not a recognized boolean. "
                    "Use one of true/1/yes/y/on or false/0/no/n/off."
                )
            return parsed
        return bool(raw)

    @staticmethod
    def _resolve_tz(arg_val: str | None, file_config: dict[str, Any]) -> str | None:
        """Resolve the timezone with the config file ranked above the environment.

        Order: --tz, then "TZ"/"tz" in config.json, then the TZ environment
        variable, then None. See the call site for why TZ inverts the usual
        precedence.

        Args:
            arg_val: Value of the --tz command line flag, if given.
            file_config: Parsed config.json contents.

        Returns:
            The timezone name, or None when nothing supplies one.
        """
        if arg_val:
            return arg_val

        for key in ("TZ", "tz"):
            value = file_config.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

        env_val = os.environ.get("TZ")
        if env_val and env_val.strip():
            return env_val.strip()

        return None

    def _resolve_config_value(
        self,
        arg_val: Any,
        env_var_name: str,
        config_key: str,
        file_config: dict[str, Any],
        default_val: Any = None,
        is_bool: bool = False,
        is_list: bool = False,
        is_json: bool = False,
        alt_config_keys: Iterable[str] = (),
        empty_string_is_value: bool = False,
    ) -> Any:
        """
        Resolve configuration value from multiple sources in priority order:
        1. Command line argument
        2. Environment variable
        3. Configuration file
        4. Default value

        A source that does not actually supply a value is skipped rather than
        winning with a blank: an unset or empty environment variable, an
        environment variable whose boolean spelling is not recognized, and an
        empty string in config.json all fall through to the next source. That
        is what lets the shipped config.example.json, which uses "" as a
        placeholder for unset scalars, still pick up the built-in defaults.
        Empty list-valued environment variables are the exception; an empty
        string there stays a deliberate way to clear a list from the file.

        Args:
            arg_val: Value from command line argument
            env_var_name: Environment variable name
            config_key: Key in configuration file
            file_config: Configuration dictionary from file
            default_val: Default value if none found
            is_bool: Whether the value should be treated as boolean
            is_list: Whether the value should be treated as a list
            is_json: Whether the value may be given as a JSON string. Applies
                to CLI, env var and file values alike; already-parsed
                structures are passed through untouched.
            alt_config_keys: Additional config file keys to try, in order,
                when config_key is absent. Used for backwards compatible
                spellings such as "TZ" vs "tz".

        Returns:
            Resolved configuration value
        """
        # Priority 1: Command line argument
        if arg_val is not None:
            if is_bool:
                resolved = self._resolve_bool(arg_val, f"--{config_key}")
                if resolved is not None:
                    return resolved
            elif is_json:
                parsed = self._coerce_json(arg_val, f"--{config_key}")
                if parsed is not _JSON_PARSE_FAILED:
                    return parsed
            else:
                return arg_val

        # Priority 2: Environment variable. An unset or blank value means
        # "not provided" so the file or default can still win.
        env_val = os.environ.get(env_var_name)
        if env_val is not None and (is_list or env_val.strip()):
            if is_bool:
                resolved = self._resolve_bool(env_val, env_var_name)
                if resolved is not None:
                    return resolved
            elif is_list:
                return [item.strip() for item in env_val.split(",")] if env_val else []
            elif is_json:
                parsed = self._coerce_json(env_val, env_var_name)
                if parsed is not _JSON_PARSE_FAILED:
                    return parsed
            else:
                return env_val

        # Priority 3: Configuration file
        file_val = file_config.get(config_key)
        if file_val is None:
            for alt_key in alt_config_keys:
                file_val = file_config.get(alt_key)
                if file_val is not None:
                    break

        # An empty string in config.json is normally a placeholder, not a
        # value. The exception is a key whose default is itself a path that
        # only exists in some deployments: there, "" has always meant "do not
        # use one", and promoting it to the default would change behaviour for
        # every install that copied config.example.json.
        if (
            isinstance(file_val, str)
            and not file_val.strip()
            and not empty_string_is_value
        ):
            file_val = None

        if file_val is not None:
            if is_bool:
                resolved = self._resolve_bool(
                    file_val, f"'{config_key}' in config.json"
                )
                if resolved is not None:
                    return resolved
            elif is_json:
                parsed = self._coerce_json(file_val, f"'{config_key}' in config.json")
                if parsed is not _JSON_PARSE_FAILED:
                    return parsed
            else:
                return file_val

        # Priority 4: Default value
        return default_val

    def setup_logging(self, log_level: str = "INFO") -> None:
        """Setup enhanced logging configuration with better formatting and colors."""
        from colorama import Back, Fore, Style, init

        # Initialize colorama for cross-platform color support
        init(autoreset=True)

        logging_levels = {
            "INFO": 20,
            "DEBUG": 10,
            "ERROR": 40,
            "WARNING": 30,
            "NOTSET": 0,
        }

        # Custom formatter with colors and better formatting
        class ColoredFormatter(logging.Formatter):
            """Custom formatter with colors and enhanced formatting."""

            def __init__(self):
                super().__init__()
                self.colors = {
                    "DEBUG": Fore.CYAN,
                    "INFO": Fore.GREEN,
                    "WARNING": Fore.YELLOW,
                    "ERROR": Fore.RED,
                    "CRITICAL": Fore.RED + Back.WHITE,
                    "USER": Fore.MAGENTA,
                    "DETAIL": Fore.BLUE,
                }
                self.reset = Style.RESET_ALL

            def format(self, record):
                # Add colors for console output
                color = self.colors.get(record.levelname, Fore.WHITE)

                # Custom formatting based on log level
                if record.levelname == "INFO":
                    formatted_time = (
                        f"{Fore.BLUE}{self.formatTime(record, '%H:%M:%S')}{self.reset}"
                    )
                    return f"{formatted_time} {Fore.GREEN}INFO{self.reset} {color}{record.getMessage()}{self.reset}"
                elif record.levelname == "WARNING":
                    return f"{Fore.YELLOW}⚠️  WARNING{self.reset} {color}{record.getMessage()}{self.reset}"
                elif record.levelname == "ERROR":
                    return f"{Fore.RED}❌ ERROR{self.reset} {color}{record.getMessage()}{self.reset}"
                elif record.levelname == "USER":
                    return f"{Fore.MAGENTA}👤 USER{self.reset} {color}{record.getMessage()}{self.reset}"
                elif record.levelname == "DETAIL":
                    return f"{Fore.BLUE}🔧 DETAIL{self.reset} {color}{record.getMessage()}{self.reset}"
                else:
                    return (
                        f"{color}{record.levelname}{self.reset} {record.getMessage()}"
                    )

        # File formatter (no colors)
        file_formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )

        # Console handler with colors
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(ColoredFormatter())

        # File handler without colors. Rotating so the log cannot grow without
        # bound in a long-running container; the active file keeps its name and
        # location, older generations become scrape-mediux.log.1 .. .3.
        file_handler = logging.handlers.RotatingFileHandler(
            LOG_FILENAME,
            mode="a",
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(file_formatter)

        # Setup root logger
        root_logger = logging.getLogger()
        root_logger.setLevel(
            logging_levels.get(
                os.environ.get("LOG_LEVEL", log_level).upper(), logging.INFO
            )
        )

        # Clear existing handlers and add our custom ones
        root_logger.handlers.clear()
        root_logger.addHandler(console_handler)
        root_logger.addHandler(file_handler)

        # Suppress verbose logs from libraries
        logging.getLogger("selenium").setLevel(logging.INFO)
        logging.getLogger("urllib3").setLevel(logging.INFO)

        # The USER (25) and DETAIL (15) levels, and the logger.user() /
        # logger.detail() helpers that emit them, are registered at import time
        # (see the module level block above) so they are available before this
        # method runs.

    def create_argument_parser(self) -> argparse.ArgumentParser:
        """Create and configure the argument parser."""
        parser = argparse.ArgumentParser(
            description="Scrape Mediux and create bulk data file with optional YAML field filtering."
        )

        # Configuration and paths.
        #
        # NOTE: --config_path is deliberately the one argument that carries an
        # argparse-level default sourced from the environment. It says where
        # config.json lives, so it cannot itself be configured from that file
        # and cannot go through _resolve_config_value. Every other argument
        # must leave its default as None so that the normal
        # CLI > env > file > default precedence applies; an argparse default
        # makes arg_val non-None and silently kills the env var and the
        # config.json key.
        parser.add_argument(
            "--config_path",
            type=str,
            help="Directory to configuration file, defaults to /config",
            default=os.environ.get("CONFIG_PATH", "/config"),
        )

        # API and authentication
        parser.add_argument("--api_key", type=str, help="TMDB API key")
        parser.add_argument("--username", type=str, help="Mediux username")
        parser.add_argument("--password", type=str, help="Mediux password")
        parser.add_argument("--nickname", type=str, help="Mediux nickname")
        parser.add_argument(
            "--profile_path", type=str, help="Path to Chrome user profile"
        )

        # External services
        parser.add_argument("--sonarr_api_key", type=str, help="Sonarr API key")
        parser.add_argument("--sonarr_endpoint", type=str, help="Sonarr API endpoint")
        parser.add_argument(
            "--discord_webhook_url",
            type=str,
            help="Discord webhook URL for notifications",
        )

        # Plex integration
        parser.add_argument(
            "--plex_url",
            type=str,
            help="Plex server URL (optional, enables Plex API mode if provided)",
        )
        parser.add_argument(
            "--plex_token",
            type=str,
            help="Plex API token (optional, enables Plex API mode if provided)",
        )
        parser.add_argument(
            "--plex_libraries",
            nargs="*",
            help="List of Plex library names to scan (optional, enables Plex API mode if provided)",
        )

        # Direct Mediux URL bypass
        parser.add_argument(
            "--mediux_url",
            type=str,
            help="Direct Mediux URL to scrape (optional, bypasses Plex library discovery)",
        )

        # DEPRECATED - Keep for error message
        parser.add_argument(
            "--root_folder",
            type=str,
            help="[DEPRECATED] This option is no longer supported. Use Plex setup instead.",
        )
        parser.add_argument(
            "--folders",
            nargs="*",
            help="[DEPRECATED] This option is no longer supported. Use Plex setup instead.",
        )

        parser.add_argument(
            "--headless",
            action=argparse.BooleanOptionalAction,
            help="Run Selenium in headless mode",
        )
        parser.add_argument(
            "--process_all",
            action=argparse.BooleanOptionalAction,
            help="Process all items regardless of existing data",
        )
        parser.add_argument(
            "--retry_on_yaml_failure",
            action=argparse.BooleanOptionalAction,
            help="Retry scraping if YAML extraction fails initially",
        )

        parser.add_argument(
            "--reset_removed_posters",
            action=argparse.BooleanOptionalAction,
            help="Replace MediUX removed-poster notices in Plex (changes posters)",
        )

        # User preferences
        parser.add_argument(
            "--preferred_users",
            nargs="*",
            help="List of preferred Mediux users for YAML data",
        )
        parser.add_argument(
            "--excluded_users",
            nargs="*",
            help="List of Mediux users to exclude for YAML data",
        )

        # Technical options
        parser.add_argument(
            "--chromedriver_path", type=str, help="Path to the ChromeDriver executable"
        )
        parser.add_argument(
            "--output_dir", type=str, help="Directory to copy the output files to"
        )
        parser.add_argument(
            "--cron", type=str, help="Cron expression for scheduling the script"
        )
        parser.add_argument(
            "--tz",
            type=str,
            help="IANA timezone name used for cron scheduling (e.g. Etc/UTC)",
        )

        # Special modes
        parser.add_argument(
            "--copy_only",
            action=argparse.BooleanOptionalAction,
            help="Only copy files to the output_dir and exit",
        )
        parser.add_argument(
            "--disable_season_fix",
            action=argparse.BooleanOptionalAction,
            help="Disable automatic fix for malformed seasons YAML structure",
        )

        # Data processing
        parser.add_argument(
            "--remove_paths",
            nargs="*",
            help="List of YAML field paths to remove (others will be kept). Use dot notation with wildcards. Examples: *.url_background, seasons.*.url_poster. Note: *.field matches all instances, use specific paths for selective removal. WARNING: Some YAML comments may be lost when filtering is applied.",
        )

        # Cache management
        parser.add_argument(
            "--disable_cache",
            action=argparse.BooleanOptionalAction,
            help="Disable loading and saving of caches (fresh start each time)",
        )
        parser.add_argument(
            "--clear_cache",
            action=argparse.BooleanOptionalAction,
            help="Clear existing cache files before running",
        )
        # No argparse default here: the default is supplied by
        # _resolve_config_value so that CACHE_DIR and the config.json
        # "cache_dir" key are still able to win.
        parser.add_argument(
            "--cache_dir",
            type=str,
            help="Directory to store cache files (defaults to --out_dir)",
        )
        parser.add_argument(
            "--out_dir",
            type=str,
            help=(
                "Base working directory for generated files: the Kometa YAML, "
                "ppsh-bulk.txt and the cache all live under it "
                "(default: ./out). This is not output_dir, which is the "
                "separate destination the finished Kometa files are copied to."
            ),
        )

        # Intelligent cache settings
        parser.add_argument(
            "--max_cache_size",
            type=int,
            help="Maximum number of cache entries (default: 1000)",
        )
        parser.add_argument(
            "--default_cache_ttl",
            type=int,
            help="Default TTL in seconds for cache entries (default: 3600)",
        )
        parser.add_argument(
            "--max_cache_memory_mb",
            type=float,
            help="Maximum memory usage in MB before triggering cleanup (default: 50.0)",
        )
        parser.add_argument(
            "--memory_check_interval",
            type=int,
            help="Check memory usage every N operations (default: 100)",
        )
        parser.add_argument(
            "--namespace_configs",
            type=str,
            help="JSON string for namespace-specific cache configurations (advanced)",
        )

        parser.add_argument(
            "--disable_ssl_verification",
            action=argparse.BooleanOptionalAction,
            help="Disable SSL certificate verification for HTTPS requests (default: false)",
        )

        return parser

    def parse_arguments_and_load_config(self) -> dict[str, Any]:
        """
        Parse command line arguments and load configuration from all sources.

        Returns:
            Dictionary containing all resolved configuration values
        """
        parser = self.create_argument_parser()
        args = parser.parse_args()

        # Check for deprecated --root_folder and --folders arguments
        if args.root_folder is not None or args.folders is not None:
            self.logger.error(
                "❌ The --root_folder and --folders arguments are no longer supported. Please use Plex configuration instead."
            )
            self.logger.info(
                "🔧 To set up Plex mode, configure 'plex_url', 'plex_token', and 'plex_libraries' in your config.json or CLI."
            )
            sys.exit(1)

        # Load file configuration. A missing or malformed config.json is a
        # user-fixable setup problem, so it exits cleanly with an actionable
        # message the same way validation failures do, rather than propagating
        # a raw traceback.
        try:
            file_config = self.load_config_file(args.config_path)
        except FileNotFoundError:
            _exit_with_error(
                f"Configuration file not found. Looked for config.json under "
                f"'{args.config_path}'. Copy config.example.json into place, or "
                "point --config_path (or the CONFIG_PATH environment variable) "
                "at the right location.",
                self.logger,
            )
        except json.JSONDecodeError as e:
            _exit_with_error(
                f"Configuration file at '{args.config_path}' is not valid JSON: "
                f"{e.msg} (line {e.lineno}, column {e.colno}). Fix the syntax "
                "error and run again.",
                self.logger,
            )

        # Base working directory. Resolved before the rest so cache_dir can
        # default to it. The default keeps the historical "./out" location, so
        # an install that never sets it writes exactly where it always has.
        out_dir = self._resolve_config_value(
            arg_val=args.out_dir,
            env_var_name="OUT_DIR",
            config_key="out_dir",
            file_config=file_config,
            default_val=FileSystemConstants.OUTPUT_DIR_DEFAULT,
        )

        # Build complete configuration dictionary
        app_config = {
            "config_path": args.config_path,
            "api_key": self._resolve_config_value(
                arg_val=args.api_key,
                env_var_name="API_KEY",
                config_key="api_key",
                file_config=file_config,
            ),
            "username": self._resolve_config_value(
                arg_val=args.username,
                env_var_name="USERNAME",
                config_key="username",
                file_config=file_config,
            ),
            "password": self._resolve_config_value(
                arg_val=args.password,
                env_var_name="PASSWORD",
                config_key="password",
                file_config=file_config,
            ),
            "nickname": self._resolve_config_value(
                arg_val=args.nickname,
                env_var_name="NICKNAME",
                config_key="nickname",
                file_config=file_config,
            ),
            "profile_path": self._resolve_config_value(
                arg_val=args.profile_path,
                env_var_name="PROFILE_PATH",
                config_key="profile_path",
                file_config=file_config,
                # Both historical behaviours must be preserved exactly, because
                # the profile directory holds the user's logged-in Mediux
                # session and losing it forces a fresh login on every run:
                #   - key absent  -> "/profile" (the long-standing default)
                #   - key present but ""  -> "" (falsy, so no --user-data-dir),
                #     which is what config.example.json ships. Letting "" fall
                #     through to the default would point an unprivileged local
                #     install at /profile, which it cannot create.
                default_val=PROFILE_PATH_DEFAULT,
                empty_string_is_value=True,
            ),
            "sonarr_api_key": self._resolve_config_value(
                arg_val=args.sonarr_api_key,
                env_var_name="SONARR_API_KEY",
                config_key="sonarr_api_key",
                file_config=file_config,
            ),
            "sonarr_endpoint": self._resolve_config_value(
                arg_val=args.sonarr_endpoint,
                env_var_name="SONARR_ENDPOINT",
                config_key="sonarr_endpoint",
                file_config=file_config,
            ),
            "discord_webhook_url": self._resolve_config_value(
                arg_val=args.discord_webhook_url,
                env_var_name="DISCORD_WEBHOOK_URL",
                config_key="discord_webhook_url",
                file_config=file_config,
            ),
            "plex_url": self._resolve_config_value(
                arg_val=args.plex_url,
                env_var_name="PLEX_URL",
                config_key="plex_url",
                file_config=file_config,
            ),
            "plex_token": self._resolve_config_value(
                arg_val=args.plex_token,
                env_var_name="PLEX_TOKEN",
                config_key="plex_token",
                file_config=file_config,
            ),
            "plex_libraries": self._resolve_config_value(
                arg_val=args.plex_libraries,
                env_var_name="PLEX_LIBRARIES",
                config_key="plex_libraries",
                file_config=file_config,
                is_list=True,
                default_val=[],
            ),
            "mediux_url": self._resolve_config_value(
                arg_val=args.mediux_url,
                env_var_name="MEDIUX_URL",
                config_key="mediux_url",
                file_config=file_config,
            ),
            "headless": self._resolve_config_value(
                arg_val=args.headless,
                env_var_name="HEADLESS",
                config_key="headless",
                file_config=file_config,
                default_val=True,
                is_bool=True,
            ),
            "process_all": self._resolve_config_value(
                arg_val=args.process_all,
                env_var_name="PROCESS_ALL",
                config_key="process_all",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "retry_on_yaml_failure": self._resolve_config_value(
                arg_val=args.retry_on_yaml_failure,
                env_var_name="RETRY_ON_YAML_FAILURE",
                config_key="retry_on_yaml_failure",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "reset_removed_posters": self._resolve_config_value(
                arg_val=args.reset_removed_posters,
                env_var_name="RESET_REMOVED_POSTERS",
                config_key="reset_removed_posters",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "preferred_users": self._resolve_config_value(
                arg_val=args.preferred_users,
                env_var_name="PREFERRED_USERS",
                config_key="preferred_users",
                file_config=file_config,
                is_list=True,
                default_val=[],
            ),
            "excluded_users": self._resolve_config_value(
                arg_val=args.excluded_users,
                env_var_name="EXCLUDED_USERS",
                config_key="excluded_users",
                file_config=file_config,
                is_list=True,
                default_val=[],
            ),
            "chromedriver_path": self._resolve_config_value(
                arg_val=args.chromedriver_path,
                env_var_name="CHROMEDRIVER_PATH",
                config_key="chromedriver_path",
                file_config=file_config,
            ),
            "output_dir": self._resolve_config_value(
                arg_val=args.output_dir,
                env_var_name="OUTPUT_DIR",
                config_key="output_dir",
                file_config=file_config,
            ),
            "cron_expression": self._resolve_config_value(
                arg_val=args.cron,
                env_var_name="CRON_EXPRESSION",
                config_key="cron",
                file_config=file_config,
            ),
            "copy_only": self._resolve_config_value(
                arg_val=args.copy_only,
                env_var_name="COPY_ONLY",
                config_key="copy_only",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "disable_season_fix": self._resolve_config_value(
                arg_val=args.disable_season_fix,
                env_var_name="DISABLE_SEASON_FIX",
                config_key="disable_season_fix",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "remove_paths": self._resolve_config_value(
                arg_val=args.remove_paths,
                env_var_name="REMOVE_PATHS",
                config_key="remove_paths",
                file_config=file_config,
                is_list=True,
                default_val=[],
            ),
            # "TZ" is the historical config.json key; "tz" is accepted too.
            #
            # Unlike every other setting, the config file outranks the
            # environment here. TZ is an ambient variable: the shipped
            # docker-compose.yml sets `TZ=Etc/UTC`, and base images and shells
            # set it too, so treating it as a deliberate override would silently
            # beat the "TZ" key a user put in config.json - which is where this
            # setting has always lived - and shift every cron time.
            "tz": self._resolve_tz(args.tz, file_config),
            "disable_cache": self._resolve_config_value(
                arg_val=args.disable_cache,
                env_var_name="DISABLE_CACHE",
                config_key="disable_cache",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "clear_cache": self._resolve_config_value(
                arg_val=args.clear_cache,
                env_var_name="CLEAR_CACHE",
                config_key="clear_cache",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "out_dir": out_dir,
            # The cache lives under the working directory unless it is given
            # its own location, so out_dir is its default rather than a second
            # hardcoded "./out".
            "cache_dir": self._resolve_config_value(
                arg_val=args.cache_dir,
                env_var_name="CACHE_DIR",
                config_key="cache_dir",
                file_config=file_config,
                default_val=out_dir,
            ),
            "max_cache_size": self._resolve_config_value(
                arg_val=args.max_cache_size,
                env_var_name="MAX_CACHE_SIZE",
                config_key="max_cache_size",
                file_config=file_config,
                default_val=1000,
            ),
            "default_cache_ttl": self._resolve_config_value(
                arg_val=args.default_cache_ttl,
                env_var_name="DEFAULT_CACHE_TTL",
                config_key="default_cache_ttl",
                file_config=file_config,
                default_val=3600,
            ),
            "max_cache_memory_mb": self._resolve_config_value(
                arg_val=args.max_cache_memory_mb,
                env_var_name="MAX_CACHE_MEMORY_MB",
                config_key="max_cache_memory_mb",
                file_config=file_config,
                default_val=50.0,
            ),
            "memory_check_interval": self._resolve_config_value(
                arg_val=args.memory_check_interval,
                env_var_name="MEMORY_CHECK_INTERVAL",
                config_key="memory_check_interval",
                file_config=file_config,
                default_val=100,
            ),
            "disable_ssl_verification": self._resolve_config_value(
                arg_val=args.disable_ssl_verification,
                env_var_name="DISABLE_SSL_VERIFICATION",
                config_key="disable_ssl_verification",
                file_config=file_config,
                default_val=False,
                is_bool=True,
            ),
            "namespace_configs": self._resolve_config_value(
                arg_val=args.namespace_configs,
                env_var_name="NAMESPACE_CONFIGS",
                config_key="namespace_configs",
                file_config=file_config,
                default_val=None,
                is_json=True,
            ),
        }

        return app_config

    def validate_config(self, app_config: dict[str, Any]) -> None:
        """Run all config validators. Raises ValueError on first failure."""
        validator = ConfigValidator(self.logger)
        validator.validate_required(app_config)
        validator.validate_cache(app_config)
        validator.validate_urls(app_config)
        validator.validate_schedule(app_config)
        validator.validate_shapes(app_config)


class ConfigValidator:
    """Validates resolved configuration values and provides helpful error messages."""

    def __init__(self, log: logging.Logger):
        self.logger = log

    def validate_required(self, config: dict[str, Any]) -> None:
        """Fail fast if required configuration keys are missing.

        Args:
            config: Fully resolved configuration dictionary.

        Raises:
            ValueError: If any required key is missing or empty.
        """
        always_required = {
            "api_key": "TMDB API key",
            "username": "Mediux username",
            "password": "Mediux password",
            "nickname": "Mediux nickname (visible username on site)",
        }

        plex_required = {
            "plex_url": "Plex server URL",
            "plex_token": "Plex API token",
        }

        missing = []
        for key, description in always_required.items():
            if not config.get(key):
                missing.append(f"  - {key}: {description}")

        # Plex config is required unless a direct --mediux_url was provided
        if not config.get("mediux_url"):
            for key, description in plex_required.items():
                if not config.get(key):
                    missing.append(f"  - {key}: {description}")
            if not config.get("plex_libraries"):
                missing.append(
                    '  - plex_libraries: At least one Plex library name (e.g. ["Movies"])'
                )

        if missing:
            self.logger.error("Missing required configuration values:")
            for item in missing:
                self.logger.error(item)
            raise ValueError(
                "Required configuration is missing. Check config.json or CLI arguments."
            )

    def validate_cache(self, config: dict[str, Any]) -> None:
        """Validate types and ranges for cache-related configuration values.

        Args:
            config: Fully resolved configuration dictionary.

        Raises:
            ValueError: If any cache setting has an invalid value.
        """
        errors = []

        max_size = config.get("max_cache_size", 1000)
        if not isinstance(max_size, int) or max_size <= 0:
            errors.append(
                f"max_cache_size must be a positive integer (got: {max_size!r}). "
                "Recommended range: 100–10000."
            )

        ttl = config.get("default_cache_ttl", 3600)
        if not isinstance(ttl, int) or ttl < 0:
            errors.append(
                f"default_cache_ttl must be a non-negative integer in seconds (got: {ttl!r}). "
                "Recommended range: 3600–86400 (1 hour to 24 hours)."
            )

        max_mem = config.get("max_cache_memory_mb", 50.0)
        if not isinstance(max_mem, (int, float)) or max_mem <= 0:
            errors.append(
                f"max_cache_memory_mb must be a positive number (got: {max_mem!r}). "
                "Recommended range: 10–500 MB."
            )

        interval = config.get("memory_check_interval", 100)
        if not isinstance(interval, int) or interval <= 0:
            errors.append(
                f"memory_check_interval must be a positive integer (got: {interval!r}). "
                "Recommended range: 10–1000."
            )

        if errors:
            self.logger.error("Invalid cache configuration:")
            for err in errors:
                self.logger.error(f"  - {err}")
            raise ValueError("Cache configuration is invalid. Check config.json.")

    def validate_urls(self, config: dict[str, Any]) -> None:
        """Validate that configured service endpoints are well-formed URLs.

        Only keys that were actually supplied are checked; whether they are
        required at all is validate_required's job.

        Args:
            config: Fully resolved configuration dictionary.

        Raises:
            ValueError: If any endpoint is not a well-formed http(s) URL.
        """
        url_keys = {
            "plex_url": "Plex server URL",
            "sonarr_endpoint": "Sonarr API endpoint",
            "mediux_url": "Direct Mediux URL",
        }

        errors = []
        for key, description in url_keys.items():
            value = config.get(key)
            if not value:
                continue
            if not isinstance(value, str):
                errors.append(
                    f"{key} ({description}) must be a string (got: {type(value).__name__})."
                )
                continue
            parsed = urlparse(value.strip())
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                errors.append(
                    f"{key} ({description}) is not a valid URL: {value!r}. "
                    "Expected something like http://192.168.1.10:32400 or "
                    "https://sonarr.example.com."
                )

        if errors:
            self.logger.error("Invalid URL configuration:")
            for err in errors:
                self.logger.error(f"  - {err}")
            raise ValueError("URL configuration is invalid. Check config.json.")

    def validate_schedule(self, config: dict[str, Any]) -> None:
        """Validate the cron expression used for scheduled runs.

        Args:
            config: Fully resolved configuration dictionary.

        Raises:
            ValueError: If the cron expression cannot be parsed by croniter.
        """
        expression = config.get("cron_expression")
        if not expression:
            return

        errors = []
        if not isinstance(expression, str):
            errors.append(
                f"cron_expression must be a string (got: {type(expression).__name__})."
            )
        else:
            from croniter import croniter

            if not croniter.is_valid(expression):
                errors.append(
                    f"cron_expression is not a valid cron expression: {expression!r}. "
                    'Expected five fields, for example "0 3 * * *" for daily at 03:00.'
                )

        if errors:
            self.logger.error("Invalid schedule configuration:")
            for err in errors:
                self.logger.error(f"  - {err}")
            raise ValueError("Schedule configuration is invalid. Check config.json.")

    def validate_shapes(self, config: dict[str, Any]) -> None:
        """Validate the structure of the collection-shaped configuration keys.

        Args:
            config: Fully resolved configuration dictionary.

        Raises:
            ValueError: If any collection-shaped key has the wrong structure.
        """
        errors = []

        for key in (
            "remove_paths",
            "plex_libraries",
            "preferred_users",
            "excluded_users",
        ):
            value = config.get(key)
            if value is None:
                continue
            if not isinstance(value, list):
                errors.append(
                    f"{key} must be a list of strings (got: {type(value).__name__})."
                )
                continue
            bad = [item for item in value if not isinstance(item, str)]
            if bad:
                errors.append(
                    f"{key} must contain only strings. Offending entries: {bad!r}."
                )

        namespace_configs = config.get("namespace_configs")
        if namespace_configs is not None:
            if not isinstance(namespace_configs, dict):
                errors.append(
                    "namespace_configs must be a JSON object mapping namespace "
                    f"names to settings objects (got: {type(namespace_configs).__name__})."
                )
            else:
                bad_namespaces = [
                    name
                    for name, settings in namespace_configs.items()
                    if not isinstance(settings, dict)
                ]
                if bad_namespaces:
                    errors.append(
                        "Each namespace_configs entry must map to a settings "
                        f"object. Offending namespaces: {bad_namespaces!r}."
                    )

        if errors:
            self.logger.error("Invalid configuration structure:")
            for err in errors:
                self.logger.error(f"  - {err}")
            raise ValueError("Configuration structure is invalid. Check config.json.")


# Shared, deliberately global round-trip YAML parser.
#
# ruamel's YAML() instance carries the round-trip state (comment and formatting
# preservation) that the scraper relies on when it edits Mediux YAML in place,
# so a single instance is shared rather than constructed per call. It is
# imported by name from this module by modules/base.py (YAMLService) and
# modules/media_processing.py, and by any other module that needs round-trip
# YAML; moving or renaming it breaks all of them.
#
# allow_duplicate_keys is enabled because Mediux-authored YAML legitimately
# contains repeated keys, and ruamel's default is to raise DuplicateKeyError,
# which would abort the whole run on one malformed upstream set. The last
# occurrence wins, matching the previous behaviour.
yaml_parser = yaml.YAML()
yaml_parser.allow_duplicate_keys = True
