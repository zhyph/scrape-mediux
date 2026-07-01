"""Regression tests for intelligent_cache.py cache key generation."""

from modules.intelligent_cache import CacheManager


def test_set_tmdb_id_not_found_is_retrievable_and_shaped_like_a_miss():
    """A cached negative lookup must round-trip as (None, None) so callers
    can distinguish 'confirmed not found' from a true cache miss (None)."""
    cache_manager = CacheManager()
    cache_manager.set_tmdb_id_not_found("tt123", "imdb_id")

    assert cache_manager.get_tmdb_id("tt123", "imdb_id") == (None, None)


def test_make_cache_key_does_not_collide_on_embedded_separator():
    """Joining parts with a bare ':' lets a colon embedded in one part (e.g.
    a media title like 'Show: Special') shift into the position of the
    separator, producing the same key for two different (name, id) pairs."""
    key1 = CacheManager._make_cache_key("Show: Special", "1")
    key2 = CacheManager._make_cache_key("Show", " Special:1")

    assert key1 != key2
