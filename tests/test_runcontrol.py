"""Tests for cross-process run control: locking, stop requests, schedule pause."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from job_search.core import runcontrol as rc


@pytest.fixture()
def paths(tmp_path: Path) -> dict[str, str]:
    return {
        "lock": str(tmp_path / "runner.lock"),
        "stop": str(tmp_path / "runner.stop"),
        "pause": str(tmp_path / "schedule.paused"),
    }


def _past(hours: int = 1) -> str:
    return (datetime.now().astimezone() - timedelta(hours=hours)).isoformat(timespec="seconds")


class TestRunnerLock:
    def test_acquire_then_contend(self, paths) -> None:
        assert rc.acquire_lock(paths["lock"], "manual", "search") is True
        assert rc.acquire_lock(paths["lock"], "scheduled") is False

    def test_lock_records_holder(self, paths) -> None:
        rc.acquire_lock(paths["lock"], "scheduled", "screen")
        info = rc.read_lock(paths["lock"])
        assert info is not None
        assert info.pid == os.getpid()
        assert info.origin == "scheduled"
        assert info.stages == "screen"

    def test_release_frees_it(self, paths) -> None:
        rc.acquire_lock(paths["lock"], "manual")
        rc.release_lock(paths["lock"])
        assert rc.is_locked(paths["lock"]) is None
        assert rc.acquire_lock(paths["lock"], "scheduled") is True


class TestRanToday:
    """The guard that lets a 07:00 trigger and a logon trigger share one job."""

    def test_unrecorded_work_has_not_run(self, tmp_path: Path) -> None:
        assert rc.ran_today(str(tmp_path / "last_run.json"), "scrape") is False

    def test_marking_makes_it_true(self, tmp_path: Path) -> None:
        path = str(tmp_path / "last_run.json")
        rc.mark_ran_today(path, "scrape")
        assert rc.ran_today(path, "scrape") is True

    def test_legs_are_tracked_separately(self, tmp_path: Path) -> None:
        """A day where scraping worked but screening died re-runs only screening."""
        path = str(tmp_path / "last_run.json")
        rc.mark_ran_today(path, "scrape")
        assert rc.ran_today(path, "scrape") is True
        assert rc.ran_today(path, "screen-cl") is False

    def test_yesterday_does_not_count(self, tmp_path: Path) -> None:
        path = tmp_path / "last_run.json"
        path.write_text(json.dumps({"scrape": _past(hours=30)}), encoding="utf-8")
        assert rc.ran_today(str(path), "scrape") is False

    def test_it_is_a_calendar_date_not_a_24h_window(self, tmp_path: Path) -> None:
        """A run at 23:50 must not suppress the next morning's."""
        path = tmp_path / "last_run.json"
        just_before_midnight = (datetime.now().astimezone()
                                .replace(hour=23, minute=50, second=0)
                                - timedelta(days=1))
        path.write_text(json.dumps({"scrape": just_before_midnight.isoformat()}),
                        encoding="utf-8")
        assert rc.ran_today(str(path), "scrape") is False

    def test_a_corrupt_marker_file_does_not_block_the_run(self, tmp_path: Path) -> None:
        """Failing open matters: failing closed would skip work indefinitely."""
        path = tmp_path / "last_run.json"
        path.write_text("{not json", encoding="utf-8")
        assert rc.ran_today(str(path), "scrape") is False

    def test_an_unparseable_timestamp_does_not_block_the_run(self, tmp_path: Path) -> None:
        path = tmp_path / "last_run.json"
        path.write_text(json.dumps({"scrape": "yesterday-ish"}), encoding="utf-8")
        assert rc.ran_today(str(path), "scrape") is False

    def test_marking_preserves_other_legs(self, tmp_path: Path) -> None:
        path = str(tmp_path / "last_run.json")
        rc.mark_ran_today(path, "scrape")
        rc.mark_ran_today(path, "screen-cl")
        assert rc.ran_today(path, "scrape") is True
        assert rc.ran_today(path, "screen-cl") is True

    def test_ran_this_week_cycle(self, tmp_path: Path) -> None:
        path = str(tmp_path / "last_run.json")
        assert rc.ran_this_week(path, "external-search") is False

        rc.mark_ran_today(path, "external-search")
        assert rc.ran_this_week(path, "external-search") is True

        # Run from last week (8 days ago) should not count as ran this week
        old_time = (datetime.now().astimezone() - timedelta(days=8)).isoformat()
        Path(path).write_text(json.dumps({"external-search": old_time}), encoding="utf-8")
        assert rc.ran_this_week(path, "external-search") is False


