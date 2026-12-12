from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from functools import lru_cache
from flask import current_app as app, has_app_context
from tempfile import NamedTemporaryFile
from .logger import init_logger
from .config_utils import normalize_optional_config
from .models import Show, DJAbsence
from .services.runtime_state import locked_state
import json
import os
import re

logger = None


DEFAULT_TIMEZONE = "America/New_York"

# Store regional IANA names; abbreviations alone do not carry DST rules.
REGIONAL_TIMEZONE_OPTIONS = [
    {"value": "America/New_York", "label": "ET — Eastern (EST/EDT)"},
    {"value": "America/Chicago", "label": "CT — Central (CST/CDT)"},
    {"value": "America/Denver", "label": "MT — Mountain (MST/MDT)"},
    {"value": "America/Los_Angeles", "label": "PT — Pacific (PST/PDT)"},
    {"value": "America/Anchorage", "label": "AKT — Alaska (AKST/AKDT)"},
    {"value": "America/Halifax", "label": "AT — Atlantic (AST/ADT)"},
    {"value": "America/St_Johns", "label": "NT — Newfoundland (NST/NDT)"},
    {"value": "America/Phoenix", "label": "MST — Arizona (no DST)"},
    {"value": "Pacific/Honolulu", "label": "HST — Hawaii (no DST)"},
    {"value": "Europe/London", "label": "UK — London (GMT/BST)"},
]
TIMEZONE_ALIASES = {
    code: name for name, codes in [
        ("America/New_York", ("ET", "EST", "EDT")),
        ("America/Chicago", ("CT", "CST", "CDT")),
        ("America/Denver", ("MT", "MST", "MDT")),
        ("America/Los_Angeles", ("PT", "PST", "PDT")),
        ("America/Anchorage", ("AKT", "AKST", "AKDT")),
        ("America/Halifax", ("AT", "AST", "ADT")),
        ("America/St_Johns", ("NT", "NST", "NDT")),
        ("Pacific/Honolulu", ("HST",)),
    ] for code in codes
}

UTC_OFFSET_TIMEZONE_OPTIONS = [
    {"value": "Etc/GMT+12", "label": "UTC-12"},
    {"value": "Etc/GMT+11", "label": "UTC-11"},
    {"value": "Etc/GMT+10", "label": "UTC-10"},
    {"value": "Etc/GMT+9", "label": "UTC-9"},
    {"value": "Etc/GMT+8", "label": "UTC-8"},
    {"value": "Etc/GMT+7", "label": "UTC-7"},
    {"value": "Etc/GMT+6", "label": "UTC-6"},
    {"value": "Etc/GMT+5", "label": "UTC-5"},
    {"value": "Etc/GMT+4", "label": "UTC-4"},
    {"value": "Etc/GMT+3", "label": "UTC-3"},
    {"value": "Etc/GMT+2", "label": "UTC-2"},
    {"value": "Etc/GMT+1", "label": "UTC-1"},
    {"value": "Etc/GMT", "label": "UTC+0"},
    {"value": "Etc/GMT-1", "label": "UTC+1"},
    {"value": "Etc/GMT-2", "label": "UTC+2"},
    {"value": "Etc/GMT-3", "label": "UTC+3"},
    {"value": "Etc/GMT-4", "label": "UTC+4"},
    {"value": "Etc/GMT-5", "label": "UTC+5"},
    {"value": "Etc/GMT-6", "label": "UTC+6"},
    {"value": "Etc/GMT-7", "label": "UTC+7"},
    {"value": "Etc/GMT-8", "label": "UTC+8"},
    {"value": "Etc/GMT-9", "label": "UTC+9"},
    {"value": "Etc/GMT-10", "label": "UTC+10"},
    {"value": "Etc/GMT-11", "label": "UTC+11"},
    {"value": "Etc/GMT-12", "label": "UTC+12"},
    {"value": "Etc/GMT-13", "label": "UTC+13"},
    {"value": "Etc/GMT-14", "label": "UTC+14"},
]

SCHEDULE_TIMEZONE_OPTIONS = REGIONAL_TIMEZONE_OPTIONS + UTC_OFFSET_TIMEZONE_OPTIONS

