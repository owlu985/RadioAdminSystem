from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import time

from flask import Flask, jsonify
import pytest

from app.routes import api
from app import scheduler
from app.services import studio_monitor, weather_alerts


@pytest.fixture
def app(monkeypatch, tmp_path):
    app = Flask(__name__)
    app.config.update(DATA_ROOT=str(tmp_path), SCHEDULE_TIMEZONE='America/New_York', TEMPEST_API_KEY='test')
    monkeypatch.setattr(studio_monitor, 'monitor_snapshot', lambda: {
        'alerts': [], 'radiodj': {'autodj': True, 'handshake_ok': True, 'playing': True, 'checked_at': time.time()}})
    monkeypatch.setattr(weather_alerts, 'weather_alert_snapshot', lambda: {'available': True, 'alerts': []})
    monkeypatch.setattr(api, '_RADIODJ_NOWPLAYING_CACHE', {})
    monkeypatch.setattr(scheduler, '_active_marathon', lambda: None)
    with app.app_context():
        with app.test_request_context('/api/studio/status'):
            yield app


def setup_automation(monkeypatch, item):
    api._RADIODJ_NOWPLAYING_CACHE.update(source_success_at=time.time(), current_item=item)
    monkeypatch.setattr(api, 'now_playing', lambda: jsonify(status='off_air'))
    monkeypatch.setattr(api, '_get_cached_radiodj_nowplaying', lambda **kwargs: None)
    monkeypatch.setattr(api, '_cover_url_for_track', lambda *args: '/cover')


def test_history_excludes_current_once_keeps_old_repeat(app, monkeypatch):
    item = {'artist': 'Artist', 'title': 'Current', 'is_music': True}
    setup_automation(monkeypatch, item)
    history = [dict(item, play_id=3), {'artist': 'Other', 'title': 'Previous', 'play_id': 2}, dict(item, play_id=1)]
    monkeypatch.setattr(api, 'recent_tracks', lambda **kw: jsonify(tracks=history))
    result = api.studio_status().get_json()['now']
    assert result['status'] == 'automation'
    assert [item['play_id'] for item in result['history']] == [2, 1]


def test_non_music_does_not_show_previous_song_as_current(app, monkeypatch):
    setup_automation(monkeypatch, {'title': 'Station ID', 'is_music': False})
    monkeypatch.setattr(api, 'recent_tracks', lambda **kw: jsonify(tracks=[{'title': 'Last Song', 'artist': 'Artist', 'play_id': 1}]))
    result = api.studio_status().get_json()['now']
    assert result['track'] is None
    assert len(result['history']) == 1


def test_stale_or_stopped_playback_hides_artwork(app, monkeypatch):
    setup_automation(monkeypatch, {'title': 'Old Song', 'is_music': True})
    api._RADIODJ_NOWPLAYING_CACHE['source_success_at'] = 0
    result = api.studio_status().get_json()['now']
    assert result['status'] == 'unknown' and result['track'] is None


def test_live_show_keeps_priority_and_tomorrow_is_not_next_show_today(app, monkeypatch):
    tomorrow = datetime.now(ZoneInfo('America/New_York')) + timedelta(days=1)
    monkeypatch.setattr(api, 'now_playing', lambda: jsonify(status='on_air', show={'name': 'Live Show'}, next_show={'window': {'start_at': tomorrow.isoformat()}}))
    monkeypatch.setattr(api, '_get_cached_radiodj_nowplaying', lambda **kwargs: pytest.fail('Live mode must not fetch music'))
    result = api.studio_status().get_json()['now']
    assert result['status'] == 'on_air' and result['next_show'] is None


