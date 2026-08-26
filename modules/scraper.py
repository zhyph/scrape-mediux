"""
Web scraping utilities for Mediux Scraper.

This module handles WebDriver management, browser automation, login functionality,
and screenshot capabilities for the Mediux scraper.
"""

import logging
import os
import random
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchDriverException,
    SessionNotCreatedException,
    StaleElementReferenceException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

# Import automation constants
from modules.base import MediuxConfig, WebAutomationConstants, WebSelectors

logger = logging.getLogger(__name__)

BROWSER_WINDOW_WIDTH = 1920
BROWSER_WINDOW_HEIGHT = 1080

# Politeness pacing toward mediux.pro.
#
# mediux.pro is a free community site, so consecutive page loads are spaced out
# by at least MEDIUX_MIN_REQUEST_INTERVAL seconds plus a random jitter of up to
# MEDIUX_REQUEST_JITTER seconds. The interval is measured from the previous
# navigation, so the time already spent waiting on the page counts toward it and
# a normal run is not noticeably slower.
MEDIUX_MIN_REQUEST_INTERVAL = 1.5
MEDIUX_REQUEST_JITTER = 0.5

# Monotonic timestamp of the last navigation to mediux.pro, or None if no
# request has been made yet in this process.
_last_mediux_request: float | None = None


def _throttle_mediux_request() -> None:
    """Sleep just long enough to keep requests to mediux.pro politely spaced."""
    global _last_mediux_request

    now = time.monotonic()
    if _last_mediux_request is not None:
        target_gap = MEDIUX_MIN_REQUEST_INTERVAL + random.uniform(
            0, MEDIUX_REQUEST_JITTER
        )
        remaining = target_gap - (now - _last_mediux_request)
        if remaining > 0:
            logger.debug(f"Throttling Mediux request for {remaining:.2f}s")
            time.sleep(remaining)

    _last_mediux_request = time.monotonic()


@contextmanager
def _instant_check(driver: WebDriver) -> Iterator[None]:
    """Temporarily disable implicit wait so find_elements() checks return instantly.

    Without this, a short explicit WebDriverWait is silently extended by the
    global implicit wait, so a "1 second" wait actually blocks for the implicit
    wait timeout and polls only once.
    """
    driver.implicitly_wait(0)
    try:
        yield
    finally:
        driver.implicitly_wait(WebAutomationConstants.IMPLICIT_WAIT_TIMEOUT)


