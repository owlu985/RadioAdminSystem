"""Evidence-based airing totals. File modification times are never airing dates."""
from datetime import date
import os
import re

from app.services.legacy_recordings import split_dj_names
from app.services.log_export import read_recording_metadata


def key(value):
    return " ".join((value or "").casefold().split())


def broadcast_status(*, evidence, missed=False, excused=False, upcoming=False):
    if missed:
        return "missed"
    if evidence and not (excused or upcoming):
        return "aired"
    return "unknown"


def station_log_status(airing, submission, *, shows, root, now):
    """Resolve the audit's evidence and overrides for one station-log window."""
    from app.models import DJAbsence
    from app.services.airing_dates import airing_date_for_start
    from app.services.missed_airings import probe_status_cleared, read_missed_status
    from app.services.probe_review import flagged_runs_for_airing
    from app.services.show_identity import identity_index, matches_label, show_title
    from app.utils import localize_datetime, scheduled_window_for_date

    aliases = identity_index(shows, show_title)
    matching = [show for show in shows if matches_label(airing.show_name, show_title(show), aliases)]
    start = localize_datetime(airing.starts_at).replace(tzinfo=None)
    end = localize_datetime(airing.ends_at).replace(tzinfo=None)
    day = airing_date_for_start(matching, start)
    names = list(dict.fromkeys([airing.show_name, *(show_title(show) for show in matching)]))
    identities = [(key(name), day) for name in names]
    overrides = [read_missed_status(root, identity) for identity in identities]
    recording = submission.recording_file if submission else None
    sidecar_missed = bool(recording and read_recording_metadata(recording).get("flagged_missed") is True)
    missed = True in overrides or (False not in overrides and (
        sidecar_missed or any(not probe_status_cleared(root, identity) and flagged_runs_for_airing(identity)
                              for identity in identities)))
    if missed or airing.status == "missed":
        return "missed"
    if airing.status == "aired":
        return "aired"

    windows = [(show, scheduled_window_for_date(show, day)) for show in matching]
    windows = [(show, window) for show, window in windows if window and window[0] < end and window[1] > start]
    hosts = metadata_hosts({}, airing.dj)
    if windows:
        for absence in DJAbsence.query.filter(
            DJAbsence.show_id.in_([show.id for show, _ in windows]),
            DJAbsence.status.in_(["approved", "resolved"]),
            DJAbsence.start_time < end, DJAbsence.end_time > start,
        ):
            hosts = {name for name in hosts if key(name) != key(absence.dj_name)}
            if absence.replacement_name:
                hosts.add(absence.replacement_name)
    upcoming = max([end, *(window[1] for _, window in windows)]) > now
    suspended = bool(matching and not windows and any(
        show.suspended_at(datetime.combine(day, show.start_time)) for show in matching))
    return broadcast_status(evidence=bool(submission and submission.entries),
                            excused=suspended or bool(windows and not hosts), upcoming=upcoming)


def recording_family(path):
    return re.sub(r"_part\d+$", "", os.path.splitext(path)[0], flags=re.I)


def evidence_identity(path, metadata=None, fallback_show=""):
    metadata = read_recording_metadata(path) if metadata is None else metadata
    show = metadata.get("show_name") or fallback_show
    for field in ("airing_date", "recorded_date"):
        try:
            return key(show), date.fromisoformat(str(metadata[field])[:10])
        except (KeyError, ValueError, TypeError):
            pass
    match = re.search(r"(\d{2})[-_](\d{2})[-_](\d{2,4})_RAWDATA", os.path.basename(path), re.I)
    if match:
        month, day, year = map(int, match.groups())
        try:
            return key(show), date(year + 2000 if year < 100 else year, month, day)
        except ValueError:
            pass
    for field in ("show_date", "show_start"):
        try:
            return key(show), date.fromisoformat(str(metadata[field])[:10])
        except (KeyError, ValueError, TypeError):
            pass
    return None


def metadata_hosts(metadata, fallback=""):
    hosts = metadata.get("dj_names") or metadata.get("hosts") or metadata.get("dj") or fallback
    if isinstance(hosts, str):
        hosts = split_dj_names(hosts.replace(",", "&"))
    return {name.strip() for name in hosts if isinstance(name, str) and name.strip()}


def build_audit(root, recordings, week, **options):
    from app.services.airing_report import build_report
    return build_report(root, recordings, week, **options)
