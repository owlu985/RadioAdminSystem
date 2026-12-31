from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.executors.pool import ThreadPoolExecutor as APSchedulerThreadPoolExecutor
from datetime import datetime, time, timedelta
import time
from app.db_utils import table_exists
from flask import current_app
from .logger import init_logger
from .models import db, Show, MarathonEvent
from app.services.detection import probe_and_record
from app.services.recording_periods import recordings_period_root
from app.services.radiodj_client import import_news_or_calendar
from app.services.health import record_failure
from app.services.log_export import recording_csv_path, write_recording_metadata, read_recording_metadata
from app.services.settings_backup import backup_settings, backup_data_snapshot
from app.services.stream_monitor import record_icecast_stat
from app.services import api_cache
from app.services.library.library_index import start_library_index_job
from .utils import (
    get_config_timezone,
    recordings_paused,
    update_user_config,
    show_display_title,
    show_primary_host,
    scheduled_window_for_date,
    is_show_preempted_by_absence,
)
from datetime import date as date_cls
import ffmpeg
import mutagen
from mutagen.id3 import COMM, TALB, TIT2, TPE1, ID3, ID3NoHeaderError
import json
import math
import os
import subprocess

class ShutdownAwareThreadPoolExecutor(APSchedulerThreadPoolExecutor):
    """Ignore due jobs after Python has begun shutting down the worker pool."""

    def submit_job(self, job, run_times):
        # Python shuts concurrent.futures pools down before every other thread
        # has necessarily stopped.  During a mod_wsgi recycle, APScheduler can
        # therefore get one final wake-up after its executor is already closed.
        # There is no work that can safely be submitted at that point, and the
        # replacement WSGI process will reconcile recurring/active jobs.
        if getattr(self._pool, "_shutdown", False):
            return
        return super().submit_job(job, run_times)


def _new_scheduler(timezone=None):
    return BackgroundScheduler(
        timezone=timezone,
        executors={"default": ShutdownAwareThreadPoolExecutor()},
    )


scheduler = _new_scheduler()
ACTIVE_RECORDINGS = {}
CATCHED_UP_SHOW_WINDOWS = set()
logger = None
flask_app = None
SHOW_JOB_PREFIX = "show:"
TEMP_SHOW_JOB_PREFIX = "temporary-show-delete:"
MARATHON_JOB_PREFIX = "marathon:"
CATCHUP_JOB_PREFIX = "show-catchup:"


def _job_options() -> dict:
    return {"coalesce": True, "max_instances": 1, "misfire_grace_time": 120}


def _scheduler_executor_shutdown() -> bool:
    """Return True when APScheduler's default thread pool has been shut down."""
    try:
        executor = scheduler._executors.get("default")  # APScheduler internal API
        pool = getattr(executor, "_pool", None)
        return bool(pool and getattr(pool, "_shutdown", False))
    except Exception:
        return False


def _reset_scheduler(reason: str, timezone=None):
    """Recreate scheduler instance when its executor can no longer accept jobs."""
    global scheduler
    logger.warning("Resetting scheduler instance: %s", reason)
    scheduler = _new_scheduler(timezone=timezone)


def _schedule_now() -> datetime:
    """Return a naive wall-clock time in the configured schedule timezone."""
    return datetime.now(get_config_timezone()).replace(tzinfo=None)


def _ensure_scheduler_ready():
    """Make sure the scheduler and its executor are ready to accept jobs."""
    if _scheduler_executor_shutdown():
        _reset_scheduler("executor thread pool was shut down")


def init_scheduler(app):
    """Initialize and start the scheduler with the Flask app context."""

    global logger, flask_app
    flask_app = app
    logger = init_logger()
    logger.info("Scheduler logger initialized.")

    _ensure_scheduler_ready()

    if not scheduler.running:
        # The database stores show times as station-local wall-clock values.  A
        # scheduler left on the host timezone (commonly UTC under WSGI) fires
        # every show at the wrong hour.
        with app.app_context():
            schedule_timezone = get_config_timezone()
        _reset_scheduler("applying configured schedule timezone", schedule_timezone)
        scheduler.start()
        with app.app_context():
            logger.info("Scheduler initialized and started.")
            refresh_schedule()
            schedule_stream_probe()
            schedule_studio_monitor()
            schedule_nas_watch()
            schedule_news_rotation()
            schedule_icecast_analytics()
            schedule_settings_backup()
            schedule_radiodj_now_playing()
            schedule_show_transition_monitor()
            schedule_library_index_job()
            schedule_transcode_cache_cleanup()
            schedule_schedule_refresh()
            schedule_station_log()
            schedule_radiodj_master_control()
            # Do not wait for an interval tick to establish the current state.
            # This creates the active show's folder/recorder and pushes its
            # metadata before the WSGI application reports itself ready.
            run_show_transition_job()

