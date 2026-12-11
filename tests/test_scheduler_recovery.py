from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
from apscheduler.executors.base import run_job
from flask import Flask

from app import scheduler as scheduler_module
from app.models import Show, db


class FakeScheduler:
    running = True

    def __init__(self):
        self.jobs = []

    def add_job(self, func, trigger, **kwargs):
        self.jobs.append((func, trigger, kwargs))


def test_shutdown_executor_drops_final_scheduler_tick_without_error():
    executor = scheduler_module.ShutdownAwareThreadPoolExecutor(max_workers=1)
    executor._pool.shutdown(wait=False)

    # APScheduler's normal executor raises RuntimeError here, which the
    # scheduler reports with a traceback during WSGI process teardown.
    executor.submit_job(SimpleNamespace(id="retiring-job"), [datetime.now()])


def test_new_schedulers_always_use_shutdown_aware_executor():
    created = scheduler_module._new_scheduler()

    try:
        created.start(paused=True)
        assert isinstance(
            created._executors["default"],
            scheduler_module.ShutdownAwareThreadPoolExecutor,
        )
    finally:
        created.shutdown(wait=False)


def test_clean_premature_ffmpeg_exit_is_not_treated_as_complete():
    assert scheduler_module._ffmpeg_completed(0, elapsed=1, requested_duration=3600) is False
    assert scheduler_module._ffmpeg_completed(255, elapsed=3600, requested_duration=3600) is False
    assert scheduler_module._ffmpeg_completed(0, elapsed=3599, requested_duration=3600) is True


def test_recovered_recording_uses_a_new_part_instead_of_overwriting(tmp_path):
    base = tmp_path / "Afternoon_Show_09-17-26_RAWDATA"
    (tmp_path / "Afternoon_Show_09-17-26_RAWDATA.mp3").write_bytes(b"partial")

    path, part = scheduler_module._next_recording_path(str(base))

    assert path == f"{base}_part2.mp3"
    assert part == 1


def test_recorder_watchdog_terminates_ffmpeg_that_stops_writing(tmp_path):
    output = tmp_path / "stalled.mp3"
    output.write_bytes(b"initial audio")
    now = [0]

    class StalledProcess:
        returncode = None
        terminated = False

        def poll(self):
            return 255 if self.terminated else None

        def terminate(self):
            self.terminated = True
            self.returncode = 255

        def communicate(self):
            return b"", b""

    process = StalledProcess()

    _, _, stalled = scheduler_module._wait_for_recorder(
        process,
        str(output),
        stall_timeout=5,
        clock=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )

    assert stalled is True
    assert process.terminated is True


def _show(show_id=7):
    return scheduler_module.Show(
        id=show_id,
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        start_time=time(10, 0),
        end_time=time(12, 0),
        days_of_week="mon",
        show_name="Campus Hour",
        host_first_name="Alex",
        host_last_name="Smith",
        djs=[],
        is_temporary=False,
    )


def test_suspension_skips_recording_and_preserves_schedule_history():
    show = _show()
    monday = datetime(2026, 9, 7, 9)
    show.set_suspended(True, monday)
    assert show.is_suspended
    assert not scheduler_module.schedule_active_show_catchup(show, monday.replace(hour=10))
    assert scheduler_module.scheduled_window_for_date(show, monday.date()) is None
    show.set_suspended(False, monday + timedelta(days=1))
    assert not show.is_suspended
    assert scheduler_module.scheduled_window_for_date(show, monday.date()) is None
    assert scheduler_module.scheduled_window_for_date(show, monday.date() + timedelta(days=7))


def test_suspension_clears_icecast_show_when_no_music_is_cached(monkeypatch):
    from app import utils
    from app.routes import api

    pushes = []
    monkeypatch.setattr(scheduler_module, "flask_app", Flask(__name__))
    monkeypatch.setattr(utils, "get_current_show", lambda: None)
    monkeypatch.setattr(api, "_get_cached_radiodj_nowplaying", lambda **options: None)
    monkeypatch.setattr(api, "_apply_nowplaying_side_effects", lambda track, **options: pushes.append(track))
    scheduler_module.run_radiodj_now_playing_job(clear_show_metadata=True)
    assert pushes == [{"title": "Automation"}]


