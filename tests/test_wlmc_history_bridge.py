"""Fixture-only history transport tests. No requests to the live automation PC."""
import base64
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import hmac
import json
from contextlib import contextmanager

import pytest

from app.models import db, StationLogEvent, StationLogImport, StationLogArchive, StationLogSubmission
from app.services import radiodj_history as history, station_log as logs
from app.services import wlmc_history_bridge as bridge
from test_station_log import app, row, connect


def wire(record):
    return json.loads(json.dumps(record, default=str))


class FakeBridge:
    def __init__(self, records):
        self.records = [wire(r) for r in records]
        self.calls = []
        self.change = None
        self.missing = []
        self.fail_at = None

    def get(self, **query):
        self.calls.append(dict(query))
        if len(self.calls) == self.fail_at:
            raise bridge.BridgeError("Fixture response signature invalid")
        after, limit = query["after_id"], query["limit"]
        all_rows = sorted(self.records, key=lambda r: r["ID"])
        maximum = max((r["ID"] for r in all_rows), default=None)
        minimum = min((r["ID"] for r in all_rows), default=None)
        high = min(maximum or 0, query.get("through_id", maximum or 0))
        anchor = next((r for r in all_rows if r["ID"] == after), None)
        selected = [r for r in all_rows if after < r["ID"] <= high
                    and query.get("from", "0001-01-01") <= r["date_played"][:10]
                    < query.get("to", "9999-12-31")]
        page = dict(rows=selected[:limit], next_after_id=selected[min(len(selected), limit)-1]["ID"] if selected else after,
            has_more=len(selected) > limit, through_id=high, max_id=maximum, min_id=minimum,
            oldest_available=min((r["date_played"] for r in all_rows), default=None), anchor=anchor,
            missing_fields=list(self.missing), timezone="America/New_York",
            checkpoint_missing=bool(after and anchor is None), ids_reversed=maximum is not None and maximum < after)
        for item in page["rows"] + ([anchor] if anchor else []):
            for key in self.missing:
                item[key] = None
        result = json.loads(json.dumps(page))
        return self.change(result, len(self.calls)) if self.change else result


def use_bridge(app, monkeypatch, records):
    api = FakeBridge(records)
    app.config.update(RADIODJ_HISTORY_TRANSPORT="bridge", RADIODJ_SQL_ENABLED=False)
    monkeypatch.setattr(history, "connect_bridge", lambda: api)
    return api


def checkpoint():
    return db.session.get(StationLogImport, history.source_name())


def playback():
    return StationLogEvent.query.filter_by(event_type="playback")


def test_transport_precedence_and_no_sql_fallback(app, monkeypatch):
    monkeypatch.setattr(history, "connect_history", lambda: pytest.fail("unexpected SQL fallback"))
    app.config.update(RADIODJ_HISTORY_TRANSPORT="disabled", RADIODJ_SQL_ENABLED=True)
    assert history.import_history()["status"] == "disabled"
    assert checkpoint() is None
    app.config["RADIODJ_HISTORY_TRANSPORT"] = "typo"
    with pytest.raises(history.HistoryImportError, match="Invalid"):
        history.import_history()
    api = use_bridge(app, monkeypatch, [row(1)])
    api.fail_at = 1
    with pytest.raises(history.HistoryImportError, match="signature"):
        history.import_history()
    assert checkpoint().last_id == 0


def test_sample_preview_two_pages_and_repeat_legacy_anchor(app, monkeypatch):
    sample = [
        row(349454, "2026-10-02 10:00:59"),
        row(409497, "2026-12-31 01:06:36", duration=Decimal("164.4133300")),
        row(409498, "2026-12-31 01:07:00", artist="Cour De Pirate", duration=Decimal("164.41333"), isrc="CAD431506206"),
        row(409499, "2026-12-31 01:10:00", song_type=1, title="Imaging"),
        row(409500, "2026-12-31 01:10:05", isrc=""),
        row(409501, "2026-12-31 01:15:00", song_type=3, title="PSA"),
        row(409502, "2026-12-31 01:15:30"),
        row(409503, "2026-12-31 01:17:00"),
        row(409710, "2026-12-31 10:00:00"),
    ]
    connect(monkeypatch, sample[:2])
    history.import_history()
    old = checkpoint().last_fingerprint
    api = use_bridge(app, monkeypatch, sample)
    api.records[1]["duration"] = "164.41333"
    api.records[1]["date_played"] += ".000000"
    result = history.preview_bridge()
    assert result["status"] == "ok" and result["counts"] == [3, 3]
    assert result["after_id"] == 409497 and result["next_after_id"] == 409500
    assert result["second_next_after_id"] == 409503 and result["through_id"] == 409710
    assert result["min_id"] == 349454 and result["oldest_available"] == "2026-10-02 10:00:59"
    assert [q.get("through_id") for q in api.calls] == [None, 409710, 409710]
    assert checkpoint().last_id == 409497 and checkpoint().last_fingerprint == old
    assert playback().count() == 2
    result = history.import_history()
    assert result["imported"] == 7 and checkpoint().generation == 1
    assert history.import_history()["imported"] == 0
    assert playback().count() == 9
    item = playback().filter_by(source_id="1:409498").one()
    assert item.artist == "Cour De Pirate" and item.isrc == "CAD431506206"
    assert item.details["duration"] == "164.41333"
    assert playback().filter_by(source_id="1:409499").one().details["song_type"] == 1
    assert playback().filter_by(source_id="1:409500").one().isrc == ""
    # Switch back to SQL using the same logical source and canonical bridge checkpoint.
    app.config["RADIODJ_HISTORY_TRANSPORT"] = "sql"
    connect(monkeypatch, sample)
    assert history.import_history()["imported"] == 0


def test_preview_no_state_and_not_enough_pages(app, monkeypatch):
    use_bridge(app, monkeypatch, [row(1)])
    assert history.preview_bridge()["status"] == "insufficient_rows_for_two_pages"
    assert checkpoint() is None and playback().count() == 0
    assert history.preview_bridge(two_pages=False)["status"] == "ok"


def test_bounded_pages_restarts_and_gaps(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(n) for n in (1, 3, 7, 11, 22)])
    app.config["RADIODJ_SQL_BATCH_SIZE"] = 2
    assert history.import_history(max_pages=1)["backlog"]
    assert checkpoint().last_id == 3
    assert history.import_history(max_pages=1)["imported"] == 2
    assert checkpoint().last_id == 11
    assert not history.import_history(max_pages=1)["backlog"]
    assert checkpoint().last_id == 22 and playback().count() == 5
    assert history.import_history()["imported"] == 0


def test_failed_page_atomicity_and_no_checkpoint_advance(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(n) for n in range(1, 6)])
    api.fail_at = 2
    with pytest.raises(history.HistoryImportError, match="signature"):
        history.import_history()
    assert checkpoint().last_id == 2 and playback().count() == 2
    api.fail_at = None
    assert history.import_history()["imported"] == 3
    assert playback().count() == 5


@pytest.mark.parametrize("change", ["changed_anchor", "cursor", "empty", "reversed", "expired", "schema"])
def test_checkpoint_review_failures(app, monkeypatch, change):
    api = use_bridge(app, monkeypatch, [row(1), row(2), row(3)])
    history.import_history(max_pages=1)
    before = checkpoint().last_id
    if change == "empty":
        api.records.clear()
    elif change == "reversed":
        api.records = [wire(row(1))]
    elif change == "expired":
        api.records = [wire(row(3))]
    elif change == "changed_anchor":
        api.records[1]["artist"] = "Wrong artist"
    elif change == "cursor":
        api.change = lambda p, n: dict(p, next_after_id=999)
    elif change == "schema":
        api.missing = ["ID"]
    with pytest.raises(history.HistoryImportError):
        history.import_history()
    assert checkpoint().last_id == before and checkpoint().needs_reset
    assert playback().count() == 2


