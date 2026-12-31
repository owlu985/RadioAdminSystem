"""Read-only RadioDJ history capture using SQL or the signed WLMC bridge."""
from datetime import date, datetime, timedelta, timezone
import csv
import hashlib
import os
from pathlib import Path
import json
import math
from zoneinfo import ZoneInfo

import pymysql
from flask import current_app

from app.models import db, StationLogEvent, StationLogImport, StationLogArchive
from app.services.runtime_state import locked_state
from app.services.station_log import day_bounds, emit_event, station_zone, utc_naive
from app.services.wlmc_history_bridge import (BridgeError, CheckpointError, canonical_row,
    connect_bridge, local_timestamp, validate_page)

FIELDS = ("ID", "trackID", "date_played", "song_type", "id_subcat", "id_genre", "duration",
          "artist", "original_artist", "title", "album", "composer", "label", "year",
          "track_no", "disc_no", "publisher", "copyright", "isrc")
SELECT_HISTORY = "SELECT " + ", ".join(f"`{field}`" for field in FIELDS) + " FROM `history`"


class HistoryImportError(RuntimeError):
    pass


def transport():
    explicit = current_app.config.get("RADIODJ_HISTORY_TRANSPORT")
    if explicit is not None and str(explicit).strip():
        mode = str(explicit).strip().lower()
        return mode if mode in {"disabled", "sql", "bridge"} else "invalid"
    return "sql" if legacy_sql_enabled() else "disabled"


def legacy_sql_enabled():
    value = current_app.config.get("RADIODJ_SQL_ENABLED", False)
    return str(value).lower() in {"1", "true", "yes", "on"}


def enabled():
    return transport() in {"sql", "bridge"}


def source_name():
    return str(current_app.config.get("RADIODJ_SQL_SOURCE") or "radiodj-main")


def connect_history():
    cfg = current_app.config
    if transport() != "sql":
        raise HistoryImportError("RadioDJ SQL capture is disabled")
    if not cfg.get("RADIODJ_SQL_HOST") or not cfg.get("RADIODJ_SQL_USER"):
        raise HistoryImportError("Set the RadioDJ SQL host and read-only username")
    options = dict(host=cfg["RADIODJ_SQL_HOST"], port=int(cfg.get("RADIODJ_SQL_PORT", 3306)),
        user=cfg["RADIODJ_SQL_USER"], password=cfg.get("RADIODJ_SQL_PASSWORD") or "",
        database=cfg.get("RADIODJ_SQL_DATABASE") or "radiodj", charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor, connect_timeout=5, read_timeout=10,
        write_timeout=10, autocommit=True, local_infile=False)
    if cfg.get("RADIODJ_SQL_SSL_CA"):
        options.update(ssl_ca=cfg["RADIODJ_SQL_SSL_CA"], ssl_verify_cert=True, ssl_verify_identity=True)
    return pymysql.connect(**options)


def safe_error(exc):
    # Driver exception messages can contain hostnames, usernames, or connection details.
    if isinstance(exc, (HistoryImportError, BridgeError)):
        return str(exc)
    code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
    messages = {1045: "Database login rejected", 1044: "Database access denied",
                1142: "SELECT permission denied", 1146: "History table not found",
                1054: "History schema does not match the expected columns",
                2003: "Cannot reach the database", 2013: "Database connection interrupted"}
    return messages.get(code, "History import failed; check connection, schema, timezone and permissions")


def _fingerprint(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str, ensure_ascii=False).encode()).hexdigest()


def _canonical_fingerprint(row):
    return _fingerprint(canonical_row(row, FIELDS))


def _event_row(event):
    return {key: event.details[key] for key in FIELDS}


def _anchor_matches(state, anchor):
    """Accept legacy SQL hashes only if the original serializer proves the stored row."""
    if not anchor or not state.last_fingerprint:
        return False
    if state.last_fingerprint == _fingerprint(anchor):
        return True
    if state.last_fingerprint == _canonical_fingerprint(anchor):
        return True
    event = StationLogEvent.query.filter_by(source=state.source,
        source_id=f"{state.generation}:{state.last_id}").one_or_none()
    if not event or not all(k in event.details for k in FIELDS):
        return False
    original = _event_row(event)
    # Decimal and datetime objects were saved by the same default=str serializer.
    return (_fingerprint(original) == state.last_fingerprint
            and canonical_row(original, FIELDS) == canonical_row(anchor, FIELDS))