def test_active_show_is_recorded_from_recovery_until_its_scheduled_end(monkeypatch, tmp_path):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "recordings_period_root", lambda create: str(tmp_path))
    monkeypatch.setattr(scheduler_module, "is_show_preempted_by_absence", lambda *args: False)
    monkeypatch.setattr(scheduler_module, "logger", SimpleNamespace(warning=lambda *args: None))
    scheduler_module.CATCHED_UP_SHOW_WINDOWS.clear()

    app = Flask(__name__, instance_path=str(tmp_path / "instance"))
    app.config["STREAM_URL"] = "http://stream.example/live"
    now = datetime(2026, 9, 7, 10, 30)
    with app.app_context():
        assert scheduler_module.schedule_active_show_catchup(_show(), now) is True
        assert scheduler_module.schedule_active_show_catchup(_show(), now + timedelta(minutes=1)) is False

    assert len(fake_scheduler.jobs) == 1
    func, trigger, options = fake_scheduler.jobs[0]
    assert func is scheduler_module.record_stream
    assert trigger == "date"
    assert options["args"][1] == 90 * 60
    assert options["id"].startswith("show-catchup:7:")


def test_overnight_show_recovery_uses_original_occurrence_date(monkeypatch, tmp_path):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "recordings_period_root", lambda create: str(tmp_path))
    monkeypatch.setattr(scheduler_module, "is_show_preempted_by_absence", lambda *args: False)
    monkeypatch.setattr(scheduler_module, "logger", SimpleNamespace(warning=lambda *args: None))
    scheduler_module.CATCHED_UP_SHOW_WINDOWS.clear()
    show = _show()
    show.start_time = time(23, 0)
    show.end_time = time(1, 0)

    app = Flask(__name__, instance_path=str(tmp_path / "instance"))
    app.config["STREAM_URL"] = "http://stream.example/live"
    with app.app_context():
        assert scheduler_module.schedule_active_show_catchup(
            show, datetime(2026, 9, 8, 0, 30)
        ) is True

    options = fake_scheduler.jobs[0][2]
    assert options["args"][1] == 30 * 60
    assert options["args"][-1] == date(2026, 9, 7)


def test_now_playing_metadata_job_runs_immediately(monkeypatch):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    scheduler_module.flask_app = Flask(__name__)
    scheduler_module.flask_app.config["SCHEDULE_TIMEZONE"] = "America/New_York"
    monkeypatch.setattr(scheduler_module, "logger", SimpleNamespace(info=lambda *args: None, error=lambda *args: None))

    with scheduler_module.flask_app.app_context():
        scheduler_module.schedule_radiodj_now_playing()

    _, trigger, options = fake_scheduler.jobs[0]
    assert trigger == "interval"
    assert options["seconds"] == 8
    assert options["next_run_time"].tzinfo is not None


def test_show_transition_monitor_checks_every_show_even_after_one_fails(monkeypatch):
    app = Flask(__name__)
    scheduler_module.flask_app = app
    shows = [SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)]
    monkeypatch.setattr(
        scheduler_module,
        "Show",
        SimpleNamespace(query=SimpleNamespace(all=lambda: shows)),
    )
    monkeypatch.setattr(scheduler_module, "table_exists", lambda name: True)
    checked = []
    metadata_updates = []

    def detect(show, now):
        checked.append(show.id)
        if show.id == 1:
            raise ValueError("invalid first show")
        return show.id == 2

    monkeypatch.setattr(scheduler_module, "schedule_active_show_catchup", detect)
    monkeypatch.setattr(scheduler_module, "run_radiodj_now_playing_job", lambda: metadata_updates.append(True))
    monkeypatch.setattr(scheduler_module, "logger", SimpleNamespace(error=lambda *args: None))

    scheduler_module.run_show_transition_job()

    assert checked == [1, 2, 3]
    assert metadata_updates == [True]


