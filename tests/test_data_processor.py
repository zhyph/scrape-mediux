"""Regression tests for YAML filtering correctness in data_processor.py."""

import pytest

from modules.data_processor import (
    DataComparisonEngine,
    YAMLDataFilter,
    YAMLStructureProcessor,
)


def test_detect_mismatched_top_level_key_flags_wrong_title():
    """MediUX has been observed serving a completely different title's poster
    set on a media item's page (e.g. a sequel/prequel). A non-null top-level
    key that doesn't match the requested ID must be flagged so the caller can
    skip it instead of writing the wrong title's data to Kometa."""
    processor = YAMLStructureProcessor()
    yaml_string = (
        "  762509: # Mufasa: The Lion King (2024) Poster by someone on MediUX.\n"
        "    url_poster: https://example.com/poster.jpg\n"
    )

    result = processor.detect_mismatched_top_level_key(
        yaml_string=yaml_string, expected_id="420818"
    )

    assert result is not None
    actual_key, comment = result
    assert actual_key == "762509"
    assert "Mufasa" in comment


def test_detect_mismatched_top_level_key_ignores_matching_key():
    """A top-level key that matches the expected ID is correct data and must
    not be flagged."""
    processor = YAMLStructureProcessor()
    yaml_string = "420818:\n  url_poster: https://example.com/poster.jpg\n"

    result = processor.detect_mismatched_top_level_key(
        yaml_string=yaml_string, expected_id="420818"
    )

    assert result is None


def test_detect_mismatched_top_level_key_ignores_null_key():
    """A null top-level key is handled separately by remap_null_top_level_key
    (the content is legitimately correct, just missing a label) and must not
    be flagged as a mismatch here."""
    processor = YAMLStructureProcessor()
    yaml_string = "null:\n  url_poster: https://example.com/poster.jpg\n"

    result = processor.detect_mismatched_top_level_key(
        yaml_string=yaml_string, expected_id="420818"
    )

    assert result is None


def test_filter_yaml_data_by_paths_marks_fully_filtered_media_as_empty():
    """When remove_paths strips every field for a media ID, the result should
    carry the `_filtered_empty_` marker nested under that media ID's key."""
    filter_engine = YAMLDataFilter()
    yaml_data = {"613": {"title": "Show Name"}}

    result = filter_engine.filter_yaml_data_by_paths(
        yaml_data=yaml_data, remove_paths=["title"]
    )

    assert result == {"613": {"_filtered_empty_": True}}


def test_filter_yaml_data_by_paths_preserves_emptied_season_as_placeholder():
    """A season that survives in name but loses all its fields to filtering
    should remain in the output as an empty placeholder ({}), not vanish
    entirely, when sibling seasons still have content (matches the explicit
    'preserve it even if empty' comment in filter_recursive)."""
    filter_engine = YAMLDataFilter()
    yaml_data = {
        "613": {
            "seasons": {
                "1": {"title": "keep me"},
                "2": {"url_poster": "http://example.com/poster.jpg"},
            }
        }
    }

    result = filter_engine.filter_yaml_data_by_paths(
        yaml_data=yaml_data, remove_paths=["seasons.*.url_poster"]
    )

    assert result == {"613": {"seasons": {"1": {"title": "keep me"}, "2": {}}}}


def test_extract_comparable_content_returns_none_for_fully_filtered_media(caplog):
    """The comparison engine must detect the `_filtered_empty_` marker (nested
    one level under the media ID key) and return None instead of silently
    passing the marker dict through as if it were real comparable content."""
    raw_yaml = "613:\n  title: Show Name\n"
    engine = DataComparisonEngine()

    with caplog.at_level("INFO"):
        result = engine.extract_comparable_content_from_scraped_yaml(
            raw_yaml_data=raw_yaml,
            media_name="Show Name",
            media_type="movie",
            tmdb_id="613",
            tvdb_id_for_tv=None,
            remove_paths=["title"],
        )

    assert result is None
    assert any(
        "marked as filtered empty" in record.message for record in caplog.records
    )


def test_remap_null_top_level_key_preserves_set_url_comments(
    mediux_tv_yaml_null_key,
):
    """The "# ... https://mediux.pro/sets/N" annotations are the ONLY source of
    ./out/ppsh-bulk.txt. Re-keying a null-keyed document by copying it into a
    plain dict throws away ruamel's round-trip comment attributes, so every
    set URL in the document is lost for that item and the user's bulk import
    file silently goes missing entries.

    Every URL present before the re-key must still be present after it."""
    from modules.data_processor import SetURLExtractor

    extractor = SetURLExtractor()
    urls_before = extractor.extract_set_urls(yaml_data=mediux_tv_yaml_null_key)
    assert urls_before == {
        "https://mediux.pro/sets/28371",
        "https://mediux.pro/sets/28372",
        "https://mediux.pro/sets/28373",
        "https://mediux.pro/sets/28374",
    }

    processor = YAMLStructureProcessor()
    remapped_yaml, was_remapped = processor.remap_null_top_level_key(
        yaml_string=mediux_tv_yaml_null_key,
        expected_id="357847",
        media_name="Undone",
    )

    assert was_remapped is True
    assert remapped_yaml.lstrip().startswith("# Undone (2019) Collection")
    assert "357847:" in remapped_yaml
    assert "null:" not in remapped_yaml
    assert extractor.extract_set_urls(yaml_data=remapped_yaml) == urls_before


