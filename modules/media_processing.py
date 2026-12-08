"""
Media processing module for Mediux Scraper.

This module handles the processing of individual media items,
including fetching artwork, data comparison, and result management.
"""

import logging
import re
from io import StringIO
from typing import Any, ClassVar

# Import global YAML parser instance
from modules.config import yaml_parser
from modules.mediux_api import fetch_title

logger = logging.getLogger(__name__)


class ServiceFactory:
    """Factory for creating and managing service instances.

    The cache is process-wide, so in cron/daemon mode it outlives a single
    run() call. Services that capture the global cache manager at construction
    are therefore rebuilt whenever that manager has been swapped, and reset()
    is available for callers that want to drop every instance up front.
    """

    _instances: ClassVar[dict[str, Any]] = {}

    @classmethod
    def reset(cls) -> None:
        """Drop every memoized service instance.

        Call this at the start of a run so no service can carry state (such as
        a cache manager) over from a previous run in the same process.
        """
        cls._instances.clear()

    @classmethod
    def get_tmdb_client(cls, api_key):
        """Get or create TMDBClient instance."""
        key = f"tmdb_{api_key}"
        if key not in cls._instances:
            from modules.tmdb_client import TMDBClient

            cls._instances[key] = TMDBClient(api_key)
        return cls._instances[key]

    @classmethod
    def get_comparison_engine(cls):
        """Get or create DataComparisonEngine instance.

        DataComparisonEngine binds the global cache manager at construction, so
        the memoized instance is discarded whenever that global has been
        replaced (run() swaps it on every invocation).
        """
        from modules.intelligent_cache import get_cache_manager

        key = "comparison_engine"
        cache_manager = get_cache_manager()
        instance = cls._instances.get(key)

        if (
            instance is None
            or getattr(instance, "cache_manager", None) is not cache_manager
        ):
            from modules.data_processor import DataComparisonEngine

            instance = DataComparisonEngine(cache_manager=cache_manager)
            cls._instances[key] = instance

        return instance