def test_refresh_passes_initialized_station_time_to_every_show(monkeypatch):
    reconciliation_time = datetime(2026, 9, 17, 14, 5)
    shows = [SimpleNamespace(id=29), SimpleNamespace(id=30)]
    observed = []

    class RefreshScheduler:
        running = True

        @staticmethod
        def get_jobs():
            return []

    monkeypatch.setattr(scheduler_module, "scheduler", RefreshScheduler())
    monkeypatch.setattr(scheduler_module, "table_exists", lambda _name: True)
    monkeypatch.setattr(scheduler_module, "_schedule_now", lambda: reconciliation_time)
    monkeypatch.setattr(
        scheduler_module,
        "Show",
        SimpleNamespace(query=SimpleNamespace(all=lambda: shows)),
    )
    monkeypatch.setattr(scheduler_module, "schedule_recording", lambda _show: None)
    monkeypatch.setattr(
        scheduler_module,
        "schedule_active_show_catchup",
        lambda show, reference_time: observed.append((show.id, reference_time)),
    )
    monkeypatch.setattr(scheduler_module, "schedule_stream_probe", lambda: None)
    monkeypatch.setattr(scheduler_module, "MarathonEvent", SimpleNamespace(
        end_time=SimpleNamespace(__ge__=lambda *_args: True),
        canceled_at=SimpleNamespace(is_=lambda _value: True),
        query=SimpleNamespace(filter=lambda *_args: SimpleNamespace(all=lambda: [])),
    ))
    monkeypatch.setattr(scheduler_module.api_cache, "invalidate", lambda _key: None)
    monkeypatch.setattr(scheduler_module, "logger", SimpleNamespace(
        info=lambda *_args: None,
        error=lambda *_args: None,
        exception=lambda *_args: None,
    ))

    scheduler_module.refresh_schedule()

    assert observed == [(29, reconciliation_time), (30, reconciliation_time)]


def test_scheduler_uses_station_timezone_instead_of_host_timezone(monkeypatch):
    app = Flask(__name__)
    app.config["SCHEDULE_TIMEZONE"] = "America/New_York"
    monkeypatch.setattr(scheduler_module, "init_logger", lambda: SimpleNamespace(
        info=lambda *args: None,
        warning=lambda *args: None,
    ))
    for name in (
        "refresh_schedule", "schedule_stream_probe", "schedule_nas_watch",
        "schedule_news_rotation", "schedule_icecast_analytics", "schedule_settings_backup",
        "schedule_radiodj_now_playing", "schedule_library_index_job",
        "schedule_transcode_cache_cleanup", "schedule_schedule_refresh",
        "schedule_show_transition_monitor", "run_show_transition_job",
    ):
        monkeypatch.setattr(scheduler_module, name, lambda: None)
    scheduler_module.scheduler = scheduler_module._new_scheduler()

    try:
        scheduler_module.init_scheduler(app)
        assert str(scheduler_module.scheduler.timezone) == "America/New_York"
    finally:
        if scheduler_module.scheduler.running:
            scheduler_module.scheduler.shutdown(wait=False)


@pytest.fixture
def cleanup_app(monkeypatch):
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite:///:memory:",
                      SCHEDULE_TIMEZONE="America/New_York")
    db.init_app(app)
    monkeypatch.setattr(scheduler_module, "flask_app", app)
    monkeypatch.setattr(scheduler_module, "_schedule_now", lambda: datetime(2026, 10, 28, 12, 12))
    monkeypatch.setattr(scheduler_module, "logger", SimpleNamespace(
        info=lambda *args: None, warning=lambda *args: None,
        error=lambda *args: None, exception=lambda *args: None,
    ))
    with app.app_context():
        db.create_all()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def _temporary_show(**changes):
    values = {name: value for name, value in vars(_show()).items() if not name.startswith("_")}
    values.update(is_temporary=True, end_date=date(2026, 10, 4),
                  start_time=time(17), end_time=time(18), days_of_week="sun")
    values.update(changes)
    return Show(**values)


