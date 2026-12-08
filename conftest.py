"""Shared pytest configuration, fixtures and global-state isolation.

Several modules in this project keep process-wide singletons (the HTTP
session, the cache manager, the memoized service factory).
Tests used to reset those ad hoc - a try/finally here, a monkeypatch there -
which meant any test that forgot leaked state into whichever test ran next.
The autouse fixtures below make that isolation unconditional.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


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
