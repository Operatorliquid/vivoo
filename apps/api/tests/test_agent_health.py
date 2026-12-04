from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from main import app
from services import health_log as health_module
from services.health_log import HealthLog, clean_health, describe_duration, explain_silence
from services.store import store


client = TestClient(app)
AGENT = {'Authorization': 'Bearer courtvision-local-agent'}
NOW = datetime(2026, 12, 3, 20, 55, tzinfo=timezone.utc)
SILENT_SINCE = NOW - timedelta(minutes=42)


def _health(**changes: object) -> dict[str, object]:
    return {
        'cpu_model': 'Intel(R) Core(TM) i5-8250U', 'cpu_cores': 8, 'cpu_percent': 61.5,
        'agent_uptime_seconds': 30_000, 'system_uptime_seconds': 90_000,
        'camera_connect_ms': 3.1, 'stall_count': 0, 'stalls': [], 'power_events': [], **changes,
    }


def test_a_suspended_computer_is_told_apart_from_a_cut_connection() -> None:
    frozen = _health(stalls=[{'at': (SILENT_SINCE + timedelta(seconds=8)).isoformat(), 'seconds': 2510}])
    assert explain_silence(SILENT_SINCE, NOW, frozen)[0] == 'suspended'
    by_windows = _health(
        stalls=[{'at': SILENT_SINCE.isoformat(), 'seconds': 2500}],
        power_events=[{'type': 'suspend', 'at': SILENT_SINCE.isoformat()}, {'type': 'resume', 'at': NOW.isoformat()}],
    )
    cause, detail = explain_silence(SILENT_SINCE, NOW, by_windows)
    assert cause == 'suspended' and 'Windows suspendió' in detail
    assert explain_silence(SILENT_SINCE, NOW, _health())[0] == 'offline'
    assert explain_silence(SILENT_SINCE, NOW, _health(agent_uptime_seconds=40))[0] == 'closed'
    assert explain_silence(SILENT_SINCE, NOW, _health(agent_uptime_seconds=40, system_uptime_seconds=90))[0] == 'restarted'
    # An old stall says nothing about this silence; neither does an older app.
    old = _health(stalls=[{'at': (SILENT_SINCE - timedelta(hours=5)).isoformat(), 'seconds': 4000}])
    assert explain_silence(SILENT_SINCE, NOW, old)[0] == 'offline'
    assert explain_silence(SILENT_SINCE, NOW, None) is None


def test_durations_read_naturally() -> None:
    assert describe_duration(42 * 60) == '42 min'
    assert describe_duration(2 * 3600) == '2 h'
    assert describe_duration(2 * 3600 + 300) == '2 h 5 min'


def test_an_oversized_or_odd_health_report_is_ignored() -> None:
    assert clean_health({'cpu_percent': 12}) == {'cpu_percent': 12}
    assert clean_health({'blob': 'x' * 20_000}) is None
    assert clean_health(['not', 'a', 'report']) is None


def test_health_history_keeps_a_sample_per_minute_and_every_event(tmp_path: Path) -> None:
    log = HealthLog(tmp_path)
    assert log.record('cam-1', {'health': {'cpu_percent': 40}}, NOW)
    assert not log.record('cam-1', {'health': {'cpu_percent': 41}}, NOW + timedelta(seconds=20))
    assert log.record('cam-1', {'event': 'silence', 'cause': 'suspended'}, NOW + timedelta(seconds=25), force=True)
    assert log.record('cam-1', {'health': {'cpu_percent': 43}}, NOW + timedelta(seconds=90))
    entries = log.read('cam-1', NOW - timedelta(hours=1))
    assert [entry.get('event') for entry in entries] == [None, 'silence', None]
    assert log.read('cam-1', NOW + timedelta(minutes=1))[0]['health'] == {'cpu_percent': 43}
    assert log.read('../other', NOW - timedelta(hours=1)) == []


