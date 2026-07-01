"""Regression tests for WebDriverManager driver lifecycle handling."""

from unittest.mock import MagicMock

import pytest

from modules.scraper import MediuxScraper, WebDriverManager


def test_init_driver_quits_driver_on_setup_failure(mocker, monkeypatch):
    """If WebDriver creation succeeds but a later setup step (timeouts, CDP
    command) raises, the partially-initialized driver process must be quit,
    not leaked."""
    monkeypatch.setattr(WebDriverManager, "_driver", None)
    monkeypatch.setattr(WebDriverManager, "_instance", None)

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

    assert result == ""
    url_builder_mock.assert_not_called()