def test_remap_null_top_level_key_preserves_episode_structure(
    mediux_tv_yaml_null_key,
):
    """Re-keying must not disturb anything below the top-level key: the season
    and episode tree that Kometa consumes has to survive byte-for-byte in
    value terms."""
    from modules.base import YAMLService

    processor = YAMLStructureProcessor()
    remapped_yaml, _ = processor.remap_null_top_level_key(
        yaml_string=mediux_tv_yaml_null_key,
        expected_id="357847",
        media_name="Undone",
    )

    parsed = YAMLService().load_from_string(remapped_yaml)
    content = parsed[357847]
    assert set(content["seasons"]) == {1, 2}
    assert set(content["seasons"][1]["episodes"]) == {1, 2, 3}
    assert (
        content["seasons"][2]["episodes"][1]["url_poster"]
        == "https://api.mediux.pro/assets/5e6f7081-92a3-44b5-cedf-4a5b6c7d8e9f"
    )


def test_filter_yaml_data_by_paths_does_not_fall_back_to_unfiltered_data():
    """When filtering leaves nothing behind, returning the ORIGINAL data means
    writing out exactly the fields the user asked remove_paths to strip - a
    filter that fails open. The empty result must be returned as-is and
    handled by the caller."""
    filter_engine = YAMLDataFilter()
    # A degenerate document (an ID with no content) filters down to nothing at
    # all, which is the case that used to trip the `or yaml_data` fallback.
    yaml_data = {"357847": None}

    result = filter_engine.filter_yaml_data_by_paths(
        yaml_data=yaml_data, remove_paths=["url_poster"]
    )

    assert result == {}
    assert result != yaml_data


def test_preprocess_yaml_string_recovers_real_season_numbers(
    mediux_tv_yaml_malformed_seasons,
):
    """When MediUX emits several `episodes:` blocks directly under `seasons:`
    the season keys are missing entirely. Numbering the repaired blocks 1..N
    in document order attributes season 3's titlecards to season 1 whenever
    the show's earlier seasons had no set. The real numbers are recoverable
    from the set comments and must be used."""
    from modules.base import YAMLService

    processor = YAMLStructureProcessor()
    fixed_yaml, was_fixed = processor.preprocess_yaml_string(
        mediux_tv_yaml_malformed_seasons
    )

    assert was_fixed is True
    parsed = YAMLService().load_from_string(fixed_yaml)
    seasons = parsed[95396]["seasons"]
    assert set(seasons) == {3, 5}
    assert set(seasons[3]["episodes"]) == {1, 2}
    assert set(seasons[5]["episodes"]) == {1}


def test_preprocess_yaml_string_warns_when_season_numbers_are_guessed(caplog):
    """If the real season numbers cannot be recovered the fallback 1..N
    numbering is a guess that can mislabel a whole season, so it must be
    reported rather than applied silently."""
    yaml_without_season_hints = """\
95396: # Severance (2022) Poster by PosterMaker on MediUX. https://mediux.pro/sets/31001
  url_poster: https://api.mediux.pro/assets/aa11bb22-cc33-4d44-8e55-6f77aa88bb99
  seasons:
      episodes:
        1:
          url_poster: https://api.mediux.pro/assets/bb22cc33-dd44-4e55-9f66-70aa88bb99cc
      episodes:
        1:
          url_poster: https://api.mediux.pro/assets/cc33dd44-ee55-4f66-a077-81bb99ccdd00
"""

    processor = YAMLStructureProcessor()
    with caplog.at_level("WARNING"):
        _, was_fixed = processor.preprocess_yaml_string(yaml_without_season_hints)

    assert was_fixed is True
    assert any(
        "Could not recover the real season numbers" in record.getMessage()
        for record in caplog.records
    )


