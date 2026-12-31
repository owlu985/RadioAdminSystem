"""Read-only master-control collector. Only the existing scheduler polls RadioDJ."""
from datetime import datetime, timedelta, timezone
import math
import os
import re
import threading
import time
from zoneinfo import ZoneInfo

from flask import current_app

from app.services.wlmc_history_bridge import BridgeError, connect_bridge
from app.services.runtime_state import read_state, locked_state

# Each route is independent. Slow/failed endpoints cannot make other samples
# appear current, and viewer requests never issue a bridge request.
ROUTES = {
    "health": (30, 60),
    "capabilities": (60, 120),
    "provider": (60, 120),
    "status": (10, 35),
    "queue": (10, 35),
    "repair/status": (15, 90),
}
STATUS_FLAGS = ("autodj", "assisted", "paused", "input_open", "has_player")
REPAIR_FIELDS = ("baseline_count", "candidates", "readable", "approved_count", "changed_this_scan")
EASTERN = ZoneInfo("America/New_York")
UTC = timezone.utc


def flag(key, default=False):
    value = current_app.config.get(key, default)
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def enabled():
    return flag("RADIODJ_MASTER_CONTROL_ENABLED")


def setting_seconds(key, default, minimum, maximum):
    try:
        return max(minimum, min(maximum, int(current_app.config.get(key, default))))
    except (ValueError, TypeError, OverflowError):
        return default


def poll_seconds():
    return setting_seconds("RADIODJ_MASTER_CONTROL_POLL_SECONDS", 15, 10, 30)


def eastern(epoch):
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, EASTERN).strftime("%b %d, %Y %I:%M:%S %p %Z")
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def utc_epoch(value):
    """C# roundtrip timestamps have up to seven fractional digits."""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,7})?(?:Z|\+00:00)", value
    ):
        raise ValueError("Invalid UTC observation")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return stamp.timestamp()


def _epoch(value):
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return value
    return None


def fresh(epoch, now, max_age):
    return type(epoch) in (int, float) and math.isfinite(epoch) and -5 <= now - epoch <= max_age


def _safe_text(value, limit=512):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid text field")
    # Only projected, bounded fields leave the server. Never return credentials,
    # signed headers, arbitrary response objects, URLs or exception payloads.
    for secret in (os.environ.get("WLMC_API_KEY"), current_app.config.get("RADIODJ_API_PASSWORD"),
                   current_app.config.get("RADIODJ_API_KEY"), current_app.config.get("RADIODJ_SQL_PASSWORD")):
        if isinstance(secret, str) and secret:
            value = value.replace(secret, "[redacted]")
    value = value.encode("utf-8", "replace").decode("utf-8")
    return value[:limit]


def _bool(value):
    if type(value) is not bool:
        raise ValueError("Invalid boolean field")
    return value


def _int(value, *, low=0):
    if type(value) is not int or not low <= value <= 2**63 - 1:
        raise ValueError("Invalid count or identifier")
    return value


