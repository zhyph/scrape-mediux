"""
Scheduler module for Mediux Scraper.

This module handles script execution scheduling using cron expressions.
"""

import logging
import os
import signal
from datetime import datetime
from time import sleep

from croniter import croniter

logger = logging.getLogger(__name__)

# Longest single sleep between schedule checks. The loop sleeps until the next
# scheduled time rather than polling on a fixed interval, but never for longer
# than this at a stretch, so a clock change cannot leave the daemon asleep past
# its next run.
MAX_SLEEP_SECONDS = 60.0

# Shortest sleep, so a schedule that is due almost immediately (a sub-minute
# cron expression, for example) cannot turn the loop into a busy wait.
MIN_SLEEP_SECONDS = 0.1

# Signals that request a clean shutdown of the daemon.
_SHUTDOWN_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class _ShutdownRequested(BaseException):
    """Raised by the scheduler's SIGINT/SIGTERM handler.

    Derived from BaseException, like KeyboardInterrupt, so the broad
    ``except Exception`` handlers used throughout the scraper cannot swallow a
    shutdown request. ``try``/``finally`` blocks still run, so an in-flight
    orchestrator run still reaches its cleanup phase and flushes whatever it
    has already collected.
    """

    def __init__(self, signum: int):
        super().__init__(f"received signal {signum}")
        self.signum = signum


class _ShutdownState:
    """Records which signal, if any, asked the scheduler to stop."""

    def __init__(self) -> None:
        self.signum: int | None = None


def _install_shutdown_handlers(state: _ShutdownState) -> dict[int, object]:
    """Install SIGINT/SIGTERM handlers for a clean daemon shutdown.

    Args:
        state: Object updated with the signal number that was received.

    Returns:
        Mapping of signal number to the handler it replaced, for restoration.
    """

    def _handle(signum: int, _frame) -> None:
        state.signum = signum
        raise _ShutdownRequested(signum)

    previous: dict[int, object] = {}
    for sig in _SHUTDOWN_SIGNALS:
        try:
            previous[sig] = signal.signal(sig, _handle)
        except (ValueError, OSError) as e:
            # signal.signal only works on the main thread of the main
            # interpreter; fall back to the default behaviour there.
            logger.debug(f"Could not install a handler for signal {sig}: {e}")
    return previous


def _restore_shutdown_handlers(previous: dict[int, object]) -> None:
    """Restore the signal handlers replaced by :func:`_install_shutdown_handlers`."""
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, TypeError) as e:
            logger.debug(f"Could not restore the handler for signal {sig}: {e}")


def _seconds_until(now: datetime, target: datetime) -> float:
    """Return how long to sleep before the next schedule check.

    Args:
        now: Current time.
        target: Time of the next scheduled run.

    Returns:
        Seconds to sleep, clamped to [MIN_SLEEP_SECONDS, MAX_SLEEP_SECONDS] so
        the wait is neither a busy loop nor longer than one poll interval.
    """
    remaining = (target - now).total_seconds()
    return max(MIN_SLEEP_SECONDS, min(remaining, MAX_SLEEP_SECONDS))


def schedule_run(*, cron_expression: str, args_dict: dict) -> None:
    """Schedule recurring scraper runs using a cron expression.

    Runs until a shutdown signal arrives, sleeping until the next scheduled
    time (in bounded steps, so the wait stays interruptible) and executing
    ``orchestrator.run()`` when that time is reached.

    Args:
        cron_expression: A valid cron expression (e.g. ``"0 2 * * *"`` for
            daily at 02:00). Timezone is determined by the ``TZ`` environment
            variable or the system default.
        args_dict: Keyword arguments forwarded verbatim to
            :func:`modules.orchestrator.run`. Must include at minimum
            ``api_key``, ``username``, ``password``, and ``nickname``.

    Raises:
        croniter.CroniterBadCronError: If ``cron_expression`` is invalid.
        KeyboardInterrupt: After a clean shutdown triggered by SIGINT, so the
            process still exits with the conventional interrupted status
            instead of looking like a successful run.

    Note:
        A failure inside a scheduled run must only fail that run. Both ordinary
        exceptions and SystemExit (which ``orchestrator._exit_with_error``
        raises, and which is a BaseException) are caught and logged so that a
        transient Plex outage does not terminate the daemon. A non-scheduled,
        one-shot run is unaffected: it calls ``orchestrator.run()`` directly and
        its SystemExit still propagates to the process exit code.
    """
    logger.info(f"Scheduling script with cron expression: {cron_expression}")
    base_time = datetime.now()  # noqa: DTZ005 - cron times are local time by design
    logger.info(f"Current time: {base_time}")
    logger.info(
        f"Environment Timezone: {os.environ.get('TZ', 'None is set, use the env from the docker compose or docker run to provide your TZ')}"
    )
    cron_iter = croniter(cron_expression, base_time)
    next_run_time = cron_iter.get_next(datetime)
    logger.info(f"Next scheduled run at: {next_run_time}")

    state = _ShutdownState()
    previous_handlers = _install_shutdown_handlers(state)

    try:
        while True:
            now = datetime.now()  # noqa: DTZ005 - cron times are local time by design
            if now >= next_run_time:
                logger.info("Scheduled run started...")
                try:
                    # Import the run function here to avoid circular imports
                    from modules.orchestrator import run

                    run(**args_dict)
                except SystemExit as e:
                    # orchestrator._exit_with_error raises SystemExit, which is
                    # a BaseException. Left uncaught it would take the whole
                    # daemon down over a recoverable, per-run condition such as
                    # a Plex outage or a momentarily empty library.
                    logger.error(
                        f"Scheduled run exited early with status {e.code}. "
                        "The scheduler will retry at the next scheduled time."
                    )
                except Exception:
                    logger.exception("Error during scheduled run")
                # Re-anchor to the current time so an overrun run skips any
                # missed interval(s) instead of immediately catching up.
                now = datetime.now()  # noqa: DTZ005 - cron times are local time by design
                cron_iter = croniter(cron_expression, now)
                next_run_time = cron_iter.get_next(datetime)
                logger.info(f"Next scheduled run at: {next_run_time}")
            sleep(_seconds_until(now, next_run_time))
    except _ShutdownRequested as shutdown:
        logger.info(f"Received signal {shutdown.signum}; shutting down the scheduler.")
    finally:
        _restore_shutdown_handlers(previous_handlers)

    if state.signum == signal.SIGINT:
        # Preserve the conventional interrupted-process exit status: main()
        # turns KeyboardInterrupt into exit code 130.
        raise KeyboardInterrupt("Scheduler interrupted by SIGINT")
