"""
Global HTTP Client Session Manager for Mediux Scraper.

This module provides a centralized HTTP session manager that maintains
persistent connections and standardized request handling across the application.
"""

import logging
from typing import Any, Self

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from modules.base import HttpConstants

logger = logging.getLogger(__name__)

# Number of positional arguments accepted by requests.Session.request between
# `url` and `timeout` (params, data, headers, cookies, files, auth). If a caller
# supplies at least this many positional arguments then it has passed `timeout`
# positionally and the default must not be injected.
_TIMEOUT_POSITIONAL_INDEX = 6


class TimeoutSession(requests.Session):
    """A requests Session that applies a default timeout to every request.

    requests has no default timeout: a request issued without one blocks
    forever if the peer never responds. Every caller in this project goes
    through the shared session, so the safe default is applied here once rather
    than relying on each call site to remember it. An explicit `timeout=`
    argument from the caller always wins.
    """

    def __init__(
        self,
        default_timeout: float
        | tuple[float, float] = HttpConstants.REQUEST_TIMEOUT_TUPLE,
    ) -> None:
        """Initialize the session.

        Args:
            default_timeout: Timeout applied when a caller supplies none.
                Either a single number of seconds or a
                (connect, read) tuple.
        """
        super().__init__()
        self.default_timeout = default_timeout

    def request(
        self, method: str, url: str, *args: Any, **kwargs: Any
    ) -> requests.Response:
        """Issue a request, injecting the default timeout when none was given."""
        caller_passed_timeout_positionally = len(args) > _TIMEOUT_POSITIONAL_INDEX
        if not caller_passed_timeout_positionally and kwargs.get("timeout") is None:
            kwargs["timeout"] = self.default_timeout
        return super().request(method, url, *args, **kwargs)


def build_retry_adapter() -> HTTPAdapter:
    """Build the HTTPAdapter used for every outbound HTTP session.

    Factored out of :meth:`GlobalSessionManager._initialize_session` so that
    sessions which cannot share the global one (plexapi mutates the session it
    is handed) still get the same retry, backoff and connection-pool behaviour.
    A single transient 5xx from Plex must not abort a whole run.

    POST is deliberately absent from allowed_methods. urllib3 retries a request
    that was already sent, and the only POSTs this project makes are Discord
    webhook notifications and Plex/Sonarr mutations, none of which are
    idempotent: a retry after a response that was sent but not received
    duplicates the message. Callers that need POST retries must implement them
    with their own idempotency handling.

    Returns:
        A freshly built adapter. Each mount needs its own instance, so this
        returns a new object on every call rather than a shared singleton.
    """
    retry_strategy = Retry(
        total=3,
        backoff_factor=0.3,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["HEAD", "GET", "OPTIONS"],
        # Explicit rather than relying on the urllib3 default: on a 429 the
        # server's Retry-After header sets the delay instead of the
        # exponential backoff.
        respect_retry_after_header=True,
    )
    return HTTPAdapter(max_retries=retry_strategy, pool_connections=50, pool_maxsize=50)


class GlobalSessionManager:
    """
    Singleton manager for global HTTP session with connection pooling and retry logic.

    This class provides a centralized requests Session that can be shared across
    all modules in the application, improving performance through connection reuse
    and providing consistent request behavior.
    """

    # Only the singleton reference is class state. The session itself is a real
    # instance attribute (annotated, not assigned, so no shadowing class
    # attribute exists) which keeps close() and the `session` property reading
    # and writing the same storage.
    _instance: "GlobalSessionManager | None" = None
    _session: requests.Session | None

    def __new__(cls) -> Self:
        if cls._instance is None:
            instance = super().__new__(cls)
            instance._session = None
            instance._initialize_session()
            cls._instance = instance
        return cls._instance

    def _initialize_session(self) -> None:
        """Initialize the HTTP session with optimized settings."""
        self._session = TimeoutSession()
        self._session.verify = True  # Default to verify SSL

        # Retry, backoff and connection pooling. Each scheme gets its own
        # adapter instance; see build_retry_adapter for the policy.
        self._session.mount("http://", build_retry_adapter())
        self._session.mount("https://", build_retry_adapter())

        logger.debug(
            "Global HTTP session initialized with connection pooling, retry logic "
            f"and a default timeout of {HttpConstants.REQUEST_TIMEOUT_TUPLE} seconds"
        )

    def set_verify(self, verify: bool) -> None:
        """Set SSL verification for the global session."""
        if self._session is None:
            self._initialize_session()
        assert self._session is not None  # Help type checker
        self._session.verify = verify
        logger.debug(f"SSL verification set to {verify}")

    @property
    def session(self) -> requests.Session:
        """Get the global requests session."""
        if self._session is None:
            self._initialize_session()
        assert self._session is not None  # Help type checker
        return self._session

    def get(self, url: str, **kwargs) -> requests.Response:
        """Perform a GET request using the global session."""
        return self.session.get(url, **kwargs)

    def post(self, url: str, **kwargs) -> requests.Response:
        """Perform a POST request using the global session."""
        return self.session.post(url, **kwargs)

    def put(self, url: str, **kwargs) -> requests.Response:
        """Perform a PUT request using the global session."""
        return self.session.put(url, **kwargs)

    def delete(self, url: str, **kwargs) -> requests.Response:
        """Perform a DELETE request using the global session."""
        return self.session.delete(url, **kwargs)

    def head(self, url: str, **kwargs) -> requests.Response:
        """Perform a HEAD request using the global session."""
        return self.session.head(url, **kwargs)

    def patch(self, url: str, **kwargs) -> requests.Response:
        """Perform a PATCH request using the global session."""
        return self.session.patch(url, **kwargs)

    def close(self) -> None:
        """Close the global session and cleanup resources.

        There is deliberately no __del__ counterpart. This object is a
        module-level singleton, so a finalizer would run during interpreter
        shutdown in an unspecified order and could close the session while
        other finalizers still hold a reference handed out by
        get_global_session(). Sockets are released by the operating system at
        process exit; call this explicitly for a deterministic teardown.
        """
        if self._session:
            self._session.close()
            self._session = None
            logger.debug("Global HTTP session closed")

    def configure(self, **kwargs) -> None:
        """Configure the global session with provided settings."""
        if kwargs.get("disable_ssl_verification"):
            self.set_verify(False)


# Global instance - import this to use the shared session
global_session = GlobalSessionManager()


def get_global_session() -> requests.Session:
    """
    Get the global HTTP session instance.

    Returns:
        The shared requests.Session instance used across the application
    """
    return global_session.session


def configure_global_session(disable_ssl_verification: bool = False) -> None:
    """
    Configure the global HTTP session.

    Args:
        disable_ssl_verification: Whether to disable SSL verification
    """
    global_session.configure(disable_ssl_verification=disable_ssl_verification)

    if disable_ssl_verification:
        logger.warning(
            "SSL certificate verification is DISABLED for all outgoing HTTP "
            "requests (TMDB, Sonarr, Plex, Discord). Connections are vulnerable "
            "to man-in-the-middle attacks while this is enabled."
        )
        try:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            logger.debug("SSL certificate verification warnings suppressed")
        except ImportError:
            logger.debug("urllib3 not available, SSL warnings may still appear")