class WebDriverManager:
    _instance = None
    _driver = None

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, config_path: str | None = None):
        if not hasattr(self, "initialized"):
            self.config_path = config_path
            self.logger = logging.getLogger(__name__)
            self.initialized = True
            return

        # This is a singleton, so a second construction reuses the existing
        # instance. Silently keeping the first config_path would send
        # screenshots to a stale directory, so adopt the new one and say so.
        if config_path is not None and config_path != self.config_path:
            self.logger.warning(
                f"WebDriverManager was already initialized with config path "
                f"'{self.config_path}'; adopting the newly requested path "
                f"'{config_path}' for screenshot output."
            )
            self.config_path = config_path

    def setup_chrome_options(
        self,
        headless: bool,
        profile_path: str | None = None,
    ) -> Options:
        """Set up Chrome options optimized for stability and long-running operations."""
        options = Options()

        # Essential stability flags
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-web-security")
        options.add_argument("--disable-features=VizDisplayCompositor")
        options.add_argument("--disable-ipc-flooding-protection")
        options.add_argument("--disable-popup-blocking")
        options.add_argument("--disable-extensions")
        options.add_argument("--disable-plugins")
        options.add_argument("--disable-images")  # Speed up page loads
        options.add_argument("--disable-component-extensions-with-background-pages")
        options.add_argument("--disable-background-timer-throttling")
        options.add_argument("--disable-backgrounding-occluded-windows")
        options.add_argument("--disable-renderer-backgrounding")
        options.add_argument("--memory-pressure-off")
        options.add_argument("--disable-low-end-device-mode")
        options.add_argument("--no-first-run")
        options.add_argument("--no-default-browser-check")
        options.add_argument("--no-pings")
        options.add_argument("--disable-background-networking")
        options.add_argument("--disable-sync")
        options.add_argument("--disable-translate")
        options.add_argument("--hide-scrollbars")
        options.add_argument("--metrics-recording-only")
        options.add_argument("--mute-audio")
        options.add_argument("--no-crash-upload")
        options.add_argument("--disable-hang-monitor")
        options.add_argument("--disable-prompt-on-repost")
        options.add_argument("--disable-component-update")
        options.add_argument("--disable-domain-reliability")
        options.add_argument("--disable-client-side-phishing-detection")

        # Memory and resource management
        options.add_argument("--max_old_space_size=4096")
        options.add_argument("--memory-allocator=malloc")
        options.add_argument("--max_new_space_size=2048")
        options.add_argument(
            "--js-flags=--max_old_space_size=8192,--max_new_space_size=4096"
        )
        options.add_argument("--disable-logging")
        options.add_argument("--disable-logging-redirect")
        options.add_argument("--log-level=3")
        options.add_argument("--silent")

        # Crashpad and error reporting
        options.add_argument("--disable-crash-reporter")
        options.add_argument("--disable-in-process-stack-traces")
        options.add_argument("--disable-breakpad")

        # Performance optimizations
        options.add_argument("--prerender=disabled")
        options.add_argument("--dns-prefetch-disable")
        options.add_argument("--disable-accelerated-2d-canvas")
        options.add_argument("--accelerated-drawing=disabled")
        options.add_argument("--disable-software-rasterizer")

        # Headless and display settings.
        # The window size must be set in both modes: MediUX uses a responsive
        # layout, and a small default viewport hides the YAML buttons entirely.
        if headless:
            options.add_argument("--headless=new")  # Use new headless mode
        options.add_argument(
            f"--window-size={BROWSER_WINDOW_WIDTH},{BROWSER_WINDOW_HEIGHT}"
        )
        options.add_argument("--start-maximized")

        # Profile path
        if profile_path:
            options.add_argument(f"--user-data-dir={profile_path}")

        # GPU settings (disable to prevent crashes)
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-gpu-compositing")
        options.add_argument("--disable-gpu-rasterization")

        # Experimental options
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)

        return options

    def init_driver(
        self,
        headless: bool = True,
        profile_path: str | None = None,
        chromedriver_path: str | None = None,
    ) -> WebDriver:
        """
        Initialize Chrome WebDriver with specified options.

        Args:
            headless: Whether to run browser in headless mode
            profile_path: Path to Chrome user profile directory
            chromedriver_path: Path to ChromeDriver executable

        Returns:
            Initialized WebDriver instance

        Raises:
            Exception: If WebDriver initialization fails
        """
        if WebDriverManager._driver:
            return WebDriverManager._driver

        # Setup optimized Chrome options
        options = self.setup_chrome_options(
            headless=headless, profile_path=profile_path
        )

        # Bound before the try block: ChromeDriverManager().install() and
        # ChromeService(...) below can raise, and the exception handler
        # inspects `driver`.
        driver = None

        try:
            # Create WebDriver service
            if chromedriver_path:
                service = ChromeService(chromedriver_path)
            else:
                from webdriver_manager.chrome import ChromeDriverManager

                service = ChromeService(ChromeDriverManager().install())

            # Initialize driver with retries
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    driver = webdriver.Chrome(service=service, options=options)
                    break
                except (NoSuchDriverException, SessionNotCreatedException) as e:
                    if attempt < max_retries - 1:
                        self.logger.warning(
                            f"WebDriver initialization attempt {attempt + 1} failed: {e}"
                        )
                        time.sleep(1)
                        driver = None
                        continue
                    else:
                        raise

            # Ensure driver was created successfully
            if driver is None:
                raise RuntimeError(
                    "Failed to create WebDriver after all retry attempts"
                )

            # Configure timeouts for stability
            driver.set_page_load_timeout(WebAutomationConstants.PAGE_LOAD_TIMEOUT)
            driver.set_script_timeout(WebAutomationConstants.SCRIPT_TIMEOUT)
            driver.implicitly_wait(WebAutomationConstants.IMPLICIT_WAIT_TIMEOUT)

            # Additional stability settings
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": """
                    Object.defineProperty(navigator, 'webdriver', {
                        get: () => undefined,
                    });
                """
                },
            )

            WebDriverManager._driver = driver
            return driver

        except Exception as e:
            self.logger.error(f"Failed to initialize WebDriver after all retries: {e}")
            if driver is not None:
                try:
                    driver.quit()
                except Exception as quit_error:
                    self.logger.warning(
                        f"Error quitting partially-initialized WebDriver: {quit_error}"
                    )
            if profile_path and self._is_profile_lock_error(e, profile_path):
                raise RuntimeError(
                    f"Chrome could not open the user profile at '{profile_path}'. "
                    "This usually means another Chrome instance is already using "
                    "that profile, or a previous run crashed and left a lock file "
                    f"(for example '{os.path.join(profile_path, 'SingletonLock')}') "
                    "behind. Close any Chrome window using this profile, or remove "
                    "the stale SingletonLock/SingletonCookie/SingletonSocket entries "
                    "from the profile directory, then run again. Do not point two "
                    "concurrent runs at the same profile."
                ) from e
            raise

    @staticmethod
    def _is_profile_lock_error(
        error: BaseException, profile_path: str | None = None
    ) -> bool:
        """Return True if a WebDriver startup error looks like a profile lock collision.

        Only strings that can mean nothing but a lock collision are matched
        outright. Generic Chrome startup failures such as "DevToolsActivePort
        file doesn't exist" (a too-small /dev/shm, an OOM kill, a missing
        sandbox) are far more often something else, so they only count when a
        SingletonLock actually exists in the profile directory. Misclassifying
        them told the user to delete their logged-in MediUX session and turned
        the WebDriverException into a RuntimeError, which the orchestrator's
        driver-recovery path no longer recognizes.

        Args:
            error: The exception raised while starting the driver.
            profile_path: Profile directory in use, when there is one.

        Returns:
            True if the failure is attributable to a profile lock.
        """
        message = str(error).lower()
        lock_markers = (
            "user data directory is already in use",
            "singletonlock",
            "failed to create a proceslock",
        )
        if any(marker in message for marker in lock_markers):
            return True

        ambiguous_markers = (
            "cannot create default profile directory",
            "the process started from chrome location",
            "devtoolsactiveport file doesn't exist",
            # Observed live on 2026-08-25: a run killed with SIGTERM left a
            # stale SingletonLock, and the next launch failed with only this
            # message, so the user got the opaque error rather than the
            # actionable one.
            "chrome instance exited",
        )
        if not profile_path:
            return False
        if not any(marker in message for marker in ambiguous_markers):
            return False
        return os.path.exists(os.path.join(profile_path, "SingletonLock"))

    def safe_quit_driver(self) -> None:
        """Safely quit the WebDriver instance and clean up processes."""
        if WebDriverManager._driver is None:
            return

        try:
            WebDriverManager._driver.quit()
            self.logger.debug("WebDriver quit successfully")
        except Exception as e:
            self.logger.warning(f"Error during driver quit: {e}")
        finally:
            WebDriverManager._driver = None

    def take_screenshot(self, name: str) -> None:
        """
        Take a screenshot and save it to the screenshots directory.

        Args:
            name: Name for the screenshot file
        """
        driver = WebDriverManager._driver
        if driver is None:
            self.logger.warning("WebDriver not initialized. Cannot take screenshot.")
            return

        screenshot_enabled = os.environ.get("SCREENSHOT") == "1"
        if not screenshot_enabled:
            return

        if self.config_path is None:
            self.logger.warning(
                "Configuration path is not set. Cannot save screenshot."
            )
            return

        screenshots_dir = os.path.join(self.config_path, "screenshots")
        os.makedirs(screenshots_dir, exist_ok=True)
        screenshot_path = os.path.join(screenshots_dir, f"{name}.png")

        try:
            driver.save_screenshot(screenshot_path)
            self.logger.info(f"Screenshot saved: {screenshot_path}")
        except Exception as e:
            self.logger.error(f"Failed to save screenshot: {e}")


class MediuxLoginManager:
    """Handles Mediux login functionality."""

    # Durable locators, tried in order. React's useId generates the ":r0:"/":r1:"
    # element IDs from hydration order, so they change whenever MediUX reorders
    # its components; they are kept only as a last-resort fallback.
    USERNAME_FIELD_LOCATORS: tuple[tuple[str, str], ...] = (
        (
            By.XPATH,
            (
                "//form//input[@type='email' or @name='username' or @name='email'"
                " or @autocomplete='username' or @autocomplete='email']"
            ),
        ),
        (By.XPATH, "//form//input[@type='text']"),
        (By.ID, ":r0:-form-item"),
    )
    PASSWORD_FIELD_LOCATORS: tuple[tuple[str, str], ...] = (
        (By.XPATH, "//form//input[@type='password']"),
        (By.XPATH, "//input[@autocomplete='current-password']"),
        (By.ID, ":r1:-form-item"),
    )
    # Readiness gate for the login dialog. It is the union of everything
    # PASSWORD_FIELD_LOCATORS accepts, so it cannot be the thing that rejects a
    # layout the fallback chain would have handled.
    LOGIN_FORM_READY_XPATH: str = (
        "//input[@type='password'] | //input[@autocomplete='current-password']"
        " | //*[@id=':r1:-form-item']"
    )
    SUBMIT_BUTTON_LOCATORS: tuple[tuple[str, str], ...] = (
        (By.XPATH, "//form//button[@type='submit']"),
        (
            By.XPATH,
            (
                "//form//button[contains(translate(normalize-space(.),"
                " 'SIGNIN', 'signin'), 'sign in')]"
            ),
        ),
        (By.XPATH, "//form//button"),
    )

    LAYOUT_CHANGED_HINT = (
        "The MediUX login form layout may have changed and the login selectors "
        "no longer match. Run with SCREENSHOT=1 to capture the page."
    )

    def __init__(self, webdriver_manager: WebDriverManager | None = None):
        self.webdriver_manager = webdriver_manager
        self.logger = logging.getLogger(__name__)

    def _find_first(
        self,
        driver: WebDriver,
        locators: tuple[tuple[str, str], ...],
        description: str,
    ) -> WebElement:
        """Return the first element matching any locator, most durable first.

        Raises:
            RuntimeError: If none of the locators match, with a message pointing
                at a likely MediUX layout change.
        """
        with _instant_check(driver):
            for by, selector in locators:
                elements = driver.find_elements(by, selector)
                if elements:
                    self.logger.debug(f"Located {description} using {by}='{selector}'")
                    return elements[0]

        raise RuntimeError(
            f"Could not locate the {description} on the MediUX login page. "
            f"{self.LAYOUT_CHANGED_HINT}"
        )

    def login(self, username: str, password: str, nickname: str) -> None:
        """
        Log into Mediux using provided credentials.

        Args:
            username: Mediux username
            password: Mediux password
            nickname: Mediux nickname to verify login

        Raises:
            Exception: If login fails
        """
        driver = WebDriverManager._driver
        if not driver:
            raise RuntimeError("WebDriver not initialized. Cannot login.")
        self.logger.debug("Checking login status on Mediux...")
        _throttle_mediux_request()
        driver.get(MediuxConfig.BASE_URL)

        try:
            # Check if already logged in. The implicit wait is suppressed so the
            # short explicit timeout below means what it says instead of
            # blocking for the full implicit wait and polling only once.
            with _instant_check(driver):
                WebDriverWait(
                    driver,
                    WebAutomationConstants.ELEMENT_WAIT_TIMEOUT_SHORT,
                ).until(
                    EC.presence_of_element_located(
                        (By.XPATH, WebSelectors.get_user_button(nickname))
                    )
                )
            self.logger.info(f"User '{nickname}' is already logged in.")
            return

        except TimeoutException:
            self.logger.debug("User is not logged in. Proceeding with login...")

        try:
            # Click sign in button
            login_button = WebDriverWait(
                driver,
                WebAutomationConstants.ELEMENT_WAIT_TIMEOUT_STANDARD,
            ).until(
                EC.presence_of_element_located((By.XPATH, WebSelectors.SIGN_IN_BUTTON))
            )
            login_button.click()

            # Wait for the login form to load. The password input is the most
            # stable marker of the form being present, but the gate must stay
            # at least as permissive as PASSWORD_FIELD_LOCATORS: scoping it to
            # //form// would time out here whenever MediUX renders the dialog
            # without a <form> wrapper, and the non-form fallbacks below would
            # never be tried. _find_first stays the single place that reports a
            # layout change.
            try:
                WebDriverWait(
                    driver,
                    WebAutomationConstants.ELEMENT_WAIT_TIMEOUT_STANDARD,
                ).until(
                    EC.presence_of_element_located(
                        (By.XPATH, self.LOGIN_FORM_READY_XPATH)
                    )
                )
            except TimeoutException:
                self.logger.warning(
                    "No password input appeared after clicking sign in; trying "
                    "the field locators anyway."
                )

            # Enter credentials
            username_field = self._find_first(
                driver, self.USERNAME_FIELD_LOCATORS, "username field"
            )
            password_field = self._find_first(
                driver, self.PASSWORD_FIELD_LOCATORS, "password field"
            )
            username_field.send_keys(username)
            password_field.send_keys(password)

            # Submit form
            submit_button = self._find_first(
                driver, self.SUBMIT_BUTTON_LOCATORS, "submit button"
            )
            submit_button.click()

            # Wait for login confirmation
            WebDriverWait(
                driver,
                WebAutomationConstants.ELEMENT_WAIT_TIMEOUT_STANDARD,
            ).until(
                EC.presence_of_element_located(
                    (By.XPATH, WebSelectors.get_user_button(nickname))
                )
            )
            self.logger.info("Logged into Mediux successfully.")

        except TimeoutException as e:
            if self.webdriver_manager:
                self.webdriver_manager.take_screenshot("error_login")
            self.logger.error(
                f"Timed out while logging into Mediux: {e}. {self.LAYOUT_CHANGED_HINT}"
            )
            raise
        except Exception as e:
            if self.webdriver_manager:
                self.webdriver_manager.take_screenshot("error_login")
            self.logger.error(f"Failed to log into Mediux: {e}")
            raise


class MediuxScraper:
    """Handles Mediux page scraping and YAML extraction."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    @contextmanager
    def _instant_check(self, driver: WebDriver) -> Iterator[None]:
        """Temporarily disable implicit wait so find_elements() checks return instantly."""
        with _instant_check(driver):
            yield

    def get_media_url_and_texts(
        self, media_type: str, tmdb_id: str
    ) -> tuple[str, str, str]:
        """
        Get URL and status text patterns for a media item.

        Args:
            media_type: Either 'movie' or 'tv'
            tmdb_id: TMDB ID of the media

        Returns:
            Tuple of (url, updating_text, success_text)
        """
        if media_type == "movie":
            url = MediuxConfig.get_movie_url(tmdb_id)
        else:
            url = MediuxConfig.get_show_url(tmdb_id)
        updating_text, success_text = self.get_toast_texts(media_type)
        return url, updating_text, success_text

    @staticmethod
    def get_toast_texts(media_type: str) -> tuple[str, str]:
        """Return the (updating, success) toast texts for a media type."""
        if media_type == "movie":
            return MediuxConfig.MOVIE_UPDATING_TEXT, MediuxConfig.MOVIE_UPDATE_SUCCESS
        return MediuxConfig.SHOW_UPDATING_TEXT, MediuxConfig.SHOW_UPDATE_SUCCESS

    @staticmethod
    def media_type_from_url(url: str, fallback: str) -> str:
        """Infer 'movie' or 'tv' from a Mediux URL path, falling back if unclear.

        Mediux serves movies under /movies/<id> and shows under /shows/<id>. The
        toast texts differ between the two, so a direct URL must be classified
        by its own path rather than assuming the movie variant.
        """
        from urllib.parse import urlparse

        path = urlparse(url).path.strip("/").lower()
        first_segment = path.split("/")[0] if path else ""

        if first_segment.startswith("movie"):
            return "movie"
        if first_segment.startswith(("show", "tv")):
            return "tv"
        return fallback

    def wait_for_update_completion(
        self,
        driver: WebDriver,
        updating_text: str,
        success_text: str,
        media_type: str,
        tmdb_id: str,
    ) -> bool:
        """
        Wait for update process to complete on Mediux page with optimized polling.

        Args:
            driver: WebDriver instance
            updating_text: Text indicating update in progress
            success_text: Text indicating successful update
            media_type: Type of media being processed
            tmdb_id: TMDB ID being processed

        Returns:
            True if the page is in a settled state (update finished, or no
            update was in progress). False if the update was still running when
            the wait timed out, meaning anything scraped afterwards may be stale.
        """
        try:
            with self._instant_check(driver):
                update_toast_xpath = f"//li[contains(@class, 'toast')]//div[contains(text(), '{updating_text}')]"
                success_toast_xpath = f"//li[contains(@class, 'toast')]//div[contains(text(), '{success_text}')]"

                # Quick initial check
                update_elements = driver.find_elements(By.XPATH, update_toast_xpath)
                success_elements = driver.find_elements(By.XPATH, success_toast_xpath)

                if update_elements:
                    toast_text = update_elements[0].text
                    self.logger.debug(f"Page updating: '{toast_text}'")
                    self.logger.debug(
                        f"Waiting for update completion for {media_type} {tmdb_id}..."
                    )

                    # Optimized polling using Selenium's WebDriverWait for clean implementation
                    wait = WebDriverWait(
                        driver,
                        WebAutomationConstants.PROCESS_WAIT_TIMEOUT,
                    )
                    wait.until(
                        lambda d: (
                            len(d.find_elements(By.XPATH, success_toast_xpath)) > 0
                        )
                    )

                    # Final state check
                    success_elements = driver.find_elements(
                        By.XPATH, success_toast_xpath
                    )
                    if success_elements:
                        self.logger.debug(
                            f"Update successful: '{success_elements[0].text}'"
                        )
                    else:
                        self.logger.debug(
                            f"Update process completed for {media_type} {tmdb_id}"
                        )

                    # Minimal sleep after update completion
                    time.sleep(WebAutomationConstants.BRIEF_DELAY)

                else:
                    if success_elements:
                        self.logger.debug(
                            f"Update successful: '{success_elements[0].text}'"
                        )
                    else:
                        self.logger.debug(
                            f"No update needed for {media_type} {tmdb_id}"
                        )

            return True

        except TimeoutException:
            self.logger.warning(
                f"Mediux was still updating {media_type} {tmdb_id} after "
                f"{WebAutomationConstants.PROCESS_WAIT_TIMEOUT}s and never showed the "
                f"'{success_text}' confirmation. Continuing against a mid-update page, "
                "so any data scraped for this item may be stale or incomplete."
            )
            return False
        except Exception as e:
            self.logger.warning(f"Error while waiting for update process: {e}")
            return False

    def wait_for_refresh_completion(
        self, driver: WebDriver, media_type: str, tmdb_id: str
    ) -> bool:
        """
        Wait for refresh operations to complete with optimized polling.

        Args:
            driver: WebDriver instance
            media_type: Type of media being processed
            tmdb_id: TMDB ID being processed

        Returns:
            True if no refresh was running or the refresh finished. False if the
            refresh spinner was still visible when the wait timed out, meaning
            anything scraped afterwards may be stale.
        """
        try:
            with self._instant_check(driver):
                self.logger.debug(
                    f"Checking for refresh operations on {media_type} {tmdb_id}..."
                )

                refresh_spinner_xpath = "//svg[contains(@class, 'lucide-refresh-cw') and contains(@class, 'animate-spin')]"

                # Quick initial check
                spinner_elements = driver.find_elements(By.XPATH, refresh_spinner_xpath)

                if spinner_elements:
                    self.logger.debug(
                        f"Page status: Refresh in progress for {media_type} {tmdb_id}"
                    )
                    self.logger.debug(
                        f"Detected refresh operation for {media_type} {tmdb_id}, waiting for completion..."
                    )

                    # Optimized polling using Selenium's WebDriverWait for clean implementation
                    wait = WebDriverWait(
                        driver,
                        WebAutomationConstants.PROCESS_WAIT_TIMEOUT,
                    )
                    wait.until(
                        lambda d: (
                            len(d.find_elements(By.XPATH, refresh_spinner_xpath)) == 0
                        )
                    )

                    self.logger.debug(
                        f"Page status: Refresh completed for {media_type} {tmdb_id}"
                    )
                    time.sleep(
                        WebAutomationConstants.BRIEF_DELAY
                    )  # Minimal post-refresh pause
                else:
                    self.logger.debug(
                        f"Page status: No refresh operation detected for {media_type} {tmdb_id}"
                    )

            return True

        except TimeoutException:
            self.logger.warning(
                f"Refresh spinner for {media_type} {tmdb_id} was still spinning after "
                f"{WebAutomationConstants.PROCESS_WAIT_TIMEOUT}s. Continuing against a "
                "mid-refresh page, so any data scraped for this item may be stale or "
                "incomplete."
            )
            return False
        except Exception as e:
            self.logger.warning(f"Error while waiting for refresh spinner: {e}")
            return False

    def _apply_user_exclusions(
        self,
        buttons: list[WebElement],
        excluded_users: list[str],
    ) -> list[WebElement]:
        """Return buttons whose associated user is not in the excluded list.

        Fails closed: a button whose author cannot be determined is dropped
        rather than kept, because keeping it would silently defeat the
        excluded_users filter the moment the Mediux DOM changes.
        """
        self.logger.info(f"Excluding users: {', '.join(excluded_users)}")
        excluded_lower = {u.lower() for u in excluded_users}
        filtered = []
        unresolved = 0
        for button in buttons:
            username: str | None = None
            try:
                ancestor_div = button.find_element(
                    By.XPATH,
                    "./ancestor::div[contains(@class, 'flex') and .//a[contains(@href, '/user/')]]",
                )
                user_link = ancestor_div.find_element(
                    By.XPATH, ".//a[contains(@href, '/user/')]"
                )
                user_href = user_link.get_attribute("href")
                if user_href:
                    match = re.search(r"/user/([^/]+)", user_href)
                    if match:
                        username = match.group(1)
            except Exception as e:
                self.logger.debug(f"Could not resolve YAML button author: {e}")

            if username is None:
                unresolved += 1
                continue

            if username.lower() in excluded_lower:
                self.logger.debug(f"Excluding YAML button from user: {username}")
                continue

            filtered.append(button)

        if unresolved:
            self.logger.warning(
                f"Could not determine the author of {unresolved} YAML "
                f"{'set' if unresolved == 1 else 'sets'} on this page. Those sets were "
                "skipped because excluded_users is configured and using them could "
                "pull in YAML from an excluded user. The Mediux page layout may have "
                "changed."
            )

        return filtered

    def _find_preferred_user_button(
        self,
        buttons: list[WebElement],
        preferred_users: list[str],
    ) -> WebElement | None:
        """Return the first button belonging to a preferred user, or None."""
        self.logger.info(
            f"Searching for YAML from preferred users: {', '.join(preferred_users)}"
        )
        # Extract username from each button once (O(m) Selenium queries)
        button_usernames: dict[int, str] = {}
        for i, button in enumerate(buttons):
            try:
                ancestor_div = button.find_element(
                    By.XPATH,
                    "./ancestor::div[contains(@class, 'flex') and .//a[contains(@href, '/user/')]]",
                )
                user_link = ancestor_div.find_element(
                    By.XPATH, ".//a[contains(@href, '/user/')]"
                )
                href = user_link.get_attribute("href") or ""
                username = href.rstrip("/").rsplit("/", 1)[-1].lower()
                if username:
                    button_usernames[i] = username
            except Exception as e:  # noqa: BLE001 - any DOM shape change here
                # Leaving this button unattributed is the safe outcome: an
                # unknown author simply cannot match a preferred user, so the
                # preference is skipped rather than mis-applied. Log it so a
                # site-side DOM change is visible instead of silently making
                # preferred_users stop working.
                self.logger.debug(
                    f"Could not resolve the author of YAML button {i}: "
                    f"{type(e).__name__}: {e}"
                )
                continue

        # Match in preferred-user priority order (O(n*m) string comparison only)
        preferred_lower = [u.lower() for u in preferred_users]
        for user_lower, user_display in zip(
            preferred_lower, preferred_users, strict=True
        ):
            for i, username in button_usernames.items():
                if username == user_lower:
                    self.logger.info(f"Using YAML from preferred user: {user_display}")
                    return buttons[i]
        return None

    def find_yaml_button(
        self,
        driver: WebDriver,
        yaml_xpath: str,
        preferred_users: list[str] | None = None,
        excluded_users: list[str] | None = None,
    ) -> WebElement | None:
        """
        Find the appropriate YAML button based on user preferences.

        Args:
            driver: WebDriver instance
            yaml_xpath: XPath selector for YAML buttons
            preferred_users: List of preferred usernames
            excluded_users: List of usernames to exclude

        Returns:
            WebElement of the selected YAML button or None
        """
        try:
            with self._instant_check(driver):
                quick_buttons = driver.find_elements(By.XPATH, yaml_xpath)
                if not quick_buttons:
                    self.logger.debug(
                        "No YAML buttons found instantly, likely no YAML available"
                    )
                    return None
                all_yaml_buttons = WebDriverWait(
                    driver,
                    WebAutomationConstants.ELEMENT_WAIT_TIMEOUT_STANDARD,
                ).until(EC.presence_of_all_elements_located((By.XPATH, yaml_xpath)))
        except TimeoutException:
            self.logger.warning("No YAML buttons found on the page.")
            return None

        if not all_yaml_buttons:
            self.logger.warning("No YAML buttons found on the page.")
            return None

        if excluded_users:
            all_yaml_buttons = self._apply_user_exclusions(
                all_yaml_buttons, excluded_users
            )
            if not all_yaml_buttons:
                self.logger.warning(
                    "No YAML buttons left after filtering excluded users."
                )
                return None

        if preferred_users:
            yaml_button = self._find_preferred_user_button(
                all_yaml_buttons, preferred_users
            )
            if yaml_button:
                return yaml_button

        if all_yaml_buttons:
            self.logger.debug("Using first available YAML button (after exclusions).")
            return all_yaml_buttons[0]

        # Distinguish "this page has no poster set at all" (by far the most
        # common case, and not a filtering outcome) from "sets exist but the
        # configured preferences/exclusions rejected them all". Blaming
        # filtering unconditionally was misleading for users who configure
        # neither preferred_users nor excluded_users.
        if excluded_users or preferred_users:
            self.logger.warning(
                "No suitable YAML button found after considering preferences "
                "and exclusions."
            )
        else:
            self.logger.debug("This page offers no YAML poster set.")
        return None

    def _check_no_sets_available(
        self, driver: WebDriver, tmdb_id: str, media_type: str
    ) -> bool:
        """Return True if the page shows 'No Sets Available.' and YAML scraping should be skipped."""
        with self._instant_check(driver):
            no_sets = driver.find_elements(
                By.XPATH, "//div[text()='No Sets Available.']"
            )
            if no_sets:
                self.logger.debug(
                    f"No Sets Available for {media_type} {tmdb_id} - skipping waits"
                )
                return True
        return False

    # Mediux renders the YAML output inside a modal dialog. The <code> node must
    # be scoped to that dialog: an unanchored //code matches the first <code>
    # anywhere in the document, which can be an unrelated snippet or a lingering
    # node from a previously opened dialog, and would return the wrong YAML.
    YAML_DIALOG_WITH_CODE_XPATH = "//*[@role='dialog' and .//code]"
    YAML_DIALOG_XPATH = "//*[@role='dialog']"
    YAML_CODE_FALLBACK_XPATH = "//code"

    def _find_yaml_code_element(self, driver: WebDriver) -> WebElement | None:
        """Return the <code> element of the currently open YAML dialog, if any.

        Returns None while a dialog is open but its content has not rendered
        yet, so the caller keeps polling instead of reading something else.
        Falls back to an unanchored lookup only when the page exposes no dialog
        container at all, so a Mediux markup change degrades to the previous
        behaviour instead of failing outright.
        """
        dialogs = driver.find_elements(By.XPATH, self.YAML_DIALOG_WITH_CODE_XPATH)
        if dialogs:
            # The most recently opened dialog is last in document order.
            code_elements = dialogs[-1].find_elements(By.XPATH, ".//code")
            return code_elements[-1] if code_elements else None

        if driver.find_elements(By.XPATH, self.YAML_DIALOG_XPATH):
            # A dialog is open but has not rendered its YAML yet. Do not reach
            # outside it for some other <code> on the page.
            return None

        code_elements = driver.find_elements(By.XPATH, self.YAML_CODE_FALLBACK_XPATH)
        if code_elements:
            self.logger.debug(
                "No dialog container found around the YAML output; falling back to an "
                "unanchored <code> lookup."
            )
            return code_elements[0]
        return None

    def _click_and_extract_yaml(
        self, driver: WebDriver, yaml_button: WebElement, tmdb_id: str
    ) -> str:
        """Click a YAML button and extract the resulting YAML content string."""
        driver.execute_script("arguments[0].scrollIntoView(true);", yaml_button)
        yaml_button.click()
        self.logger.info(f"Extracting YAML data for TMDB ID {tmdb_id}")

        def _loaded_yaml_text(current_driver: WebDriver) -> str | None:
            """Re-find the element on every poll so a re-render cannot go stale."""
            try:
                element = self._find_yaml_code_element(current_driver)
                if element is None:
                    return None
                text = element.get_attribute("innerText") or ""
            except StaleElementReferenceException:
                return None
            text = text.strip()
            return text or None

        # The implicit wait is suppressed so each poll of the predicate returns
        # immediately instead of blocking for the full implicit wait timeout.
        with self._instant_check(driver):
            yaml_data = WebDriverWait(
                driver,
                WebAutomationConstants.YAML_LOAD_TIMEOUT,
                ignored_exceptions=(StaleElementReferenceException,),
            ).until(_loaded_yaml_text)

        if not yaml_data:
            self.logger.warning(
                f"YAML content for TMDB ID {tmdb_id} was unexpectedly empty after waiting. "
                "This might indicate an issue with the page or element structure. Returning empty."
            )
            return ""

        self.logger.info(f"YAML data loaded successfully ({len(yaml_data)} characters)")
        return yaml_data

    def scrape_mediux(
        self,
        tmdb_id: str,
        media_type: str,
        retry_on_yaml_failure: bool = False,
        preferred_users: list[str] | None = None,
        excluded_users: list[str] | None = None,
        direct_url: str | None = None,
        _already_retried: bool = False,
    ) -> str | None:
        """
        Scrape YAML data from a Mediux page.

        This performs the live page scrape only. Caching of scrape results is
        handled by the caller in modules.media_processing.

        Args:
            tmdb_id: TMDB ID to scrape
            media_type: Type of media ('movie' or 'tv')
            retry_on_yaml_failure: Whether to retry on YAML extraction failure
            preferred_users: List of preferred usernames
            excluded_users: List of usernames to exclude
            direct_url: Override URL (bypasses TMDB ID → URL construction)

        Returns:
            YAML data as string, empty string if extraction fails
        """
        driver = WebDriverManager._driver
        if not driver:
            raise RuntimeError("WebDriver not initialized. Cannot scrape.")

        self.logger.info(
            f"Scraping Mediux for TMDB ID {tmdb_id}, Media Type: {media_type}"
        )

        if direct_url:
            url = direct_url
            # The toast texts differ between movies and shows, so classify the
            # direct URL by its own path. Assuming the movie variant made the
            # readiness wait silently no-op for every TV direct URL.
            url_media_type = self.media_type_from_url(direct_url, media_type)
            updating_text, success_text = self.get_toast_texts(url_media_type)
            self.logger.info(f"Using direct URL: {direct_url} ({url_media_type})")
        else:
            url, updating_text, success_text = self.get_media_url_and_texts(
                media_type, tmdb_id
            )

        try:
            self.logger.debug(f"Navigating to: {url}")
            _throttle_mediux_request()
            driver.get(url)
            self.logger.debug(f"Navigated to URL: {url}")
        except Exception as e:
            self.logger.error(f"An error occurred during navigation to {url}: {e}")
            raise

        if self._check_no_sets_available(driver, tmdb_id, media_type):
            return ""

        yaml_xpath = "//button[span[contains(text(), 'YAML')]]"
        time.sleep(WebAutomationConstants.BRIEF_DELAY)

        update_settled = self.wait_for_update_completion(
            driver, updating_text, success_text, media_type, tmdb_id
        )
        refresh_settled = self.wait_for_refresh_completion(driver, media_type, tmdb_id)

        if not update_settled or not refresh_settled:
            self.logger.warning(
                f"Mediux page for {media_type} {tmdb_id} never reached a settled state. "
                "Any YAML extracted below may be stale or incomplete and should not be "
                "treated as authoritative."
            )

        try:
            self.logger.debug(f"Looking for YAML button for {media_type} {tmdb_id}...")
            yaml_button = self.find_yaml_button(
                driver=driver,
                yaml_xpath=yaml_xpath,
                preferred_users=preferred_users,
                excluded_users=excluded_users,
            )

            if not yaml_button:
                # find_yaml_button has already logged the reason at the right
                # level, distinguishing "no set on this page" from "filtered
                # out". The caller then logs "No YAML data found", so a third
                # warning here was redundant noise.
                self.logger.debug(f"No YAML button available for TMDB ID {tmdb_id}.")
                return ""

            return self._click_and_extract_yaml(driver, yaml_button, tmdb_id)

        except Exception as scrape_error:
            # Every driver call below runs inside a failure handler, so the
            # session may already be dead. Guard them: an unguarded call would
            # raise a second, unrelated error out of scrape_mediux and destroy
            # the original one.
            try:
                with self._instant_check(driver):
                    yaml_button_present = bool(
                        driver.find_elements(By.XPATH, yaml_xpath)
                    )
            except WebDriverException as probe_error:
                self.logger.error(
                    f"WebDriver session is unusable while handling a scrape error for "
                    f"TMDB ID {tmdb_id} ({probe_error}). Original error: {scrape_error}"
                )
                raise probe_error from scrape_error

            if not yaml_button_present:
                self.logger.warning(f"YAML button not found for TMDB ID {tmdb_id}")
                return ""

            if retry_on_yaml_failure:
                self.logger.warning(
                    f"YAML button found but an error occurred. Retrying for TMDB ID {tmdb_id}."
                )
                try:
                    _throttle_mediux_request()
                    driver.refresh()
                except WebDriverException as refresh_error:
                    self.logger.error(
                        f"Could not refresh the page to retry TMDB ID {tmdb_id} "
                        f"({refresh_error}). Original error: {scrape_error}"
                    )
                    raise refresh_error from scrape_error
                self.logger.debug(f"Page refreshed for TMDB ID {tmdb_id}")
                time.sleep(WebAutomationConstants.BRIEF_DELAY)
                return self.scrape_mediux(
                    tmdb_id=tmdb_id,
                    media_type=media_type,
                    retry_on_yaml_failure=False,
                    preferred_users=preferred_users,
                    excluded_users=excluded_users,
                    direct_url=direct_url,
                    _already_retried=True,
                )

            # Distinct from "this page has no poster set", which returns "".
            # This is a real failure - the page was reachable but the YAML
            # could not be extracted - so it is reported once, here, with the
            # actual cause, and None tells the caller not to add a second,
            # contradictory line. Logging an ERROR whose own text said "this
            # may be normal" and then a WARNING saying "no YAML data found"
            # made a recoverable hiccup look like two different problems.
            self.logger.warning(
                f"Could not extract the poster set for TMDB ID {tmdb_id} "
                f"({type(scrape_error).__name__}: {scrape_error}). The page "
                f"was reachable, so this is a transient failure rather than a "
                f"missing set."
                + (
                    ""
                    if (retry_on_yaml_failure or _already_retried)
                    else " Enable retry_on_yaml_failure to retry these automatically."
                )
            )
            return None
