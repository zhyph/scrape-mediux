"""
Data processing and filtering utilities for Mediux Scraper.

This module handles YAML data filtering, structure preprocessing, data comparison,
and change detection for the Mediux scraper.
"""

import copy
import logging
import re
from collections.abc import Iterable
from typing import Any

from modules.base import CachedService, MediuxConfig, YAMLService

logger = logging.getLogger(__name__)


def _keys_mismatch_expected_id(
    keys: Iterable[Any], expected_id: str | None
) -> list[str] | None:
    """
    Single source of truth for the "wrong title's poster set" policy.

    Mediux has been observed serving an entirely different title's poster set
    on a media item's page. A top-level key that does not match the requested
    ID means the content itself is wrong, not just its label, so callers must
    skip the data rather than relabel it.

    Args:
        keys: Top-level keys of the parsed document.
        expected_id: The ID expected as a top-level key, or None when no
                     trustworthy ID is available (nothing to verify against).

    Returns:
        The list of non-null keys when none of them matches the expected ID,
        otherwise None (no mismatch, or nothing to compare against).
    """
    if not expected_id:
        return None

    # Null keys are the remap_null_top_level_key case (right content, no
    # label) and are deliberately not treated as a mismatch here.
    actual_keys = [str(key) for key in keys if key is not None and str(key) != "None"]
    if not actual_keys:
        return None

    if any(key == str(expected_id) for key in actual_keys):
        return None

    return actual_keys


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
            "# ... https://mediux.pro/sets/N" annotation that is the only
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