def refresh_schedule():
    """Refresh the scheduler with the latest shows from the database."""
    try:
        if not scheduler.running:
            api_cache.invalidate("schedule")
            return
        # New triggers must use the latest station setting, including changes
        # made while the scheduler is running. Existing interval jobs survive.
        scheduler.timezone = get_config_timezone()
        if table_exists("show"):
            # Maintenance jobs must survive schedule edits.  Only replace jobs
            # derived from shows and marathon database rows.
            for job in scheduler.get_jobs():
                if job.id == "news_rotation_job":
                    schedule_news_rotation()
                if job.id.startswith((SHOW_JOB_PREFIX, TEMP_SHOW_JOB_PREFIX, MARATHON_JOB_PREFIX)):
                    scheduler.remove_job(job.id)
            reconciliation_time = _schedule_now()
            # Keep recovery de-duplication bounded to recent show windows.
            CATCHED_UP_SHOW_WINDOWS.intersection_update({
                key for key in CATCHED_UP_SHOW_WINDOWS
                if datetime.fromisoformat(key[1]) >= reconciliation_time - timedelta(days=1)
            })
            for show in Show.query.all():
                try:
                    schedule_recording(show)
                    schedule_active_show_catchup(show, reconciliation_time)
                except Exception as exc:  # noqa: BLE001
                    # A bad path or malformed row for one show must not prevent
                    # every later show from receiving its recorder trigger.
                    logger.exception("Unable to reconcile recorder for show %s: %s", show.id, exc)
            logger.info("Schedule refreshed with latest shows.")
            schedule_stream_probe()
            marathon_time = datetime.utcnow()
            for event in MarathonEvent.query.filter(
                MarathonEvent.end_time >= marathon_time, MarathonEvent.canceled_at.is_(None)
            ).all():
                _schedule_marathon_jobs(event)
            api_cache.invalidate("schedule")
    except Exception as e:
        logger.error(f"Error refreshing schedule: {e}")

