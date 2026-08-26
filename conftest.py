"""Shared pytest configuration, fixtures and global-state isolation.

Several modules in this project keep process-wide singletons (the HTTP
session, the WebDriver, the cache manager, the memoized service factory).
Tests used to reset those ad hoc - a try/finally here, a monkeypatch there -
which meant any test that forgot leaked state into whichever test ran next.
The autouse fixtures below make that isolation unconditional.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


# ---------------------------------------------------------------------------
# Production-shaped MediUX YAML fixtures.
#
# These mirror what the scraper actually pulls out of the MediUX "YAML" dialog:
# a top-level media ID key, poster/backdrop asset URLs, a nested seasons ->
# episodes tree, and "# ... on MediUX. https://mediux.pro/sets/N" annotations
# naming every set that contributed. Those comments are the source of
# ./out/ppsh-bulk.txt, so a fixture without them cannot exercise the
# comment-preservation behaviour at all.
# ---------------------------------------------------------------------------

# A show MediUX has no TVDB ID for: the top-level key comes back as `null`
# (issue #19). The set annotations sit both above and on the key line.
MEDIUX_TV_YAML_NULL_KEY = """\
# Undone (2019) Collection by PosterMaker on MediUX. https://mediux.pro/sets/28371
null: # Undone (2019) Poster by PosterMaker on MediUX. https://mediux.pro/sets/28372
  url_poster: https://api.mediux.pro/assets/8c7d0b6e-1f2a-4c3d-9e10-7b2f5a4d1c88
  url_background: https://api.mediux.pro/assets/2b41f7c9-56d8-40a1-9c3e-1d0e6f8a2b77
  seasons:
    1: # Undone Season 1 Titlecards by CardMaker on MediUX. https://mediux.pro/sets/28373
      url_poster: https://api.mediux.pro/assets/9f3c2d61-7a45-4b8e-8d21-3c6f0a9b4e52
      episodes:
        1:
          url_poster: https://api.mediux.pro/assets/1a2b3c4d-5e6f-4071-8a9b-0c1d2e3f4a5b
        2:
          url_poster: https://api.mediux.pro/assets/2b3c4d5e-6f70-4182-9bac-1d2e3f4a5b6c
        3:
          url_poster: https://api.mediux.pro/assets/3c4d5e6f-7081-4293-acbd-2e3f4a5b6c7d
    2: # Undone Season 2 Titlecards by CardMaker on MediUX. https://mediux.pro/sets/28374
      url_poster: https://api.mediux.pro/assets/4d5e6f70-8192-43a4-bdce-3f4a5b6c7d8e
      episodes:
        1:
          url_poster: https://api.mediux.pro/assets/5e6f7081-92a3-44b5-cedf-4a5b6c7d8e9f
        2:
          url_poster: https://api.mediux.pro/assets/6f708192-a3b4-45c6-dfe0-5b6c7d8e9fa0
"""

# The same show once MediUX does know its TVDB ID: keyed by the TVDB ID
# (357847), which is NOT the TMDB ID (80752) the scraper looked it up with.
MEDIUX_TV_YAML_TVDB_KEYED = """\
357847: # Undone (2019) Poster by PosterMaker on MediUX. https://mediux.pro/sets/28372
  url_poster: https://api.mediux.pro/assets/8c7d0b6e-1f2a-4c3d-9e10-7b2f5a4d1c88
  url_background: https://api.mediux.pro/assets/2b41f7c9-56d8-40a1-9c3e-1d0e6f8a2b77
  seasons:
    1: # Undone Season 1 Titlecards by CardMaker on MediUX. https://mediux.pro/sets/28373
      url_poster: https://api.mediux.pro/assets/9f3c2d61-7a45-4b8e-8d21-3c6f0a9b4e52
      episodes:
        1:
          url_poster: https://api.mediux.pro/assets/1a2b3c4d-5e6f-4071-8a9b-0c1d2e3f4a5b
        2:
          url_poster: https://api.mediux.pro/assets/2b3c4d5e-6f70-4182-9bac-1d2e3f4a5b6c
    2: # Undone Season 2 Titlecards by CardMaker on MediUX. https://mediux.pro/sets/28374
      url_poster: https://api.mediux.pro/assets/4d5e6f70-8192-43a4-bdce-3f4a5b6c7d8e
      episodes:
        1:
          url_poster: https://api.mediux.pro/assets/5e6f7081-92a3-44b5-cedf-4a5b6c7d8e9f