UTC_OFFSET_TIMEZONE_LABELS = {item["value"]: item["label"] for item in UTC_OFFSET_TIMEZONE_OPTIONS}


def timezone_label(name: str | None) -> str:
    normalized = normalize_timezone_name(name)
    labels = {item["value"]: item["label"] for item in REGIONAL_TIMEZONE_OPTIONS}
    return labels.get(normalized, UTC_OFFSET_TIMEZONE_LABELS.get(normalized, normalized))


def init_utils():
    global logger
    logger = init_logger()
    logger.info("Utils logger initialized.")


def update_user_config(updates):
    """Update the user configuration file and Flask's configuration."""

    config_path = os.path.join(app.instance_path, 'user_config.json')

    # The station-log settings editor writes the same configuration file.
    with locked_state("station-log-config"):
        current_config = {}
        if os.path.exists(config_path):
            try:
                with open(config_path, 'r') as f:
                    current_config = json.load(f)
            except Exception as e:
                raise ValueError("Unable to read user configuration") from e

        current_config.update(updates)
        normalize_optional_config(current_config)

        with NamedTemporaryFile(mode="w", dir=app.instance_path, delete=False) as handle:
            try:
                json.dump(current_config, handle, indent=4)
                handle.close()
                if os.path.exists(config_path):
                    os.chmod(handle.name, os.stat(config_path).st_mode & 0o777)
                os.replace(handle.name, config_path)
            finally:
                if os.path.exists(handle.name):
                    os.unlink(handle.name)

        app.config.update(current_config)
        if logger:
            logger.info("Updated configuration keys: %s", ", ".join(updates))


def recordings_paused(config_path=None):
    """Read the shared setting, including changes from another WSGI worker."""
    path = config_path or os.path.join(app.instance_path, "user_config.json")
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError):
        return True
    default = app.config.get("PAUSE_SHOWS_RECORDING", False) if has_app_context() else False
    return config.get("PAUSE_SHOWS_RECORDING", default) is True


def _normalize_day(day: str) -> str:
    return day.lower()[:3]




@lru_cache(maxsize=32)
def _coerce_zoneinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("America/New_York")


def normalize_timezone_name(name: str | None) -> str:
    if not name:
        return DEFAULT_TIMEZONE
    candidate = str(name).strip()
    if not candidate:
        return DEFAULT_TIMEZONE
    upper = candidate.upper()
    if upper in TIMEZONE_ALIASES:
        return TIMEZONE_ALIASES[upper]
    if upper == "UTC" or upper == "GMT":
        return "Etc/GMT"
    if upper.startswith(("UTC", "GMT")):
        offset = candidate[3:].strip()
        if offset:
            try:
                hours = int(offset)
            except ValueError:
                pass
            else:
                if hours == 0:
                    return "Etc/GMT"
                if -12 <= hours <= 14:
                    return f"Etc/GMT{(-hours):+d}"
    return getattr(_coerce_zoneinfo(candidate), "key", DEFAULT_TIMEZONE)


def get_config_timezone_name() -> str:
    name = app.config.get("SCHEDULE_TIMEZONE", "America/New_York") if app else "America/New_York"
    return normalize_timezone_name(name)


def get_config_timezone() -> ZoneInfo:
    return _coerce_zoneinfo(get_config_timezone_name())


def localize_datetime(value: datetime | None, tz: ZoneInfo | None = None) -> datetime | None:
    if value is None:
        return None
    tz = tz or get_config_timezone()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz)


def parse_clock_time(value: str) -> time:
    """Accept AM/PM imports as well as existing canonical HH:MM files."""
    value = value.strip().upper()
    for pattern in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(value, pattern).time()
        except ValueError:
            continue
    raise ValueError("Enter a clock time such as 1:30 PM")


def format_time12(value, seconds: bool = False) -> str:
    """Format a wall-clock time without changing its timezone or stored value."""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        raw = value.strip()
        for pattern in ("%H:%M", "%H:%M:%S", "%H:%M:%S.%f", "%I:%M %p", "%I:%M:%S %p"):
            try:
                value = datetime.strptime(raw, pattern).time()
                break
            except ValueError:
                continue
        else:
            return raw
    return value.strftime("%I:%M:%S %p" if seconds else "%I:%M %p").lstrip("0")