def _check_archive(event, cache):
    """Prior source CSVs are evidence, never a substitute for the retained DB.
    Refuse to recreate a missing archived row; legitimate late rows can be added.
    """
    day = event.occurred_at.replace(tzinfo=timezone.utc).astimezone(station_zone()).date()
    if day not in cache:
        archives = StationLogArchive.query.filter_by(day=day).all()
        cache[day] = set()
        for archive in archives:
            mount = current_app.config.get("STATION_LOG_ARCHIVE_MOUNT")
            try:
                if mount and not os.path.ismount(mount):
                    raise OSError()
                with Path(archive.sources_path).open(encoding="utf-8-sig", newline="") as fp:
                    reader = csv.DictReader(fp)
                    if not {"source", "source_id"} <= set(reader.fieldnames or []):
                        raise ValueError()
                    cache[day].update((item["source"], item["source_id"]) for item in reader)
            except (OSError, ValueError, csv.Error):
                raise HistoryImportError("Cannot verify existing source archive; restore archive access before importing late rows") from None
    if (event.source, event.source_id) in cache[day]:
        raise HistoryImportError("Previously archived history row is missing from RAMS; reconcile database and archive before importing")


def _convert(row, generation):
    original = row["date_played"]
    value = original if isinstance(original, datetime) else datetime.fromisoformat(str(original))
    zone = ZoneInfo(current_app.config.get("RADIODJ_SQL_TIMEZONE", "America/New_York"))
    ambiguous = False
    if value.tzinfo is None:
        ambiguous = value.replace(tzinfo=zone, fold=0).utcoffset() != value.replace(tzinfo=zone, fold=1).utcoffset()
        value = value.replace(tzinfo=zone, fold=0)
    duration = float(row["duration"]) if row.get("duration") is not None else None
    if duration is not None and (not math.isfinite(duration) or duration < 0):
        duration = None
    details = {key: val for key, val in row.items() if key not in {"listeners"}}
    details["date_played"] = str(original)
    details.update(duration_basis="RadioDJ reported item length; actual airtime unverified",
                   database_timezone=str(zone), timestamp_ambiguous=ambiguous)
    # Normalize Decimal/datetime values without discarding original metadata.
    details = json.loads(json.dumps(details, default=str))
    return StationLogEvent(source=source_name(), source_id=f"{generation}:{row['ID']}",
        occurred_at=utc_naive(value), event_type="playback", title=row.get("title"),
        artist=row.get("artist"), album=row.get("album"), isrc=row.get("isrc"),
        track_id=row.get("trackID"), reported_duration=duration, details=details,
        severity="warning" if ambiguous else "info")


def _insert_batch(rows, state, *, checkpoint, cursor_row=None, bridge=False):
    source_ids = [f"{state.generation}:{row['ID']}" for row in rows]
    existing = {e.source_id: e for e in StationLogEvent.query.filter(
        StationLogEvent.source == state.source, StationLogEvent.source_id.in_(source_ids)).all()}
    added = 0
    archive_cache = {}
    for row, source_id in zip(rows, source_ids):
        if source_id in existing:
            previous = existing[source_id]
            if (not all(k in previous.details for k in FIELDS) or
                    canonical_row(_event_row(previous), FIELDS) != canonical_row(row, FIELDS)):
                raise CheckpointError("Existing history evidence differs; source review required")
            continue
        event = _convert(row, state.generation)
        _check_archive(event, archive_cache)
        db.session.add(event)
        added += 1
    cursor_row = cursor_row if cursor_row is not None else (rows[-1] if rows else None)
    if checkpoint and cursor_row is not None:
        state.last_id = int(cursor_row["ID"])
        # SQL keeps its legacy representation. Bridge checkpoints use canonical evidence
        # even when a pre-coverage row is intentionally not inserted.
        state.last_fingerprint = (_canonical_fingerprint(cursor_row) if bridge
                                  else _fingerprint(cursor_row))
    # A checkpoint advances in the SAME transaction as its records.
    db.session.commit()
    return added


