"""Regression test for scheduler.py catch-up timing behavior."""

import datetime as datetime_mod

import pytest

import modules.scheduler as scheduler_module


class _FakeDateTime(datetime_mod.datetime):
    """datetime subclass whose now() returns a scripted sequence of values."""

    _values = []
    _index = 0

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
    base_time = datetime_mod.datetime(2024, 1, 1, 0, 0, 0)
    run_trigger_time = datetime_mod.datetime(2024, 1, 1, 0, 5, 0)
    post_run_time = datetime_mod.datetime(2024, 1, 1, 0, 12, 0)  # run "took" 7 min
    second_poll_time = datetime_mod.datetime(2024, 1, 1, 0, 13, 0)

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