# Real MediUX output for a multi-movie collection set (Prometheus / Alien:
# Covenant, https://mediux.pro/sets/25345), captured from a live scrape on
# 2026-08-25. Mediux emits the second entry at indent 2 while the first
# entry's body sits at indent 4, which matches no open block level and makes
# the document unparseable as-is.
MEDIUX_COLLECTION_SET_YAML = (
    "70981: # Prometheus (2012) Poster by willtong93 on MediUX. https://mediux.pro/sets/25345\n"
    "    url_poster: https://api.mediux.pro/assets/3698485a-23da-4989-9db9-38d684ed7e83\n"
    "\n"
    "  126889: # Alien: Covenant (2017) Poster by willtong93 on MediUX. https://mediux.pro/sets/25345\n"
    "    url_poster: https://api.mediux.pro/assets/fe87ab06-509a-4a6e-b56b-96bf59e0b1bf\n"
)


def test_collection_set_yaml_is_unparseable_before_normalisation():
    """Guard the premise: the raw Mediux string really is invalid YAML."""
    from ruamel.yaml.error import YAMLError

    from modules.config import yaml_parser

    with pytest.raises(YAMLError):
        yaml_parser.load(MEDIUX_COLLECTION_SET_YAML)


def test_normalise_collection_set_makes_every_entry_top_level():
    """
    A Mediux collection set must survive scraping. Before this fix the
    document failed to parse, extract_comparable_content_from_scraped_yaml
    returned None, and the item was dropped with 'is not a valid dictionary
    or is empty' while still being logged as COMPLETED.
    """
    from modules.config import yaml_parser
    from modules.data_processor import YAMLStructureProcessor

    fixed, changed = YAMLStructureProcessor().normalize_top_level_key_indentation(
        yaml_string=MEDIUX_COLLECTION_SET_YAML, media_name="Alien: Covenant"
    )

    assert changed is True
    parsed = yaml_parser.load(fixed)
    assert set(parsed) == {70981, 126889}
    assert (
        parsed[126889]["url_poster"]
        == "https://api.mediux.pro/assets/fe87ab06-509a-4a6e-b56b-96bf59e0b1bf"
    )


def test_normalise_preserves_the_set_url_comment_on_each_entry():
    """The '# ... /sets/N' comment feeds out/ppsh-bulk.txt and must survive."""
    from modules.data_processor import YAMLStructureProcessor

    fixed, _ = YAMLStructureProcessor().normalize_top_level_key_indentation(
        yaml_string=MEDIUX_COLLECTION_SET_YAML, media_name="Alien: Covenant"
    )
    assert fixed.count("https://mediux.pro/sets/25345") == 2


def test_normalise_leaves_a_well_formed_document_untouched():
    """A document that already parses must not be rewritten."""
    from modules.data_processor import YAMLStructureProcessor

    good = "126889: # Alien: Covenant\n  url_poster: https://example.invalid/a.jpg\n"
    fixed, changed = YAMLStructureProcessor().normalize_top_level_key_indentation(
        yaml_string=good, media_name="Alien: Covenant"
    )
    assert changed is False
    assert fixed == good


def test_collection_set_yields_comparable_content_end_to_end():
    """The whole point: the requested title must not be dropped any more."""
    from modules.data_processor import DataComparisonEngine, YAMLStructureProcessor

    fixed, _ = YAMLStructureProcessor().normalize_top_level_key_indentation(
        yaml_string=MEDIUX_COLLECTION_SET_YAML, media_name="Alien: Covenant"
    )
    content = DataComparisonEngine().extract_comparable_content_from_scraped_yaml(
        raw_yaml_data=fixed,
        media_name="Alien: Covenant",
        media_type="movie",
        tmdb_id="126889",
        tvdb_id_for_tv=None,
    )
    assert content is not None
    assert content != {}


# A realistic single-item Mediux document: the set-URL comment rides on the
# top-level media-ID key, which is what feeds out/ppsh-bulk.txt.
MEDIUX_ITEM_WITH_COMMENT = (
    "421069: # TVDB id for OSHI NO KO. Set by DBMEN on MediUX. https://mediux.pro/sets/29153\n"
    "  url_poster: https://api.mediux.pro/assets/502a52c4\n"
    "  url_background: https://api.mediux.pro/assets/7bda989c\n"
    "  seasons:\n"
    "    1:\n"
    "      url_poster: https://api.mediux.pro/assets/059dc6e7\n"
    "      episodes:\n"
    "        1:\n"
    "          url_poster: https://api.mediux.pro/assets/43fbb4b2\n"
)


def test_filtering_preserves_the_set_url_comment():
    """
    remove_paths filtering must not destroy the '# ... /sets/N' comment on the
    media-ID key. filter_recursive rebuilt every level as a plain dict, which
    dropped ruamel's comment metadata, so every user with remove_paths
    configured silently lost their entire ppsh-bulk.txt.
    """
    from modules.config import yaml_parser
    from modules.data_processor import YAMLDataFilter

    parsed = yaml_parser.load(MEDIUX_ITEM_WITH_COMMENT)
    filtered = YAMLDataFilter().filter_yaml_data_by_paths(
        yaml_data=parsed, remove_paths=["url_background"]
    )

    import io

    buf = io.StringIO()
    yaml_parser.dump(filtered, buf)
    dumped = buf.getvalue()

    assert "https://mediux.pro/sets/29153" in dumped, (
        f"set URL comment was lost by filtering; got:\n{dumped}"
    )


