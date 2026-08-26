"""Regression tests for the shared HTTP session's safety defaults."""

import requests

import modules.http_client as http_client_module
from modules.base import HttpConstants
from modules.http_client import TimeoutSession


def test_configure_global_session_warns_when_ssl_disabled(caplog):
    """Disabling TLS verification is a security-relevant change and must be
    visible at the default (INFO+) log level, not buried at debug."""
    # The `isolate_global_http_session` autouse fixture in conftest.py restores
    # the session's verify flag afterwards, so this cannot leak into any other
    # test.
    with caplog.at_level("WARNING"):
        http_client_module.configure_global_session(disable_ssl_verification=True)

    assert any(
        record.levelname == "WARNING" and "SSL" in record.getMessage()
        for record in caplog.records
    )
    assert http_client_module.get_global_session().verify is False


def test_session_applies_a_default_timeout_when_the_caller_omits_one(mocker):
    """requests blocks forever by default. Every call site is supposed to pass
    a timeout, but a single forgotten one hangs the whole scrape with no
    error, so the shared session injects a bounded default."""
    request_mock = mocker.patch.object(requests.Session, "request")

    TimeoutSession().get("https://api.themoviedb.org/3/movie/603")

    assert request_mock.call_args.kwargs["timeout"] == (
        HttpConstants.REQUEST_TIMEOUT_TUPLE
    )
    connect_timeout, read_timeout = HttpConstants.REQUEST_TIMEOUT_TUPLE
    assert connect_timeout > 0
    assert read_timeout > 0


def test_session_does_not_override_an_explicit_timeout(mocker):
    """The default must only fill in a gap; a caller that asked for its own
    budget (e.g. the longer Plex library scan) keeps it."""
    request_mock = mocker.patch.object(requests.Session, "request")

    TimeoutSession().get("https://plex.local/library/sections", timeout=45)

    assert request_mock.call_args.kwargs["timeout"] == 45