class TestExclusiveLock:
    """The collect lock: whoever loses steps aside rather than racing."""

    def test_only_one_holder_at_a_time(self, tmp_path: Path) -> None:
        path = str(tmp_path / "collect.lock")
        with rc.exclusive(path) as outer:
            assert outer is True
            with rc.exclusive(path) as inner:
                assert inner is False

    def test_released_on_exit(self, tmp_path: Path) -> None:
        path = str(tmp_path / "collect.lock")
        with rc.exclusive(path) as held:
            assert held is True
        assert not Path(path).exists()
        with rc.exclusive(path) as held:
            assert held is True

    def test_released_even_when_the_block_raises(self, tmp_path: Path) -> None:
        path = str(tmp_path / "collect.lock")
        with pytest.raises(RuntimeError):
            with rc.exclusive(path):
                raise RuntimeError("boom")
        assert not Path(path).exists()

    def test_a_dead_holder_does_not_block_forever(self, tmp_path: Path) -> None:
        """A hard kill must not wedge every later collect."""
        path = tmp_path / "collect.lock"
        path.write_text(json.dumps({
            "pid": 999_999_999,          # no such process
            "started_at": _past(0),
            "origin": "batch-collect",
        }), encoding="utf-8")

        with rc.exclusive(str(path)) as held:
            assert held is True

    def test_an_ancient_holder_is_swept(self, tmp_path: Path) -> None:
        path = tmp_path / "collect.lock"
        path.write_text(json.dumps({
            "pid": os.getpid(),          # alive, but far too old to be real
            "started_at": _past(3),
            "origin": "batch-collect",
        }), encoding="utf-8")

        with rc.exclusive(str(path), stale_after_minutes=30) as held:
            assert held is True

    def test_a_live_recent_holder_is_respected(self, tmp_path: Path) -> None:
        path = tmp_path / "collect.lock"
        path.write_text(json.dumps({
            "pid": os.getpid(),
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "origin": "batch-collect",
        }), encoding="utf-8")

        with rc.exclusive(str(path), stale_after_minutes=30) as held:
            assert held is False
        assert path.exists()             # not ours, so not deleted

    def test_missing_lock_is_not_locked(self, paths) -> None:
        assert rc.is_locked(paths["lock"]) is None

    def test_dead_pid_is_ignored(self, paths) -> None:
        """A crashed run must not block every later run."""
        Path(paths["lock"]).write_text(
            json.dumps({"pid": 999999, "started_at": _past(), "origin": "scheduled"}),
            encoding="utf-8",
        )
        assert rc.is_locked(paths["lock"]) is None

    def test_dead_pid_lock_is_self_healed(self, paths) -> None:
        """A dead owner's lock is deleted on detection, not merely ignored, so
        it cannot re-log on every subsequent check."""
        Path(paths["lock"]).write_text(
            json.dumps({"pid": 999999, "started_at": _past(), "origin": "scheduled"}),
            encoding="utf-8",
        )
        assert rc.is_locked(paths["lock"]) is None
        assert not Path(paths["lock"]).exists()

    def test_live_stale_lock_is_not_deleted(self, paths) -> None:
        """An age-stale lock whose process is still alive is ignored but left in
        place — deleting it would drop a legitimately long-running holder."""
        Path(paths["lock"]).write_text(
            json.dumps({"pid": os.getpid(), "started_at": _past(hours=5), "origin": "scheduled"}),
            encoding="utf-8",
        )
        assert rc.is_locked(paths["lock"], stale_after_minutes=30) is None
        assert Path(paths["lock"]).exists()

    def test_stale_lock_is_ignored(self, paths) -> None:
        Path(paths["lock"]).write_text(
            json.dumps({"pid": 1, "started_at": _past(hours=5), "origin": "scheduled"}),
            encoding="utf-8",
        )
        assert rc.is_locked(paths["lock"], stale_after_minutes=30) is None

    def test_corrupt_lock_is_ignored(self, paths) -> None:
        Path(paths["lock"]).write_text("not json", encoding="utf-8")
        assert rc.is_locked(paths["lock"]) is None

    def test_release_does_not_drop_another_process_lock(self, paths) -> None:
        Path(paths["lock"]).write_text(
            json.dumps({"pid": 999999, "started_at": _past(), "origin": "scheduled"}),
            encoding="utf-8",
        )
        rc.release_lock(paths["lock"])
        assert Path(paths["lock"]).exists()