def parse_sample(route, body, received):
    """Return only the v0.1.1 contract fields and a validated source timestamp."""
    if not isinstance(body, dict):
        raise ValueError("Invalid monitoring response")
    if route == "health":
        return {"version": _safe_text(body["version"], 32),
                "listener": _bool(body["listener"])}, utc_epoch(body["utc"])
    if route == "capabilities":
        supported = body["routes"]
        if not isinstance(supported, list) or len(supported) > 50 or any(not isinstance(r, str) for r in supported):
            raise ValueError("Invalid capabilities")
        return {"version": _safe_text(body["version"], 32), "read_only": _bool(body["read_only"]),
                "port": _int(body["port"]), "history_limit": _int(body["history_limit"]),
                "routes": [name for name in (*ROUTES, "history") if name in supported]}, received
    if route == "provider":
        return {"available": _bool(body["available"]), "version": _safe_text(body.get("version"), 32),
                "database_tested": _bool(body["database_tested"])}, received
    if route == "status":
        data = {key: _bool(body[key]) for key in STATUS_FLAGS}
        data["queue_count"] = _int(body["queue_count"])
        return data, utc_epoch(body["observed_utc"])
    if route == "queue":
        count = _int(body["queue_count"])
        rows = body["queue"]
        if not isinstance(rows, list) or len(rows) > 50:
            raise ValueError("Invalid queue length")
        projected = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or _int(row["index"]) != index:
                raise ValueError("Invalid queue order")
            # Track IDs are not queue item IDs. Zero and type -1 are the
            # plugin's missing-track placeholders, and duplicate IDs are valid.
            projected.append({"index": index, "id": _int(row["id"]),
                              "artist": _safe_text(row["artist"]), "title": _safe_text(row["title"]),
                              "song_type": _int(row["song_type"], low=-1)})
        return {"queue_count": count, "rows": projected,
                "count_matches": len(rows) == min(count, 50), "truncated": count > 50}, utc_epoch(body["observed_utc"])
    if route == "repair/status":
        if not _bool(body["available"]):
            return {"available": False}, received
        report = body["report"]
        if not isinstance(report, dict):
            raise ValueError("Invalid repair report")
        data = {"available": True}
        for key in ("mode", "state", "incident"):
            value = report.get(key)
            if type(value) is int:
                value = str(value)
            data[key] = _safe_text(value, 128)
        for key in REPAIR_FIELDS:
            data[key] = _int(report[key]) if report.get(key) is not None else None
        return data, utc_epoch(report["observed_utc"])
    raise ValueError("Unknown monitoring source")


def _sample_view(entry, route, now):
    if not entry:
        return {"state": "unknown", "authenticated": None, "observed": None,
                "received": None, "last_attempt": None, "message": "Waiting for a scheduled sample", "data": None}
    observed = entry.get("observed")
    received = entry.get("received")
    state = entry["state"]
    if state == "valid":
        age = ROUTES[route][1]
        if not fresh(observed, now, age) or not fresh(received, now, age):
            state = "stale"
    return {"state": state, "authenticated": entry.get("authenticated"),
            "observed": eastern(observed), "received": eastern(received),
            "last_attempt": eastern(entry.get("attempt")),
            "message": ("Sample overdue or source clock differs" if state == "stale" else entry.get("message")),
            "data": entry.get("data") if state == "valid" else None}


def _valid_data(entries, route, now):
    return _sample_view(entries.get(route), route, now)["data"]


def _station_context(now):
    """Conservative schedule/recording guards; no inference of audible playback."""
    from app.models import Show, ShowRun, MarathonEvent
    from app.scheduler import ACTIVE_RECORDINGS
    from app.utils import (get_config_timezone, scheduled_window_for_date,
                           is_show_preempted_by_absence, recordings_paused)
    local = datetime.fromtimestamp(now, get_config_timezone()).replace(tzinfo=None)
    utc_now = datetime.fromtimestamp(now, UTC).replace(tzinfo=None)
    seconds = setting_seconds("RADIODJ_MASTER_CONTROL_TAKEOVER_SECONDS", 120, 30, 600)
    lead = timedelta(seconds=seconds)
    active = upcoming = False
    for show in Show.query.all():
        for day in (local.date() - timedelta(days=1), local.date(), local.date() + timedelta(days=1)):
            window = scheduled_window_for_date(show, day)
            if not window:
                continue
            start, end = window
            if end <= local or start > local + lead or is_show_preempted_by_absence(show, start, end):
                continue
            if start <= local < end:
                active = True
            elif local < start <= local + lead:
                upcoming = True
    open_run = ShowRun.query.filter(ShowRun.end_time.is_(None)).first() is not None
    # Existing marathon records are naive; the scheduler has historically
    # compared them with UTC while the form accepts local wall-clock values.
    # Suppress during either possible window rather than miss a takeover.
    from sqlalchemy import and_, or_
    marathon = MarathonEvent.query.filter(MarathonEvent.status.in_(["pending", "running"]),
        MarathonEvent.canceled_at.is_(None),
        or_(and_(MarathonEvent.start_time <= utc_now + lead, MarathonEvent.end_time > utc_now),
            and_(MarathonEvent.start_time <= local + lead, MarathonEvent.end_time > local))).first() is not None
    return {"known": True, "observed": now,
            "live_show": active or open_run or bool(ACTIVE_RECORDINGS),
            "scheduled_takeover": upcoming, "marathon": marathon,
            "maintenance": flag("RADIODJ_MASTER_CONTROL_MAINTENANCE"),
            "recordings_paused": recordings_paused()}