class YAMLStructureProcessor(CachedService):
    """Handles YAML structure preprocessing and fixes."""

    _SEASONS_RE = re.compile(r"^(?P<indent>\s*)seasons:", re.MULTILINE)

    # Patterns used to recover the real season number from the text of a
    # misplaced 'episodes' block (Mediux annotates its entries with comments
    # such as "... Season 2 Poster by ..." or "... S02E01 ...").
    _SEASON_HINT_RES = (
        re.compile(r"[Ss]eason\s+(\d+)"),
        re.compile(r"\bS(\d{1,3})E\d{1,3}\b"),
    )

    # A Mediux poster-set entry: a bare numeric media ID whose line carries
    # nothing but an optional trailing comment, e.g.
    #     126889: # Alien: Covenant (2017) Poster by ... https://mediux.pro/sets/25345
    _ENTRY_KEY_RE = re.compile(
        r"^(?P<indent>[ \t]*)(?P<id>\d+):[ \t]*(?P<comment>#.*)?$"
    )

    # A media-ID entry is annotated with the set it came from. Season and
    # episode keys are bare integers too, so the annotation is what tells them
    # apart - without it, a season key was treated as a top-level entry, its
    # block dedented to column 0, and the season/episode artwork destroyed
    # while the result still parsed.
    _SET_COMMENT_RE = re.compile(r"mediux\.pro/sets/\d+", re.IGNORECASE)

    def __init__(self, yaml_service=None, cache_manager=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    @staticmethod
    def _parses(yaml_string: str) -> bool:
        """
        Report whether a string is valid YAML, without logging.

        YAMLService.load_from_string logs at ERROR on failure, which is right
        for a real parse but wrong for a probe: a Mediux collection set is
        expected to fail the first check and then be repaired, and logging it
        made a healthy run look like it had hundreds of errors.
        """
        from modules.config import yaml_parser

        try:
            return yaml_parser.load(yaml_string) is not None
        except Exception:  # noqa: BLE001 - any failure here means "does not parse"
            return False

    def normalize_top_level_key_indentation(
        self, yaml_string: str, media_name: str
    ) -> tuple[str, bool]:
        """
        Repair a Mediux collection set, where several media IDs share one
        poster set and every entry after the first is emitted at an indent
        that matches no open block level. Observed live for
        https://mediux.pro/sets/25345 (Prometheus + Alien: Covenant):

            70981: # Prometheus (2012) ...
                url_poster: ...

              126889: # Alien: Covenant (2017) ...
                url_poster: ...

        The first entry's body sits at indent 4 while the second key sits at
        indent 2, so the document is not valid YAML at all. Every consumer
        parses it, gets nothing, and the title is silently dropped.

        Each entry line is moved to column 0 and its block is dedented by the
        same amount, which preserves the trailing '# ... /sets/N' comments
        that feed out/ppsh-bulk.txt.

        This only runs on a document that does not already parse, and it
        returns the input unchanged if the repair does not produce valid
        YAML, so a well-formed document is never rewritten. Verified against
        132 real production entries: none was modified.

        Known limitation: the trigger is "does not parse". Mediux indents an
        entry's body by 4 and the following key by 2, which is unparseable and
        therefore caught. If it ever emitted a body indented by 2, the next key
        would sit at the same level and the document would parse - as the
        second media ID nested *inside* the first. That is silently wrong
        rather than an error, and this function would not see it. Detecting it
        means treating a bare numeric key directly under a media ID as
        suspicious, which risks false positives against season/episode maps, so
        it is deliberately not attempted until such output is actually
        observed.

        Args:
            yaml_string: Raw YAML string as scraped from Mediux.
            media_name: Title being processed, for logging only.

        Returns:
            Tuple of the (possibly repaired) YAML string and whether it was
            changed.
        """
        if not yaml_string:
            return yaml_string, False

        # Conservative: a document that already parses is left alone.
        if self._parses(yaml_string):
            return yaml_string, False

        lines = yaml_string.split("\n")

        def _is_media_entry(line: str) -> bool:
            """Distinguish a media-ID entry from a season/episode key."""
            match = self._ENTRY_KEY_RE.match(line)
            if not match:
                return False
            # A key at column 0 can only be top-level. Anything indented has to
            # prove it is a media entry by carrying its set annotation,
            # otherwise it is a season or episode number living inside a block.
            if not match.group("indent"):
                return True
            comment = match.group("comment") or ""
            return bool(self._SET_COMMENT_RE.search(comment))

        entry_indices = [i for i, line in enumerate(lines) if _is_media_entry(line)]
        if not any(
            self._ENTRY_KEY_RE.match(lines[i]).group("indent") for i in entry_indices
        ):
            # Nothing is indented, so misindented entries are not the problem.
            return yaml_string, False

        repaired = list(lines)
        for position, start in enumerate(entry_indices):
            indent = self._ENTRY_KEY_RE.match(lines[start]).group("indent")
            if not indent:
                continue
            end = (
                entry_indices[position + 1]
                if position + 1 < len(entry_indices)
                else len(lines)
            )
            for i in range(start, end):
                repaired[i] = repaired[i].removeprefix(indent)

        candidate = "\n".join(repaired)
        if not self._parses(candidate):
            self.logger.warning(
                f"YAML for '{media_name}' does not parse and does not look "
                f"like a repairable Mediux collection set; leaving it as-is."
            )
            return yaml_string, False

        # "It parses" is not enough. A dedent that orphaned a nested block can
        # still produce a valid document - one where a key lost its body and
        # became null, or where a nested key was promoted to the top level. Both
        # mean artwork was destroyed, so the repair is rejected rather than
        # written to the Kometa file.
        from modules.config import yaml_parser

        parsed = yaml_parser.load(candidate) or {}
        expected_keys = {
            self._ENTRY_KEY_RE.match(lines[i]).group("id") for i in entry_indices
        }
        produced_keys = {str(key) for key in parsed}
        orphaned = [key for key, value in parsed.items() if value is None]

        if orphaned or produced_keys != expected_keys:
            self.logger.warning(
                f"Discarding the indentation repair for '{media_name}': it "
                f"would have produced keys {sorted(produced_keys)} instead of "
                f"{sorted(expected_keys)}"
                + (f" and orphaned {sorted(map(str, orphaned))}" if orphaned else "")
                + ". Leaving the document as-is."
            )
            return yaml_string, False

        self.logger.info(
            f"📚 Repaired the indentation of a Mediux collection set for "
            f"'{media_name}' ({len(entry_indices)} entries)."
        )
        return candidate, True

    def preprocess_yaml_string(self, yaml_string: str) -> tuple[str, bool]:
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
        matches = list(regex.finditer(yaml_string))

        if not matches:
            result = (yaml_string, False)
            return result

        season_numbers = self._recover_season_numbers(yaml_string, matches)

        numbers_iter = iter(season_numbers)

        def season_replacer(match: re.Match) -> str:
            season_number = next(numbers_iter)
            return f"{valid_season_indent}{season_number}:\n{match.group(0)}"

        self.logger.info(
            f"Preprocessing YAML to fix {len(matches)} misplaced 'episodes' blocks."
        )
        processed_yaml = regex.sub(season_replacer, yaml_string)

        result = (processed_yaml, True)
        return result

    def _recover_season_numbers(
        self, yaml_string: str, matches: list[re.Match]
    ) -> list[int]:
        """
        Work out which season each misplaced 'episodes' block belongs to.

        The malformed markup carries no season keys, so the only place the
        real season number can come from is the text of the block itself
        (Mediux comments name the season). When every block yields a distinct
        number the recovered numbers are used; otherwise the blocks are
        numbered sequentially and a warning is emitted because that ordering
        is a guess and can attribute data to the wrong season.

        Args:
            yaml_string: The full raw YAML string being repaired.
            matches: The regex matches for each misplaced 'episodes:' line,
                     in document order.

        Returns:
            One season number per match, in the same order.
        """
        recovered: list[int] = []
        for index, match in enumerate(matches):
            block_end = (
                matches[index + 1].start()
                if index + 1 < len(matches)
                else len(yaml_string)
            )
            block = yaml_string[match.start() : block_end]

            season_number = None
            for hint_re in self._SEASON_HINT_RES:
                hint = hint_re.search(block)
                if hint:
                    season_number = int(hint.group(1))
                    break

            if season_number is None:
                break
            recovered.append(season_number)

        if len(recovered) == len(matches) and len(set(recovered)) == len(recovered):
            self.logger.info(
                f"Recovered season numbers {recovered} for the misplaced "
                f"'episodes' blocks from the source text."
            )
            return recovered

        self.logger.warning(
            f"Could not recover the real season numbers for "
            f"{len(matches)} misplaced 'episodes' block(s); numbering them "
            f"1-{len(matches)} in document order. Repaired data may be "
            f"attributed to the wrong season."
        )
        return list(range(1, len(matches) + 1))

    def remap_null_top_level_key(
        self, yaml_string: str, expected_id: str, media_name: str
    ) -> tuple[str, bool]:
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
            remapped = self._rekey_preserving_comments(parsed, None, typed_key)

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

    @staticmethod
    def _rekey_preserving_comments(
        parsed: dict[Any, Any], old_key: Any, new_key: Any
    ) -> dict[Any, Any]:
        """
        Replace a mapping key while keeping ruamel round-trip metadata.

        Rebuilding the document as a plain dict drops the CommentedMap's
        comment attributes, which is where the "# https://mediux.pro/sets/N"
        annotation lives. Those URLs are harvested later for ppsh-bulk.txt,
        so the comments have to survive the re-key.

        Args:
            parsed: Parsed YAML mapping (a CommentedMap in round-trip mode).
            old_key: Key to replace.
            new_key: Key to replace it with.

        Returns:
            A mapping with the key replaced, preserving key order and, when
            the input was a CommentedMap, its comment attributes.
        """
        from ruamel.yaml.comments import CommentedMap

        if not isinstance(parsed, CommentedMap):
            return {
                (new_key if key == old_key else key): value
                for key, value in parsed.items()
            }

        remapped = CommentedMap()
        for key, value in parsed.items():
            remapped[new_key if key == old_key else key] = value

        # Carries over the comment, format, line/col, anchor and tag
        # attributes; the per-key comment entries are then re-filed under the
        # new key so the root key keeps its inline set URL comment.
        parsed.copy_attributes(remapped)
        comment_items = remapped.ca.items
        if old_key in comment_items:
            comment_items[new_key] = comment_items.pop(old_key)

        return remapped

    def detect_mismatched_top_level_key(
        self, yaml_string: str, expected_id: str
    ) -> tuple[str, str] | None:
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
            mismatch is detected, otherwise None. When the document has
            several top-level keys and none of them match, every offending
            key is reported in the first element.
        """
        if not yaml_string or not expected_id:
            return None

        try:
            parsed = self.yaml_service.load_from_string(yaml_string)
            if not isinstance(parsed, dict):
                return None

            # A document with several top-level keys is checked the same way
            # as a single-key one: it is rejected only when NONE of them is the
            # requested ID. A payload that carries the requested ID alongside
            # another title's key is accepted whole, and file_manager's
            # metadata.update() then merges that other title in too. That
            # partial-match case is not handled here.
            actual_keys = _keys_mismatch_expected_id(parsed.keys(), expected_id)
            if not actual_keys:
                return None

            comment = ""
            for actual_key in actual_keys:
                comment_match = re.search(
                    rf"^\s*{re.escape(actual_key)}:\s*#\s*(.*)$",
                    yaml_string,
                    re.MULTILINE,
                )
                if comment_match:
                    comment = comment_match.group(1).strip()
                    break

            return ", ".join(actual_keys), comment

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

            # Mediux keys TV poster sets by TVDB id and movie sets by TMDB id.
            # When no TVDB id is available (Sonarr not configured, or it did
            # not find the show) there is nothing trustworthy to verify a TV
            # key against, so verification is skipped instead of rejecting the
            # item.
            if media_type == "tv":
                expected_key = str(tvdb_id_for_tv) if tvdb_id_for_tv else None
            else:
                expected_key = str(tmdb_id) if tmdb_id else None

            # Same rejection policy as detect_mismatched_top_level_key: a key
            # that is not the requested ID means Mediux served a different
            # title's poster set, so the content must not be used.
            mismatched_keys = _keys_mismatch_expected_id(
                parsed_wrapper.keys(), expected_key
            )
            if mismatched_keys:
                # Bad upstream data, not a script failure - see the matching
                # comment in media_processing._scrape_and_process_mediux_data.
                self.logger.warning(
                    f"Scraped YAML for '{media_name}' (TMDB: {tmdb_id}) is keyed "
                    f"'{', '.join(mismatched_keys)}' instead of expected "
                    f"'{expected_key}' - likely a different title's poster set. "
                    f"Skipping to avoid comparing mismatched data."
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

            if expected_key is not None and expected_key in parsed_wrapper:
                return parsed_wrapper[expected_key]

            # Past the mismatch gate the remaining keys are either null (no
            # label from Mediux) or unverifiable because no expected id exists.
            # A single key is safe to use; several are ambiguous.
            if len(parsed_wrapper) == 1:
                first_key = next(iter(parsed_wrapper))
                self.logger.info(
                    f"Scraped YAML for '{media_name}' (TMDB: {tmdb_id}) was keyed by "
                    f"'{first_key}' and could not be verified against an expected id. "
                    f"Using content from '{first_key}'."
                )
                return parsed_wrapper[first_key]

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
