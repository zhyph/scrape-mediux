"""
Data processing and filtering utilities for Mediux Scraper.

This module handles YAML data filtering, structure preprocessing, data comparison,
and change detection for the Mediux scraper.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from modules.base import CachedService, YAMLService, MediuxConfig

logger = logging.getLogger(__name__)


class YAMLDataFilter(CachedService):
    """Handles filtering of YAML data based on path patterns."""

    def __init__(self, yaml_service=None, cache_manager=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    def _matches_path_pattern(self, current_path: List[str], pattern: str) -> bool:
        """
        Check if a path matches a pattern with wildcards.

        Args:
            current_path: List of keys representing the current path
            pattern: Pattern string with wildcards

        Returns:
            True if the path matches the pattern
        """
        pattern_parts = pattern.split(".")
        path_parts = [str(p) for p in current_path]

        # If pattern is longer than path, no match
        if len(pattern_parts) > len(path_parts):
            return False

        # For basic field names (no dots), be more selective about matching
        if len(pattern_parts) == 1 and "." not in pattern:
            field_name = pattern_parts[0]
            # Only match if the last part of the path equals the pattern
            if path_parts[-1] != field_name:
                return False

            # For basic field patterns, only match top-level fields (directly under media ID)
            # Don't match fields that are nested deeper in structures like seasons or episodes
            if len(path_parts) != 2:
                # This field is nested deeper than the top level - don't match basic field patterns
                return False

            return True

        # For dotted patterns, try to match at every possible starting position in the path
        for start_pos in range(len(path_parts) - len(pattern_parts) + 1):
            matches = True
            for i, pattern_part in enumerate(pattern_parts):
                path_part = path_parts[start_pos + i]
                if pattern_part != "*" and pattern_part != path_part:
                    matches = False
                    break
            if matches:
                return True

        return False

    def _should_remove_path(
        self, current_path: List[str], remove_paths: Optional[List[str]]
    ) -> bool:
        """
        Determine if a path should be removed based on remove_paths patterns.

        Args:
            current_path: Current path being evaluated
            remove_paths: List of path patterns to remove

        Returns:
            True if the path should be removed
        """
        if not remove_paths:
            return False

        path_str = ".".join(str(p) for p in current_path)
        self.logger.debug(f"Checking path: {path_str}")

        for pattern in remove_paths:
            matches = self._matches_path_pattern(current_path, pattern)
            if matches:
                self.logger.debug(f"  Path {path_str} matches pattern {pattern}")
                return True
            else:
                self.logger.debug(f"  Path {path_str} does NOT match pattern {pattern}")

        return False

    def filter_yaml_data_by_paths(
        self, yaml_data: Dict[str, Any], remove_paths: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Filter YAML data by removing specified fields using path patterns.

        Args:
            yaml_data: Parsed YAML data (dict)
            remove_paths: List of field path patterns to remove

        Returns:
            Filtered YAML data
        """
        if not yaml_data or not isinstance(yaml_data, dict):
            return yaml_data

        if not remove_paths:
            return yaml_data

        self.logger.debug(f"Filtering YAML data with remove_paths: {remove_paths}")

        def filter_recursive(obj: Any, path: List[str]) -> Any:
            """Apply remove_paths filtering recursively."""
            if isinstance(obj, dict):
                filtered_dict = {}
                for key, value in obj.items():
                    new_path = path + [str(key)]
                    # Check if this field (key) should be removed
                    field_should_be_removed = self._should_remove_path(
                        new_path, remove_paths
                    )
                    if not field_should_be_removed:
                        if isinstance(value, (dict, list)):
                            filtered_value = filter_recursive(value, new_path)
                            # Keep the key whenever filter_recursive returned a
                            # value: an empty dict here is a deliberate
                            # placeholder (e.g. a season/episode entry that
                            # lost all its fields to filtering), not a signal
                            # to drop the key.
                            if filtered_value is not None:
                                filtered_dict[key] = filtered_value
                        else:
                            # For leaf values, add them directly since we've already checked the key path
                            filtered_dict[key] = value
                # Handle empty structures intelligently for Kometa compatibility
                if not filtered_dict:
                    # Check if this is the seasons section - convert to empty list for Kometa
                    if path and len(path) >= 1 and path[-1] == "seasons":
                        # Convert empty seasons dict to empty list to avoid iteration errors
                        return []

                    # Check if this is a structural element that should be preserved
                    if path and len(path) >= 2:
                        parent_key = path[-2] if len(path) >= 2 else None
                        if parent_key in ("seasons", "episodes") or (
                            path[-1].isdigit()
                            and len(path) >= 3
                            and path[-3] == "seasons"
                        ):
                            # This is a season/episode entry or season number - preserve it even if empty
                            return {}

                    # Check if we're at the top level (media ID level)
                    if len(path) == 1:
                        # At the top level, mark as filtered empty
                        return {"_filtered_empty_": True}

                    # For other cases, return empty dict to preserve structure
                    return {}

                # Check if this is the seasons section and all its children are empty
                if path and len(path) >= 1 and path[-1] == "seasons":
                    # Check if all values in the seasons dict are empty
                    if all(
                        isinstance(v, dict) and len(v) == 0
                        for v in filtered_dict.values()
                    ):
                        # All season entries are empty - convert to empty list for Kometa compatibility
                        return []

                return filtered_dict
            elif isinstance(obj, list):
                filtered_list = []
                for i, item in enumerate(obj):
                    new_path = path + [str(i)]
                    if not self._should_remove_path(new_path, remove_paths):
                        if isinstance(item, (dict, list)):
                            filtered_item = filter_recursive(item, new_path)
                            if filtered_item is not None and not (
                                isinstance(filtered_item, dict)
                                and len(filtered_item) == 0
                            ):
                                filtered_list.append(filtered_item)
                        else:
                            # For list items, check if the item should be removed
                            if not self._should_remove_path(new_path, remove_paths):
                                filtered_list.append(item)

                # For lists, preserve them even if they're empty to maintain structure
                # Only mark as filtered empty if we're at the top level
                if not filtered_list:
                    # Check if we're at the top level (media ID level)
                    if len(path) == 1:
                        # At the top level, mark as filtered empty
                        return {"_filtered_empty_": True}

                    # For other cases, return empty list to preserve structure
                    return []

                return filtered_list
            else:
                return obj

        filtered_data = {}
        for media_id, content in yaml_data.items():
            if remove_paths:
                # For remove_paths: use filtering to remove specified paths
                filtered_content = filter_recursive(content, [str(media_id)])
                if filtered_content is not None:
                    filtered_data[media_id] = filtered_content

        if remove_paths:
            self.logger.info(
                f"YAML filtering applied - removing paths: {', '.join(remove_paths)}"
            )

        return filtered_data if filtered_data else yaml_data