class TestStopRequests:
    def test_request_detect_clear(self, paths) -> None:
        assert not rc.stop_requested(paths["stop"])
        rc.request_stop(paths["stop"], reason="test")
        assert rc.stop_requested(paths["stop"])
        rc.clear_stop(paths["stop"])
        assert not rc.stop_requested(paths["stop"])

    def test_clear_is_idempotent(self, paths) -> None:
        rc.clear_stop(paths["stop"])
        rc.clear_stop(paths["stop"])


class TestSchedulePause:
    @pytest.mark.parametrize("preset,hours", [("12h", 12), ("24h", 24)])
    def test_relative_presets(self, paths, preset: str, hours: int) -> None:
        resume_at = rc.pause_schedule(paths["pause"], preset)
        assert resume_at is not None
        delta = resume_at - datetime.now().astimezone()
        assert timedelta(hours=hours - 1) < delta <= timedelta(hours=hours)

    def test_tomorrow_morning_lands_on_the_configured_hour(self, paths) -> None:
        resume_at = rc.pause_schedule(paths["pause"], "tomorrow_morning", morning_hour=7)
        assert resume_at.hour == 7
        assert resume_at > datetime.now().astimezone()

    def test_indefinite_has_no_resume_time(self, paths) -> None:
        assert rc.pause_schedule(paths["pause"], "indefinite") is None
        assert rc.pause_remaining(paths["pause"]) == "indefinitely"

    def test_active_pause_is_reported(self, paths) -> None:
        rc.pause_schedule(paths["pause"], "12h")
        assert rc.pause_state(paths["pause"]) is not None
        assert rc.pause_remaining(paths["pause"]).endswith("m")

    def test_expired_pause_auto_resumes_and_deletes_the_file(self, paths) -> None:
        """Auto-resume is lazy: the next reader clears it, so a sleeping laptop
        cannot miss the resume moment."""
        Path(paths["pause"]).write_text(
            json.dumps({"paused_at": _past(2), "resume_at": _past(1)}), encoding="utf-8"
        )
        assert rc.pause_state(paths["pause"]) is None
        assert not Path(paths["pause"]).exists()

    def test_no_pause_file_means_active(self, paths) -> None:
        assert rc.pause_state(paths["pause"]) is None
        assert rc.pause_remaining(paths["pause"]) is None

    def test_manual_resume(self, paths) -> None:
        rc.pause_schedule(paths["pause"], "24h")
        rc.resume_schedule(paths["pause"])
        assert rc.pause_state(paths["pause"]) is None

    def test_corrupt_pause_file_is_cleared(self, paths) -> None:
        Path(paths["pause"]).write_text("not json", encoding="utf-8")
        assert rc.pause_state(paths["pause"]) is None

    def test_resolve_is_absolute_at_pause_time(self, paths) -> None:
        """Resolving now, not at read time, means a DST shift cannot move it."""
        first = rc.resolve_resume_at("12h")
        second = rc.resolve_resume_at("12h")
        assert abs((second - first).total_seconds()) < 2


