"""Regression tests for intelligent_cache.py cache key generation."""

from modules.intelligent_cache import CacheManager, NamespaceCache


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


def test_corrupt_cache_file_starts_empty_instead_of_failing(tmp_path, caplog):
    """intelligent_cache.pkl is written on every run, so a crash or a full disk
    used to leave a truncated pickle behind. Loading it must degrade to an
    empty cache with a warning, not take the run down."""
    cache_file = tmp_path / "intelligent_cache.pkl"

    # A real, populated cache file cut in half, which is what an interrupted
    # save actually leaves behind.
    writer = CacheManager(cache_dir=str(tmp_path))
    for index in range(50):
        writer.set_tmdb_id(f"tt{index:07d}", "imdb_id", str(index), "movie")
    writer.cache.save_to_file(str(cache_file))
    full = cache_file.read_bytes()
    cache_file.write_bytes(full[: len(full) // 2])

    namespace_cache = NamespaceCache()
    with caplog.at_level("WARNING"):
        namespace_cache.load_from_file(str(cache_file))

    assert namespace_cache.namespaces == {}
    assert any(str(cache_file) in record.getMessage() for record in caplog.records)


def test_cache_file_round_trips_a_negative_lookup(tmp_path):
    """The negative entries are the ones worth persisting - they are what stop
    a dead ID being re-queried on every run - so they must survive a
    save/load cycle as (None, None) rather than disappearing."""
    cache_file = tmp_path / "intelligent_cache.pkl"

    writer = CacheManager(cache_dir=str(tmp_path))
    writer.set_tmdb_id_not_found("tt0000001", "imdb_id")
    writer.cache.save_to_file(str(cache_file))

    reader = CacheManager(cache_dir=str(tmp_path))
    reader.cache.load_from_file(str(cache_file))

    assert reader.get_tmdb_id("tt0000001", "imdb_id") == (None, None)


def test_set_honours_an_explicit_zero_ttl(tmp_path):
    """`ttl or self.default_ttl` turns an explicit ttl=0 ("expire this
    immediately") into the namespace default, keeping a value alive for the
    full hour instead of dropping it."""
    namespace_cache = NamespaceCache(default_ttl=3600)
    namespace_cache.set("tmdb_api", "key", ("603", "movie"), ttl=0)

    assert namespace_cache.get("tmdb_api", "key") is None

    namespace_cache.set("tmdb_api", "other", ("604", "movie"))
    assert namespace_cache.get("tmdb_api", "other") == ("604", "movie")


def test_memoryerror_from_the_unpickler_is_handled_as_a_corrupt_file(
    tmp_path, monkeypatch, caplog
):
    """Older CPython unpicklers allocate a protocol-4 FRAME eagerly, so a file
    truncated inside its frame header raises MemoryError - which is none of
    (OSError, EOFError, ValueError, UnpicklingError). It fell through to the
    outer handler and logged "Failed to load intelligent cache: " with an empty
    message: MemoryError carries no args, so the operator got no path, no
    reason and no hint that the cache file was the problem. The image runs
    Python 3.12, so the handler must cover it regardless of what the local
    interpreter raises."""
    import pickle as pickle_module

    cache_file = tmp_path / "intelligent_cache.pkl"
    cache_file.write_bytes(b"\x80\x04\x95truncated-garbage")

    def _raise_memory_error(_fileobj):
        raise MemoryError()

    monkeypatch.setattr(pickle_module, "load", _raise_memory_error)

    namespace_cache = NamespaceCache()
    with caplog.at_level("WARNING"):
        namespace_cache.load_from_file(str(cache_file))

    assert namespace_cache.namespaces == {}
    messages = [record.getMessage() for record in caplog.records]
    assert any(str(cache_file) in message for message in messages)
    assert any("corrupt" in message for message in messages)
    # The reason must be identifiable even though the exception has no message.
    assert any("MemoryError" in message for message in messages)


def test_a_corrupt_file_clears_whatever_was_already_loaded(tmp_path, caplog):
    """The handler promises "Starting with an empty cache". It must actually
    empty the namespaces rather than rely on the caller happening to load into
    a fresh instance."""
    cache_file = tmp_path / "intelligent_cache.pkl"
    cache_file.write_bytes(b"\x80\x04\x95not-a-pickle")

    namespace_cache = NamespaceCache()
    namespace_cache.get_namespace("tmdb_ids").set("leftover", "value")
    assert namespace_cache.namespaces

    with caplog.at_level("WARNING"):
        namespace_cache.load_from_file(str(cache_file))

    assert namespace_cache.namespaces == {}