def test_overdue_temporary_cleanup_executes_and_is_not_recreated(cleanup_app, monkeypatch, caplog):
    real_scheduler = scheduler_module._new_scheduler(timezone="America/New_York")
    real_scheduler.start(paused=True)
    monkeypatch.setattr(scheduler_module, "scheduler", real_scheduler)
    monkeypatch.setattr(scheduler_module, "schedule_stream_probe", lambda: None)
    monkeypatch.setattr(scheduler_module, "_show_recording_args", lambda *_args: pytest.fail(
        "Expired shows must not create recording folders or recorder jobs"
    ))
    try:
        with cleanup_app.app_context():
            db.session.add(_temporary_show())
            db.session.commit()
            scheduler_module.refresh_schedule()
        job = real_scheduler.get_job("temporary-show-delete:7")
        assert job is not None
        assert job.next_run_time.replace(tzinfo=None) == datetime(2026, 10, 4, 19)
        assert job.misfire_grace_time is None
        real_scheduler.remove_job(job.id)  # Date jobs are removed when submitted.

        # Run through APScheduler's real misfire check, outside a Flask context.
        events = run_job(job, "default", [job.next_run_time], "apscheduler.executors.default")
        assert [event.code for event in events] == [EVENT_JOB_EXECUTED]
        assert not any(event.code == EVENT_JOB_MISSED for event in events)
        assert "was missed by" not in caplog.text
        with cleanup_app.app_context():
            assert db.session.get(Show, 7) is None
            scheduler_module.refresh_schedule()
            scheduler_module.refresh_schedule()
        assert real_scheduler.get_jobs() == []
    finally:
        real_scheduler.shutdown(wait=False)


@pytest.mark.parametrize("changes", [
    {"is_temporary": False},
    {"end_date": date(2026, 12, 31)},
    {"end_date": date(2026, 10, 28), "end_time": time(12)},
    # Overnight cleanup is due on the following day at 02:00, not 01:00.
    {"end_date": date(2026, 10, 28), "start_time": time(23), "end_time": time(1)},
])
def test_stale_cleanup_preserves_shows_that_are_no_longer_due(cleanup_app, monkeypatch, changes):
    monkeypatch.setattr(scheduler_module, "refresh_schedule", lambda: pytest.fail("Nothing deleted"))
    with cleanup_app.app_context():
        db.session.add(_temporary_show(**changes))
        db.session.commit()
    scheduler_module.delete_show(7)
    with cleanup_app.app_context():
        assert db.session.get(Show, 7) is not None


def test_overnight_cleanup_keeps_one_hour_buffer_and_recorder_grace(cleanup_app, monkeypatch):
    fake_scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", fake_scheduler)
    monkeypatch.setattr(scheduler_module, "_show_recording_args", lambda *_args: [])
    with cleanup_app.app_context():
        scheduler_module.schedule_recording(_temporary_show(
            end_date=date(2026, 10, 28), start_time=time(23), end_time=time(1)
        ))
    cleanup, recorder = fake_scheduler.jobs
    assert cleanup[2]["run_date"] == datetime(2026, 10, 29, 2)
    assert cleanup[2]["misfire_grace_time"] is None
    assert recorder[2]["misfire_grace_time"] == 120


def test_cleanup_commit_failure_rolls_back_and_can_be_retried(cleanup_app, monkeypatch):
    refreshed = []
    monkeypatch.setattr(scheduler_module, "refresh_schedule", lambda: refreshed.append(True))
    with cleanup_app.app_context():
        db.session.add(_temporary_show())
        db.session.commit()
    with monkeypatch.context() as failure:
        def fail_commit():
            raise RuntimeError("database temporarily unavailable")
        failure.setattr(db.session, "commit", fail_commit)
        scheduler_module.delete_show(7)
    with cleanup_app.app_context():
        assert db.session.get(Show, 7) is not None
    assert refreshed == []
    scheduler_module.delete_show(7)
    scheduler_module.delete_show(7)  # Repeated/missing-row cleanup is harmless.
    with cleanup_app.app_context():
        assert db.session.get(Show, 7) is None
    assert refreshed == [True]
