"""Regression tests for YAML filtering correctness in data_processor.py."""

from modules.data_processor import (
    DataComparisonEngine,
    YAMLDataFilter,
)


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
