"""Regression tests for WebDriverManager driver lifecycle handling."""

from unittest.mock import MagicMock

import pytest
from selenium.common.exceptions import TimeoutException, WebDriverException

from modules.scraper import MediuxScraper, WebDriverManager


def test_init_driver_quits_driver_on_setup_failure(mocker):
    """If WebDriver creation succeeds but a later setup step (timeouts, CDP
    command) raises, the partially-initialized driver process must be quit,
    not leaked."""
    # WebDriverManager's singleton state is reset by the
    # `isolate_webdriver_singleton` autouse fixture in conftest.py.
    fake_driver = MagicMock()
    fake_driver.set_page_load_timeout.side_effect = RuntimeError("boom")

    mocker.patch("modules.scraper.ChromeService")
    mocker.patch("modules.scraper.webdriver.Chrome", return_value=fake_driver)

    manager = WebDriverManager()

    with pytest.raises(RuntimeError):
        manager.init_driver(headless=True, chromedriver_path="/fake/chromedriver")

    fake_driver.quit.assert_called_once()


def test_scrape_mediux_retry_preserves_direct_url(mocker, monkeypatch):
    """When a YAML extraction error triggers the retry-on-failure path, the
    retry must reuse the original direct_url instead of falling back to
    reconstructing the URL from tmdb_id/media_type (which would navigate to
    a different page than the one that was just refreshed)."""
    fake_driver = MagicMock()
    fake_driver.find_elements.return_value = [MagicMock()]  # YAML button exists
    monkeypatch.setattr(WebDriverManager, "_driver", fake_driver)

    mocker.patch.object(MediuxScraper, "_check_no_sets_available", return_value=False)
    mocker.patch.object(MediuxScraper, "wait_for_update_completion")
    mocker.patch.object(MediuxScraper, "wait_for_refresh_completion")
    mocker.patch.object(
        MediuxScraper, "find_yaml_button", side_effect=RuntimeError("boom")
    )
    url_builder_mock = mocker.patch.object(MediuxScraper, "get_media_url_and_texts")
    mocker.patch("modules.scraper.time.sleep")

    scraper = MediuxScraper()
    result = scraper.scrape_mediux(
        tmdb_id="613",
        media_type="movie",
        retry_on_yaml_failure=True,
        direct_url="https://mediux.pro/movies/613",
    )

    # A failed extraction now returns None so the caller can tell it apart
    # from "this page has no poster set" ("") and not log a second,
    # contradictory line.
    assert result is None
    url_builder_mock.assert_not_called()


def test_generic_chrome_startup_failure_is_not_reported_as_a_profile_lock(tmp_path):
    """ "DevToolsActivePort file doesn't exist" is what Chrome says for a
    too-small /dev/shm or an OOM kill at startup - both common in Docker, where
    profile_path is always set. Classifying it as a profile lock told the user
    to delete their logged-in MediUX session, and converted the
    WebDriverException into a RuntimeError the orchestrator's driver-recovery
    path no longer recognizes."""
    error = WebDriverException(
        "session not created: DevToolsActivePort file doesn't exist"
    )

    # No SingletonLock in the profile directory: nothing points at a lock.
    assert WebDriverManager._is_profile_lock_error(error, str(tmp_path)) is False


def test_generic_failure_counts_as_a_lock_when_a_singletonlock_exists(tmp_path):
    """The same ambiguous message does mean a lock collision when the profile
    really is locked, so the actionable advice is still given then."""
    (tmp_path / "SingletonLock").write_text("host-1234")
    error = WebDriverException(
        "session not created: DevToolsActivePort file doesn't exist"
    )

    assert WebDriverManager._is_profile_lock_error(error, str(tmp_path)) is True


def test_unambiguous_lock_message_is_detected_without_a_profile_path():
    """Messages that can only mean a lock collision stay a straight match."""
    error = WebDriverException(
        "session not created: probably user data directory is already in use"
    )

    assert WebDriverManager._is_profile_lock_error(error) is True


def test_login_form_gate_accepts_a_dialog_rendered_without_a_form_wrapper():
    """The readiness gate ran before the password-field fallback chain. Scoping
    it to //form//input[@type='password'] made it strictly narrower than the
    fallbacks, so if MediUX re-rendered the dialog as a <div> (react-hook-form
    does this) the gate timed out first and PASSWORD_FIELD_LOCATORS[1] and [2]
    could never be reached."""
    from modules.scraper import MediuxLoginManager

    gate = MediuxLoginManager.LOGIN_FORM_READY_XPATH

    # Every password-field fallback must be reachable through the gate.
    assert "//input[@type='password']" in gate
    assert "@autocomplete='current-password'" in gate
    assert ":r1:-form-item" in gate
    # The gate itself must not be form-scoped.
    assert "//form//" not in gate