class MediaProcessingPipeline:
    """Pipeline for processing single media items with all helper functionality."""

    def should_skip_scraping(
        self,
        *,
        media_name,
        media_type,
        tmdb_id,
        key_for_log,
        ended_status,
        is_in_yaml,
        process_all_flag,
    ):
        """Determine if scraping should be skipped based on series status and existing data."""
        if is_in_yaml and not process_all_flag:
            if media_type == "tv":
                if ended_status:
                    logger.info(
                        f"⏭️  SKIPPING: {media_name} (ID: {key_for_log}, TMDB: {tmdb_id}) - ENDED series already in YAML."
                    )
                    return True
                else:
                    logger.info(
                        f"📺 ONGOING TV SHOW: {media_name} (ID: {key_for_log}, TMDB: {tmdb_id}) is in YAML. Will check for changes."
                    )
                    return False
            elif media_type == "movie":
                logger.info(
                    f"⏭️  SKIPPING: {media_name} (TMDB: {tmdb_id}) - Movie already in YAML."
                )
                return True
        return False

    def _resolve_tmdb_id(
        self,
        *,
        media_id_from_folder,
        external_source_type,
        media_type_from_plex,
        media_name,
        tmdb_client,
    ):
        """Resolve TMDB ID and media type with error handling."""
        tmdb_id = None
        media_type = media_type_from_plex

        if external_source_type == "tmdb_id":
            tmdb_id = media_id_from_folder
            if not media_type:
                try:
                    _, media_type = tmdb_client.fetch_tmdb_id(
                        media_id=tmdb_id,
                        external_source="tmdb_id",
                        media_name=media_name,
                    )
                except Exception as e:
                    logger.error(
                        f"Error determining media type for TMDB ID {tmdb_id}: {e}"
                    )
                    return None, None
        else:
            if not tmdb_client.api_key:
                logger.error(
                    f"TMDB API key is missing. Cannot fetch TMDB ID for {media_name}."
                )
                return None, None
            try:
                tmdb_id, media_type_from_fetch = tmdb_client.fetch_tmdb_id(
                    media_id=media_id_from_folder,
                    external_source=external_source_type,
                    media_name=media_name,
                )
                if not media_type:
                    media_type = media_type_from_fetch
            except Exception as e:
                logger.error(
                    f"  - Error fetching TMDB ID for {external_source_type} {media_id_from_folder}: {e}"
                )
                return None, None

        return tmdb_id, media_type

    def _check_sonarr_status(
        self,
        *,
        media_type,
        media_name,
        tmdb_id,
        sonarr_api_key,
        sonarr_endpoint,
        api_key=None,
    ):
        """Resolve a TV series' TVDB ID and ended status.

        Kometa keys TV metadata by TVDB ID. Sonarr is the primary source but is
        optional, so TMDB's external_ids endpoint is used as a second one.
        """
        tvdb_id_for_tv, ended_status = None, None

        if media_type == "tv" and sonarr_api_key and sonarr_endpoint:
            from modules.external_services import SonarrClient

            sonarr_client = SonarrClient(sonarr_api_key, sonarr_endpoint)
            tvdb_id_for_tv, ended_status = sonarr_client.check_series_status(
                media_name=media_name,
                tmdb_id=tmdb_id,
            )

        if media_type == "tv" and not tvdb_id_for_tv and api_key:
            resolved_tvdb_id, conclusive = ServiceFactory.get_tmdb_client(
                api_key=api_key
            ).fetch_tvdb_id_for_tv(str(tmdb_id))
            if resolved_tvdb_id:
                tvdb_id_for_tv = resolved_tvdb_id
            elif not conclusive:
                logger.warning(
                    f"Could not reach TMDB to resolve a TVDB ID for "
                    f"'{media_name}' (TMDB: {tmdb_id})."
                )

        return tvdb_id_for_tv, ended_status

    def _get_existing_yaml_data(
        self,
        *,
        media_type,
        tvdb_id_for_tv,
        tmdb_id,
        media_id_from_folder,
        folder_map_for_media,
        folder_bulk_data,
    ):
        """Find and return existing YAML content, status, and log key."""
        old_yaml_content, is_already_in_yaml, key_for_log = None, False, None

        # Keys to look an existing entry up by, in order of preference.
        #
        # A TV show is normally stored under its TVDB ID. On an install without
        # Sonarr the TVDB ID used to be unavailable, so those entries were
        # written under the TMDB ID instead. Looking only under the TVDB ID
        # would miss them: each show would be re-fetched and re-written under
        # the new key while the old TMDB-keyed entry lingered forever (the
        # writer merges, never removes).
        # Checking the legacy key as well keeps the upgrade in place.
        if media_type == "tv":
            key_for_log = tvdb_id_for_tv
            lookup_keys = [tvdb_id_for_tv, tmdb_id]
        elif media_type == "movie":
            key_for_log = tmdb_id
            lookup_keys = [tmdb_id]
        else:
            lookup_keys = []

        candidates = [str(key) for key in lookup_keys if key]
        if key_for_log:
            key_for_log = str(key_for_log)

        for candidate in candidates:
            for f_name_map in folder_map_for_media.get(media_id_from_folder, []):
                key_for_bulk_data = (
                    f_name_map[0] if isinstance(f_name_map, tuple) else f_name_map
                )
                f_bulk_data = folder_bulk_data.get(key_for_bulk_data, {})
                metadata = f_bulk_data.get("metadata", {})

                if candidate in metadata:
                    old_yaml_content = metadata[candidate]
                    is_already_in_yaml = True
                    if candidate != key_for_log:
                        logger.debug(
                            f"Found an existing entry for TMDB {tmdb_id} under the "
                            f"legacy key '{candidate}' rather than '{key_for_log}'."
                        )
                    break
            if is_already_in_yaml:
                break

        return old_yaml_content, is_already_in_yaml, key_for_log

    def _extract_comparable_content(
        self,
        *,
        raw_yaml_data,
        media_name,
        media_type,
        tmdb_id,
        tvdb_id_for_tv,
        comparison_engine,
    ):
        """Extract comparable content from YAML data - helper function."""
        return comparison_engine.extract_comparable_content_from_scraped_yaml(
            raw_yaml_data=raw_yaml_data,
            media_name=media_name,
            media_type=media_type,
            tmdb_id=tmdb_id,
            tvdb_id_for_tv=tvdb_id_for_tv,
            remove_paths=None,
        )

    def _handle_filtered_empty_case(
        self,
        *,
        parsed_yaml,
        media_name,
        tmdb_id,
    ):
        """Handle the case where filtering resulted in empty structure."""
        media_id_key = next(iter(parsed_yaml.keys()))
        # Emit an explicit empty mapping, never a bare "<id>:". A bare key
        # re-parses as {id: None}, and the writer's metadata.update() would put
        # that null into the Kometa file, which Kometa cannot read at all.
        #
        # This does not preserve what was previously stored for the id: the
        # writer replaces the entry either way, so the on-disk value becomes an
        # empty mapping. That is the intended outcome here - remove_paths asked
        # for every path of this item to be stripped - but it does mean the
        # previous content is discarded, not merged.
        final_yaml_data = f"# Filtered empty by remove_paths\n{media_id_key}: {{}}\n"
        logger.info(
            f"Filtering resulted in empty structure for '{media_name}' (TMDB: {tmdb_id}) - marked as filtered empty"
        )
        return final_yaml_data, None

    def _apply_yaml_filters(
        self,
        *,
        parsed_yaml,
        remove_paths,
    ):
        """Apply YAML filtering logic."""
        from modules.data_processor import YAMLDataFilter

        filter_engine = YAMLDataFilter()
        return filter_engine.filter_yaml_data_by_paths(
            yaml_data=parsed_yaml,
            remove_paths=remove_paths,
        )

    def _blank_empty_mappings(self, node, depth: int = 0) -> None:
        """Replace nested empty mappings with None, in place.

        Filtering can leave placeholder entries (a season that lost all of its
        fields) as empty mappings. Kometa expects `1:` rather than `1: {}`.
        This is done on the parsed structure instead of by rewriting the dumped
        text, so comments and quoted scalars that happen to contain "x: {}"
        cannot be corrupted. Top-level media entries are left as-is so they
        never turn into a null-valued key.
        """
        if isinstance(node, dict):
            for key, value in list(node.items()):
                if isinstance(value, dict) and not value and depth >= 1:
                    node[key] = None
                else:
                    self._blank_empty_mappings(value, depth + 1)
        elif isinstance(node, list):
            for item in node:
                self._blank_empty_mappings(item, depth + 1)

    def _process_filtered_yaml(
        self,
        *,
        filtered_yaml,
    ):
        """Process filtered YAML result and convert to string."""
        self._blank_empty_mappings(filtered_yaml)

        string_stream = StringIO()
        yaml_parser.dump(filtered_yaml, string_stream)
        return string_stream.getvalue()

    def _perform_yaml_filtering(
        self,
        *,
        parsed_yaml,
        media_name,
        tmdb_id,
        new_raw_yaml,
        comparison_engine,
        media_type,
        tvdb_id_for_tv,
        remove_paths,
    ):
        """Perform YAML filtering and return final data and comparable content."""
        filtered_yaml = self._apply_yaml_filters(
            parsed_yaml=parsed_yaml,
            remove_paths=remove_paths,
        )

        if filtered_yaml:
            # The marker is nested under each emptied media-ID key. A collection
            # set has several: siblings left with nothing are dropped so they do
            # not blank an existing entry. The requested title comes first.
            requested = next(iter(parsed_yaml))
            emptied = [
                key
                for key, value in filtered_yaml.items()
                if isinstance(value, dict) and value.get("_filtered_empty_") is True
            ]
            for key in emptied:
                if key != requested:
                    del filtered_yaml[key]

            if requested in emptied and len(filtered_yaml) > 1:
                filtered_yaml[requested] = {}

            if requested in emptied and len(filtered_yaml) == 1:
                return self._handle_filtered_empty_case(
                    parsed_yaml=parsed_yaml,
                    media_name=media_name,
                    tmdb_id=tmdb_id,
                )
            else:
                final_yaml_data = self._process_filtered_yaml(
                    filtered_yaml=filtered_yaml,
                )
                new_comparable_content = self._extract_comparable_content(
                    raw_yaml_data=final_yaml_data,
                    media_name=media_name,
                    media_type=media_type,
                    tmdb_id=tmdb_id,
                    tvdb_id_for_tv=tvdb_id_for_tv,
                    comparison_engine=comparison_engine,
                )
                return final_yaml_data, new_comparable_content
        else:
            final_yaml_data = new_raw_yaml
            logger.warning(
                f"Filtering resulted in empty YAML for '{media_name}' (TMDB: {tmdb_id}), keeping original"
            )
            new_comparable_content = self._extract_comparable_content(
                raw_yaml_data=final_yaml_data,
                media_name=media_name,
                media_type=media_type,
                tmdb_id=tmdb_id,
                tvdb_id_for_tv=tvdb_id_for_tv,
                comparison_engine=comparison_engine,
            )
            return final_yaml_data, new_comparable_content

    def _handle_filtering_error(
        self,
        *,
        media_name,
        tmdb_id,
        new_raw_yaml,
        comparison_engine,
        media_type,
        tvdb_id_for_tv,
        e,
    ):
        """Handle YAML filtering errors and return fallback data."""
        logger.error(f"Failed to filter YAML for '{media_name}' (TMDB: {tmdb_id}): {e}")
        final_yaml_data = new_raw_yaml
        new_comparable_content = self._extract_comparable_content(
            raw_yaml_data=final_yaml_data,
            media_name=media_name,
            media_type=media_type,
            tmdb_id=tmdb_id,
            tvdb_id_for_tv=tvdb_id_for_tv,
            comparison_engine=comparison_engine,
        )
        return final_yaml_data, new_comparable_content

    def _apply_filtering_and_extract_content(
        self,
        *,
        new_raw_yaml,
        media_name,
        tmdb_id,
        tvdb_id_for_tv,
        media_type,
        remove_paths,
        comparison_engine,
    ):
        """Apply filtering and extract comparable content from YAML data."""
        final_yaml_data = new_raw_yaml
        new_comparable_content = None

        if remove_paths:
            try:
                parsed_yaml = yaml_parser.load(new_raw_yaml)

                if parsed_yaml and isinstance(parsed_yaml, dict):
                    final_yaml_data, new_comparable_content = (
                        self._perform_yaml_filtering(
                            parsed_yaml=parsed_yaml,
                            media_name=media_name,
                            tmdb_id=tmdb_id,
                            new_raw_yaml=new_raw_yaml,
                            comparison_engine=comparison_engine,
                            media_type=media_type,
                            tvdb_id_for_tv=tvdb_id_for_tv,
                            remove_paths=remove_paths,
                        )
                    )
                else:
                    # Fall back to original extraction if parsing failed
                    new_comparable_content = self._extract_comparable_content(
                        raw_yaml_data=final_yaml_data,
                        media_name=media_name,
                        media_type=media_type,
                        tmdb_id=tmdb_id,
                        tvdb_id_for_tv=tvdb_id_for_tv,
                        comparison_engine=comparison_engine,
                    )
            except Exception as e:
                final_yaml_data, new_comparable_content = self._handle_filtering_error(
                    media_name=media_name,
                    tmdb_id=tmdb_id,
                    new_raw_yaml=new_raw_yaml,
                    comparison_engine=comparison_engine,
                    media_type=media_type,
                    tvdb_id_for_tv=tvdb_id_for_tv,
                    e=e,
                )
        else:
            # No filtering needed
            new_comparable_content = self._extract_comparable_content(
                raw_yaml_data=final_yaml_data,
                media_name=media_name,
                media_type=media_type,
                tmdb_id=tmdb_id,
                tvdb_id_for_tv=tvdb_id_for_tv,
                comparison_engine=comparison_engine,
            )

        return final_yaml_data, new_comparable_content

    def _perform_comparison_and_update(
        self,
        *,
        comparison_engine,
        media_name,
        media_type,
        tvdb_id_for_tv,
        tmdb_id,
        old_yaml_content,
        new_comparable_content,
        final_yaml_data,
        updated_titles_list,
        folder_map_for_media,
        media_id_from_folder,
        new_data,
    ):
        """Perform comparison, update lists, and store new data."""
        id_for_comp_log = (
            tvdb_id_for_tv if media_type == "tv" and tvdb_id_for_tv else tmdb_id
        )

        title_should_be_updated_flag = comparison_engine.compare_yaml_and_log_changes(
            media_name=media_name,
            media_type=media_type,
            id_for_logging=id_for_comp_log,
            old_content=old_yaml_content,
            new_content_to_compare=new_comparable_content,
        )

        if title_should_be_updated_flag:
            log_id_str = (
                f"TVDB: {tvdb_id_for_tv}"
                if media_type == "tv" and tvdb_id_for_tv
                else f"TMDB: {tmdb_id}"
            )
            updated_titles_list.append((media_name, log_id_str, tmdb_id, media_type))

        # Store data in new_data for each folder
        for folder_name in folder_map_for_media.get(media_id_from_folder, []):
            new_data[folder_name][tmdb_id] = final_yaml_data