"""

# The malformed shape MediUX emits for some multi-season shows: several
# `episodes:` blocks hang directly off `seasons:` with no season key at all.
# The season number only survives inside the set comments (here: 3 and 5, not
# 1 and 2 - the show's earlier seasons had no titlecard set).
MEDIUX_TV_YAML_MALFORMED_SEASONS = """\
95396: # Severance (2022) Poster by PosterMaker on MediUX. https://mediux.pro/sets/31001
  url_poster: https://api.mediux.pro/assets/aa11bb22-cc33-4d44-8e55-6f77aa88bb99
  seasons:
      episodes: # Severance Season 3 Titlecards by CardMaker on MediUX. https://mediux.pro/sets/31003
        1:
          url_poster: https://api.mediux.pro/assets/bb22cc33-dd44-4e55-9f66-70aa88bb99cc
        2:
          url_poster: https://api.mediux.pro/assets/cc33dd44-ee55-4f66-a077-81bb99ccdd00
      episodes: # Severance Season 5 Titlecards by CardMaker on MediUX. https://mediux.pro/sets/31005
        1:
          url_poster: https://api.mediux.pro/assets/dd44ee55-ff66-4077-b188-92cc00ddee11
"""


@pytest.fixture
def mediux_tv_yaml_null_key() -> str:
    """Production-shaped MediUX YAML whose top-level key is `null`."""
    return MEDIUX_TV_YAML_NULL_KEY


@pytest.fixture
def mediux_tv_yaml_tvdb_keyed() -> str:
    """Production-shaped MediUX YAML keyed by the show's TVDB ID."""
    return MEDIUX_TV_YAML_TVDB_KEYED


@pytest.fixture
def mediux_tv_yaml_malformed_seasons() -> str:
    """MediUX YAML with several `episodes:` blocks directly under `seasons:`."""
    return MEDIUX_TV_YAML_MALFORMED_SEASONS


# ---------------------------------------------------------------------------
# Global-state isolation.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolate_global_http_session():
    """Restore the shared requests session's TLS setting after every test.

    `modules.http_client.global_session` is a module-level singleton, so a test
    that calls configure_global_session(disable_ssl_verification=True) would
    otherwise leave verification off for every test that follows it.
    """
    from modules import http_client

    manager = http_client.global_session
    previous_verify = manager.session.verify
    try:
        yield
    finally:
        manager.session.verify = previous_verify


@pytest.fixture(autouse=True)
def isolate_webdriver_singleton():
    """Reset the WebDriverManager singleton around every test.

    WebDriverManager keeps the browser and its own instance on the class, and
    __new__ short-circuits when _instance is already set, so a leftover
    MagicMock driver would silently be handed to the next test.
    """
    from modules.scraper import WebDriverManager

    previous_instance = WebDriverManager._instance
    previous_driver = WebDriverManager._driver
    WebDriverManager._instance = None
    WebDriverManager._driver = None
    try:
        yield
    finally:
        WebDriverManager._instance = previous_instance
        WebDriverManager._driver = previous_driver


@pytest.fixture(autouse=True)
def isolate_cache_manager():
    """Give every test a fresh global cache manager and service factory.

    Entries written by one test (especially the negative-result entries, which
    carry a 24h TTL) must not turn into cache hits in another, and the
    memoized services in ServiceFactory capture whichever cache manager was
    global when they were first built.
    """
    from modules.intelligent_cache import (
        CacheManager,
        get_cache_manager,
        set_global_cache_manager,
    )
    from modules.media_processing import ServiceFactory

    previous_manager = get_cache_manager()
    set_global_cache_manager(CacheManager())
    ServiceFactory.reset()
    try:
        yield
    finally:
        set_global_cache_manager(previous_manager)
        ServiceFactory.reset()