def test_filtering_still_removes_the_requested_field():
    """The comment fix must not weaken the actual filtering."""
    from modules.config import yaml_parser
    from modules.data_processor import YAMLDataFilter

    parsed = yaml_parser.load(MEDIUX_ITEM_WITH_COMMENT)
    filtered = YAMLDataFilter().filter_yaml_data_by_paths(
        yaml_data=parsed, remove_paths=["url_background"]
    )

    assert "url_background" not in filtered[421069]
    assert "url_poster" in filtered[421069]


def test_filtering_preserves_nested_structure_and_comments():
    """Nested season/episode content must survive alongside the comment."""
    from modules.config import yaml_parser
    from modules.data_processor import YAMLDataFilter

    parsed = yaml_parser.load(MEDIUX_ITEM_WITH_COMMENT)
    filtered = YAMLDataFilter().filter_yaml_data_by_paths(
        yaml_data=parsed, remove_paths=["url_background"]
    )

    seasons = filtered[421069]["seasons"]
    assert seasons[1]["url_poster"] == "https://api.mediux.pro/assets/059dc6e7"
    assert seasons[1]["episodes"][1]["url_poster"] == (
        "https://api.mediux.pro/assets/43fbb4b2"
    )


def test_set_url_extractor_still_finds_the_url_after_filtering():
    """End to end: the URL must still reach ppsh-bulk.txt after filtering."""
    import io

    from modules.config import yaml_parser
    from modules.data_processor import SetURLExtractor, YAMLDataFilter

    parsed = yaml_parser.load(MEDIUX_ITEM_WITH_COMMENT)
    filtered = YAMLDataFilter().filter_yaml_data_by_paths(
        yaml_data=parsed, remove_paths=["url_background"]
    )
    buf = io.StringIO()
    yaml_parser.dump(filtered, buf)

    assert SetURLExtractor().extract_set_urls(yaml_data=buf.getvalue()) == {
        "https://mediux.pro/sets/29153"
    }


# A TV collection set: two shows sharing one set, each with season/episode
# artwork, and the second entry misindented the way Mediux emits them.
MEDIUX_TV_COLLECTION_SET_YAML = (
    "357847: # Undone (2019) Collection by X on MediUX. https://mediux.pro/sets/28371\n"
    "    url_poster: https://api.mediux.pro/assets/aaa\n"
    "    seasons:\n"
    "      1:\n"
    "        url_poster: https://api.mediux.pro/assets/bbb\n"
    "        episodes:\n"
    "          1:\n"
    "            url_poster: https://api.mediux.pro/assets/ccc\n"
    "\n"
    "  123456: # Another Show (2021) by X on MediUX. https://mediux.pro/sets/28372\n"
    "    url_poster: https://api.mediux.pro/assets/ddd\n"
)


def test_normalise_does_not_mistake_season_keys_for_media_entries():
    """
    Season and episode keys are bare integers too. Treating them as top-level
    entries dedented their blocks to column 0, which produced `seasons: null`,
    invented bogus top-level keys, and destroyed every season/episode artwork
    entry - and the result still parsed, so it sailed past the validity guard
    and was written to the Kometa file.
    """
    from modules.config import yaml_parser
    from modules.data_processor import YAMLStructureProcessor

    fixed, _ = YAMLStructureProcessor().normalize_top_level_key_indentation(
        yaml_string=MEDIUX_TV_COLLECTION_SET_YAML, media_name="Undone"
    )
    parsed = yaml_parser.load(fixed)

    assert set(parsed) == {357847, 123456}, (
        f"season keys leaked into the top level: {sorted(parsed)}"
    )
    assert parsed[357847]["seasons"] is not None, "season artwork was destroyed"
    assert (
        parsed[357847]["seasons"][1]["episodes"][1]["url_poster"]
        == "https://api.mediux.pro/assets/ccc"
    )
    assert parsed[123456]["url_poster"] == "https://api.mediux.pro/assets/ddd"


def test_normalise_never_produces_a_null_top_level_value():
    """A null value means a block was orphaned by the dedent - never acceptable."""
    from modules.config import yaml_parser
    from modules.data_processor import YAMLStructureProcessor

    fixed, _ = YAMLStructureProcessor().normalize_top_level_key_indentation(
        yaml_string=MEDIUX_TV_COLLECTION_SET_YAML, media_name="Undone"
    )
    parsed = yaml_parser.load(fixed) or {}
    assert all(v is not None for v in parsed.values()), (
        f"null-valued keys present: {[k for k, v in parsed.items() if v is None]}"
    )