def _state():
    state = db.session.get(StationLogImport, source_name())
    if state is None:
        days = max(1, int(current_app.config.get("RADIODJ_SQL_INITIAL_DAYS", 7)))
        start, _ = day_bounds(datetime.now(station_zone()).date() - timedelta(days=days))
        state = StationLogImport(source=source_name(), coverage_start=start, last_id=0, generation=1)
        db.session.add(state)
        db.session.commit()
    return state


def import_history(*, day=None, max_pages=None):
    """Bounded incremental capture, or explicit full-day backfill/reconciliation."""
    mode = transport()
    if mode == "invalid":
        raise HistoryImportError("Invalid RadioDJ history transport; choose disabled, sql or bridge")
    if mode == "disabled":
        return {"status": "disabled", "imported": 0}
    if max_pages is not None and not 1 <= max_pages <= 1000:
        raise HistoryImportError("Invalid import page budget")
    with locked_state("station-log-sql"):
        state = _state()
        connection = None
        try:
            if state.needs_reset:
                raise HistoryImportError("History source needs explicit administrative review")
            if mode == "bridge":
                return _import_bridge(state, day=day, max_pages=max_pages)
            connection = connect_history()
            with connection.cursor() as cursor:
                cursor.execute("SELECT MIN(`date_played`) AS oldest, MAX(`ID`) AS max_id FROM `history`")
                bounds = cursor.fetchone() or {}
                maximum = bounds.get("max_id")
                if maximum is None:
                    raise CheckpointError("RadioDJ history is empty; coverage cannot be verified")
                if int(maximum) < state.last_id:
                    state.needs_reset = True
                    db.session.commit()
                    raise HistoryImportError("History IDs moved backwards; reset the source generation before importing")
                if state.last_id:
                    cursor.execute(SELECT_HISTORY + " WHERE `ID` = %s", (state.last_id,))
                    anchor = cursor.fetchone()
                    if not _anchor_matches(state, anchor):
                        state.needs_reset = True
                        db.session.commit()
                        raise HistoryImportError("History checkpoint changed; review and reset the source generation")
                batch_size = max(1, min(5000, int(current_app.config.get("RADIODJ_SQL_BATCH_SIZE", 500))))
                max_batches = max_pages or max(1, int(current_app.config.get("RADIODJ_SQL_MAX_BATCHES", 20)))
                zone = ZoneInfo(current_app.config.get("RADIODJ_SQL_TIMEZONE", "America/New_York"))
                if day is not None:
                    start, end = day_bounds(day)
                    start = start.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
                    end = end.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
                    after = 0
                else:
                    start = state.coverage_start.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)
                    end, after = None, state.last_id
                state.oldest_available = str(bounds.get("oldest") or "unknown")
                oldest = bounds.get("oldest")
                if isinstance(oldest, str):
                    oldest = datetime.fromisoformat(oldest)
                warning = None
                if oldest is None:
                    warning = "RadioDJ history is empty; coverage cannot be verified"
                elif oldest > start and (day is not None or not state.last_id):
                    warning = "Requested period begins before the oldest retained RadioDJ record; earlier coverage is unverified"
                if warning and warning != state.coverage_warning:
                    state.coverage_warning = warning
                    emit_event("sql_coverage_warning", warning, severity="warning",
                               details={"requested_start": str(start), "oldest_available": state.oldest_available})
                imported, complete = 0, False
                for _ in range(max_batches):
                    if day is not None:
                        query = SELECT_HISTORY + " WHERE `ID` > %s AND `date_played` >= %s AND `date_played` < %s ORDER BY `ID` LIMIT %s"
                        args = (after, start, end, batch_size)
                    elif after:
                        query = SELECT_HISTORY + " WHERE `ID` > %s ORDER BY `ID` LIMIT %s"
                        args = (after, batch_size)
                    else:
                        query = SELECT_HISTORY + " WHERE `ID` > %s AND `date_played` >= %s ORDER BY `ID` LIMIT %s"
                        args = (after, start, batch_size)
                    cursor.execute(query, args)
                    rows = cursor.fetchall()
                    eligible = rows
                    if state.generation > 1:
                        eligible = [row for row in rows if _convert(row, state.generation).occurred_at >= state.coverage_start]
                    imported += _insert_batch(eligible, state, checkpoint=day is None,
                                              cursor_row=rows[-1] if rows else None)
                    if rows:
                        after = int(rows[-1]["ID"])
                    if len(rows) < batch_size:
                        complete = True
                        break
                if day is not None and not complete:
                    # Reconciliation can be rerun with a higher batch limit; it must not be marked complete.
                    raise HistoryImportError("Day reconciliation exceeded the batch limit; increase RADIODJ_SQL_MAX_BATCHES")
                recovered = bool(state.last_error)
                state.last_success, state.last_error = datetime.utcnow(), None
                if day is None:
                    state.backlog = not complete
                else:
                    state.last_reconciled_day = day
                db.session.commit()
                if recovered:
                    emit_event("sql_import_recovered", "RadioDJ SQL history connection recovered")
                return {"status": "ok", "imported": imported, "backlog": not complete,
                        "oldest_available": str(bounds.get("oldest") or "unknown")}
        except Exception as exc:
            db.session.rollback()
            state = db.session.get(StationLogImport, source_name())
            message = safe_error(exc)
            if state.last_error != message:
                emit_event("sql_import_failed", message, severity="error")
            state.last_error = message
            if isinstance(exc, CheckpointError):
                state.needs_reset = True
            db.session.commit()
            raise HistoryImportError(message) from None
        finally:
            if connection is not None:
                connection.close()