def _log_media_header(
    media_name: str, media_id_from_folder, folder_map_for_media
) -> None:
    """Log the start-of-processing header for a single media item."""
    media_separator = "=" * 60
    library_name = "Unknown"
    if folder_map_for_media and media_id_from_folder:
        folder_entries = folder_map_for_media.get(media_id_from_folder, [])
        if folder_entries:
            first_entry = folder_entries[0]
            library_name = (
                first_entry[0] if isinstance(first_entry, tuple) else first_entry
            )
    logger.info(media_separator)
    logger.info(f"🎬 STARTING: {media_name} [Library: {library_name}]")
    logger.info(f"   Source ID: {media_id_from_folder}")
    logger.info(media_separator)


def process_single_media_item(
    *,
    media_id_from_folder,
    media_name,
    external_source_type,
    folder_map_for_media,
    config,
    media_type_from_plex=None,
    context,
) -> bool:
    """Process a single media item.

    Args:
        media_id_from_folder: Media identifier from folder structure
        media_name: Name of the media item
        external_source_type: Type of external source (e.g., 'tmdb_id', 'imdb_id')
        folder_map_for_media: Mapping of folders to media items
        config: MediaProcessingConfig object containing processing parameters
        media_type_from_plex: Optional media type hint from Plex
        context: ScraperContext carrying the API client and sync state

    Returns:
        True when MediUX was queried, False when the item was skipped.

    Raises:
        MediuxAPIError: When MediUX could not be queried.
    """
    # Extract values from context for easier access
    new_data = context.new_data
    folder_bulk_data = context.folder_bulk_data
    updated_titles_list = context.updated_titles_list

    pipeline = MediaProcessingPipeline()
    tmdb_client = ServiceFactory.get_tmdb_client(config.api_key)
    comparison_engine = ServiceFactory.get_comparison_engine()

    _log_media_header(media_name, media_id_from_folder, folder_map_for_media)

    # Resolve TMDB ID and media type
    tmdb_id, media_type = pipeline._resolve_tmdb_id(
        media_id_from_folder=media_id_from_folder,
        external_source_type=external_source_type,
        media_type_from_plex=media_type_from_plex,
        media_name=media_name,
        tmdb_client=tmdb_client,
    )

    if not tmdb_id or media_type not in ("movie", "tv"):
        return False

    state = context.state
    title = f"{media_type}:{tmdb_id}"

    tvdb_id_for_tv, ended_status = pipeline._check_sonarr_status(
        media_type=media_type,
        media_name=media_name,
        tmdb_id=tmdb_id,
        sonarr_api_key=config.sonarr_api_key,
        sonarr_endpoint=config.sonarr_endpoint,
        api_key=config.api_key,
    )
    # A show written under the TVDB ID that only MediUX knew about.
    if media_type == "tv" and not tvdb_id_for_tv:
        last_key = state.known_key(title)
        if last_key != str(tmdb_id):
            tvdb_id_for_tv = last_key

    def existing(folder_map) -> tuple:
        return pipeline._get_existing_yaml_data(
            media_type=media_type,
            tvdb_id_for_tv=tvdb_id_for_tv,
            tmdb_id=tmdb_id,
            media_id_from_folder=media_id_from_folder,
            folder_map_for_media=folder_map,
            folder_bulk_data=folder_bulk_data,
        )

    # Check existing YAML data, overall and per library
    old_yaml_content, is_already_in_yaml, key_for_log = existing(folder_map_for_media)
    present = [
        existing({media_id_from_folder: [library]})[1]
        for library in folder_map_for_media.get(media_id_from_folder, [])
    ]

    # Determine if we should skip scraping based on series status
    should_skip = pipeline.should_skip_scraping(
        media_name=media_name,
        media_type=media_type,
        tmdb_id=tmdb_id,
        key_for_log=key_for_log,
        ended_status=ended_status,
        is_in_yaml=is_already_in_yaml,
        process_all_flag=config.process_all,
    )

    if not should_skip and state.should_skip(title, present):
        logger.info(f"⏭️  SKIPPING: {media_name} - no changes on MediUX since last run.")
        should_skip = True

    if should_skip:
        logger.info(f"{'=' * 60}\n")
        return False

    current_images: list[str] = []
    keep_keys: set[str] = set()
    if config.keep_current_set:
        current_images = re.findall(
            r"mediux\.(?:pro|io)/assets/(?:\w+/)?([0-9a-f-]{36})",
            str(old_yaml_content),
        )
        for library in folder_map_for_media.get(media_id_from_folder, []):
            name = library[0] if isinstance(library, tuple) else library
            keep_keys.update(folder_bulk_data.get(name, {}).get("metadata", {}))

    artwork = fetch_title(
        context.mediux,
        media_type,
        tmdb_id,
        tvdb_id=tvdb_id_for_tv,
        preferred_users=config.preferred_users,
        excluded_users=config.excluded_users,
        current_images=current_images,
        keep_keys=keep_keys,
    )

    if artwork.text is None:
        logger.warning(
            f"No poster set available on Mediux for '{media_name}' (TMDB ID {tmdb_id})."
        )
        # "found" is what the next run expects to see in the YAML, so an
        # existing entry still counts.
        state.remember(
            title,
            found=bool(present) and all(present),
            ids=artwork.ids,
            key=artwork.key,
        )
        return True

    if media_type == "tv" and artwork.key != str(tmdb_id):
        tvdb_id_for_tv = artwork.key

    # Apply filtering and extract comparable content
    final_yaml_data, new_comparable_content = (
        pipeline._apply_filtering_and_extract_content(
            new_raw_yaml=artwork.text,
            media_name=media_name,
            tmdb_id=tmdb_id,
            tvdb_id_for_tv=tvdb_id_for_tv,
            media_type=media_type,
            remove_paths=config.remove_paths,
            comparison_engine=comparison_engine,
        )
    )

    # Perform comparison and update lists
    pipeline._perform_comparison_and_update(
        comparison_engine=comparison_engine,
        media_name=media_name,
        media_type=media_type,
        tvdb_id_for_tv=tvdb_id_for_tv,
        tmdb_id=tmdb_id,
        old_yaml_content=old_yaml_content,
        new_comparable_content=new_comparable_content,
        final_yaml_data=final_yaml_data,
        updated_titles_list=updated_titles_list,
        folder_map_for_media=folder_map_for_media,
        media_id_from_folder=media_id_from_folder,
        new_data=new_data,
    )

    state.remember(title, found=True, ids=artwork.ids, key=artwork.key)

    # Mark completion of this media item with prominent separator
    logger.info(f"✅ COMPLETED: {media_name}")
    logger.info(f"{'=' * 60}\n")
    return True