def _context_reason(context, now):
    if not context.get("known") or not fresh(context.get("observed"), now, 35):
        return "Schedule or maintenance state unknown"
    for field, label in (("maintenance", "Maintenance mode"), ("live_show", "Scheduled show or open recording"),
                         ("scheduled_takeover", "Scheduled takeover approaching"), ("marathon", "Marathon active or approaching"),
                         ("recordings_paused", "RAMS recordings paused")):
        if context.get(field) is not False:
            return label if context.get(field) is True else "Schedule or maintenance state unknown"
    return None


def _queue_condition(entries, context, now):
    status, queue = (_valid_data(entries, name, now) for name in ("status", "queue"))
    if status is None or queue is None:
        return "unknown", "Fresh signed status and queue observations required"
    reason = _context_reason(context, now)
    if reason:
        return ("unknown" if reason.endswith("unknown") else "suppressed"), reason
    if not status["autodj"]:
        return "suppressed", "AutoDJ is off"
    for field, reason in (("assisted", "Assisted mode"), ("paused", "RadioDJ paused"), ("input_open", "Input open")):
        if status[field]:
            return "suppressed", reason
    if status["queue_count"] != queue["queue_count"] or not queue["count_matches"]:
        return "unknown", "Status and queue counts differ; observations are not atomic"
    if queue["queue_count"] > 0:
        return "clear", "Queue contains upcoming items"
    return "empty", "AutoDJ on and both observations report an empty queue"


def _empty_warning(entries, context, prior, now):
    state, reason = _queue_condition(entries, context, now)
    if state != "empty":
        return {"state": state, "reason": reason}
    pair = (entries["status"]["observed"], entries["queue"]["observed"])
    # Require advancing source observations, not repeated HTTP responses/cache views.
    old_pair = prior.get("pair")
    last = prior.get("last_observed")
    sample_time = max(pair)
    if old_pair and (pair[0] <= old_pair[0] or pair[1] <= old_pair[1]):
        if last is not None and fresh(last, now, 35):
            return prior
        return {"state": "unknown", "reason": "Empty queue observations stopped advancing"}
    if last is None or sample_time - last > 35 or sample_time < last:
        started = sample_time
    else:
        started = prior.get("started", sample_time)
    delay = setting_seconds("RADIODJ_EMPTY_QUEUE_WARNING_SECONDS", 60, 15, 600)
    warning = sample_time - started >= delay
    return {"state": "warning" if warning else "pending", "reason": reason,
            "pair": pair, "last_observed": sample_time, "started": started,
            "seconds": max(0, int(sample_time - started)), "delay": delay}


def _local_now_playing(now):
    # Scheduler already samples the legacy REST endpoint. Use its all-type
    # current_item, never its sticky last-music cache or side-effecting helper.
    from app.routes.api import _RADIODJ_NOWPLAYING_CACHE
    cache = dict(_RADIODJ_NOWPLAYING_CACHE)
    observed = _epoch(cache.get("source_success_at"))
    item = cache.get("current_item")
    if not isinstance(item, dict) or not fresh(observed, now, 25) or cache.get("error_until") is not None:
        return {"state": "unknown", "observed": eastern(observed), "epoch": observed, "item": None}
    return {"state": "valid", "observed": eastern(observed), "epoch": observed, "item": {
        key: _safe_text(item.get(key)) for key in ("title", "artist", "album")
    } | {"is_music": item.get("is_music") is True}}