def format_datetime_local(value: datetime | None, fmt: str | None = None) -> str:
    localized = localize_datetime(value)
    if localized is None:
        return ""
    return localized.strftime(fmt) if fmt else f"{localized:%Y-%m-%d} {format_time12(localized)}"


def format_log_line_time12(value: str) -> str:
    """Render only the log prefix in 12-hour time; retain raw log files verbatim."""
    def replace(match):
        clock = format_time12(match[2], seconds=True)
        number, period = clock.rsplit(" ", 1)
        return f"{match[1]}{number}{match[3] or ''} {period}"

    return re.sub(r"^(\[?\d{4}-\d{2}-\d{2}[ T])((?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d)([.,]\d+)?(?=[\s\]])", replace, value)


def format_datetime_zone(value: datetime | None) -> str:
    """Display the abbreviation for the timestamp's own date, not today's."""
    localized = localize_datetime(value)
    return f"{format_datetime_local(value)} {localized.tzname()}" if localized else ""


def format_date_local(value: datetime | None, fmt: str = "%Y-%m-%d") -> str:
    localized = localize_datetime(value)
    return localized.strftime(fmt) if localized else ""


def datetime_iso_local(value: datetime | None) -> str | None:
    localized = localize_datetime(value)
    return localized.isoformat() if localized else None

DAY_ORDER = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def normalize_days_list(days: list[str]) -> str:
    """Normalize and order day strings into a comma-separated list of 3-letter keys."""
    cleaned = []
    for d in days:
        if not d:
            continue
        key = _normalize_day(d)
        if key not in cleaned:
            cleaned.append(key)
    cleaned.sort(key=lambda x: DAY_ORDER.index(x) if x in DAY_ORDER else 99)
    return ",".join(cleaned)


def show_occurs_on_date(show: Show, show_date) -> bool:
    if show.start_date and show_date < show.start_date:
        return False
    if show.end_date and show_date > show.end_date:
        return False
    days = [d.strip() for d in (show.days_of_week or '').split(',') if d.strip()]
    return _normalize_day(show_date.strftime('%a')) in days


def scheduled_window_for_date(show: Show, show_date, *, include_suspended=False) -> tuple[datetime, datetime] | None:
    if not show_occurs_on_date(show, show_date):
        return None
    start_dt = datetime.combine(show_date, show.start_time)
    if not include_suspended and show.suspended_at(start_dt):
        return None
    end_dt = datetime.combine(show_date, show.end_time)
    if show.end_time <= show.start_time:
        end_dt += timedelta(days=1)
    return start_dt, end_dt


def approved_absence_for_window(show: Show, start_dt: datetime, end_dt: datetime | None = None) -> DJAbsence | None:
    if not getattr(show, 'id', None):
        return None
    query = DJAbsence.query.filter(
        DJAbsence.show_id == show.id,
        DJAbsence.status == "approved",
        DJAbsence.start_time <= start_dt,
        DJAbsence.end_time >= (end_dt or start_dt),
    ).order_by(DJAbsence.start_time.desc())
    return query.first()


def uncovered_approved_absence_for_window(show: Show, start_dt: datetime, end_dt: datetime | None = None) -> DJAbsence | None:
    absence = approved_absence_for_window(show, start_dt, end_dt)
    if absence and not (absence.replacement_name or "").strip():
        return absence
    return None


def is_show_preempted_by_absence(show: Show, start_dt: datetime, end_dt: datetime | None = None) -> bool:
    return uncovered_approved_absence_for_window(show, start_dt, end_dt) is not None


def get_current_absent_show(now: datetime | None = None) -> tuple[Show, DJAbsence] | tuple[None, None]:
    if now is None:
        now = datetime.now(get_config_timezone()).replace(tzinfo=None)
    for show in Show.query.all():
        if show.suspended_at(now):
            continue
        for show_date in (now.date(), now.date() - timedelta(days=1)):
            window = scheduled_window_for_date(show, show_date)
            if not window:
                continue
            start_dt, end_dt = window
            if start_dt <= now < end_dt:
                absence = uncovered_approved_absence_for_window(show, start_dt, end_dt)
                if absence:
                    return show, absence
    return None, None