def test_standby_poll_skips_now_playing_and_weather_until_marathon(app, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(studio_monitor, 'overnight_standby_allowed', lambda now: True)
    monkeypatch.setattr(api, 'get_current_show', lambda now: None)
    monkeypatch.setattr(api, 'now_playing', lambda: pytest.fail('standby polled now playing'))
    monkeypatch.setattr(weather_alerts, 'weather_alert_snapshot', lambda: pytest.fail('standby checked NWS'))
    with app.test_request_context('/api/studio/status?standby=1'):
        assert api.studio_status().get_json() == {'standby': True}
    monkeypatch.setattr(scheduler, '_active_marathon', lambda: SimpleNamespace(name='Marathon'))
    monkeypatch.setattr(api, 'now_playing', lambda: jsonify(status='off_air'))
    monkeypatch.setattr(api, '_get_cached_radiodj_nowplaying', lambda **kwargs: None)
    monkeypatch.setattr(weather_alerts, 'weather_alert_snapshot', lambda: {'available': True, 'alerts': []})
    with app.test_request_context('/api/studio/status?standby=1'):
        data = api.studio_status().get_json()
        assert not data['standby']
        assert data['now']['marathon']['name'] == 'Marathon'


def test_tempest_keeps_zero_degree_temperatures_and_conditions(app, monkeypatch):
    now = datetime(2026, 10, 28, 12, tzinfo=ZoneInfo('America/New_York')).timestamp()
    tomorrow = datetime(2026, 10, 29, tzinfo=ZoneInfo('America/New_York')).timestamp()
    monkeypatch.setattr(api.time, 'time', lambda: now)
    class Response:
        def raise_for_status(self): pass
        def json(self):
            return {'current_conditions': {'air_temperature': 0, 'conditions': 'Snow'},
                    'forecast': {'daily': [{'day_start_local': tomorrow, 'air_temp_high': 0, 'air_temp_low': -4, 'conditions': 'Light snow', 'precip_probability': 0}]}}
    monkeypatch.setattr(api.requests, 'get', lambda *args, **kwargs: Response())
    data = api.weather_tempest().get_json()
    assert data['current']['temp'] == 0
    assert data['next_days'][0] == {'day': 'Thu', 'date': '2026-10-29', 'high': 0, 'low': -4, 'condition': 'Light snow', 'icon': None, 'precip_probability': 0}
    assert data['current']['high'] is None  # Tomorrow must not become today's high.


@pytest.mark.parametrize('instant', ['2026-10-28T21:30:00-04:00', '2026-10-31T23:30:00-04:00', '2026-12-31T23:30:00-05:00'])
def test_tempest_separates_today_from_next_three_local_dates(app, monkeypatch, instant):
    now = datetime.fromisoformat(instant)
    today = now.date()
    zone = ZoneInfo('America/New_York')
    daily = [{
        'day_start_local': datetime.combine(today + timedelta(days=offset), datetime.min.time(), zone).timestamp(),
        'air_temp_high': 60 + offset, 'air_temp_low': 40 + offset,
        'conditions': 'Partly cloudy', 'precip_probability': offset * 20,
    } for offset in [3, 0, 1, -1, 2, 4]]

    class Response:
        def raise_for_status(self): pass
        def json(self):
            return {'current_conditions': {'air_temperature': 58, 'conditions': 'Cloudy'}, 'forecast': {'daily': daily}}

    monkeypatch.setattr(api.requests, 'get', lambda *args, **kwargs: Response())
    monkeypatch.setattr(api.time, 'time', lambda: now.timestamp())
    data = api.weather_tempest().get_json()
    assert data['current'] == {'temp': 58, 'condition': 'Cloudy', 'icon': None, 'high': 60, 'low': 40, 'precip_probability': 0}
    assert [day['date'] for day in data['next_days']] == [(today + timedelta(days=n)).isoformat() for n in [1, 2, 3]]
    assert [day['precip_probability'] for day in data['next_days']] == [20, 40, 60]


def test_tempest_future_only_forecast_and_missing_probability(app, monkeypatch):
    class Response:
        def raise_for_status(self): pass
        def json(self):
            return {'forecast': {'daily': [
                {'day': '2026-10-29', 'conditions': 'Sunny'},
                {'day': '2026-10-30', 'conditions': 'Rain'},
                {'day': '2026-10-31', 'conditions': 'Cloudy'},
                {'day': 'invalid'},
            ]}}

    monkeypatch.setattr(api.requests, 'get', lambda *args, **kwargs: Response())
    monkeypatch.setattr(api.time, 'time', lambda: datetime(2026, 10, 28, 16, tzinfo=ZoneInfo('UTC')).timestamp())
    data = api.weather_tempest().get_json()
    assert [day['day'] for day in data['next_days']] == ['Thu', 'Fri', 'Sat']
    assert data['next_days'][0]['precip_probability'] is None
    assert data['current']['high'] is None
