"""Master-control fixtures only; no station connection or production command."""
import base64
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, time, timezone
import hashlib
import hmac
import json

import pytest

from test_station_log import app
from app.services import radiodj_master_control as control
from app.services import wlmc_history_bridge as bridge
from app.services.radiodj_control_protocol import (
    CommandRequest, OperatorContext, simulate_autodj_workflow,
)


class Clock:
    now = datetime(2026, 12, 31, 15, tzinfo=timezone.utc).timestamp()

    def __call__(self):
        return self.now

    def advance(self, seconds=15):
        self.now += seconds

    def stamp(self, offset=0):
        return datetime.fromtimestamp(self.now + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.1234567Z")


def context(now, **updates):
    return dict({"known": True, "observed": now, "live_show": False,
                 "scheduled_takeover": False, "marathon": False, "maintenance": False,
                 "recordings_paused": False}, **updates)


class FakeBridge:
    def __init__(self, clock):
        self.clock = clock
        self.count = 32
        self.calls = []
        self.overrides = {}
        self.errors = {}
        self.flags = dict(autodj=True, assisted=False, paused=False, input_open=False, has_player=True)

    def read(self, route):
        self.calls.append(route)
        if route in self.errors:
            raise self.errors[route]
        rows = [dict(index=i, id=42, title=["Cœur de pirate", "Station ID", "<script>"][i % 3],
                     artist="Élodie", song_type=[0, 1, 4][i % 3])
                for i in range(min(self.count, 50))]
        stamp = self.clock.stamp(-1)
        values = {
            "health": dict(version="0.1.1", listener=True, utc=stamp),
            "capabilities": dict(version="0.1.1", read_only=True, port=4567, history_limit=500,
                                 routes=list(control.ROUTES) + ["history", "unsupported-action"]),
            "provider": dict(available=True, version="2.0.0.0", database_tested=False),
            "status": dict(observed_utc=stamp, queue_count=self.count, **self.flags),
            "queue": dict(observed_utc=stamp, queue_count=self.count, queue=rows),
            "repair/status": dict(available=True, report=dict(observed_utc=stamp,
                mode="report-only", state="idle", incident="fixture", baseline_count=5,
                candidates=2, readable=1, approved_count=0, changed_this_scan=0)),
        }
        return self.overrides.get(route, values[route])


@pytest.fixture
def monitor(app):
    app.config.update(RADIODJ_MASTER_CONTROL_ENABLED=True, RADIODJ_EMPTY_QUEUE_WARNING_SECONDS=30)
    clock = Clock()
    api = FakeBridge(clock)
    cache = control.cache()
    def poll(**kwargs):
        cache.poll(clock=clock, client_factory=lambda timeout: api,
                   context_reader=kwargs.get("context_reader", context))
        return cache.view(clock())
    return clock, api, poll


def test_mixed_queue_repair_and_independent_evidence(app, monitor):
    clock, api, poll = monitor
    view = poll()
    sources = view["sources"]
    assert sources["health"]["data"]["listener"] is True
    assert sources["provider"]["data"]["database_tested"] is False
    assert "unsupported-action" not in sources["capabilities"]["data"]["routes"]
    assert sources["status"]["data"]["has_player"] is True
    rows = sources["queue"]["data"]["rows"]
    assert [r["index"] for r in rows] == list(range(32))
    assert [r["id"] for r in rows] == [42] * 32
    assert {r["song_type"] for r in rows} == {0, 1, 4}
    assert rows[0]["title"] == "Cœur de pirate"
    assert sources["repair/status"]["data"]["changed_this_scan"] == 0
    assert "09:59:59 AM EST" in sources["queue"]["observed"]
    assert view["queue_warning"]["state"] == "clear"
    assert view["remote_actions_available"] is False
    # Another WSGI worker reads the bounded process-shared state, not RadioDJ.
    assert control.MonitorCache().view(clock())["sources"]["queue"]["data"]["rows"] == rows
    calls = list(api.calls)
    for _ in range(20):
        control.cache().view(clock())
    assert api.calls == calls
    api.count = 64
    clock.advance()
    data = poll()["sources"]["queue"]["data"]
    assert data["queue_count"] == 64 and len(data["rows"]) == 50 and data["truncated"] and data["count_matches"]


def test_stale_invalid_and_disconnected_sources(app, monitor):
    clock, api, poll = monitor
    poll()
    api.errors["queue"] = bridge.BridgeError("DO NOT EXPOSE KEY", authenticated=False)
    clock.advance()
    view = poll()
    queue = view["sources"]["queue"]
    assert queue["state"] == "failed" and queue["authenticated"] is False and queue["data"] is None
    assert "DO NOT EXPOSE" not in json.dumps(view)
    assert view["sources"]["health"]["data"]["listener"] is True
    assert view["queue_warning"]["state"] == "unknown"
    clock.advance()
    api.errors["queue"] = OSError("secret")
    api.overrides["repair/status"] = dict(available=True, report=dict(observed_utc=clock.stamp(-91)))
    view = poll()
    assert view["sources"]["repair/status"]["state"] == "stale"
    assert view["sources"]["repair/status"]["data"] is None
    calls = api.calls.count("queue")
    clock.advance(10)
    poll()
    assert api.calls.count("queue") == calls
    clock.advance(150)
    view = control.cache().view(clock())
    assert view["sources"]["health"]["state"] == "stale"
    assert view["sources"]["status"]["data"] is None
    assert view["queue_warning"]["state"] == "unknown"


@pytest.mark.parametrize("guard", ["live_show", "scheduled_takeover", "marathon", "maintenance", "recordings_paused"])
def test_empty_queue_suppressed_for_station_context(app, monitor, guard):
    clock, api, poll = monitor
    api.count = 0
    for _ in range(5):
        view = poll(context_reader=lambda now: context(now, **{guard: True}))
        clock.advance()
        assert view["queue_warning"]["state"] == "suppressed"


@pytest.mark.parametrize("flag", ["assisted", "paused", "input_open"])
def test_empty_queue_suppressed_for_status(app, monitor, flag):
    clock, api, poll = monitor
    api.count = 0
    api.flags[flag] = True
    assert poll()["queue_warning"]["state"] == "suppressed"
    api.flags[flag] = False
    api.flags["autodj"] = False
    clock.advance()
    assert poll()["queue_warning"]["state"] == "suppressed"


def test_empty_warning_requires_advancing_consistent_observations(app, monitor):
    clock, api, poll = monitor
    api.count = 0
    assert poll()["queue_warning"]["state"] == "pending"
    assert control.cache().view(clock())["queue_warning"]["state"] == "pending"
    clock.advance()
    assert poll()["queue_warning"]["state"] == "pending"
    clock.advance()
    assert poll()["queue_warning"]["state"] == "warning"
    # Counts are independent and can differ; never treat this as verified empty.
    api.overrides["queue"] = dict(observed_utc=clock.stamp(), queue_count=1, queue=[])
    clock.advance()
    assert poll()["queue_warning"]["state"] == "unknown"
    del api.overrides["queue"]
    clock.advance()
    assert poll()["queue_warning"]["state"] == "pending"
    stamp = clock.stamp(-1)
    api.overrides["status"] = dict(observed_utc=stamp, queue_count=0, **api.flags)
    api.overrides["queue"] = dict(observed_utc=stamp, queue_count=0, queue=[])
    for _ in range(3):
        clock.advance()
        assert poll()["queue_warning"]["state"] != "warning"
    api.overrides["status"]["autodj"] = "false"
    clock.advance()
    view = poll()
    assert view["sources"]["status"]["state"] == "failed"
    assert view["sources"]["status"]["authenticated"] is True


def test_disabled_no_network_and_permissions(app, monitor, monkeypatch):
    clock, api, poll = monitor
    app.config["RADIODJ_MASTER_CONTROL_ENABLED"] = False
    assert not poll()["enabled"] and not api.calls
    app.config["RADIODJ_MASTER_CONTROL_ENABLED"] = True
    poll()
    monkeypatch.setattr(control.time, "time", clock)
    c = app.test_client()
    path = "/admin/radiodj-master-control"
    assert c.get(path).status_code == c.get(path + "/snapshot").status_code == 403
    with c.session_transaction() as s:
        s.update(authenticated=True, role="viewer", permissions=["RDJ:write"])
    assert c.get(path).status_code == 403
    with c.session_transaction() as s:
        s.update(permissions=["RDJ:read"])
    app.config["RADIODJ_MASTER_CONTROL_WRITES_ENABLED"] = True
    page = c.get(path)
    assert page.status_code == 200
    assert b"/admin/radiodj-master-control/snapshot" in page.data
    assert b"&lt;script&gt;" in page.data
    assert b"private, no-store" in page.headers["Cache-Control"].encode()
    response = c.get(path + "/snapshot")
    assert response.status_code == 200 and response.json["remote_actions_available"] is False
    assert response.headers["Cache-Control"] == "private, no-store"
    assert c.post(path + "/snapshot").status_code == 405
    assert len(api.calls) == len(control.ROUTES)


def test_metadata_and_audio_are_not_inferred_from_queue(app, monkeypatch):
    from app.routes import api
    clock = Clock()
    monkeypatch.setattr(api, "_RADIODJ_NOWPLAYING_CACHE", dict(
        payload={"title": "Previous music"}, current_item={"title": "Station ID", "artist": "WLMC", "is_music": False},
        source_success_at=clock(), error_until=None))
    assert control._local_now_playing(clock())["item"]["title"] == "Station ID"
    assert not control._local_now_playing(clock())["item"]["is_music"]
    api._RADIODJ_NOWPLAYING_CACHE["error_until"] = clock() + 30
    assert control._local_now_playing(clock())["item"] is None
    monkeypatch.setattr(control, "read_state", lambda name: dict(checked_at=clock(), playable=True, classification="dead_air"))
    assert "Code 02" in control._audio(clock())["audio"]
    assert control._audio(clock() + 200)["audio"] == "Unknown"


def test_signed_monitor_reads_allowlist_only(monkeypatch):
    key = b"k" * 32
    api = bridge.Bridge("192.0.2.5", base64.b64encode(key).decode(), timeout=2)
    calls = []
    statuses = [200, 200, 503, 200]
    signed = True
    def mac(value):
        return base64.b64encode(hmac.digest(key, value, hashlib.sha256)).decode()
    class Response:
        def __init__(self, nonce):
            self.nonce = nonce
            self.status = statuses.pop(0)
        def read(self, _):
            return b'{"listener":true}'
        def getheader(self, name, default):
            return mac(f"{self.nonce}\n{self.status}\n".encode() + self.read(0)) if signed else ""
    class Connection:
        def __init__(self, ip, port, timeout):
            assert (ip, port, timeout) == ("192.0.2.5", 4567, 2)
        def request(self, method, target, headers):
            assert method == "GET" and target in {"/api/v1/health", "/api/v1/queue"}
            stamp, self.nonce = headers["X-WLMC-Time"], headers["X-WLMC-Nonce"]
            assert headers["X-WLMC-Signature"] == mac(f"GET\n{target}\n{stamp}\n{self.nonce}".encode())
            calls.append(self.nonce)
        def getresponse(self):
            return Response(self.nonce)
        def close(self):
            pass
    monkeypatch.setattr(bridge.http.client, "HTTPConnection", Connection)
    assert api.read("health") == api.read("queue") == {"listener": True}
    with pytest.raises(bridge.BridgeError, match="503"):
        api.read("health")
    assert len(calls) == 3  # one attempt, not history retry semantics
    signed = False
    with pytest.raises(bridge.BridgeError) as error:
        api.read("queue")
    assert error.value.authenticated is False
    with pytest.raises(bridge.BridgeError):
        api.read("autodj")
    assert len(set(calls)) == len(calls) == 4


def test_fixture_only_desired_state_workflow(app):
    clock = Clock()
    class Adapter:
        sends = []
        reads = 0
        def read_state(self):
            self.reads += 1
            return dict(authenticated=True, observed=clock(), autodj=bool(self.sends),
                        assisted=False, paused=False, input_open=False)
        def send_desired_state(self, desired):
            self.sends.append(desired)
            clock.advance(1)
    class Audit:
        ids = set()
        events = []
        def reserve(self, request):
            if request.operation_id in self.ids:
                return False
            self.ids.add(request.operation_id)
            return True
        def record(self, request, outcome, message):
            self.events.append(outcome)
    adapter, audit = Adapter(), Audit()
    operator = OperatorContext(True, True, True, True)
    command = CommandRequest("test-1", "fixture", True, "Off-air fixture", True)
    def run(request=command, op=operator, schedule=lambda: context(clock())):
        return simulate_autodj_workflow(request, op, adapter=adapter, audit=audit,
            station_context=schedule, clock=clock, station_lock=nullcontext)
    for field in ("can_write", "valid_csrf", "feature_enabled", "contract_verified"):
        assert run(op=replace(operator, **{field: False}))["state"] == "blocked"
    assert run(replace(command, confirmed=False))["state"] == "blocked"
    assert run(replace(command, operation_id="live"), schedule=lambda: context(clock(), live_show=True))["state"] == "blocked"
    assert not adapter.sends
    assert run()["state"] == "verified"
    assert adapter.sends == [True]
    assert audit.events[-2:] == ["pending", "verified"]
    assert run()["state"] == "blocked"
    assert run(replace(command, operation_id="already"))["state"] == "verified"
    assert adapter.sends == [True]
    def lost_response(_):
        clock.advance(1)
        raise OSError("timeout")
    adapter.send_desired_state = lost_response
    assert run(replace(command, operation_id="lost", desired=False))["state"] == "unconfirmed"
    assert run(replace(command, operation_id="lost", desired=False))["state"] == "blocked"


def test_real_station_schedule_guards_and_scheduler_opt_in(app, monkeypatch):
    from app import scheduler, utils
    from app.models import db, Show, MarathonEvent, ShowRun
    clock = Clock()
    monkeypatch.setattr(utils, "recordings_paused", lambda: False)
    monkeypatch.setattr(scheduler, "ACTIVE_RECORDINGS", {})
    assert control._context_reason(control._station_context(clock()), clock()) is None
    show = Show(show_name="Test show", host_first_name="Alex", host_last_name="Smith",
                start_date=date(2026, 12, 31), end_date=date(2026, 12, 31),
                days_of_week="thu", start_time=time(10, 1), end_time=time(11))
    db.session.add(show)
    db.session.commit()
    assert control._station_context(clock())["scheduled_takeover"] is True
    clock.advance(120)
    assert control._station_context(clock())["live_show"] is True
    db.session.delete(show)
    db.session.commit()
    run = ShowRun(dj_first_name="Alex", dj_last_name="Smith", show_name="Test",
                  start_time=datetime(2026, 12, 31, 10), end_time=None)
    db.session.add(run)
    db.session.commit()
    assert control._station_context(clock())["live_show"] is True
    db.session.delete(run)
    db.session.commit()
    event = MarathonEvent(name="Test", safe_name="Test", start_time=datetime(2026,12,31,10),
                          end_time=datetime(2026,12,31,11), status="pending")
    db.session.add(event)
    db.session.commit()
    assert control._station_context(clock())["marathon"] is True
    event.canceled_at = datetime(2026,12,31,10)
    db.session.commit()
    assert control._station_context(clock())["marathon"] is False

    class Scheduler:
        jobs = []
        def add_job(self, fn, trigger, **kwargs):
            self.jobs.append((fn, trigger, kwargs))
    fake = Scheduler()
    monkeypatch.setattr(scheduler, "scheduler", fake)
    monkeypatch.setattr(scheduler, "flask_app", app)
    app.config["RADIODJ_MASTER_CONTROL_ENABLED"] = False
    scheduler.schedule_radiodj_master_control()
    assert not fake.jobs
    app.config["RADIODJ_MASTER_CONTROL_ENABLED"] = True
    scheduler.schedule_radiodj_master_control()
    assert len(fake.jobs) == 1 and fake.jobs[0][2]["max_instances"] == 1
    calls = []
    monkeypatch.setattr(control, "poll", lambda: calls.append("poll"))
    fake.jobs[0][0]()
    assert calls == ["poll"]


def test_independent_snapshot_times_and_unavailable_repair(app, monitor):
    clock, api, poll = monitor
    # v0.1.1 observations can be eleven seconds apart; both are independent.
    api.overrides["status"] = dict(observed_utc=clock.stamp(-12), queue_count=32, **api.flags)
    api.overrides["repair/status"] = {"available": False}
    view = poll()
    assert view["sources"]["status"]["observed"] != view["sources"]["queue"]["observed"]
    assert view["sources"]["repair/status"]["data"] == {"available": False}
    assert view["queue_warning"]["state"] == "clear"
    assert view["sources"]["queue"]["data"]["queue_count"] == 32