def pause_shows_until(date):
    """Pause all recordings until a specified date."""

    try:
        if not scheduler.running:
            return
        scheduler.add_job(
            reconcile_pause, 'date',
            run_date=date,
            id="pause_resume_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info(f"Recordings resume job added.")
    except Exception as e:
        logger.error(f"Error adding resume jobs: {e}")

def _active_marathon():
    now = datetime.utcnow()
    return MarathonEvent.query.filter(
        MarathonEvent.status.in_(["pending", "running"]),
        MarathonEvent.start_time <= now,
        MarathonEvent.end_time > now,
        MarathonEvent.canceled_at.is_(None),
    ).first()


def _update_marathon_status(event_id: int, status: str, job_ids=None, canceled=False):
    event = MarathonEvent.query.get(event_id)
    if not event:
        return
    event.status = status
    if job_ids is not None:
        event.job_ids = job_ids
    if canceled:
        event.canceled_at = datetime.utcnow()
    db.session.commit()


def _format_host_list(hosts):
    cleaned = [host.strip() for host in hosts if host and host.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} & {cleaned[1]}"
    return f"{', '.join(cleaned[:-1])}, and {cleaned[-1]}"




def _active_recording_key(show_name, output_file):
    return f"{show_name or ''}|{output_file}"


def stop_active_show_recording(*, show_name=None, show_id=None, output_file=None, reason="cancelled"):
    key = _active_recording_key(show_name, output_file)
    state = ACTIVE_RECORDINGS.get(key) if show_id is None else None
    if not state:
        for candidate_key, candidate in list(ACTIVE_RECORDINGS.items()):
            if ((show_id is not None and candidate.get("show_id") == show_id)
                    or (show_id is None and show_name and candidate.get("show_name") == show_name)):
                state = candidate
                key = candidate_key
                break
    if not state:
        return False
    state["stop_requested"] = True
    state["stop_reason"] = reason
    proc = state.get("process")
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return True

def _apply_recording_tags(path, show_name, hosts, recorded_at, note=None):
    try:
        host_text = _format_host_list(hosts)
        title = f"{show_name} ({recorded_at.strftime('%m-%d-%Y')})"
        comment = (
            f"Official Logger File for {show_name}"
            f"{' with ' + host_text if host_text else ''} on WLMC Radio. "
            "The log for this show, if applicable, is available through the show/log management portal."
        )
        if note:
            comment = f"{comment} Note: {note}"

        if path.lower().endswith(".mp3"):
            try:
                audio = ID3(path)
            except ID3NoHeaderError:
                audio = ID3()
            audio.delall("TIT2")
            audio.delall("TPE1")
            audio.delall("TALB")
            audio.delall("COMM")
            audio.add(TIT2(encoding=3, text=title))
            if host_text:
                audio.add(TPE1(encoding=3, text=host_text))
            audio.add(TALB(encoding=3, text=show_name))
            audio.add(COMM(encoding=3, lang="eng", desc="", text=comment))
            audio.save(path)
            logger.info("Applied metadata tags to recording %s.", path)
            return

        audio = mutagen.File(path, easy=True)
        if not audio:
            logger.warning("Unable to tag recording %s (unsupported format).", path)
            return
        if audio.tags is None:
            audio.add_tags()
        audio["title"] = [title]
        audio["artist"] = [host_text] if host_text else []
        audio["album"] = [show_name]
        audio["comment"] = [comment]
        audio.save()
        logger.info("Applied metadata tags to recording %s.", path)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to tag recording %s: %s", path, exc)


def _next_recording_path(base_output_file, segment=0):
    """Return a new path without overwriting a recording from an earlier run."""
    part = segment
    while True:
        suffix = "" if part == 0 else f"_part{part + 1}"
        candidate = f"{base_output_file}{suffix}.mp3"
        if not os.path.exists(candidate) and not any(
            state.get("output_file") == candidate for state in ACTIVE_RECORDINGS.values()
        ):
            return candidate, part
        part += 1


def _ffmpeg_completed(returncode, elapsed, requested_duration):
    """Distinguish a complete timed capture from a clean, premature EOF."""
    return returncode == 0 and elapsed >= max(0, requested_duration - 2)


class RecordingPaused(Exception):
    pass


def _wait_for_recorder(process, output_file, stall_timeout, *, paused=None, clock=time.monotonic, sleep=time.sleep):
    """Wait for FFmpeg while ensuring that it continues writing audio bytes."""
    last_size = -1
    last_progress = clock()
    stalled = False

    while process.poll() is None:
        if paused and paused():
            process.terminate()
            raise RecordingPaused
        try:
            current_size = os.path.getsize(output_file)
        except OSError:
            current_size = 0
        if current_size > last_size:
            last_size = current_size
            last_progress = clock()
        elif clock() - last_progress >= stall_timeout:
            stalled = True
            process.terminate()
            break
        sleep(1)

    stdout, stderr = process.communicate()
    return stdout, stderr, stalled


def record_stream(stream_url, duration, output_file, config_file_path, marathon_event_id=None, chunk_end=None,
                  label=None, show_name=None, hosts=None, show_start_date=None, show_end_date=None, show_id=None,
                  show_occurrence_date=None):
    """Records the stream using FFmpeg."""

    from contextlib import nullcontext
    with flask_app.app_context() if flask_app else nullcontext():
        return _record_stream(stream_url, duration, output_file, config_file_path, marathon_event_id,
                              chunk_end, label, show_name, hosts, show_start_date, show_end_date,
                              show_id, show_occurrence_date)


def _record_stream(stream_url, duration, output_file, config_file_path, marathon_event_id,
                   chunk_end, label, show_name, hosts, show_start_date, show_end_date,
                   show_id, show_occurrence_date):
    if recordings_paused(config_file_path):
        logger.info("Recording paused. Skipping recording.")
        return

    if marathon_event_id is None:
        active_marathon = _active_marathon()
        if active_marathon:
            logger.info("Skipping show recording due to active marathon %s", active_marathon.name)
            return

    if show_start_date or show_end_date:
        occurrence_date = show_occurrence_date or _schedule_now().date()
        if show_start_date and occurrence_date < show_start_date:
            logger.info("Skipping recording before show start date %s.", show_start_date)
            return
        if show_end_date and occurrence_date > show_end_date:
            logger.info("Skipping recording after show end date %s.", show_end_date)
            return

    if show_id:
        show = Show.query.get(show_id)
        occurrence_date = show_occurrence_date or _schedule_now().date()
        window = scheduled_window_for_date(show, occurrence_date) if show else None
        if not show or show.is_suspended or not window:
            if ctx:
                ctx.pop()
            return
        if is_show_preempted_by_absence(show, window[0], window[1]):
            logger.info("Skipping recording for approved uncovered absence %s at %s.", show_name or show.id, window[0])
            if ctx:
                ctx.pop()
            return

    recorded_at = _schedule_now()
    airing_date = show_occurrence_date or recorded_at.date()
    base_output_file = f"{output_file}_{airing_date.strftime('%m-%d-%y')}_RAWDATA"
    start_time = recorded_at.strftime('%H-%M-%S')
    if marathon_event_id:
        _update_marathon_status(marathon_event_id, "running")
    remaining_duration = max(0, int(duration))
    recording_deadline = time.monotonic() + remaining_duration
    segment = 0
    while remaining_duration > 0:
        if recordings_paused(config_file_path):
            return
        output_file, segment = _next_recording_path(base_output_file, segment)
        started_at = datetime.utcnow()
        attempt_started = time.monotonic()
        sidecar_start = started_at
        sidecar_end = sidecar_start + timedelta(seconds=remaining_duration)
        try:
            metadata = read_recording_metadata(output_file)
            metadata.update({
                "schema_version": 1,
                "show_name": show_name or label or "Unscheduled Show",
                "dj": ", ".join(hosts or []),
                "show_date": airing_date.isoformat(),
                "airing_date": airing_date.isoformat(),
                "show_id": show_id,
                "show_start": sidecar_start.isoformat(),
                "show_end": sidecar_end.isoformat(),
                "log_file": os.path.basename(recording_csv_path(output_file)),
                "updated_at": datetime.utcnow().isoformat(),
            })
            metadata.setdefault("flagged_missed", False)
            write_recording_metadata(output_file, metadata)
        except OSError as exc:
            logger.warning("Unable to write recording metadata sidecar for %s: %s", output_file, exc)
        key = None
        process = None
        try:
            process = subprocess.Popen([
                'ffmpeg', '-loglevel', 'error', '-y', '-i', stream_url,
                '-t', str(remaining_duration), '-acodec', 'copy', output_file,
            ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            key = _active_recording_key(show_name, output_file)
            ACTIVE_RECORDINGS[key] = {
                'process': process,
                'show_id': show_id,
                'show_name': show_name,
                'output_file': output_file,
                'hosts': hosts or [],
                'recorded_at': recorded_at,
                'stop_requested': False,
                'stop_reason': None,
            }
            stall_timeout = max(
                5,
                int(flask_app.config.get("RECORDING_STALL_TIMEOUT_SECONDS", 45))
                if flask_app else 45,
            )
            _, stderr, stalled = _wait_for_recorder(
                process, output_file, stall_timeout, paused=lambda: recordings_paused(config_file_path)
            )
            state = ACTIVE_RECORDINGS.get(key, {})
            elapsed = max(0.0, time.monotonic() - attempt_started)
            if state.get('stop_requested'):
                logger.info("Recording stopped for %s: %s", output_file, state.get('stop_reason'))
                return
            if stalled:
                raise RuntimeError(
                    f"ffmpeg wrote no new audio for {stall_timeout} seconds"
                )
            # Live HTTP inputs can close cleanly, causing ffmpeg to return
            # zero after writing only a second or two.  A zero status is a
            # success only when it actually ran for the requested time.
            completed_duration = _ffmpeg_completed(process.returncode, elapsed, remaining_duration)
            if not completed_duration:
                err_msg = stderr.decode(errors='ignore') if stderr else f'ffmpeg exited {process.returncode}'
                if process.returncode == 0 and not completed_duration:
                    err_msg = (
                        f"stream ended after {elapsed:.1f}s with "
                        f"{remaining_duration}s requested"
                    )
                raise RuntimeError(err_msg.strip() or f'ffmpeg exited {process.returncode}')
            logger.info(f"Recording completed for {output_file}.")
            logger.info(f"Start time:{start_time}.")
            if show_name and os.path.exists(output_file):
                _apply_recording_tags(output_file, show_name, hosts or [], recorded_at)
            return
        except RecordingPaused:
            logger.info("Recording stopped by station pause: %s", output_file)
            return
        except ffmpeg.Error as e:
            err_msg = e.stderr.decode() if getattr(e, "stderr", None) else str(e)
            record_failure("recorder", reason=err_msg, restarted=False)
            logger.error(f"FFmpeg error (segment {segment}): {err_msg}")
        except Exception as exc:  # noqa: BLE001
            record_failure("recorder", reason=str(exc), restarted=False)
            logger.error(f"Recording error (segment {segment}): {exc}")
        finally:
            if key is not None:
                ACTIVE_RECORDINGS.pop(key, None)
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                    process.wait(timeout=10)
                except Exception:
                    try:
                        process.kill()
                        process.wait(timeout=5)
                    except Exception:
                        logger.warning("Unable to reap recorder process for %s", output_file)

        remaining_duration = max(0, math.ceil(recording_deadline - time.monotonic()))

        if show_name and os.path.exists(output_file):
            _apply_recording_tags(output_file, show_name, hosts or [], recorded_at, note="Barix Error - partial recording")

        if not (flask_app and flask_app.config.get("SELF_HEAL_ENABLED", True)):
            logger.warning("Recorder self-heal is disabled; not restarting the stream source.")
            break

        # The scheduled decoded stream probe owns Barix recovery. A local
        # recorder/storage fault must not independently reboot the encoder.
        segment += 1
        time.sleep(3)
        remaining_duration = max(0, math.ceil(recording_deadline - time.monotonic()))
    if marathon_event_id:
        event = _active_marathon()
        if event and chunk_end and chunk_end >= event.end_time:
            _update_marathon_status(marathon_event_id, "completed")


def _show_schedule_end(show):
    end = datetime.combine(show.end_date, show.end_time)
    if show.end_time <= show.start_time:
        end += timedelta(days=1)
    return end


def delete_show(show_id):
    """Remove an expired temporary show, including cleanup missed during downtime."""
    if flask_app is None:
        return

    with flask_app.app_context():
        try:
            show = Show.query.get(show_id)
            # A queued cleanup may outlive an edit that extends the show or
            # makes it permanent. Always check the current database row.
            if not show or not show.is_temporary:
                return
            if _show_schedule_end(show) + timedelta(hours=1) > _schedule_now():
                return
            db.session.delete(show)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logger.error(f"Error deleting show {show_id}: {e}")
            return
        logger.info(f"Temporary show with ID {show_id} deleted.")
        refresh_schedule()

def schedule_recording(show):
    """Schedules the recurring recording and deletion of a show."""

    if show.start_date and show.end_date and show.start_date > show.end_date:
        logger.warning("Skipping show %s due to start date after end date.", show.id)
        return

    start_time = datetime.combine(show.start_date, show.start_time)
    end_time = datetime.combine(show.start_date, show.end_time)

    if show.end_time <= show.start_time:
        end_time += timedelta(days=1)

    duration = (end_time - start_time).total_seconds()
    schedule_end = _show_schedule_end(show)

    try:
        if show.is_temporary:
            # Cleanup remains necessary however late it is. With the normal
            # two-minute recording grace, each refresh would recreate this
            # overdue job only for APScheduler to skip it and warn again.
            cleanup_options = {**_job_options(), "misfire_grace_time": None}
            scheduler.add_job(
                delete_show, 'date',
                run_date=schedule_end + timedelta(hours=1),
                args=[show.id],
                id=f"{TEMP_SHOW_JOB_PREFIX}{show.id}",
                replace_existing=True,
                **cleanup_options,
            )
            logger.info(f"Deletion scheduled for temporary show {show.id} after last airing.")

        # Expired rows need cleanup, not recorder jobs or new output folders.
        if show.is_suspended or schedule_end <= _schedule_now():
            return
        recording_args = _show_recording_args(show, duration)
        scheduler.add_job(
            record_stream, 'cron',
            day_of_week=show.days_of_week, hour=show.start_time.hour, minute=show.start_time.minute,
            args=recording_args,
            start_date=start_time,
            end_date=schedule_end,
            id=f"{SHOW_JOB_PREFIX}{show.id}",
            replace_existing=True,
            **_job_options(),
        )
        logger.info(f"Recording scheduled for show {show.id}.")

    except Exception as e:
        logger.error(f"Error scheduling recording for show {show.id}: {e}")


def _show_recording_args(show, duration, occurrence_date=None):
    stream_url = current_app.config['STREAM_URL']
    display_name = show_display_title(show)
    safe_name = display_name.replace(" ", "_")
    if show.djs:
        hosts = [f"{dj.first_name} {dj.last_name}".strip() for dj in show.djs]
    elif show.host_first_name or show.host_last_name:
        hosts = [f"{show.host_first_name} {show.host_last_name}".strip()]
    else:
        hosts = []

    primary_host = show_primary_host(show)
    primary_host_label = (
        f"{primary_host[0]} {primary_host[1]}".strip()
        if primary_host
        else f"{show.host_first_name or ''} {show.host_last_name or ''}".strip() or display_name
    )
    show_folder = os.path.join(recordings_period_root(create=True), primary_host_label)
    os.makedirs(show_folder, exist_ok=True)
    return [
        stream_url,
        duration,
        os.path.join(show_folder, safe_name),
        os.path.join(current_app.instance_path, 'user_config.json'),
        None,
        None,
        None,
        display_name,
        hosts,
        show.start_date,
        show.end_date,
        show.id,
        occurrence_date,
    ]


def schedule_active_show_catchup(show, reference_time=None):
    """Start the unrecorded remainder of a show after service startup/recovery."""
    reference_time = reference_time or _schedule_now()
    if show.is_suspended:
        return False
    windows = []
    for show_date in (reference_time.date(), reference_time.date() - timedelta(days=1)):
        window = scheduled_window_for_date(show, show_date)
        if window and window[0] <= reference_time < window[1]:
            windows.append(window)
    if not windows:
        return False

    start_dt, end_dt = windows[0]
    window_key = (show.id, start_dt.isoformat())
    if recordings_paused():
        CATCHED_UP_SHOW_WINDOWS.discard(window_key)
        return False
    if window_key in CATCHED_UP_SHOW_WINDOWS:
        return False
    if any(
        state.get("show_id") == show.id
        and state.get("process") is not None
        and state["process"].poll() is None
        for state in ACTIVE_RECORDINGS.values()
    ):
        return False
    if is_show_preempted_by_absence(show, start_dt, end_dt):
        return False

    scheduler.add_job(
        record_stream,
        "date",
        run_date=reference_time,
        args=_show_recording_args(
            show,
            max(1, int((end_dt - reference_time).total_seconds())),
            start_dt.date(),
        ),
        id=f"{CATCHUP_JOB_PREFIX}{show.id}:{start_dt.isoformat()}",
        replace_existing=True,
        **_job_options(),
    )
    CATCHED_UP_SHOW_WINDOWS.add(window_key)
    logger.warning(
        "Show %s is already in progress; recording the remaining %s seconds after scheduler recovery.",
        show.id,
        int((end_dt - reference_time).total_seconds()),
    )
    return True


def _schedule_marathon_jobs(event: MarathonEvent):
    stream_url = flask_app.config["STREAM_URL"]
    base_folder = os.path.join(recordings_period_root(create=True), "Marathons", event.safe_name)
    os.makedirs(base_folder, exist_ok=True)
    user_config_path = os.path.join(flask_app.instance_path, "user_config.json")

    # Clear existing jobs for this event before rescheduling
    for job_id in (event.job_ids or "").split(','):
        if job_id:
            try:
                scheduler.remove_job(job_id)
            except Exception:
                pass

    job_ids: list[str] = []
    current = event.start_time
    while current < event.end_time:
        chunk_end = min(current + timedelta(hours=event.chunk_hours), event.end_time)
        label = f"{event.safe_name}_{current.strftime('%a_%I%p').lstrip('0')}_{chunk_end.strftime('%I%p').lstrip('0')}"
        output_file = os.path.join(base_folder, label)
        job_id = f"{MARATHON_JOB_PREFIX}{event.id}:{int(current.timestamp())}"
        try:
            scheduler.add_job(
                record_stream,
                "date",
                id=job_id,
                run_date=current,
                args=[
                    stream_url,
                    (chunk_end - current).total_seconds(),
                    output_file,
                    user_config_path,
                    event.id,
                    chunk_end,
                    None,
                    None,
                    None,
                    None,
                    None,
                ],
                replace_existing=True,
                **_job_options(),
            )
            job_ids.append(job_id)
            logger.info("Scheduled marathon chunk %s from %s to %s", job_id, current, chunk_end)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to schedule marathon chunk %s: %s", job_id, exc)
        current = chunk_end

    event.job_ids = ",".join(job_ids)
    db.session.commit()


def schedule_marathon_event(name: str, start_dt: datetime, end_dt: datetime, chunk_hours: int = 2):
    """
    Schedule a temporary marathon recording window in fixed-size chunks.
    Files are written under OUTPUT_FOLDER/Marathons/<name>/Name_day_start_end_RAWDATA.mp3
    """
    if end_dt <= start_dt:
        return
    safe_name = name.replace(" ", "_")

    event = MarathonEvent(
        name=name,
        safe_name=safe_name,
        start_time=start_dt,
        end_time=end_dt,
        chunk_hours=chunk_hours,
        status="pending",
    )
    db.session.add(event)
    db.session.commit()

    if scheduler.running and flask_app is not None:
        _schedule_marathon_jobs(event)
    api_cache.invalidate("schedule")


def cancel_marathon_event(event_id: int):
    event = MarathonEvent.query.get(event_id)
    if not event:
        return False
    job_ids = (event.job_ids or "").split(',') if event.job_ids else []
    now = datetime.utcnow()
    for job_id in job_ids:
        job = scheduler.get_job(job_id.strip()) if scheduler.running else None
        if job and job.next_run_time and job.next_run_time > now:
            scheduler.remove_job(job_id)
    _update_marathon_status(event_id, "cancelled", canceled=True)
    api_cache.invalidate("schedule")
    return True


def schedule_stream_probe():
    """Schedule periodic stream probing for silence/automation detection."""
    if flask_app is None:
        return

    interval_minutes = flask_app.config.get("STREAM_PROBE_INTERVAL_MINUTES", 5)

    try:
        existing = scheduler.get_job("stream_probe_job")
        if existing and getattr(existing.trigger, "interval", None) == timedelta(minutes=interval_minutes):
            # The one-minute schedule reconciliation must not postpone the next probe.
            return
        scheduler.add_job(
            run_stream_probe_job,
            "interval",
            minutes=interval_minutes,
            id="stream_probe_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("Stream probe job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling stream probe job: {e}")


def schedule_icecast_analytics():
    if flask_app is None:
        return
    interval_minutes = max(1, int(flask_app.config.get("ICECAST_ANALYTICS_INTERVAL_MINUTES", 15)))
    try:
        scheduler.add_job(
            run_icecast_analytics_job,
            "interval",
            minutes=interval_minutes,
            id="icecast_analytics_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("Icecast analytics job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling icecast analytics job: {e}")


def schedule_nas_watch():
    """Monitor NAS news/calendar files and import to RadioDJ folder."""
    if flask_app is None:
        return
    interval = 5  # minutes
    try:
        scheduler.add_job(
            run_nas_watch_job,
            "interval",
            minutes=interval,
            id="nas_watch_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("NAS watch job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling NAS watch job: {e}")


def schedule_settings_backup():
    if flask_app is None:
        return
    hours = flask_app.config.get("SETTINGS_BACKUP_INTERVAL_HOURS", 12)
    try:
        scheduler.add_job(
            run_settings_backup_job,
            "interval",
            hours=hours,
            id="settings_backup_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("Settings backup job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling settings backup: {e}")


def schedule_radiodj_now_playing():
    """Poll RadioDJ now-playing and update cache/Icecast metadata."""
    if flask_app is None:
        return
    try:
        scheduler.add_job(
            run_radiodj_now_playing_job,
            "interval",
            seconds=8,
            next_run_time=datetime.now(get_config_timezone()),
            id="radiodj_now_playing_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("RadioDJ now-playing job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling RadioDJ now-playing job: {e}")


def schedule_show_transition_monitor():
    """Detect every show transition independently of its cron trigger."""
    if flask_app is None:
        return
    seconds = max(5, int(flask_app.config.get("SHOW_TRANSITION_POLL_SECONDS", 15)))
    try:
        scheduler.add_job(
            run_show_transition_job,
            "interval",
            seconds=seconds,
            next_run_time=datetime.now(get_config_timezone()),
            id="show_transition_monitor_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("Show transition monitor scheduled every %s seconds.", seconds)
    except Exception as exc:  # noqa: BLE001
        logger.error("Error scheduling show transition monitor: %s", exc)


def run_show_transition_job():
    """Start missing recordings whenever RAMS detects an active show."""
    if flask_app is None:
        return
    with flask_app.app_context():
        if not table_exists("show"):
            return
        now = _schedule_now()
        started_recording = False
        for show in Show.query.all():
            try:
                started_recording = schedule_active_show_catchup(show, now) or started_recording
            except Exception as exc:  # noqa: BLE001
                # One invalid show must never prevent the rest from recording.
                logger.error("Show transition detection failed for show %s: %s", show.id, exc)
        if started_recording:
            # Keep the listener-facing title synchronized with the same show
            # transition that started the recorder, rather than relying only
            # on the independent eight-second RadioDJ poll.
            run_radiodj_now_playing_job()


def schedule_library_index_job(run_now: bool = False):
    if flask_app is None:
        return
    hours = flask_app.config.get("LIBRARY_INDEX_INTERVAL_HOURS", 12)
    try:
        scheduler.add_job(
            run_library_index_job,
            "interval",
            hours=hours,
            id="library_index_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("Library index job scheduled.")
        if run_now:
            run_library_index_job()
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling library index job: {e}")


def schedule_news_rotation():
    """Daily job to activate the news file for the current date if available."""
    if flask_app is None:
        return
    try:
        scheduler.add_job(
            run_news_rotation_job,
            "cron",
            hour=0,
            minute=5,
            id="news_rotation_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("News rotation job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling news rotation job: {e}")


def schedule_transcode_cache_cleanup():
    if flask_app is None:
        return
    try:
        scheduler.add_job(
            run_transcode_cache_cleanup_job,
            "interval",
            hours=24,
            id="transcode_cache_cleanup_job",
            replace_existing=True,
            **_job_options(),
        )
        logger.info("Transcode cache cleanup job scheduled.")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error scheduling transcode cache cleanup: {e}")


def schedule_schedule_refresh():
    """Reconcile database schedule changes made by stateless web workers."""
    seconds = int(flask_app.config.get("SCHEDULE_REFRESH_INTERVAL_SECONDS", 60))
    scheduler.add_job(
        run_schedule_refresh_job,
        "interval",
        seconds=max(15, seconds),
        id="schedule_refresh_job",
        replace_existing=True,
        **_job_options(),
    )
    _schedule_pause_resume_from_config()


def reconcile_pause():
    with flask_app.app_context():
        _schedule_pause_resume_from_config()


def _schedule_pause_resume_from_config():
    path = os.path.join(flask_app.instance_path, "user_config.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        # PAUSE_END_DATE was briefly written by the settings route; accept it
        # for existing installations while keeping PAUSE_SHOW_END_DATE canonical.
        raw_end = config.get("PAUSE_SHOW_END_DATE") or config.get("PAUSE_END_DATE")
        if not config.get("PAUSE_SHOWS_RECORDING") or not raw_end:
            return
        run_date = datetime.fromisoformat(raw_end) if isinstance(raw_end, str) else raw_end
        if run_date <= _schedule_now():
            update_user_config({
                "PAUSE_SHOWS_RECORDING": False,
                "PAUSE_SHOW_END_DATE": None,
                "PAUSE_END_DATE": None,
            })
            return
        pause_shows_until(run_date)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("Unable to reconcile pause resume job: %s", exc)


def run_schedule_refresh_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        refresh_schedule()
        _schedule_pause_resume_from_config()


def run_news_rotation_job():
    if flask_app is None:
        return
    from app.routes.news import activate_news_for_date  # lazy import to avoid cycles
    with flask_app.app_context():
        activate_news_for_date(date_cls.today())


def run_nas_watch_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        for kind in ("news", "community_calendar"):
            try:
                import_news_or_calendar(kind)
            except Exception as exc:  # noqa: BLE001
                logger.warning("NAS watch import failed for %s: %s", kind, exc)


def run_stream_probe_job():
    if flask_app is None:
        return

    with flask_app.app_context():
        try:
            probe_and_record()
        except Exception as exc:  # noqa: BLE001
            logger.error("Probe job crashed: %s", exc)
            record_failure("stream_probe", reason=str(exc), restarted=False)
            if flask_app.config.get("SELF_HEAL_ENABLED", True):
                logger.warning("Retrying probe after crash...")
                time.sleep(1)
                try:
                    probe_and_record()
                    record_failure("stream_probe", reason="job_retry_success", restarted=True)
                except Exception as exc2:  # noqa: BLE001
                    logger.error("Probe retry failed: %s", exc2)


def run_icecast_analytics_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        try:
            record_icecast_stat()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Icecast analytics sample failed: %s", exc)


def run_settings_backup_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        try:
            backup_settings()
            backup_data_snapshot()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Settings backup failed: %s", exc)


def run_radiodj_now_playing_job(*, clear_show_metadata=False):
    if flask_app is None:
        return
    from app.routes.api import _get_cached_radiodj_nowplaying, _push_icecast_metadata
    from app.utils import get_current_show, show_display_title, show_host_names
    with flask_app.app_context():
        try:
            show = get_current_show()
            if show:
                show_name = show_display_title(show)
                host_label = show_host_names(show)
                from app.routes.api import _RADIODJ_NOWPLAYING_CACHE
                _RADIODJ_NOWPLAYING_CACHE.pop('last_pushed_track_id', None)
                _push_icecast_metadata({
                    "artist": host_label,
                    "title": show_name,
                    "song": f"{show_name} with {host_label}",
                })
            track = _get_cached_radiodj_nowplaying(push_icecast=not show, write_log=True)
            if not show and not track and (clear_show_metadata or recordings_paused()):
                from app.routes.api import _apply_nowplaying_side_effects
                _apply_nowplaying_side_effects({"title": "Automation"}, push_icecast=True, write_log=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("RadioDJ now-playing update failed: %s", exc)


def run_library_index_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        start_library_index_job()


def run_transcode_cache_cleanup_job():
    if flask_app is None:
        return
    retention_hours = flask_app.config.get("TRANSCODE_CACHE_RETENTION_HOURS", 48)
    cutoff = datetime.utcnow() - timedelta(hours=retention_hours)
    cache_dir = os.path.join(flask_app.instance_path, "transcodes")
    if not os.path.exists(cache_dir):
        return
    removed = 0
    retained = []
    for entry in os.scandir(cache_dir):
        if not entry.is_file():
            continue
        try:
            mtime = datetime.utcfromtimestamp(entry.stat().st_mtime)
        except OSError:
            continue
        if mtime <= cutoff:
            try:
                os.remove(entry.path)
                removed += 1
            except OSError:
                continue
        else:
            try:
                retained.append((entry.stat().st_mtime, entry.stat().st_size, entry.path))
            except OSError:
                continue
    max_bytes = int(flask_app.config.get("TRANSCODE_CACHE_MAX_BYTES", 0) or 0)
    total_bytes = sum(item[1] for item in retained)
    if max_bytes > 0 and total_bytes > max_bytes:
        for _, size, path in sorted(retained):
            if total_bytes <= max_bytes:
                break
            try:
                os.remove(path)
                total_bytes -= size
                removed += 1
            except OSError:
                continue
    if removed:
        logger.info("Removed %s expired transcode cache file(s).", removed)


def schedule_studio_monitor():
    if flask_app is None:
        return
    scheduler.add_job(run_studio_monitor_job, "interval",
                      seconds=max(30, int(flask_app.config.get("STUDIO_MONITOR_INTERVAL_SECONDS", 30))),
                      id="studio_monitor_job", replace_existing=True,
                      next_run_time=datetime.now(get_config_timezone()), **_job_options())


def run_studio_monitor_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        from app.services.studio_monitor import run_studio_checks, studio_in_standby
        from app.services.weather_alerts import refresh_weather_alerts
        run_studio_checks()
        if not studio_in_standby():
            refresh_weather_alerts()
        from app.services.studio_monitor import monitor_snapshot
        monitor_snapshot()


def schedule_station_log():
    if flask_app is None:
        return
    scheduler.add_job(run_station_log_job, "interval",
                      seconds=max(30, int(flask_app.config.get("RADIODJ_SQL_POLL_SECONDS", 60))),
                      id="station_log_job", replace_existing=True,
                      next_run_time=datetime.now(get_config_timezone()), **_job_options())


def run_station_log_job():
    if flask_app is None:
        return
    with flask_app.app_context():
        from app.services.station_log import drain_events, archive_due_days, station_zone, emit_event, register_scheduled_airings
        from app.services.station_log_isrc import enrich_recent_submissions
        from app.services.radiodj_history import import_history, HistoryImportError, enabled, source_name
        from app.models import StationLogImport
        from app.services.runtime_state import locked_state
        try:
            drain_events()
            today = datetime.now(station_zone()).date()
            register_scheduled_airings(today)
            register_scheduled_airings(today - timedelta(days=1))
            if enabled():
                try:
                    result = import_history()
                    state = db.session.get(StationLogImport, source_name())
                    yesterday = datetime.now(station_zone()).date() - timedelta(days=1)
                    if not result.get("backlog") and state.last_reconciled_day != yesterday:
                        import_history(day=yesterday)
                except HistoryImportError:
                    pass  # importer records a sanitized failure and retains its checkpoint
            enrich_recent_submissions()
            drain_events()
            with locked_state("station-log-maintenance") as state:
                now = time.time()
                if now - state.get("archived_at", 0) >= 3600:
                    archive_due_days()
                    state["archived_at"] = now
                    state.pop("archive_error", None)
        except Exception:
            db.session.rollback()
            # Retry later; keep local evidence and all DB records.
            emit_event("station_log_maintenance_failed", "Station log maintenance failed; check database/NAS availability",
                       severity="error")
            logger.exception("Station log maintenance failed")


def schedule_radiodj_master_control():
    """Opt-in read-only sampling in the same scheduler; never a second owner."""
    if flask_app is None:
        return
    from app.services.radiodj_master_control import enabled, poll_seconds
    with flask_app.app_context():
        if enabled():
            scheduler.add_job(run_radiodj_master_control_job, "interval",
                              seconds=poll_seconds(), id="radiodj_master_control_job",
                              replace_existing=True, next_run_time=datetime.now(get_config_timezone()),
                              **_job_options())


def run_radiodj_master_control_job():
    if flask_app is None:
        return
    from app.services.radiodj_master_control import poll
    with flask_app.app_context():
        try:
            poll()
        except Exception:
            db.session.rollback()
            # The new job must not expose transport or configuration exceptions.
            logger.warning("RadioDJ master control sample unavailable; check monitoring configuration")