def test_missing_isrc_and_invalid_row(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(1), row(2)])
    api.missing = ["isrc"]
    history.import_history()
    assert "isrc" in checkpoint().coverage_warning
    assert all(item.isrc is None for item in playback().all())
    api.records.append(wire(row(3, duration="invalid")))
    with pytest.raises(history.HistoryImportError):
        history.import_history()
    assert checkpoint().last_id == 2


def test_reset_partial_day_skip_cursor_and_dst(app, monkeypatch):
    # Exact coverage start is UTC 14:05; first page contains only older items.
    api = use_bridge(app, monkeypatch, [
        row(1, "2026-10-28 01:00:00"), row(2, "2026-10-28 09:59:59"),
        row(3, "2026-10-28 10:05:00"), row(4, "2026-11-01 01:30:00.123456")])
    state = history._state()
    state.generation, state.coverage_start = 2, datetime(2026, 10, 28, 14, 5)
    db.session.commit()
    assert history.import_history(max_pages=1)["imported"] == 0
    assert checkpoint().last_id == 2 and checkpoint().backlog
    assert history.import_history()["imported"] == 2
    assert playback().filter_by(source_id="2:4").one().details["timestamp_ambiguous"]
    assert history.import_history(day=date(2026,10,28))["imported"] == 0
    assert playback().count() == 2 and checkpoint().last_id == 4


def test_reconcile_archive_dj_and_manual_preserved(app, monkeypatch):
    day = date(2026, 10, 28)
    api = use_bridge(app, monkeypatch, [row(1), row(2, "2026-10-29 00:00:00")])
    history.import_history()
    manual = StationLogEvent(source="operator", source_id="note", event_type="operator_note",
                             occurred_at=datetime(2026,10,28,14,5), title="Manual")
    db.session.add(manual)
    db.session.commit()
    logs.save_submission(entries=[dict(time="10:05", title="DJ song", entry_type="music")],
        show_name="Show", dj="DJ", starts_at=datetime(2026,10,28,14), ends_at=datetime(2026,10,28,15))
    logs.archive_day(day)
    prior = checkpoint().last_id
    assert history.import_history(day=day)["imported"] == 0
    assert checkpoint().last_id == prior
    assert StationLogArchive.query.count() == 1
    api.records.append(wire(row(3, title="Late PSA", song_type=3)))
    assert history.import_history(day=day)["imported"] == 1
    assert checkpoint().last_id == prior
    assert logs.archive_day(day).revision == 2
    assert history.import_history()["imported"] == 0
    assert StationLogSubmission.query.count() == 1
    assert StationLogEvent.query.filter_by(source="operator").count() == 1
    db.session.delete(playback().filter_by(source_id="1:1").one())
    db.session.commit()
    with pytest.raises(history.HistoryImportError, match="archived history row"):
        history.import_history(day=day)
    assert playback().filter_by(source_id="1:1").count() == 0


def test_day_incomplete_does_not_mark_reconciled_or_move_live_cursor(app, monkeypatch):
    use_bridge(app, monkeypatch, [row(1), row(2), row(3)])
    with pytest.raises(history.HistoryImportError, match="batch limit"):
        history.import_history(day=date(2026,10,28), max_pages=1)
    assert checkpoint().last_id == 0 and checkpoint().last_reconciled_day is None
    assert history.import_history(day=date(2026,10,28))["imported"] == 1
    assert checkpoint().last_reconciled_day == date(2026,10,28)


def test_lock_is_same_as_sql_and_read_only_preview(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(1)])
    held = []
    real_get = api.get
    @contextmanager
    def lock(name):
        assert name == "station-log-sql"
        held.append(name)
        try:
            yield {}
        finally:
            held.pop()
    monkeypatch.setattr(history, "locked_state", lock)
    monkeypatch.setattr(api, "get", lambda **q: (held and real_get(**q)) or pytest.fail("missing lock"))
    history.import_history()
    assert not held


def test_full_evidence_comparison_null_empty_and_decimal_precision():
    a = row(1, duration=Decimal("164.4133300"), artist=None)
    b = wire(a)
    b["date_played"] += ".000000"
    b["duration"] = "164.41333"
    assert history._canonical_fingerprint(a) == history._canonical_fingerprint(b)
    b["artist"] = ""
    assert history._canonical_fingerprint(a) != history._canonical_fingerprint(b)
    b["artist"] = None
    b["duration"] = "164.413330000000000000000000000001"
    assert history._canonical_fingerprint(a) != history._canonical_fingerprint(b)