def test_login_falls_through_to_the_locator_chain_when_the_gate_times_out(mocker):
    """Even with a permissive gate, a timeout there must not pre-empt
    _find_first: _find_first is the single place that reports a layout change."""
    from selenium.common.exceptions import TimeoutException

    from modules.scraper import MediuxLoginManager

    manager = MediuxLoginManager(webdriver_manager=None)
    mocker.patch.object(WebDriverManager, "_driver", MagicMock())

    # 1: the "already logged in" probe (must miss), 2: the sign-in button,
    # 3: the form-readiness gate (times out), 4: the login confirmation.
    outcomes = iter(
        [TimeoutException("not logged in"), None, TimeoutException("no form"), None]
    )

    class _FakeWait:
        def __init__(self, *args, **kwargs):
            pass

        def until(self, _condition):
            outcome = next(outcomes)
            if outcome is not None:
                raise outcome
            return MagicMock()

    mocker.patch("modules.scraper.WebDriverWait", _FakeWait)
    find_first = mocker.patch.object(
        MediuxLoginManager, "_find_first", return_value=MagicMock()
    )

    manager.login(username="u", password="p", nickname="n")

    assert find_first.called


def test_chrome_instance_exited_counts_as_a_lock_when_singletonlock_exists(tmp_path):
    """
    Observed live on 2026-08-25: a run killed with SIGTERM left a stale
    SingletonLock, and the next launch failed with only "Chrome instance
    exited". That message was not in the marker list, so the user got the
    opaque WebDriver error instead of the actionable lock message.
    """
    from selenium.common.exceptions import SessionNotCreatedException

    from modules.scraper import WebDriverManager

    error = SessionNotCreatedException(
        "session not created: Chrome instance exited. Examine ChromeDriver "
        "verbose log to determine the cause."
    )
    (tmp_path / "SingletonLock").write_text("host-12345")

    assert WebDriverManager._is_profile_lock_error(error, str(tmp_path)) is True


def test_chrome_instance_exited_is_not_a_lock_without_singletonlock(tmp_path):
    """It stays ambiguous: with no lock file present it must not be reclassified."""
    from selenium.common.exceptions import SessionNotCreatedException

    from modules.scraper import WebDriverManager

    error = SessionNotCreatedException("session not created: Chrome instance exited.")

    assert WebDriverManager._is_profile_lock_error(error, str(tmp_path)) is False


def test_extraction_failure_reports_once_and_is_not_called_normal(mocker, caplog):
    """
    A failure to extract the YAML used to log an ERROR whose own text said
    "this may be normal if no YAML is available", and the caller then logged a
    WARNING saying no YAML was found. One condition, two lines, contradictory
    levels, and the wording hid a real transient failure (observed live: a 28s
    stall on TMDB 348 where the set did exist).
    """
    from modules.scraper import MediuxScraper, WebDriverManager

    mocker.patch.object(WebDriverManager, "_driver", mocker.MagicMock())
    mocker.patch.object(
        MediuxScraper,
        "find_yaml_button",
        side_effect=TimeoutException("dialog never rendered"),
    )
    mocker.patch.object(MediuxScraper, "_check_no_sets_available", return_value=False)
    mocker.patch.object(MediuxScraper, "wait_for_update_completion", return_value=True)
    mocker.patch.object(MediuxScraper, "wait_for_refresh_completion", return_value=True)

    with caplog.at_level("DEBUG"):
        result = MediuxScraper().scrape_mediux(
            tmdb_id="348",
            media_type="movie",
            retry_on_yaml_failure=False,
            preferred_users=None,
            excluded_users=None,
        )

    assert result is None, "an extraction failure must be distinguishable from ''"
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert errors == [], f"a transient failure must not log at ERROR: {errors}"
    assert any(
        "Could not extract the poster set" in r.getMessage() for r in caplog.records
    )
    assert not any("may be normal" in r.getMessage() for r in caplog.records)


def test_no_poster_set_on_page_returns_empty_not_none(mocker, caplog):
    """A page that genuinely offers no set is normal data, reported once."""
    from modules.scraper import MediuxScraper, WebDriverManager

    mocker.patch.object(WebDriverManager, "_driver", mocker.MagicMock())
    mocker.patch.object(MediuxScraper, "find_yaml_button", return_value=None)
    mocker.patch.object(MediuxScraper, "_check_no_sets_available", return_value=False)
    mocker.patch.object(MediuxScraper, "wait_for_update_completion", return_value=True)
    mocker.patch.object(MediuxScraper, "wait_for_refresh_completion", return_value=True)

    with caplog.at_level("DEBUG"):
        result = MediuxScraper().scrape_mediux(
            tmdb_id="12345",
            media_type="movie",
            retry_on_yaml_failure=False,
            preferred_users=None,
            excluded_users=None,
        )

    assert result == "", "no set available must stay distinct from a failure"
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []
