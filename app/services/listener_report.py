from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone

from app.services.listener_store import samples


DIMENSIONS = {"client": "Client", "network": "Network", "country": "Country", "region": "State / province"}
GROUPS = ("Trend", "Time of day", "Programming", "Mode", *DIMENSIONS.values())
CRAWLERS = {"ClaudeBot (crawler)", "Other crawler"}


def report_dates(period, anchor, last=None):
    if period == "day":
        return anchor, anchor
    if period == "month":
        start = anchor.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    if period in {"year", "ytd"}:
        return date(anchor.year, 1, 1), date(anchor.year, 12, 31) if period == "year" else anchor
    if period == "range" and last and anchor <= last:
        return anchor, last
    raise ValueError("Choose a valid period and inclusive date range.")


def report_window(period, anchor, zone, last=None):
    start, end = report_dates(period, anchor, last)
    return [int(datetime.combine(day, time.min, zone).timestamp())
            for day in (start, end + timedelta(days=1))]


def trend_labels(period, start, end, zone):
    if start == end:
        lower, upper = report_window("day", start, zone)
        return [datetime.fromtimestamp(t, zone).strftime("%I %p %Z").lstrip("0")
                for t in range(lower, upper, 3600)]
    months = period in {"year", "ytd"} or (end - start).days > 92
    fmt = "%Y-%m" if months else "%Y-%m-%d"
    return list(dict.fromkeys((start + timedelta(days=i)).strftime(fmt)
                              for i in range((end - start).days + 1)))


def _row():
    return {"samples": 0, "total": 0, "peak": 0}


def _observe(row, count):
    row["samples"] += 1
    row["total"] += count
    row["peak"] = max(row["peak"], count)


def _legacy(item, filters, exclude):
    detail = item["detail"]
    if detail is None:
        if filters or exclude:
            return None
        return item["listeners"], {}, None
    clients = detail["clients"]
    if filters.keys() - {"client", "network"}:
        return None
    selected = {k: v for k, v in clients.items() if
                (not exclude or k not in CRAWLERS) and ("client" not in filters or k == filters["client"])}
    networks = {k: v for k, v in detail["networks"].items()
                if "network" not in filters or k == filters["network"]}
    total = item["listeners"]
    n_clients, n_networks = sum(selected.values()), sum(networks.values())
    # Legacy samples store two marginal distributions. Their intersection is
    # usable only when the upper and lower bounds agree.
    count = min(n_clients, n_networks)
    if count != max(0, n_clients + n_networks - total):
        return None
    groups = {}
    for group, counts, subtotal in (("Client", selected, n_clients), ("Network", networks, n_networks)):
        if not count:
            groups[group] = {}
        elif subtotal == count:
            groups[group] = counts
        elif len(counts) == 1:
            groups[group] = {next(iter(counts)): count}
    session = None
    if count == item["listeners"]:
        session = (detail["first_seen"], detail["age_seconds"], detail["age_count"])
    elif count == 0:
        session = (0, 0, 0)
    return count, groups, session


def _project(item, filters, exclude, options):
    detail = item["detail"] or {}
    if "buckets" not in detail:
        for key in ("client", "network"):
            options[key].update(detail.get(key + "s", {}))
        return _legacy(item, filters, exclude)
    groups = {group: Counter() for group in DIMENSIONS.values()}
    count = first_seen = seconds = ages = 0
    for client, network, country, region, n, new, age_sum, age_count in detail["buckets"]:
        labels = dict(client=client, network=network, country=country, region=region)
        for key, label in labels.items():
            options[key].add(label)
        if exclude and client in CRAWLERS or any(labels[k] != v for k, v in filters.items()):
            continue
        count += n
        first_seen += new
        seconds += age_sum
        ages += age_count
        for key, label in labels.items():
            groups[DIMENSIONS[key]][label] += n
    return count, groups, (first_seen, seconds, ages)


def listener_report(period, anchor, zone, selected="", *, last=None, filters=None, exclude=False,
                    daily=False):
    start, end = report_window(period, anchor, zone, last)
    first_day, last_day = report_dates(period, anchor, last)
    groups = {key: defaultdict(_row) for key in GROUPS}
    options = {key: set() for key in DIMENSIONS}
    denominators = Counter()
    summary = _row()
    programs = set()
    seen = detailed = session_samples = first_seen = age_seconds = age_count = 0
    if daily:
        fmt = "%Y-%m-%d"
    elif period == "day" or first_day == last_day:
        fmt = "%I %p %Z"
    elif period in {"year", "ytd"} or (last_day - first_day).days > 92:
        fmt = "%Y-%m"
    else:
        fmt = "%Y-%m-%d"
    for item in samples(start, end, detailed=True):
        mode = {"live_show": "Scheduled show", "automation": "Automation",
                "dead_air": "Dead air"}.get(item["state"], "Unknown")
        program = item["show"] or mode
        programs.add(program)
        if selected and selected != program:
            continue
        seen += 1
        projected = _project(item, filters or {}, exclude, options)
        if projected is None:
            continue
        count, breakdown, session = projected
        local = datetime.fromisoformat(item["ts"]).replace(tzinfo=timezone.utc).astimezone(zone)
        trend = local.strftime(fmt)
        if fmt.startswith("%I"):
            trend = trend.lstrip("0")
        hour = local.strftime("%I %p").lstrip("0")
        _observe(summary, count)
        for group, label in (("Trend", trend), ("Time of day", hour), ("Programming", program), ("Mode", mode)):
            _observe(groups[group][label], count)
        for group, counts in breakdown.items():
            denominators[group] += 1
            for label, value in counts.items():
                _observe(groups[group][label], value)
        detailed += item["detail"] is not None
        if session is not None:
            session_samples += 1
            first_seen += session[0]
            age_seconds += session[1]
            age_count += session[2]

    hours = [datetime(2000, 1, 1, h).strftime("%I %p").lstrip("0") for h in range(24)]
    groups["Time of day"] = {h: groups["Time of day"][h] for h in hours if h in groups["Time of day"]}
    for group, rows in groups.items():
        for row in rows.values():
            if group in denominators:
                row["samples"] = denominators[group]
            row["average"] = round(row["total"] / row["samples"], 2)
    return {"groups": groups, "programs": sorted(programs), "options": {k: sorted(v) for k, v in options.items()},
            "samples": summary["samples"], "skipped": seen - summary["samples"], "session_samples": session_samples,
            "average": round(summary["total"] / summary["samples"], 2) if summary["samples"] else None,
            "peak": summary["peak"] if summary["samples"] else None, "detailed": detailed,
            "first_seen": first_seen if session_samples else None,
            "mean_age": round(age_seconds / age_count / 60, 1) if age_count else None}


def comparison_rows(current, baseline):
    metrics = {"average": "Mean concurrent connections", "peak": "Peak connections",
               "first_seen": "First-seen connections", "mean_age": "Mean connected age (min)",
               "samples": "Samples"}
    rows = []
    for key, label in metrics.items():
        now, previous = current[key], baseline[key]
        delta = round(now - previous, 2) if now is not None and previous is not None else None
        percent = round(100 * delta / previous, 1) if delta is not None and previous else None
        rows.append(dict(label=label, current=now, baseline=previous, delta=delta, percent=percent))
    return rows