def _bridge_zone():
    if current_app.config.get("RADIODJ_SQL_TIMEZONE", "America/New_York") != "America/New_York":
        raise HistoryImportError("Bridge history requires America/New_York database timestamps")
    return ZoneInfo("America/New_York")


def _local(value, zone):
    return value.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)


def _window(state, day):
    zone = _bridge_zone()
    if day is not None:
        start, end = day_bounds(day)
        return _local(start, zone), _local(end, zone), 0
    if state is None:
        days = max(1, int(current_app.config.get("RADIODJ_SQL_INITIAL_DAYS", 7)))
        start, _ = day_bounds(datetime.now(station_zone()).date() - timedelta(days=days))
        return _local(start, zone), None, 0
    if state.coverage_start is None:
        raise CheckpointError("History coverage start is missing; source review required")
    return _local(state.coverage_start, zone), None, state.last_id


def _options(start, end, after, limit, *, day=None):
    query = {"after_id": after, "limit": limit}
    if day is not None or not after:
        query["from"] = start.date().isoformat()
    if end is not None:
        # Endpoint uses whole dates: round end up if timezones differ.
        query["to"] = (end.date() + timedelta(days=end.time() != datetime.min.time())).isoformat()
    return query


def _check_saved_anchor(state, page, after):
    if state is not None and after and after == state.last_id:
        if not _anchor_matches(state, page["anchor"]):
            raise CheckpointError("History checkpoint changed or legacy fingerprint could not be reconciled; source review required")


def _coverage(page, state, start, day):
    oldest = local_timestamp(page["oldest_available"])
    warnings = []
    if oldest > start and (day is not None or not state.last_id):
        warnings.append("Requested period begins before the oldest retained RadioDJ record; earlier coverage is unverified")
    if page["missing_fields"]:
        warnings.append("Bridge history missing fields: " + ", ".join(sorted(page["missing_fields"])))
    # Do not erase an earlier coverage warning just because a later incremental page
    # has no retention concern. Report newly observed missing fields separately.
    prior = state.coverage_warning or ""
    warning = "; ".join([item for item in [prior] + warnings if item and (item == prior or item not in prior)])
    state.oldest_available = str(oldest)
    if warning and warning != state.coverage_warning:
        state.coverage_warning = warning
        emit_event("sql_coverage_warning", warning, severity="warning",
                   details={"oldest_available": state.oldest_available})