def _now_playing(now):
    # The collector publishes the existing scheduler's legacy REST metadata
    # for other WSGI workers. Never promote a stale sticky music item.
    local = _local_now_playing(now)
    shared = read_state("radiodj-master-control").get("now_playing", {}) if enabled() else {}
    if (isinstance(shared, dict) and fresh(shared.get("epoch"), now, 25)
            and (shared.get("epoch") or 0) > (local.get("epoch") or 0)):
        return shared
    return local


def _audio(now):
    # Same independently sampled decoded stream state used by studio monitor.
    # Reading this does not trigger probes, restarts or station-log transitions.
    state = read_state("stream")
    checked = _epoch(state.get("checked_at"))
    stale_after = max(90, setting_seconds("STREAM_PROBE_INTERVAL_MINUTES", 1, 1, 60) * 180)
    valid = fresh(checked, now, stale_after)
    stream = audio = "Unknown"
    if valid and state.get("playable") is True:
        stream = "Decoded stream available"
        if state.get("classification") == "dead_air":
            audio = "Dead air detected (Code 02)"
        elif state.get("classification") not in (None, "", "unknown"):
            audio = "Latest probe not classified as dead air"
    elif valid and state.get("playable") is False:
        stream = ("Decoded stream unavailable" if type(state.get("consecutive_failures")) is int
                  and state["consecutive_failures"] >= 2 else "Latest probe failed; awaiting confirmation")
    return {"stream": stream, "audio": audio, "observed": eastern(checked)}


def _history(now):
    from app.services.radiodj_history import history_status
    result = history_status()  # DB read only, never calls RadioDJ history.
    stamp = result.get("last_success")
    observed = utc_epoch(stamp) if stamp else None
    if not result.get("enabled"):
        state = "Disabled"
    elif result.get("needs_reset"):
        state = "Administrative review required"
    elif result.get("last_error"):
        state = "Import failed; see Master Station Log"
    elif observed is None or result.get("stale"):
        state = "Unknown / overdue"
    elif result.get("backlog"):
        state = "Catching up"
    else:
        state = "Last import/check successful"
    return {"state": state, "observed": eastern(observed), "transport": result["transport"],
            "last_id": result.get("last_id"), "backlog": bool(result.get("backlog")),
            "coverage_warning": bool(result.get("coverage_warning"))}