def test_heartbeat_with_health_explains_a_silence_in_the_activity(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(health_module.health_log, '_root', tmp_path)
    monkeypatch.setattr(health_module.health_log, '_last_sample', {})
    camera = next(item for item in store.cameras if item['serial_number'] == 'CV-PTZ-002')
    silent_since = datetime.now(timezone.utc) - timedelta(minutes=42)
    camera['agent_last_seen_at'] = silent_since.isoformat()
    payload = {
        'device_id': 'CV-PTZ-002', 'observed_at': datetime.now(timezone.utc).isoformat(),
        'camera_status': 'online', 'agent_version': '0.9.17',
        'health': _health(stalls=[{'at': silent_since.isoformat(), 'seconds': 2500}]),
    }
    assert client.post('/agent/heartbeat', json=payload, headers=AGENT).status_code == 204
    assert camera['agent_health']['cpu_model'].startswith('Intel')
    event = next(item for item in store.activity_events if item['id'].startswith(f"camera-silence:{camera['id']}"))
    assert event['title'] == 'La computadora del club estuvo 42 min sin conexión'
    assert 'suspendida' in event['detail'] and event['status'] == 'error'
    entries = health_module.health_log.read(str(camera['id']), silent_since - timedelta(minutes=1))
    assert [entry.get('event') for entry in entries] == ['silence', None]
    assert entries[1]['health']['cpu_percent'] == 61.5
    # The next heartbeat arrives on time: nothing new to tell.
    before = len(store.activity_events)
    assert client.post('/agent/heartbeat', json=payload, headers=AGENT).status_code == 204
    assert len(store.activity_events) == before


def test_heartbeat_without_health_still_works() -> None:
    response = client.post('/agent/heartbeat', json={
        'device_id': 'CV-PTZ-002', 'observed_at': '2026-08-07T21:00:00Z',
        'camera_status': 'online', 'agent_version': '0.9.16',
    }, headers=AGENT)
    assert response.status_code == 204


def test_a_silent_computer_is_not_shown_as_a_camera_without_signal() -> None:
    camera = next(item for item in store.cameras if item['serial_number'] == 'CV-PTZ-002')
    field = next(item for item in store.fields if item['id'] == camera['field_id'])
    beat = {'device_id': 'CV-PTZ-002', 'observed_at': datetime.now(timezone.utc).isoformat(), 'agent_version': '0.9.18'}

    assert client.post('/agent/heartbeat', json={**beat, 'camera_status': 'online'}, headers=AGENT).status_code == 204
    view = store._field_view(field)
    assert view['camera_status'] == 'live' and view['camera_offline_reason'] is None

    # The computer reports fine, and says the camera does not answer.
    assert client.post('/agent/heartbeat', json={**beat, 'camera_status': 'offline'}, headers=AGENT).status_code == 204
    view = store._field_view(field)
    assert view['camera_status'] == 'offline' and view['camera_offline_reason'] == 'camera'

    # The club app was opened a moment ago and is still connecting the camera.
    assert client.post('/agent/heartbeat', json={**beat, 'camera_status': 'offline', 'health': {'agent_uptime_seconds': 20}}, headers=AGENT).status_code == 204
    assert store._field_view(field)['camera_offline_reason'] == 'starting'
    assert client.post('/agent/heartbeat', json={**beat, 'camera_status': 'offline', 'health': {'agent_uptime_seconds': 900}}, headers=AGENT).status_code == 204
    assert store._field_view(field)['camera_offline_reason'] == 'camera'

    # The computer itself went quiet while the camera was fine.
    assert client.post('/agent/heartbeat', json={**beat, 'camera_status': 'online'}, headers=AGENT).status_code == 204
    camera['agent_last_seen_at'] = (datetime.now(timezone.utc) - timedelta(minutes=4)).isoformat()
    view = store._field_view(field)
    assert view['camera_status'] == 'offline' and view['camera_offline_reason'] == 'computer'
    camera['agent_last_seen_at'] = datetime.now(timezone.utc).isoformat()
