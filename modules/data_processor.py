"""
Data processing and filtering utilities for Mediux Scraper.

This module handles YAML data filtering, data comparison, and change detection
for the Mediux scraper.
"""

import copy
import logging
import re
from typing import Any

from modules.base import CachedService, MediuxConfig, YAMLService

logger = logging.getLogger(__name__)


class YAMLDataFilter(CachedService):
    """Handles filtering of YAML data based on path patterns."""

    def __init__(self, yaml_service=None, cache_manager=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    def _matches_path_pattern(self, current_path: list[str], pattern: str) -> bool:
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

            # A bare field name only matches a top-level field (directly under
            # the media ID). A path of any other depth is nested inside
            # seasons/episodes, which a bare pattern must not reach - use a
            # dotted pattern such as "seasons.*.url_poster" for those.
            return len(path_parts) == 2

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
        self, current_path: list[str], remove_paths: list[str] | None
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
        self, yaml_data: dict[str, Any], remove_paths: list[str] | None = None
    ) -> dict[str, Any]:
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

        def filter_recursive(obj: Any, path: list[str]) -> Any:
            """Apply remove_paths filtering recursively.

            Keys are deleted from the mapping in place rather than copied into
            a new one. Rebuilding produced plain dicts, which discarded
            ruamel's round-trip comment attributes - including the
            "# ... https://mediux.io/sets/N" annotation that is the only
            source of ./out/ppsh-bulk.txt - so every user with remove_paths
            configured silently lost their bulk import file.
            """
            if isinstance(obj, dict):
                for key in list(obj.keys()):
                    new_path = path + [str(key)]
                    # Check if this field (key) should be removed
                    if self._should_remove_path(new_path, remove_paths):
                        del obj[key]
                        continue

                    value = obj[key]
                    if isinstance(value, (dict, list)):
                        filtered_value = filter_recursive(value, new_path)
                        # Keep the key whenever filter_recursive returned a
                        # value: an empty dict here is a deliberate
                        # placeholder (e.g. a season/episode entry that
                        # lost all its fields to filtering), not a signal
                        # to drop the key.
                        if filtered_value is None:
                            del obj[key]
                        elif filtered_value is not value:
                            # Assigning to an existing key keeps that key's
                            # comment: ruamel stores comments against the key,
                            # not the value.
                            obj[key] = filtered_value
                # Handle empty structures intelligently for Kometa compatibility
                filtered_dict = obj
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
                # Kometa cannot iterate a mapping of empty seasons, so a
                # seasons block whose entries all filtered down to nothing
                # becomes an empty list instead.
                if (
                    path
                    and path[-1] == "seasons"
                    and all(
                        isinstance(v, dict) and len(v) == 0
                        for v in filtered_dict.values()
                    )
                ):
                    # All season entries are empty - convert to empty list for Kometa compatibility
                    return []

                return filtered_dict
            elif isinstance(obj, list):
                kept = []
                for i, item in enumerate(obj):
                    new_path = path + [str(i)]
                    if not self._should_remove_path(new_path, remove_paths):
                        if isinstance(item, (dict, list)):
                            filtered_item = filter_recursive(item, new_path)
                            if filtered_item is not None and not (
                                isinstance(filtered_item, dict)
                                and len(filtered_item) == 0
                            ):
                                kept.append(filtered_item)
                        else:
                            kept.append(item)

                # Replace the contents in place so a CommentedSeq keeps its
                # round-trip metadata, for the same reason as the mapping
                # branch above.
                obj[:] = kept
                filtered_list = obj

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

        # Work on a copy so the caller's parsed document is left alone, and
        # filter it in place so the top-level mapping keeps its type. The
        # set-URL comment lives on the media ID key itself, so rebuilding this
        # mapping as a plain dict was what actually emptied ppsh-bulk.txt for
        # anyone using remove_paths. deepcopy preserves ruamel's comments.
        filtered_data = copy.deepcopy(yaml_data)
        for media_id in list(filtered_data.keys()):
            # For remove_paths: use filtering to remove specified paths
            filtered_content = filter_recursive(
                filtered_data[media_id], [str(media_id)]
            )
            if filtered_content is None:
                del filtered_data[media_id]
            elif filtered_content is not filtered_data[media_id]:
                filtered_data[media_id] = filtered_content

        if remove_paths:
            self.logger.info(
                f"YAML filtering applied - removing paths: {', '.join(remove_paths)}"
            )

        # Always return the filtered result, even when it is empty. Falling
        # back to the unfiltered input here would write out exactly the fields
        # the user asked remove_paths to strip. Callers detect the empty /
        # "_filtered_empty_" outcome and handle it explicitly.
        return filtered_data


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
        tvdb_id_for_tv: str | None,
        remove_paths: list[str] | None = None,
    ) -> dict[str, Any] | None:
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

            # TV entries are keyed by TVDB id when one is known, else TMDB id.
            expected_key = str(
                tvdb_id_for_tv if media_type == "tv" and tvdb_id_for_tv else tmdb_id
            )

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

            if expected_key in parsed_wrapper:
                return parsed_wrapper[expected_key]

            self.logger.error(
                f"Could not find key '{expected_key}' in the new YAML for "
                f"'{media_name}': {list(parsed_wrapper.keys())}"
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

    def extract_set_urls(self, yaml_data: str) -> set[str]:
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