class YAMLStructureProcessor(CachedService):
    """Handles YAML structure preprocessing and fixes."""

    _SEASONS_RE = re.compile(r"^(?P<indent>\s*)seasons:", re.MULTILINE)

    def __init__(self, yaml_service=None, cache_manager=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    def preprocess_yaml_string(self, yaml_string: str) -> Tuple[str, bool]:
        """
        Pre-processes a raw YAML string to fix structural issues where multiple
        'episodes:' blocks appear directly under 'seasons:'. This is invalid YAML.
        The function uses a targeted regex to wrap each misplaced 'episodes:' block
        in a numbered season key.

        Args:
            yaml_string: Raw YAML string to process

        Returns:
            Tuple containing the processed YAML string and a boolean indicating
            if any changes were made.
        """
        if "seasons:" not in yaml_string or "episodes:" not in yaml_string:
            result = (yaml_string, False)
            return result

        seasons_match = self._SEASONS_RE.search(yaml_string)
        if not seasons_match:
            result = (yaml_string, False)
            return result

        seasons_indent = seasons_match.group("indent")
        valid_season_indent = seasons_indent + "  "
        misplaced_episode_indent = valid_season_indent + "  "

        regex = re.compile(
            f"^{re.escape(misplaced_episode_indent)}episodes:", re.MULTILINE
        )
        matches = regex.findall(yaml_string)

        if not matches:
            result = (yaml_string, False)
            return result

        season_count = 1

        def season_replacer(match):
            nonlocal season_count
            replacement = f"{valid_season_indent}{season_count}:\n{match.group(0)}"
            season_count += 1
            return replacement

        self.logger.info(
            f"Preprocessing YAML to fix {len(matches)} misplaced 'episodes' blocks."
        )
        processed_yaml = regex.sub(season_replacer, yaml_string)

        result = (processed_yaml, True)
        return result

    def remap_null_top_level_key(
        self, yaml_string: str, expected_id: str, media_name: str
    ) -> Tuple[str, bool]:
        """
        Detect a null top-level key in a YAML string and remap it to the
        expected media ID. This happens when Mediux has no TVDB ID for a
        show and emits ``null:`` as the root key, which Kometa rejects.

        Args:
            yaml_string: Raw YAML string returned by the scraper.
            expected_id: The correct ID to use as the top-level key
                         (tvdb_id for TV, tmdb_id for movies).
            media_name: Human-readable name used in log messages.

        Returns:
            Tuple of (possibly-modified yaml string, bool indicating whether
            remapping occurred).
        """
        if not yaml_string or not expected_id:
            return yaml_string, False

        try:
            parsed = self.yaml_service.load_from_string(yaml_string)
            if not isinstance(parsed, dict) or None not in parsed:
                return yaml_string, False

            self.logger.warning(
                f"Mediux returned a null top-level key for '{media_name}'. "
                f"Re-keying to '{expected_id}'."
            )

            typed_key = int(expected_id) if str(expected_id).isdigit() else expected_id
            remapped = {}
            for key, value in parsed.items():
                remapped[typed_key if key is None else key] = value

            result = self.yaml_service.dump_to_string(remapped)
            if result is None:
                self.logger.error(
                    f"Failed to serialize remapped YAML for '{media_name}'. "
                    f"Returning original YAML string."
                )
                return yaml_string, False
            return result, True

        except Exception as e:
            self.logger.error(
                f"Failed to remap null key for '{media_name}': {e}. "
                f"Returning original YAML string."
            )
            return yaml_string, False

    def detect_mismatched_top_level_key(
        self, yaml_string: str, expected_id: str
    ) -> Optional[Tuple[str, str]]:
        """
        Detect a non-null top-level key that doesn't match the expected
        media ID. Unlike the null-key case (where Mediux has the right
        content but no ID to label it with, safe to remap), a mismatched
        non-null key has been observed to mean Mediux served an entirely
        different title's poster set on this page (e.g. a sequel/prequel
        or a same-named show) - the content itself is wrong, not just its
        label. Remapping it would mislabel wrong content as correct, so
        callers should skip the data instead.

        Args:
            yaml_string: Raw YAML string returned by the scraper.
            expected_id: The ID we expected as the top-level key
                         (tvdb_id for TV, tmdb_id for movies).

        Returns:
            Tuple of (actual_key, inline_comment_or_empty_string) if a
            mismatch is detected, otherwise None.
        """
        if not yaml_string or not expected_id:
            return None

        try:
            parsed = self.yaml_service.load_from_string(yaml_string)
            if not isinstance(parsed, dict) or len(parsed) != 1:
                return None

            actual_key = next(iter(parsed.keys()))
            if actual_key is None or str(actual_key) == str(expected_id):
                return None

            comment_match = re.search(
                rf"^\s*{re.escape(str(actual_key))}:\s*#\s*(.*)$",
                yaml_string,
                re.MULTILINE,
            )
            comment = comment_match.group(1).strip() if comment_match else ""
            return str(actual_key), comment

        except Exception as e:
            self.logger.error(
                f"Failed to check top-level key for expected id '{expected_id}': {e}"
            )
            return None


class DataComparisonEngine(CachedService):
    """Handles comparison of YAML data and change detection."""

    def __init__(self, yaml_service=None, cache_manager=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    def compare_yaml_and_log_changes(
        self,
        media_name: str,
        media_type: str,
        id_for_logging: str,
        old_content: Any,
        new_content_to_compare: Any,
    ) -> bool:
        """
        Compare old and new YAML content and log changes.

        Args:
            media_name: Name of the media item
            media_type: Type of media ('movie' or 'tv')
            id_for_logging: ID to use for logging
            old_content: Previous YAML content
            new_content_to_compare: New YAML content to compare

        Returns:
            True if content has changed, False otherwise
        """
        if new_content_to_compare is None:
            self.logger.warning(
                f"No new YAML content to compare for '{media_name}' (ID: {id_for_logging})."
            )
            return False

        from modules.tmdb_client import to_standard_dict

        id_type_str = "TVDB" if media_type == "tv" else "TMDB"

        if old_content is None:
            self.logger.info(
                f"New {media_type} entry for '{media_name}' ({id_type_str}: {id_for_logging}). Adding to updated titles."
            )
            return True

        std_new_content = to_standard_dict(item=new_content_to_compare)
        std_old_content = to_standard_dict(item=old_content)
        if std_new_content != std_old_content:
            self.logger.info(
                f"YAML data for {media_type} '{media_name}' ({id_type_str}: {id_for_logging}) has changed."
            )
            return True
        else:
            self.logger.info(
                f"YAML data for {media_type} '{media_name}' ({id_type_str}: {id_for_logging}) is unchanged."
            )
            return False

    def extract_comparable_content_from_scraped_yaml(
        self,
        raw_yaml_data: str,
        media_name: str,
        media_type: str,
        tmdb_id: str,
        tvdb_id_for_tv: Optional[str],
        remove_paths: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Extract comparable content from scraped YAML data.

        Args:
            raw_yaml_data: Raw YAML string
            media_name: Name of the media item
            media_type: Type of media
            tmdb_id: TMDB ID
            tvdb_id_for_tv: TVDB ID (for TV shows)
            remove_paths: Paths to remove during filtering

        Returns:
            Extracted content or None if parsing fails
        """
        if not raw_yaml_data:
            return None

        try:
            parsed_wrapper = self.yaml_service.load_from_string(raw_yaml_data)
            if not parsed_wrapper or not isinstance(parsed_wrapper, dict):
                self.logger.error(
                    f"Parsed new YAML for '{media_name}' (TMDB: {tmdb_id}) is not a valid dictionary or is empty."
                )
                return None

            from modules.tmdb_client import to_standard_dict

            parsed_wrapper = {
                str(k): to_standard_dict(v) for k, v in parsed_wrapper.items()
            }

            # Apply filtering if specified
            if remove_paths:
                filter_engine = YAMLDataFilter()
                parsed_wrapper = filter_engine.filter_yaml_data_by_paths(
                    yaml_data=parsed_wrapper,
                    remove_paths=remove_paths,
                )
                filtered_empty = False
                if isinstance(parsed_wrapper, dict) and len(parsed_wrapper) == 1:
                    only_value = next(iter(parsed_wrapper.values()))
                    filtered_empty = (
                        isinstance(only_value, dict)
                        and only_value.get("_filtered_empty_") is True
                    )

                if not parsed_wrapper or filtered_empty:
                    if filtered_empty:
                        self.logger.info(
                            f"Filtering resulted in empty structure for '{media_name}' (TMDB: {tmdb_id}) - marked as filtered empty"
                        )
                    else:
                        self.logger.warning(
                            f"Filtering removed all content for '{media_name}' (TMDB: {tmdb_id})"
                        )
                    return None

            expected_key = str(tvdb_id_for_tv if media_type == "tv" else tmdb_id)

            if expected_key in parsed_wrapper:
                return parsed_wrapper[expected_key]
            elif len(parsed_wrapper) == 1:
                first_key = list(parsed_wrapper.keys())[0]
                self.logger.warning(
                    f"Scraped YAML for '{media_name}' (TMDB: {tmdb_id}) was keyed by '{first_key}' instead of expected '{expected_key}'. Using content from '{first_key}'."
                )
                return parsed_wrapper[first_key]
            else:
                self.logger.error(
                    f"Could not find expected key '{expected_key}' or a single key in newly parsed YAML for '{media_name}': {list(parsed_wrapper.keys())}"
                )
                return None

        except Exception as e:
            self.logger.error(
                f"Failed to parse or process newly scraped YAML for '{media_name}' (TMDB: {tmdb_id}): {e}"
            )
            return None


class SetURLExtractor(CachedService):
    """Extracts set URLs from YAML data."""

    _URL_RE = re.compile(rf"#.*({MediuxConfig.get_set_url_pattern()})")

    def __init__(self, cache_manager=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)

    def extract_set_urls(self, yaml_data: str) -> Set[str]:
        """
        Extract set URLs from YAML data.

        Args:
            yaml_data: YAML data as string

        Returns:
            Set of extracted URLs
        """
        set_urls = set()
        for line in yaml_data.split("\n"):
            match = self._URL_RE.search(line)
            if match:
                set_urls.add(match.group(1))
        return set_urls