def _import_bridge(state, *, day, max_pages):
    api = connect_bridge()
    start, end, after = _window(state, day)
    limit = max(1, min(500, int(current_app.config.get("RADIODJ_SQL_BATCH_SIZE", 500))))
    budget = max_pages or max(1, int(current_app.config.get("RADIODJ_SQL_MAX_BATCHES", 20)))
    query = _options(start, end, after, limit, day=day)
    if day is not None and state.last_id:
        # A manual reconciliation must not continue under the old generation
        # if the live source checkpoint has expired or been replaced.
        anchor_page = validate_page(api.get(after_id=state.last_id, limit=1),
                                    state.last_id, 1, None, FIELDS)
        _check_saved_anchor(state, anchor_page, state.last_id)
    through = previous = None
    expected_missing = None
    imported = 0
    complete = False
    for _ in range(budget):
        query["after_id"] = after
        page = validate_page(api.get(**query), after, limit, through, FIELDS, previous)
        if through is None:
            through = page["through_id"]
            query["through_id"] = through
            if day is None:
                _check_saved_anchor(state, page, after)
            expected_missing = set(page["missing_fields"])
        elif set(page["missing_fields"]) != expected_missing:
            raise CheckpointError("History schema changed between pages; source review required")
        _coverage(page, state, start, day)
        rows = page["rows"]
        # Initial/reset capture filters exact UTC coverage, not merely the whole local day.
        # For an explicit backfill, use the reviewed station-day boundaries; it never moves
        # the incremental checkpoint. Other incremental pages also respect reset coverage.
        if day is None:
            rows_to_insert = [row for row in rows if _convert(row, state.generation).occurred_at >= state.coverage_start]
        else:
            lower, upper = day_bounds(day)
            rows_to_insert = [row for row in rows if lower <= _convert(row, state.generation).occurred_at < upper]
        if day is not None and state.generation > 1:
            # A reset must not turn old broadcasts into new evidence on a later reconciliation.
            rows_to_insert = [row for row in rows_to_insert if _convert(row, state.generation).occurred_at >= state.coverage_start]
        # Advance using the validated *fetch* cursor even if exact coverage filtered out
        # every returned row. Keep the cursor and any inserted events atomic.
        imported += _insert_batch(rows_to_insert, state, checkpoint=day is None,
                                  cursor_row=rows[-1] if rows else None, bridge=True)
        if rows:
            previous = rows[-1]
        after = page["next_after_id"]
        if not page["has_more"]:
            complete = True
            break
    if day is not None and not complete:
        raise HistoryImportError("Day reconciliation exceeded the batch limit; increase RADIODJ_SQL_MAX_BATCHES")
    recovered = bool(state.last_error)
    state.last_success, state.last_error = datetime.utcnow(), None
    if day is None:
        state.backlog = not complete
    else:
        state.last_reconciled_day = day
    db.session.commit()
    if recovered:
        emit_event("sql_import_recovered", "RadioDJ history bridge connection recovered")
    return {"status": "ok", "transport": "bridge", "imported": imported, "backlog": not complete,
            "oldest_available": state.oldest_available, "last_id": state.last_id,
            "missing_fields": sorted(expected_missing or [])}


