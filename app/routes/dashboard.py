import csv
import io
import random
from datetime import date, datetime, timedelta

from flask import Response, abort, current_app, flash, redirect, render_template, request, session, url_for

from app.auth_utils import admin_required
from app.logger import init_logger
from app.main_routes import main_bp
from app.models import DJAbsence, Show
from app.services.listener_report import CRAWLERS, DIMENSIONS, GROUPS, comparison_rows, listener_report, report_dates, trend_labels
from app.utils import get_config_timezone
from app.services.health import get_health_snapshot
from app.services.barix import restart_instreamer
from app.services.health import record_failure
from app.services.stream_monitor import fetch_icecast_listeners, live_snapshot
from app.services.probe_review import effective_run_missed
from app.utils import format_show_window, get_current_show, get_config_timezone_name

logger = init_logger()


@main_bp.route('/')
def index():
    """Redirect to login or dashboard depending on authentication."""

    if session.get('authenticated'):
        logger.info("Redirecting to dashboard.")
        return redirect(url_for('main.dashboard'))
    logger.info("Redirecting to login.")
    return redirect(url_for('main.login'))


@main_bp.route('/dashboard')
@admin_required
def dashboard():
    """Admin landing page with current show status and quick links."""

    current_show = get_current_show()
    current_run = None
    window = None
    if current_show:
        window = format_show_window(current_show)
        from app.services.show_run_service import get_or_create_active_run
        current_run = get_or_create_active_run(
            show_name=current_show.show_name or f"{current_show.host_first_name} {current_show.host_last_name}",
            dj_first_name=current_show.host_first_name,
            dj_last_name=current_show.host_last_name,
        )

    absences = DJAbsence.query.filter(
        DJAbsence.end_time >= datetime.utcnow() - timedelta(days=1),
        DJAbsence.status.in_(["pending", "approved"])
    ).order_by(DJAbsence.start_time).limit(10).all()

    health = get_health_snapshot()
    listeners = fetch_icecast_listeners()

    greeting = random.choice(["Hello", "Bonjour", "Hola", "Howdy", "Greetings", "Salutations", "Welcome"])

    return render_template(
        'dashboard.html',
        current_show=current_show,
        current_run=current_run,
        current_run_flagged=effective_run_missed(current_run) if current_run else False,
        window=window,
        absences=absences,
        health=health,
        listeners=listeners,
        greeting=greeting,
    )


def _live_listeners(exclude):
    checked, snapshot = live_snapshot()
    count, clients = snapshot if snapshot is not None else (None, None)
    rows = None
    if clients is not None:
        rows = [{key: client.get(key) for key in ("client", "network", "country", "region", "seconds")}
                for client in clients if not exclude or client["client"] not in CRAWLERS]
        count = len(rows)
    elif exclude:
        count = None
    response = current_app.json.response(checked=checked, count=count, rows=rows, available=snapshot is not None)
    response.cache_control.no_store = True
    return response