class MonitorCache:
    def __init__(self):
        self.poll_lock = threading.Lock()
        # Atomic replacement; readers never wait for the network.
        self.snapshot = ({}, {}, {}, None)

    def poll(self, *, clock=time.time, client_factory=None, context_reader=None):
        if not enabled() or not self.poll_lock.acquire(blocking=False):
            return
        try:
            client_factory = client_factory or connect_bridge
            context_reader = context_reader or _station_context
            before, _, prior, _ = self.snapshot
            entries = dict(before)
            api = None
            try:
                api = client_factory(timeout=2)
            except Exception:
                # No raw error strings, config values, headers, or addresses.
                pass
            for route, (interval, _) in ROUTES.items():
                now = clock()
                old = before.get(route, {})
                if now < old.get("next_at", 0):
                    continue
                received = None
                observed = None
                authenticated = None
                try:
                    if api is None:
                        raise BridgeError("Configure the bridge host and key")
                    payload = api.read(route)
                    received = clock()
                    authenticated = True
                    data, observed = parse_sample(route, payload, received)
                    entries[route] = {"state": "valid", "authenticated": True, "received": received,
                                      "observed": observed, "data": data, "attempt": now,
                                      "next_at": received + interval, "failures": 0, "message": None}
                except Exception as exc:
                    if isinstance(exc, BridgeError):
                        authenticated = exc.authenticated
                    failures = min(5, old.get("failures", 0) + 1)
                    # Differentiate schema failure after authenticated response from
                    # unreachable/invalid signature and never expose the original exception.
                    if authenticated is True:
                        message = "Authenticated response; sample unavailable or invalid"
                    elif authenticated is False:
                        message = "Response signature could not be verified"
                    else:
                        message = "Bridge read failed; check host, key, connectivity and service"
                    entries[route] = {"state": "failed", "authenticated": authenticated,
                                      "received": received, "observed": old.get("observed"),
                                      "attempt": now, "data": None, "failures": failures,
                                      "next_at": clock() + min(120, 10 * 2**(failures - 1)),
                                      "message": message}
            now = clock()
            try:
                context = context_reader(now)
            except Exception:
                context = {"known": False, "observed": now}
                # Failed DB read must not leave the scheduler session unusable.
                from app.models import db
                db.session.rollback()
            warning = _empty_warning(entries, context, prior, now)
            self.snapshot = (entries, context, warning, now)
            # Publish bounded, sanitized observations atomically through RAMS's
            # existing process-shared state store for every WSGI worker.
            with locked_state("radiodj-master-control") as shared:
                shared.clear()
                try:
                    playing = _local_now_playing(now)
                except (ValueError, TypeError):
                    playing = {"state": "unknown", "observed": None, "epoch": None, "item": None}
                shared.update(entries=entries, context=context, warning=warning, sampled=now, now_playing=playing)
        finally:
            self.poll_lock.release()

    def view(self, now):
        entries, context, warning, sampled = self.snapshot
        if enabled():
            shared = read_state("radiodj-master-control")
            if isinstance(shared.get("sampled"), (int, float)) and shared["sampled"] >= (sampled or 0):
                entries, context, warning, sampled = (shared.get("entries", {}), shared.get("context", {}),
                                                      shared.get("warning", {}), shared["sampled"])
        if not enabled():
            entries, context, warning, sampled = {}, {}, {}, None
        condition, reason = _queue_condition(entries, context, now)
        if condition != "empty":
            warning = {"state": condition, "reason": reason}
        elif not fresh(warning.get("last_observed"), now, 35):
            warning = {"state": "unknown", "reason": "Empty queue observations stopped advancing"}
        warning = {k: v for k, v in warning.items() if k in {"state", "reason", "seconds", "delay"}}
        if not enabled():
            warning = {"state": "unknown", "reason": "Monitoring is disabled"}
        return {"enabled": enabled(), "sampled": eastern(sampled), "poll_seconds": poll_seconds(),
                "sources": {name: _sample_view(entries.get(name), name, now) for name in ROUTES},
                "queue_warning": warning,
                "context": _context_reason(context, now) or "No scheduled lockout detected",
                # No verified production write adapter exists, even if an
                # operator sets the separate future-actions flag.
                "remote_actions_available": False}


def cache():
    return current_app.extensions.setdefault("radiodj_master_control", MonitorCache())


def poll():
    cache().poll()


def snapshot():
    now = time.time()
    view = cache().view(now)
    # These local reads are separate evidence; the endpoint never requests
    # legacy REST, history or bridge on behalf of the browser.
    for name, reader, fallback in (
        ("now_playing", _now_playing, {"state": "unknown", "observed": None, "item": None}),
        ("audio", _audio, {"stream": "Unknown", "audio": "Unknown", "observed": None}),
        ("history", _history, {"state": "Unknown / unavailable", "transport": "unknown", "observed": None,
                               "last_id": None, "backlog": False, "coverage_warning": False})):
        try:
            view[name] = reader(now)
        except Exception:
            view[name] = fallback
            if name == "history":
                from app.models import db
                db.session.rollback()
    view["display"] = presentation(view)
    return view