def preview_bridge(*, limit=3, two_pages=True):
    """Read only; no _state(), import lock, checkpoint changes or station-log inserts."""
    try:
        if not 1 <= limit <= 500:
            raise HistoryImportError("History preview limit must be 1–500")
        state = db.session.get(StationLogImport, source_name())
        start, end, after = _window(state, None)
        api = connect_bridge()
        query = _options(start, end, after, limit)
        first = validate_page(api.get(**query), after, limit, None, FIELDS)
        _check_saved_anchor(state, first, after)
        query["through_id"] = first["through_id"]
        second = None
        if two_pages:
            if first["has_more"]:
                second_query = dict(query, after_id=first["next_after_id"])
                second = validate_page(api.get(**second_query), first["next_after_id"], limit,
                                       first["through_id"], FIELDS, first["rows"][-1])
                if set(second["missing_fields"]) != set(first["missing_fields"]):
                    raise CheckpointError("History schema changed between pages; source review required")
            replay = validate_page(api.get(**query), after, limit, first["through_id"], FIELDS)
            for key in ("next_after_id", "through_id", "has_more", "missing_fields", "timezone"):
                if first[key] != replay[key]:
                    raise CheckpointError("Repeated history page changed; source review required")
            if [canonical_row(r, FIELDS) for r in first["rows"]] != [canonical_row(r, FIELDS) for r in replay["rows"]]:
                raise CheckpointError("Repeated history page changed; source review required")
            if after and canonical_row(first["anchor"], FIELDS) != canonical_row(replay["anchor"], FIELDS):
                raise CheckpointError("Repeated history anchor changed; source review required")
        return {"status": "ok" if not two_pages or second is not None else "insufficient_rows_for_two_pages",
                "verified_pages": 2 if second else 1, "repeat_verified": two_pages,
                "after_id": after, "next_after_id": first["next_after_id"],
                "second_next_after_id": second["next_after_id"] if second else None,
                "through_id": first["through_id"], "counts": [len(first["rows"])] + ([len(second["rows"])] if second else []),
                "oldest_available": first["oldest_available"], "min_id": first["min_id"],
                "max_id": first["max_id"], "missing_fields": first["missing_fields"],
                "coverage_start": str(start), "coverage_warning": local_timestamp(first["oldest_available"]) > start and not after,
                "backlog": (second or first)["has_more"], "needs_review": bool(state and state.needs_reset)}
    except Exception as exc:
        raise HistoryImportError(safe_error(exc)) from None


def resume_bridge():
    """Clear review only after re-verifying the existing checkpoint, never replace it."""
    with locked_state("station-log-sql"):
        state = db.session.get(StationLogImport, source_name())
        if not state or not state.needs_reset:
            raise HistoryImportError("No flagged history source to resume")
        result = preview_bridge(two_pages=False)
        if result["status"] != "ok":
            raise HistoryImportError("Cannot verify current history checkpoint")
        state.needs_reset = False
        state.last_error = None
        db.session.commit()
        emit_event("sql_source_reviewed", "Operator verified existing history checkpoint; capture may resume",
                   severity="warning", details={"source": state.source, "generation": state.generation})


def reset_generation():
    with locked_state("station-log-sql"):
        state = _state()
        state.generation += 1
        state.last_id, state.last_fingerprint, state.needs_reset = 0, None, False
        state.last_error, state.last_success, state.last_reconciled_day = None, None, None
        state.backlog, state.oldest_available, state.coverage_warning = False, None, None
        # Avoid replaying an entire restored database as new broadcasts.
        state.coverage_start = datetime.utcnow()
        db.session.commit()
        emit_event("sql_source_reset", "RadioDJ history source generation reset", severity="warning",
                   details={"source": state.source, "generation": state.generation})


def history_status():
    state = db.session.get(StationLogImport, source_name())
    checkpoint = (StationLogEvent.query.filter_by(source=state.source, source_id=f"{state.generation}:{state.last_id}").one_or_none()
                  if state and state.last_id else None)
    return dict(enabled=enabled(), transport=transport(), legacy_sql_enabled=legacy_sql_enabled(),
        source=source_name(), last_id=state.last_id if state else 0,
        checkpoint_age_seconds=max(0, int((datetime.utcnow() - checkpoint.occurred_at).total_seconds())) if checkpoint else None,
        lag_seconds=max(0, int((datetime.utcnow() - state.last_success).total_seconds())) if state and state.last_success else None,
        last_success=state.last_success.isoformat() + "Z" if state and state.last_success else None,
        last_error=("Invalid RadioDJ history transport; choose disabled, sql or bridge" if transport() == "invalid"
                    else state.last_error if state else None),
        coverage_start=state.coverage_start.isoformat() + "Z" if state and state.coverage_start else None,
        last_reconciled_day=str(state.last_reconciled_day) if state and state.last_reconciled_day else None,
        oldest_available=state.oldest_available if state else None,
        coverage_warning=state.coverage_warning if state else None,
        stale=bool(state and state.last_success and (datetime.utcnow() - state.last_success).total_seconds() >
                   max(180, int(current_app.config.get("RADIODJ_SQL_POLL_SECONDS", 60)) * 3)),
        backlog=state.backlog if state else False, needs_reset=state.needs_reset if state else False)
