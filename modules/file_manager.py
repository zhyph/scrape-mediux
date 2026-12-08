"""
File I/O and cache management for Mediux Scraper.

This module handles cache operations, file reading/writing, data persistence,
and bulk data management for the Mediux scraper.
"""

import contextlib
import logging
import os
import shutil
import tempfile
from typing import Any

from modules.base import (
    CachedService,
    FileSystemConstants,
    YAMLService,
    safe_library_name,
)

logger = logging.getLogger(__name__)

# Permissions applied to a newly created data file. tempfile.mkstemp() creates
# its file with 0600, which would make the Kometa output unreadable by other
# users (a common setup when Kometa runs in its own container), so the mode is
# set explicitly before the file is moved into place.
_NEW_FILE_MODE = 0o644

# How many untouched metadata keys to name in the "kept as-is" debug line.
_STALE_KEYS_PREVIEW = 10


def _atomic_write_text(path: str, content: str, encoding: str = "utf-8") -> None:
    """Write text to a file atomically.

    The content is written to a temporary file in the same directory, flushed
    and fsynced, then moved onto the target with os.replace(). A crash, a full
    disk or a SIGKILL therefore leaves the previous version of the file fully
    intact instead of a truncated one - the accumulated Kometa metadata is
    expensive to rebuild, so a partial write is worse than no write at all.

    Args:
        path: Destination file path.
        content: Full text content to write.
        encoding: Text encoding to use.

    Raises:
        OSError: If the file cannot be written or moved into place.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())

        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = _NEW_FILE_MODE
        os.chmod(temp_path, mode)

        os.replace(temp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise


def _folder_display_name(folder_name: str | tuple[str, ...]) -> str:
    """Return the human-readable library/folder name used for the file slug.

    Args:
        folder_name: Library name, or a tuple whose first element is the name.

    Returns:
        The name to slug with safe_library_name().
    """
    return folder_name[0] if isinstance(folder_name, tuple) else folder_name


class BulkDataManager(CachedService):
    """Manages bulk data file operations."""

    def __init__(self, cache_manager=None, yaml_service=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    def load_bulk_data(
        self, bulk_data_file: str, only_set_urls: bool = False
    ) -> dict[str, Any] | set[str]:
        """
        Load bulk data from a YAML file.

        Nothing is cached here: the file is read from disk on every call.

        A failure to read or parse the file is logged (with the path and the
        reason) and reported as an empty result, so it is visible in the log
        rather than looking like "no data collected yet".

        Args:
            bulk_data_file: Path to bulk data file
            only_set_urls: If True, return only set URLs

        Returns:
            Bulk data dictionary or set of URLs
        """
        if os.path.exists(bulk_data_file):
            self.logger.info(f"Loading bulk data from {bulk_data_file}...")
            try:
                with open(bulk_data_file, encoding="utf-8") as f:
                    file_content = f.read()
            except OSError as e:
                self.logger.warning(
                    f"Could not read bulk data file {bulk_data_file}: {e}. "
                    "Continuing as if it were empty."
                )
                return set() if only_set_urls else {"metadata": {}}

            if only_set_urls:
                from modules.data_processor import SetURLExtractor

                extractor = SetURLExtractor()
                bulk_data = extractor.extract_set_urls(file_content)
                self.logger.info(f"Loaded {len(bulk_data)} set URLs from bulk data.")
            else:
                try:
                    bulk_data = self.yaml_service.load_from_string(file_content)
                    if (
                        bulk_data
                        and "metadata" in bulk_data
                        and isinstance(bulk_data["metadata"], dict)
                    ):
                        bulk_data["metadata"] = {
                            str(k): v for k, v in bulk_data["metadata"].items()
                        }
                    self.logger.info("Bulk data loaded successfully.")
                except Exception as e:
                    self.logger.error(
                        f"Error loading bulk data from {bulk_data_file}: {e}"
                    )
                    bulk_data = {"metadata": {}}

                if bulk_data is None:
                    # YAMLService swallows parse errors and returns None, so
                    # report the malformed file here instead of letting it look
                    # like an empty one.
                    self.logger.warning(
                        f"Bulk data file {bulk_data_file} could not be parsed as "
                        "YAML (see the preceding error). Continuing as if it "
                        "were empty."
                    )

            if not bulk_data:
                self.logger.warning(
                    f"No data found in bulk data file {bulk_data_file}."
                )
                empty_result = set() if only_set_urls else {"metadata": {}}
                return empty_result

            return bulk_data

        self.logger.debug(f"Bulk data file {bulk_data_file} not found.")
        empty_result = set() if only_set_urls else {"metadata": {}}
        return empty_result


class FileWriter(CachedService):
    """Handles writing data to files and managing output directories."""

    def __init__(self, cache_manager=None, yaml_service=None):
        # Initialize parent class (provides self.cache_manager and self.logger)
        super().__init__(cache_manager)
        self.yaml_service = yaml_service if yaml_service else YAMLService()

    def _collect_existing_urls_from_yaml_files(self) -> set[str]:
        """
        Collect existing set URLs from all YAML files in the kometa output directory.

        Returns:
            Set of existing URLs
        """
        existing_urls = set()
        kometa_dir = FileSystemConstants.KOMETA_DIR

        if not os.path.exists(kometa_dir):
            self.logger.debug("Kometa output directory doesn't exist yet")
            return existing_urls

        # Scan all YAML files in the kometa directory
        bulk_manager = BulkDataManager()
        for filename in os.listdir(kometa_dir):
            if filename.endswith(FileSystemConstants.DATA_FILE_SUFFIX):
                file_path = os.path.join(kometa_dir, filename)
                file_urls = bulk_manager.load_bulk_data(
                    bulk_data_file=file_path, only_set_urls=True
                )
                existing_urls.update(file_urls)
                self.logger.debug(f"Collected {len(file_urls)} URLs from {filename}")

        self.logger.debug(f"Total existing URLs collected: {len(existing_urls)}")
        return existing_urls

    def _update_data_file(
        self,
        folder_name: str | tuple[str, ...],
        data_to_write: dict[str, Any],
        existing_urls_set: set[str],
    ) -> tuple[str, int]:
        """
        Update a data file with new data.

        Args:
            folder_name: Name of the folder/file
            data_to_write: Data to write
            existing_urls_set: Set to update with new URLs

        Returns:
            Tuple of (file_name, total_urls_added)

        Raises:
            RuntimeError: If the merged data cannot be serialized.
        """
        name_to_process = _folder_display_name(folder_name)
        safe_folder = safe_library_name(name_to_process)
        file_name = os.path.join(
            FileSystemConstants.KOMETA_DIR,
            f"{safe_folder}{FileSystemConstants.DATA_FILE_SUFFIX}",
        )
        total_urls = 0

        file_data = {"metadata": {}}
        if os.path.exists(file_name):
            with open(file_name, encoding="utf-8") as f:
                loaded_data = self.yaml_service.load_from_string(f.read())
                if loaded_data and "metadata" in loaded_data:
                    file_data = loaded_data
                elif loaded_data:
                    file_data["metadata"] = loaded_data

        if not isinstance(file_data.get("metadata"), dict):
            # A hand-edited file can carry a non-mapping 'metadata' value,
            # which the merge below cannot work with. Start from an empty
            # mapping rather than raising mid-write.
            self.logger.warning(
                f"'metadata' in '{file_name}' is not a mapping; "
                "rebuilding it from this run's data."
            )
            file_data["metadata"] = {}

        from modules.data_processor import SetURLExtractor

        extractor = SetURLExtractor()

        # Track keys written by this run only, so refreshing a pre-existing
        # entry (the normal case on every re-run) isn't flagged as a
        # collision - only two different items in this run mapping to the
        # same metadata key is a genuine collision worth warning about.
        keys_written_this_run: set[str] = set()
        keys_already_on_disk: set[str] = set(file_data["metadata"])

        for key, item_yaml_data in data_to_write.items():
            parsed_item_yaml = self.yaml_service.load_from_string(item_yaml_data)
            if parsed_item_yaml:
                new_keys = set(parsed_item_yaml)
                # A Mediux collection set lists every media ID it covers, so
                # two items in the same run legitimately carry the same keys
                # (Alien: Covenant and Prometheus both ship the whole set).
                # That is only worth reporting when the content actually
                # differs; warning on key overlap alone produced hundreds of
                # warnings for identical data on a normal run.
                collisions = sorted(
                    k
                    for k in new_keys & keys_written_this_run
                    if file_data["metadata"].get(k) != parsed_item_yaml.get(k)
                )
                if collisions:
                    self.logger.warning(
                        f"Overwriting metadata key(s) {collisions} in "
                        f"'{file_name}' with different content: multiple scraped "
                        f"items this run map to the same key while merging data "
                        f"for '{key}'."
                    )
                keys_written_this_run.update(new_keys)
                # Merge the parsed YAML content directly into metadata
                # instead of nesting it under the key
                file_data["metadata"].update(parsed_item_yaml)
                # update() keeps the old key comments, which name the old set.
                new_comments = getattr(parsed_item_yaml, "ca", None)
                old_comments = getattr(file_data["metadata"], "ca", None)
                if new_comments and old_comments:
                    old_comments.items.update(new_comments.items)
            item_urls = extractor.extract_set_urls(yaml_data=item_yaml_data)
            existing_urls_set.update(item_urls)
            total_urls += len(item_urls)

        # Entries are only ever merged in, never removed. This is a DEBUG note,
        # not a warning: `data_to_write` holds only the items this run actually
        # re-scraped, and the pipeline deliberately skips anything already
        # present in the file (every movie already in the YAML, every ended TV
        # show), so "not rewritten this run" is the normal case and says
        # nothing about whether the item is still in Plex. Deriving a pruning
        # recommendation from it would tell the user to delete good data.
        if keys_written_this_run:
            untouched_keys = keys_already_on_disk - keys_written_this_run
            if untouched_keys:
                sample = sorted(str(k) for k in untouched_keys)
                preview = ", ".join(sample[:_STALE_KEYS_PREVIEW])
                if len(sample) > _STALE_KEYS_PREVIEW:
                    preview += f", ... (+{len(sample) - _STALE_KEYS_PREVIEW} more)"
                noun = "entry was" if len(sample) == 1 else "entries were"
                self.logger.debug(
                    f"{len(sample)} existing {noun} not rewritten by this run "
                    f"and kept as-is in '{file_name}' (skipped as unchanged, or "
                    f"not part of this run): {preview}."
                )

        yaml_string = self.yaml_service.dump_to_string(file_data)
        if not yaml_string:
            raise RuntimeError(
                f"Refusing to write '{file_name}': the merged data could not be "
                "serialized to YAML. The existing file is left untouched."
            )
        _atomic_write_text(file_name, yaml_string)

        return file_name, total_urls

    def prune_entries(self, library: str, keys: set[str]) -> None:
        """Drop metadata entries from a library's data file so they re-scrape."""
        file_name = os.path.join(
            FileSystemConstants.KOMETA_DIR,
            f"{safe_library_name(library)}{FileSystemConstants.DATA_FILE_SUFFIX}",
        )
        if not os.path.exists(file_name):
            return
        with open(file_name, encoding="utf-8") as f:
            data = self.yaml_service.load_from_string(f.read())
        metadata = data.get("metadata") if data else None
        if not isinstance(metadata, dict):
            return

        stale = [k for k in metadata if str(k) in keys]
        if not stale:
            return
        for key in stale:
            del metadata[key]
        yaml_string = self.yaml_service.dump_to_string(data)
        if yaml_string:
            _atomic_write_text(file_name, yaml_string)
            self.logger.info(f"Removed {len(stale)} entries from '{file_name}'.")

    def copy_to_output_dir(self, output_dir_global: str | None) -> None:
        """
        Copy the generated Kometa files to the user's output directory.

        This is the public entry point used by --copy_only in main.py. The
        underscore-prefixed name is kept as an alias so any existing caller
        keeps working.

        Args:
            output_dir_global: Output directory path
        """
        if not output_dir_global:
            return

        self.logger.info(f"Copying files to {output_dir_global}...")
        if not os.path.exists(output_dir_global):
            os.makedirs(output_dir_global, exist_ok=True)
            self.logger.debug(f"Created output directory {output_dir_global}.")

        kometa_out_dir = FileSystemConstants.KOMETA_DIR
        if not os.path.exists(kometa_out_dir):
            self.logger.warning(
                f"Source directory {kometa_out_dir} does not exist. Nothing to copy."
            )
            return

        for filename in os.listdir(kometa_out_dir):
            src_file = os.path.join(kometa_out_dir, filename)
            dst_file = os.path.join(output_dir_global, filename)
            shutil.copy2(src_file, dst_file)
        self.logger.info(f"Files copied to {output_dir_global}.")

    # Backwards-compatible alias for the previous private name.
    _copy_to_output_dir = copy_to_output_dir

    def _warn_on_slug_collisions(
        self, new_data: dict[Any, dict[str, str]]
    ) -> dict[str, set[str]]:
        """
        Warn when distinct library names in this run share one output file.

        The slug drops every character outside [A-Za-z0-9_-], so "TV Shows",
        "TV-Shows" and "tv/shows" all resolve to tv_shows_data.yml and would be
        merged into a single Kometa file. The slug itself is deliberately left
        alone (changing it would orphan every existing ./out/kometa file), so
        the collision is reported instead.

        Args:
            new_data: Mapping of library/folder name to its scraped data.

        Returns:
            Mapping of slug to the set of distinct names that produced it.
        """
        names_by_slug: dict[str, set[str]] = {}
        for folder_name in new_data:
            name = _folder_display_name(folder_name)
            names_by_slug.setdefault(safe_library_name(name), set()).add(name)

        for slug, names in names_by_slug.items():
            if len(names) > 1:
                self.logger.warning(
                    f"Libraries {sorted(names)} all map to the same output file "
                    f"'{slug}{FileSystemConstants.DATA_FILE_SUFFIX}'; their "
                    "metadata will be merged together. Rename them so their "
                    "names differ by more than punctuation or case."
                )

        return names_by_slug

    def write_data_to_files(
        self,
        new_data: dict[str, dict[str, str]],
        output_dir_global: str | None,
    ) -> None:
        """
        Write all collected data to files with support for both Plex and folder modes.

        Args:
            new_data: Mapping of library/folder name (or tuple whose first
                element is the name) to the scraped YAML strings for it.
            output_dir_global: Optional directory the written files are copied
                to afterwards. No copy is made when it is None.
        """
        self.logger.info("Writing data to files...")

        self._warn_on_slug_collisions(new_data)

        os.makedirs(FileSystemConstants.KOMETA_DIR, exist_ok=True)
        self.logger.debug(
            f"Ensured output directory '{FileSystemConstants.KOMETA_DIR}' exists."
        )

        # Collect existing URLs from all YAML files in kometa directory
        existing_urls = self._collect_existing_urls_from_yaml_files()

        updated_files_list = []
        total_urls_written = 0
        refused: list[str] = []

        for folder_name, data_for_folder in new_data.items():
            try:
                file_name_str, urls_in_file = self._update_data_file(
                    folder_name=folder_name,
                    data_to_write=data_for_folder,
                    existing_urls_set=existing_urls,
                )
            except RuntimeError as e:
                self.logger.error(str(e))
                refused.append(str(e))
                continue
            updated_files_list.append(file_name_str)
            total_urls_written += urls_in_file

        if updated_files_list:
            self.logger.info(
                f"Updated {len(updated_files_list)} files "
                f"({total_urls_written} set URLs written): "
                f"{', '.join(updated_files_list)}"
            )
        else:
            self.logger.info("No data files were updated.")

        self.logger.info(f"Collected a total of {len(existing_urls)} unique set URLs.")

        _atomic_write_text(
            FileSystemConstants.BULK_FILE_PATH,
            "".join(f"{url}\n" for url in sorted(existing_urls)),
        )
        self.logger.info(f"Set URLs updated in '{FileSystemConstants.BULK_FILE_PATH}'.")

        self.logger.info("Data writing completed.")

        self._copy_to_output_dir(output_dir_global)

        # Raised last so one bad file does not cost the others, but the run
        # still fails and the sync state is not advanced.
        if refused:
            raise RuntimeError(" ".join(refused))