def presentation(view):
    """One set of labels for initial HTML, refreshes and accessible text."""
    display = {"monitor_mode": "Monitoring enabled" if view["enabled"] else "Monitoring disabled in server configuration",
               "collected": view["sampled"] or "Waiting for scheduled collector",
               "context": view["context"],
               "warning": view["queue_warning"].get("reason") or "Unknown",
               "warning_state": view["queue_warning"].get("state", "unknown").capitalize()}
    warning = view["queue_warning"]
    if warning.get("seconds") is not None:
        display["warning"] += f" ({warning['seconds']}s observed; {warning['delay']}s warning threshold)"
    def word(value):
        return "Unknown" if value is None else str(value)
    def on(value):
        return "On" if value is True else "Off" if value is False else "Unknown"
    def yes(value):
        return "Yes" if value is True else "No" if value is False else "Unknown"
    def source(name):
        item = view["sources"][name]
        auth = {True: "Authenticated", False: "Signature invalid", None: "Authentication unknown"}[item["authenticated"]]
        label = name.replace("/", "_")
        display[label + "_sample"] = f"{item['state'].capitalize()} · {auth}"
        display[label + "_time"] = item["observed"] or "No source observation"
        display[label + "_attempt"] = item["last_attempt"] or "Not attempted"
        display[label + "_message"] = item.get("message") or ""
        return item["data"] or {}
    health, capabilities, provider, status, queue, repair = (source(name) for name in ROUTES)
    display.update(listener=("Listener answered" if health.get("listener") is True else
                             "Listener reports unavailable" if health.get("listener") is False else "Unknown"),
                   version=word(health.get("version")),
                   capabilities=("Read-only API" if capabilities.get("read_only") is True else
                                 "Read-only contract not reported" if capabilities else "Unknown"),
                   capability_version=word(capabilities.get("version")),
                   routes=", ".join(capabilities.get("routes", [])) or "Not reported",
                   provider=("Provider available" if provider.get("available") is True else
                             "Provider unavailable" if provider.get("available") is False else "Unknown"),
                   provider_version=word(provider.get("version")),
                   db_tested=("Provider reports database tested" if provider.get("database_tested") is True else
                              "Provider has not tested the database" if provider.get("database_tested") is False else "Unknown"),
                   autodj=on(status.get("autodj")), assisted=on(status.get("assisted")),
                   paused=yes(status.get("paused")), input_open=yes(status.get("input_open")),
                   has_player=("Present" if status.get("has_player") is True else "Absent" if status.get("has_player") is False else "Unknown"),
                   status_count=word(status.get("queue_count")),
                   queue_count=word(queue.get("queue_count")))
    if queue:
        note = f"Showing {len(queue['rows'])} returned entries"
        if queue["truncated"]:
            note += "; plugin returns at most 50"
        if not queue["count_matches"]:
            note += "; count does not match returned list"
        if status and status.get("queue_count") != queue.get("queue_count"):
            note += "; latest status count differs"
        display["queue_note"] = note
    else:
        display["queue_note"] = "No fresh queue sample available"
    display["repair_availability"] = ("Fresh file report" if repair.get("available") is True else
                                      "No report available" if repair.get("available") is False else "Unavailable / unknown")
    for key in ("mode", "state", "incident", *REPAIR_FIELDS):
        display["repair_" + key] = word(repair.get(key))
    playing = view["now_playing"]
    item = playing.get("item") or {}
    display.update(item_title=item.get("title") or ("Title not reported" if item else "Unknown"),
                   item_artist=item.get("artist") or "", item_album=item.get("album") or "",
                   item_kind=("Music" if item.get("is_music") else "Non-music or unspecified" if item else "Unknown"),
                   item_time=playing.get("observed") or "No metadata sample",
                   audio=view["audio"]["audio"], stream=view["audio"]["stream"],
                   audio_time=view["audio"]["observed"] or "No decoded probe",
                   history_state=view["history"]["state"], history_transport=view["history"]["transport"],
                   history_id=word(view["history"]["last_id"]),
                   history_time=view["history"]["observed"] or "No successful import/check",
                   history_coverage="Coverage warning; review Master Station Log" if view["history"]["coverage_warning"] else "")
    return display