class TestLockHeartbeat:
    """Staleness must mean "no sign of life", not "started a while ago".

    A sweep over a large backlog outlives the two-hour ceiling routinely. Under
    the old rule it then stopped being protected: the next scheduled task saw a
    free lock and started alongside it, two processes sharing one LinkedIn
    session and one database.
    """

    def test_a_long_run_that_keeps_beating_keeps_its_lock(self, paths) -> None:
        rc.acquire_lock(paths["lock"], "manual", "clean")
        _age_lock(paths["lock"], started_hours=9, heartbeat_hours=0)

        assert rc.is_locked(paths["lock"], stale_after_minutes=120) is not None
        assert rc.acquire_lock(paths["lock"], "scheduled") is False

    def test_a_wedged_run_still_loses_its_lock(self, paths) -> None:
        rc.acquire_lock(paths["lock"], "manual", "clean")
        _age_lock(paths["lock"], started_hours=9, heartbeat_hours=5)

        assert rc.is_locked(paths["lock"], stale_after_minutes=120) is None

    def test_refresh_clears_staleness(self, paths) -> None:
        rc.acquire_lock(paths["lock"], "manual", "clean")
        _age_lock(paths["lock"], started_hours=9, heartbeat_hours=5)
        assert rc.is_locked(paths["lock"], stale_after_minutes=120) is None

        rc.refresh_lock(paths["lock"])
        assert rc.is_locked(paths["lock"], stale_after_minutes=120) is not None

    def test_refresh_preserves_the_rest_of_the_record(self, paths) -> None:
        rc.acquire_lock(paths["lock"], "scheduled", "clean")
        before = rc.read_lock(paths["lock"])
        rc.refresh_lock(paths["lock"])
        after = rc.read_lock(paths["lock"])
        assert (after.pid, after.origin, after.stages, after.started_at) == (
            before.pid, before.origin, before.stages, before.started_at
        )

    def test_a_foreign_lock_is_not_refreshed(self, paths) -> None:
        """Only the owner may beat, so a force-stop cannot be undone."""
        stamp = _past(9)
        Path(paths["lock"]).write_text(json.dumps({
            "pid": os.getpid() + 1, "started_at": stamp,
            "origin": "manual", "stages": "clean", "heartbeat": stamp,
        }), encoding="utf-8")
        rc.refresh_lock(paths["lock"])
        assert rc.read_lock(paths["lock"]).heartbeat == stamp

    def test_a_lock_without_a_heartbeat_falls_back_to_started_at(self, paths) -> None:
        """Locks written before heartbeats existed must still go stale."""
        Path(paths["lock"]).write_text(json.dumps({
            "pid": os.getpid(), "started_at": _past(9),
            "origin": "manual", "stages": "clean",
        }), encoding="utf-8")
        assert rc.is_locked(paths["lock"], stale_after_minutes=120) is None

    def test_age_still_reports_the_real_run_length(self, paths) -> None:
        """The UI shows how long the run has been going, not time since a beat."""
        rc.acquire_lock(paths["lock"], "manual", "clean")
        _age_lock(paths["lock"], started_hours=9, heartbeat_hours=0)
        info = rc.read_lock(paths["lock"])
        assert info.age_minutes > 500          # ~9h
        assert info.silent_minutes < 5


def _age_lock(path: str, started_hours: float, heartbeat_hours: float) -> None:
    """Rewrite a lock's timestamps to simulate a long-running holder."""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    data["started_at"] = _past(started_hours)
    data["heartbeat"] = _past(heartbeat_hours)
    p.write_text(json.dumps(data), encoding="utf-8")
