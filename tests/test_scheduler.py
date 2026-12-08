"""Regression tests for scheduler.py timing and failure-isolation behavior.

The naive datetimes below are deliberate: the scheduler computes cron times in
local time (see the `# noqa: DTZ005` markers in modules/scheduler.py), so the
fake clock has to be naive too.
"""

import datetime as datetime_mod
from typing import ClassVar

import pytest

import modules.scheduler as scheduler_module


class _FakeDateTime(datetime_mod.datetime):
    """datetime subclass whose now() returns a scripted sequence of values."""

    _values: ClassVar[list[datetime_mod.datetime]] = []
    _index: int = 0

    @classmethod
    def now(cls, tz=None):
        value = cls._values[cls._index]
        cls._index += 1
        return value


class _StopLoop(Exception):
    """Sentinel used to break schedule_run's otherwise-infinite while loop."""


def test_schedule_run_skips_missed_interval_after_overrun(monkeypatch, mocker):
    """If a run overruns its cron interval, next_run_time must be computed
    from the time the run actually finished, not the croniter's stale
    internal cursor -- otherwise an overrun causes an immediate catch-up
    re-fire instead of waiting for the next real future occurrence."""
    base_time = datetime_mod.datetime(2024, 1, 1, 0, 0, 0)  # noqa: DTZ001
    run_trigger_time = datetime_mod.datetime(2024, 1, 1, 0, 5, 0)  # noqa: DTZ001
    # The run "took" 7 minutes, overrunning its 5-minute interval.
    post_run_time = datetime_mod.datetime(2024, 1, 1, 0, 12, 0)  # noqa: DTZ001
    second_poll_time = datetime_mod.datetime(2024, 1, 1, 0, 13, 0)  # noqa: DTZ001
    _FakeDateTime._values = [
        base_time,
        run_trigger_time,
        post_run_time,
        second_poll_time,
    ]
    _FakeDateTime._index = 0
    monkeypatch.setattr(scheduler_module, "datetime", _FakeDateTime)

    run_mock = mocker.patch("modules.orchestrator.run")
    mocker.patch.object(scheduler_module, "sleep", side_effect=[None, _StopLoop()])

    with pytest.raises(_StopLoop):
        scheduler_module.schedule_run(cron_expression="*/5 * * * *", args_dict={})

    # Without the fix, the second poll (00:13) is still >= the stale
    # next_run_time (00:10, derived from the cron iterator's original
    # cursor) and triggers a second, unwanted catch-up run.
    assert run_mock.call_count == 1


def test_scheduled_run_that_exits_early_does_not_kill_the_scheduler(
    monkeypatch, mocker, caplog
):
    """orchestrator._exit_with_error raises SystemExit, which is a
    BaseException and therefore slips past `except Exception`. In cron/daemon
    mode that terminated the whole container over a per-run condition such as
    a Plex outage or a momentarily empty library, and nothing ran again until
    someone noticed. The daemon must log it and wait for the next occurrence."""
    _FakeDateTime._values = [
        datetime_mod.datetime(2024, 1, 1, 0, 0, 0),  # noqa: DTZ001
        datetime_mod.datetime(2024, 1, 1, 0, 5, 0),  # first run fires  # noqa: DTZ001
        datetime_mod.datetime(2024, 1, 1, 0, 5, 30),  # noqa: DTZ001
        datetime_mod.datetime(2024, 1, 1, 0, 6, 0),  # still waiting  # noqa: DTZ001
    ]
    _FakeDateTime._index = 0
    monkeypatch.setattr(scheduler_module, "datetime", _FakeDateTime)

    run_mock = mocker.patch("modules.orchestrator.run", side_effect=SystemExit(1))
    mocker.patch.object(scheduler_module, "sleep", side_effect=[None, _StopLoop()])

    # _StopLoop, not SystemExit: reaching the second sleep proves the loop
    # survived the failed run.
    with caplog.at_level("ERROR"), pytest.raises(_StopLoop):
        scheduler_module.schedule_run(cron_expression="*/5 * * * *", args_dict={})

    run_mock.assert_called_once()
    assert any(
        "exited early with status 1" in record.getMessage() for record in caplog.records
    )


def test_scheduled_run_that_raises_does_not_kill_the_scheduler(monkeypatch, mocker):
    """The ordinary-exception path must behave the same way."""
    _FakeDateTime._values = [
        datetime_mod.datetime(2024, 1, 1, 0, 0, 0),  # noqa: DTZ001
        datetime_mod.datetime(2024, 1, 1, 0, 5, 0),  # noqa: DTZ001
        datetime_mod.datetime(2024, 1, 1, 0, 5, 30),  # noqa: DTZ001
        datetime_mod.datetime(2024, 1, 1, 0, 6, 0),  # noqa: DTZ001
    ]
    _FakeDateTime._index = 0
    monkeypatch.setattr(scheduler_module, "datetime", _FakeDateTime)

    mocker.patch("modules.orchestrator.run", side_effect=RuntimeError("boom"))
    mocker.patch.object(scheduler_module, "sleep", side_effect=[None, _StopLoop()])

    with pytest.raises(_StopLoop):
        scheduler_module.schedule_run(cron_expression="*/5 * * * *", args_dict={})
