"""Tests for the shared foundation in base.py.

base.py had no test file despite defining the slug that determines every Kometa
filename, the run-state container, and the YAML service every other module
parses through. A silent change to any of these invalidates data on disk.
"""

import logging

import pytest

from modules.base import (
    FileSystemConstants,
    HttpConstants,
    ScraperContext,
    WebAutomationConstants,
    YAMLService,
    _exit_with_error,
    safe_library_name,
)


class TestSafeLibraryName:
    """The slug decides ./out/kometa/<slug>_data.yml, so it is a data contract.

    Changing it orphans every file an existing install has already written.
    """

    @pytest.mark.parametrize(
        "library,expected",
        [
            ("Movies", "movies"),
            ("TV Shows", "tv_shows"),
            ("Anime", "anime"),
            ("TV Shows (4K)", "tv_shows__4k_"),
            ("Anime-Series", "anime-series"),
            ("4K.Movies!", "4k_movies_"),
            ("a/b\\c", "a_b_c"),
            ("  spaced  ", "__spaced__"),
            ("", ""),
        ],
    )
    def test_known_slugs_are_frozen(self, library, expected):
        assert safe_library_name(library) == expected

    def test_matches_the_expression_it_replaced(self):
        """Byte-identical to the inline regex previously duplicated in two files."""
        import re

        for name in (
            "Movies",
            "TV Shows",
            "Ünïcode Tïtle",
            "Kids & Family",
            "4K",
            "a.b-c_d",
        ):
            assert safe_library_name(name) == re.sub(r"[^\w\-]", "_", name.lower())

    def test_unicode_letters_are_preserved(self):
        r"""Python's \w is unicode-aware, so accented names keep their letters."""
        assert safe_library_name("Ünïcode") == "ünïcode"

    def test_genuinely_distinct_names_can_collide(self):
        """Documents a real hazard: two libraries can map to one file.

        Every character outside [A-Za-z0-9_-] becomes "_", so a space, a slash
        and a dot are indistinguishable in the filename. file_manager warns
        when two libraries in one run collide; this pins why that warning has
        to exist.
        """
        colliding = ["TV Shows", "TV/Shows", "TV.Shows", "TV:Shows"]
        slugs = {safe_library_name(name) for name in colliding}
        assert slugs == {"tv_shows"}, (
            f"expected all of {colliding} to collide, got {slugs}"
        )

    def test_hyphens_and_underscores_do_not_collide_with_spaces(self):
        """Hyphen and underscore are preserved, so these stay distinct files."""
        assert safe_library_name("TV-Shows") == "tv-shows"
        assert safe_library_name("TV_Shows") == "tv_shows"
        assert safe_library_name("TV-Shows") != safe_library_name("TV Shows")


class TestExitWithError:
    def test_always_raises_system_exit(self):
        with pytest.raises(SystemExit) as exc:
            _exit_with_error("boom", logging.getLogger(__name__))
        assert exc.value.code == 1

    def test_exit_code_is_configurable(self):
        with pytest.raises(SystemExit) as exc:
            _exit_with_error("boom", logging.getLogger(__name__), code=3)
        assert exc.value.code == 3

    def test_blank_message_does_not_emit_an_empty_error_line(self, caplog):
        """orchestrator called this with "" and produced a blank ERROR line."""
        with caplog.at_level("ERROR"), pytest.raises(SystemExit):
            _exit_with_error("   ", logging.getLogger("modules.base"))

        messages = [r.getMessage() for r in caplog.records]
        assert messages, "a message must still be logged"
        assert all(m.strip() for m in messages), f"blank line emitted: {messages!r}"

    def test_real_message_is_kept(self, caplog):
        with caplog.at_level("ERROR"), pytest.raises(SystemExit):
            _exit_with_error("Plex unreachable", logging.getLogger("modules.base"))
        assert any("Plex unreachable" in r.getMessage() for r in caplog.records)


class TestScraperContext:
    def test_starts_empty(self):
        ctx = ScraperContext()
        assert ctx.new_data == {}
        assert ctx.updated_titles_list == []
        assert ctx.fixed_titles_list == []
        assert ctx.unverified_key_titles_list == []

    def test_new_data_autovivifies_per_folder(self):
        ctx = ScraperContext()
        ctx.new_data["Movies"]["348"] = "yaml"
        assert ctx.new_data["Movies"] == {"348": "yaml"}

    def test_clear_all_resets_every_list(self):
        """Cron mode reuses the process, so leftover state would leak between runs."""
        ctx = ScraperContext()
        ctx.new_data["Movies"]["348"] = "yaml"
        ctx.updated_titles_list.append(("Alien", "TMDB: 348", "348", "movie"))
        ctx.fixed_titles_list.append(("Show", "TVDB: 1", "1", "tv"))
        ctx.unverified_key_titles_list.append(("Show", "1"))
        ctx.cache["k"] = "v"
        ctx.folder_bulk_data["Movies"] = {}

        ctx.clear_all()

        assert ctx.new_data == {}
        assert ctx.updated_titles_list == []
        assert ctx.fixed_titles_list == []
        assert ctx.unverified_key_titles_list == []
        assert ctx.cache == {}
        assert ctx.folder_bulk_data == {}

    def test_instances_do_not_share_state(self):
        a, b = ScraperContext(), ScraperContext()
        a.updated_titles_list.append(("x", "y", "z", "movie"))
        assert b.updated_titles_list == []


class TestYAMLService:
    def test_roundtrips_a_document(self):
        service = YAMLService()
        loaded = service.load_from_string("348:\n  url_poster: http://x/a.jpg\n")
        assert loaded[348]["url_poster"] == "http://x/a.jpg"
        assert "url_poster" in service.dump_to_string(loaded)

    def test_invalid_yaml_returns_none_rather_than_raising(self):
        """Callers branch on None; an exception here would abort a whole run."""
        service = YAMLService()
        assert service.load_from_string("a:\n b: c\n  d: e\n") is None

    def test_preserves_comments_on_roundtrip(self):
        """The set-URL comment rides on the key and feeds ppsh-bulk.txt."""
        service = YAMLService()
        source = "348: # https://mediux.pro/sets/123\n  url_poster: http://x/a.jpg\n"
        assert "https://mediux.pro/sets/123" in service.dump_to_string(
            service.load_from_string(source)
        )


class TestConstants:
    def test_http_timeouts_are_separate_from_selenium_waits(self):
        """Reusing the 5s element-wait as an HTTP timeout was the original bug."""
        assert HttpConstants.REQUEST_TIMEOUT > (
            WebAutomationConstants.ELEMENT_WAIT_TIMEOUT_STANDARD
        )
        assert HttpConstants.LIBRARY_SCAN_TIMEOUT >= HttpConstants.REQUEST_TIMEOUT

    def test_working_paths_are_consistent_with_each_other(self):
        """Derived paths must sit under the base, or reads and writes diverge."""
        assert FileSystemConstants.KOMETA_DIR.startswith(
            FileSystemConstants.OUTPUT_DIR_DEFAULT
        )
        assert FileSystemConstants.BULK_FILE_PATH.startswith(
            FileSystemConstants.OUTPUT_DIR_DEFAULT
        )