def _listener_csv(period, anchor, zone, program, filters, exclude, reports, changes, grouping):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Period", "As of", "Time zone", "Programming filter", "Group", "Label",
                     "Samples", "Mean connections", "Peak connections", "Detailed samples",
                     "First-seen connections", "Mean connected age (min)", "Selection", "Start", "End",
                     "Exclude crawlers", *DIMENSIONS, "Skipped samples", "Session samples",
                     "Current", "Baseline", "Change", "Change (%)"])

    def cell(value):
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

    prefix = [period, anchor, str(zone), cell(program)]
    for name, start, end, report in reports:
        scope = [name, start, end, exclude, *(cell(filters.get(k, "")) for k in DIMENSIONS),
                 report["skipped"], report["session_samples"]]
        writer.writerow([*prefix, "Summary", "All selected samples", report["samples"], report["average"],
                         report["peak"], report["detailed"], report["first_seen"], report["mean_age"], *scope])
        for group, rows in report["groups"].items():
            if grouping and grouping != group:
                continue
            for label, row in rows.items():
                writer.writerow([*prefix, group, cell(label), row["samples"], row["average"], row["peak"],
                                 "", "", "", *scope])
    for row in changes:
        writer.writerow([*prefix, "Comparison", row["label"], *([""] * 16),
                         row["current"], row["baseline"], row["delta"], row["percent"]])
    return Response(output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="listeners-{period}-{anchor}.csv"'})


@main_bp.get('/dashboard/listeners')
@admin_required
def listeners_report():
    args = request.args
    exclude = args.get("crawlers") == "exclude"
    if args.get("format") == "live":
        return _live_listeners(exclude)
    zone = get_config_timezone()
    today = datetime.now(zone).date()
    view = args.get("view", "reports" if args else "home")
    if view not in {"home", "reports", "shows", "compare", "live"}:
        abort(400, "Choose a valid analytics view.")
    if view == "live":
        return render_template("listener_report.html", view=view, exclude=exclude, zone=zone)
    period = args.get("period", "day" if "date" in args or args.get("format") == "csv" else "range")
    program = args.get("program", "")
    filters = {k: args[k] for k in DIMENSIONS if args.get(k)}
    grouping = args.get("group", "")
    if grouping and grouping not in GROUPS:
        abort(400, "Choose a valid report grouping.")
    try:
        default_anchor = today - timedelta(days=6) if period == "range" else today
        anchor = date.fromisoformat(args["date"]) if args.get("date") else default_anchor
        last = date.fromisoformat(args["end"]) if args.get("end") and period == "range" else today
        start, end = report_dates(period, anchor, last)
        days = (end - start).days + 1
        if days > 3660:
            raise ValueError("Choose a range of ten years or less.")
        options = dict(filters=filters, exclude=exclude, daily=view == "compare")
        report = listener_report(period, anchor, zone, program, last=last, **options)
        reports = [("Current", start, end, report)]
        changes = []
        chart_compare = []
        baseline_start = None
        if view == "compare":
            baseline_start = (date.fromisoformat(args["baseline"]) if args.get("baseline")
                              else start - timedelta(days=days))
            baseline_end = baseline_start + timedelta(days=days - 1)
            baseline = listener_report("range", baseline_start, zone, program, last=baseline_end, **options)
            reports.append(("Baseline", baseline_start, baseline_end, baseline))
            changes = comparison_rows(report, baseline)
            for offset in range(days):
                day = (start + timedelta(days=offset)).isoformat()
                other = (baseline_start + timedelta(days=offset)).isoformat()
                chart_compare.append([day, report["groups"]["Trend"].get(day), other, baseline["groups"]["Trend"].get(other)])
            report["programs"] = sorted(set(report["programs"]) | set(baseline["programs"]))
            for k in DIMENSIONS:
                report["options"][k] = sorted(set(report["options"][k]) | set(baseline["options"][k]))
    except (ValueError, OverflowError):
        abort(400, "Choose valid dates in chronological order within a ten-year range.")
    if args.get("format") == "csv":
        return _listener_csv(period, anchor, zone, program, filters, exclude, reports, changes, grouping)
    return render_template("listener_report.html", report=report, zone=zone, period=period, view=view,
                           anchor=anchor, start=start, end=end, program=program, filters=filters,
                           dimensions=DIMENSIONS, groups=GROUPS, grouping=grouping, exclude=exclude,
                           reports=reports, changes=changes, chart_compare=chart_compare,
                           timeline=trend_labels(period, start, end, zone) if view != "compare" else [],
                           baseline_input=args.get("baseline", ""))


@main_bp.post('/dashboard/barix/restart')
@admin_required
def manual_barix_restart():
    result = restart_instreamer(reason="manual_dashboard_restart", force=True)
    record_failure(
        "barix_manual_restart",
        reason=f"{result.status}: {result.message}",
        restarted=result.accepted,
    )
    flash(result.message, "success" if result.accepted else "danger")
    return redirect(url_for("main.dashboard"))


@main_bp.route("/api-docs")
@admin_required
def api_docs_page():
    return render_template("api_docs.html")


@main_bp.route("/dj/status")
def dj_status_page():
    """Public DJ status screen."""
    return render_template("dj_status.html")


@main_bp.route('/schedule/grid')
def schedule_grid():
    return render_template('schedule_grid.html')


@main_bp.route('/schedule/ical')
def schedule_ical():
    shows = Show.query.order_by(Show.days_of_week, Show.start_time).all()
    tz = get_config_timezone_name()
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"X-WR-TIMEZONE:{tz}",
    ]
    for show in shows:
        days = [d.strip() for d in (show.days_of_week or "").split(',') if d.strip()]
        for day in days:
            uid = f"show-{show.id}-{day}@rams"
            dtstart = f"{show.start_time.strftime('%H%M%S')}"
            dtend = f"{show.end_time.strftime('%H%M%S')}"
            lines.extend([
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"SUMMARY:{show.show_name or (show.host_first_name + ' ' + show.host_last_name)}",
                f"RRULE:FREQ=WEEKLY;BYDAY={day.upper()};UNTIL={show.end_date.strftime('%Y%m%dT%H%M%SZ')}",
                f"DTSTART;TZID={tz}:{show.start_date.strftime('%Y%m%d')}T{dtstart}",
                f"DTEND;TZID={tz}:{show.start_date.strftime('%Y%m%d')}T{dtend}",
                "END:VEVENT",
            ])
    lines.append("END:VCALENDAR")
    ical = "\r\n".join(lines)
    return current_app.response_class(ical, mimetype="text/calendar")