def get_current_show(now: datetime | None = None):
    """Return the on-air show, accounting for recording pauses and approved absences."""
    if recordings_paused():
        return None
    if now is None:
        now = datetime.now(get_config_timezone()).replace(tzinfo=None)

    current_time = now.time()
    day_key = _normalize_day(now.strftime('%a'))
    yesterday_key = _normalize_day((now - timedelta(days=1)).strftime('%a'))

    today_shows = Show.query.all()

    def _has_day(show_obj: Show, key: str) -> bool:
        days = [d.strip() for d in (show_obj.days_of_week or '').split(',') if d.strip()]
        return key in days

    for show in today_shows:
        if show.suspended_at(now) or not _has_day(show, day_key):
            continue
        window = scheduled_window_for_date(show, now.date())
        if not window:
            continue
        start_dt, end_dt = window
        if start_dt <= now < end_dt and not is_show_preempted_by_absence(show, start_dt, end_dt):
            return show
        if show.start_time > show.end_time and current_time >= show.start_time and not is_show_preempted_by_absence(show, start_dt, end_dt):
            return show

    for show in today_shows:
        if show.suspended_at(now) or not _has_day(show, yesterday_key):
            continue
        show_date = now.date() - timedelta(days=1)
        window = scheduled_window_for_date(show, show_date)
        if not window:
            continue
        start_dt, end_dt = window
        if start_dt <= now < end_dt and not is_show_preempted_by_absence(show, start_dt, end_dt):
            return show

    return None


def format_show_window(show: Show) -> dict:
    return {
        "start_time": show.start_time.strftime("%H:%M"),
        "end_time": show.end_time.strftime("%H:%M"),
        "start_date": show.start_date.isoformat(),
        "end_date": show.end_date.isoformat(),
        "days_of_week": show.days_of_week,
    }


def show_host_names(show: Show) -> str:
    names = []
    primary = f"{show.host_first_name} {show.host_last_name}".strip()
    if primary:
        names.append(primary)
    if getattr(show, "djs", None):
        for dj in show.djs:
            cohost = f"{dj.first_name} {dj.last_name}".strip()
            if cohost and cohost not in names:
                names.append(cohost)
    return ", ".join(names)


def show_primary_host(show: Show) -> tuple[str, str]:
    if show.host_first_name or show.host_last_name:
        return show.host_first_name, show.host_last_name
    if getattr(show, "djs", None):
        for dj in show.djs:
            return dj.first_name, dj.last_name
    return "", ""


def show_display_title(show: Show) -> str:
    return show.show_name or show_host_names(show)


def active_absence_for_show(show: Show, *, now: datetime | None = None) -> DJAbsence | None:
    if now is None:
        now = datetime.utcnow()

    query = DJAbsence.query.filter(
        DJAbsence.start_time <= now,
        DJAbsence.end_time >= now,
        DJAbsence.status.in_(["approved", "pending"]),
    )
    if getattr(show, "id", None):
        query = query.filter((DJAbsence.show_id == show.id) | (DJAbsence.show_name == show.show_name))
    else:
        query = query.filter(DJAbsence.show_name == show.show_name)
    return query.order_by(DJAbsence.status.desc(), DJAbsence.start_time.desc()).first()


def next_show_occurrence(show: Show, *, now: datetime | None = None, include_uncovered_absence: bool = False) -> tuple[datetime, datetime] | None:
    """Return the next scheduled start/end datetimes for a show within the next two weeks."""
    if now is None:
        now = datetime.now(get_config_timezone()).replace(tzinfo=None)

    days = [d.strip() for d in (show.days_of_week or '').split(',') if d.strip()]
    if not days:
        return None

    today = now.date()
    for offset in range(0, 14):
        candidate = today + timedelta(days=offset)
        key = _normalize_day(candidate.strftime('%a'))
        if key not in days:
            continue
        window = scheduled_window_for_date(show, candidate)
        if not window:
            continue
        start_dt, end_dt = window
        if start_dt >= now or offset > 0:
            if include_uncovered_absence or not is_show_preempted_by_absence(show, start_dt, end_dt):
                return start_dt, end_dt
    return None