def test_signed_http_fixed_port_retry_and_unsigned_rejection(monkeypatch):
    key = b"k" * 32
    api = bridge.Bridge("192.0.2.5", base64.b64encode(key).decode())
    calls = []
    statuses = [503, 200]
    signed = True
    def mac(data):
        return base64.b64encode(hmac.digest(key, data, hashlib.sha256)).decode()
    class Response:
        def __init__(self, nonce):
            self.nonce = nonce
            self.status = statuses.pop(0)
        def read(self, limit):
            return b'{"rows":[]}'
        def getheader(self, name, default):
            assert name == "X-WLMC-Response"
            return mac(f"{self.nonce}\n{self.status}\n".encode() + self.read(0)) if signed else ""
    class Connection:
        def __init__(self, ip, port, timeout):
            assert ip == "192.0.2.5" and port == 4567
        def request(self, method, target, headers):
            assert method == "GET" and target == "/api/v1/history?after_id=1&limit=3"
            stamp, nonce = headers["X-WLMC-Time"], headers["X-WLMC-Nonce"]
            assert headers["X-WLMC-Signature"] == mac(f"GET\n{target}\n{stamp}\n{nonce}".encode())
            calls.append(nonce)
            self.nonce = nonce
        def getresponse(self):
            return Response(self.nonce)
        def close(self):
            pass
    monkeypatch.setattr(bridge.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(bridge.time, "sleep", lambda _: None)
    assert api.get(after_id=1, limit=3) == {"rows": []}
    assert len(set(calls)) == 2
    signed = False
    statuses.append(200)
    with pytest.raises(bridge.BridgeError, match="signature"):
        api.get(after_id=1, limit=3)
    signed = True
    statuses.append(302)
    with pytest.raises(bridge.BridgeError, match="HTTP 302"):
        api.get(after_id=1, limit=3)
    assert len(calls) == 4


def test_preview_cli_and_admin_connection_dont_expose_secret(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(i, title="PRIVATE ROW TITLE") for i in range(1, 8)])
    monkeypatch.setenv("WLMC_API_KEY", "a-secret-not-to-render")
    result = app.test_cli_runner().invoke(args=["station-log", "preview-bridge"])
    assert result.exit_code == 0 and "PRIVATE ROW TITLE" not in result.output
    assert checkpoint() is None
    client = app.test_client()
    with client.session_transaction() as s:
        s.update(authenticated=True, role="admin")
    page = client.get("/admin/station-log/connection")
    assert page.status_code == 200 and b"a-secret-not-to-render" not in page.data
    with client.session_transaction() as s:
        token = s["station_log_csrf"]
    result = client.post("/admin/station-log/connection/test", data={"csrf_token": token})
    assert result.status_code == 302
    assert checkpoint() is None
    assert len(api.calls) == 4


def test_day_backfill_verifies_live_anchor_before_inserting(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(1), row(2)])
    history.import_history()
    api.records = [wire(row(3, "2026-10-28 12:00:00"))]
    with pytest.raises(history.HistoryImportError, match="checkpoint"):
        history.import_history(day=date(2026,10,28))
    assert checkpoint().last_id == 2 and checkpoint().needs_reset
    assert playback().count() == 2


def test_resume_requires_verified_existing_anchor(app, monkeypatch):
    api = use_bridge(app, monkeypatch, [row(1), row(2)])
    history.import_history()
    saved = checkpoint().last_fingerprint
    api.records = [wire(row(1))]
    with pytest.raises(history.HistoryImportError):
        history.import_history()
    with pytest.raises(history.HistoryImportError):
        history.resume_bridge()
    api.records.append(wire(row(2)))
    history.resume_bridge()
    assert checkpoint().last_id == 2 and checkpoint().last_fingerprint == saved
    assert checkpoint().generation == 1 and not checkpoint().needs_reset
