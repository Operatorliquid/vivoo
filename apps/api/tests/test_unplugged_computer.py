"""No match starts while the club computer runs on a low battery (under 30%).

A notebook on battery slows itself down until the gesture AI is useless
(3 FPS once Windows turns its battery saver on at 20%) and then switches off
in the middle of the match. The computer says how it is powered in every
report, so the platform can hold the start and tell people to plug it in.
"""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from main import app
from services.store import AGENT_POWER_FRESH, store


client = TestClient(app)
AGENT = {'Authorization': 'Bearer courtvision-local-agent'}
PLAYER = {'display_name': 'Martín', 'phone_e164': '+5491155550118', 'recording_consent': True, 'messaging_consent': True}


def _owner() -> dict[str, str]:
    login = client.post('/auth/login', json={'email': 'owner@courtvision.local', 'password': 'courtvision-demo'})
    return {'Authorization': f"Bearer {login.json()['access_token']}"}


def _report(power: dict[str, object] | None, **more: object) -> None:
    health: dict[str, object] = {'cpu_percent': 40.0}
    if power is not None:
        health['power'] = power
    response = client.post('/agent/heartbeat', json={
        'device_id': 'CV-PTZ-002', 'observed_at': datetime.now(timezone.utc).isoformat(),
        'camera_status': 'online', 'agent_version': '0.9.21', 'health': health, **more,
    }, headers=AGENT)
    assert response.status_code == 204


def _camera() -> dict[str, object]:
    return next(item for item in store.cameras if item['serial_number'] == 'CV-PTZ-002')


def _start(key: str):
    return client.post('/public/fields/demo-field-02/sessions', json=PLAYER, headers={'Idempotency-Key': key})


def _end_matches() -> None:
    for session in store.sessions.values():
        if session.ended_at is None and session.field_slug == 'field-02':
            session.ended_at = datetime.now(timezone.utc)


def test_the_qr_does_not_start_a_match_on_battery_and_does_once_plugged_in() -> None:
    _end_matches()
    _report({'on_battery': True, 'battery_percent': 28, 'battery_saver': False})
    context = client.get('/public/fields/demo-field-02').json()
    assert context['computer_on_battery'] is True and context['computer_battery_low'] is True
    held = _start('unplugged-01')
    assert held.status_code == 409 and 'poca batería' in held.json()['detail']

    _report({'on_battery': False, 'battery_percent': 29, 'battery_saver': False})
    assert client.get('/public/fields/demo-field-02').json()['computer_on_battery'] is False
    assert _start('unplugged-01').status_code == 201
    _end_matches()


def test_the_club_sees_the_power_of_its_computer_and_cannot_start_either() -> None:
    _end_matches()
    _report({'on_battery': True, 'battery_percent': 21, 'battery_saver': False})
    headers = _owner()
    field = next(item for item in client.get('/owner/fields', headers=headers).json()['items'] if item['id'] == 'field-02')
    assert field['camera']['power'] == {'on_battery': True, 'battery_percent': 21}
    assert 'agent_power' not in field['camera']
    held = client.post('/owner/fields/field-02/recording/start', headers=headers)
    assert held.status_code == 409 and 'Enchufá' in held.json()['detail']

    _report({'on_battery': False, 'battery_percent': 62, 'battery_saver': False})
    assert client.post('/owner/fields/field-02/recording/start', headers=headers).status_code == 200
    _end_matches()


def test_a_match_being_played_is_not_cut_when_the_charger_comes_out() -> None:
    _end_matches()
    _report({'on_battery': False, 'battery_percent': 90, 'battery_saver': False})
    started = _start('unplugged-02')
    assert started.status_code == 201
    _report({'on_battery': True, 'battery_percent': 25, 'battery_saver': False})
    context = client.get('/public/fields/demo-field-02').json()
    assert context['active_session_id'] == started.json()['session_id'] and context['computer_battery_low'] is True
    # The same scan sent again (a retry on a bad connection) still answers.
    assert _start('unplugged-02').status_code == 201
    # A team-mate can still join the match being played.
    joined = client.post(f"/public/sessions/{started.json()['session_token']}/players", json={
        **PLAYER, 'display_name': 'Juan', 'phone_e164': '+5491155550119',
    }, headers={'Idempotency-Key': 'unplugged-02-mate'})
    assert joined.status_code == 201
    # A new match on top of it has to wait for the charger.
    assert _start('unplugged-03').status_code == 409
    _end_matches()
    _report({'on_battery': False, 'battery_percent': 88, 'battery_saver': False})


def test_what_is_not_known_never_blocks_a_match() -> None:
    _end_matches()
    camera = _camera()
    # A computer without a battery (or an older app) says nothing about power.
    _report(None)
    assert camera['agent_power'] is None
    assert client.get('/public/fields/demo-field-02').json()['computer_on_battery'] is False

    # It said "on battery" and then stopped saying anything for too long:
    # the last word is no longer believed.
    _report({'on_battery': True, 'battery_percent': 12, 'battery_saver': False})
    camera['agent_power']['at'] = (datetime.now(timezone.utc) - AGENT_POWER_FRESH - timedelta(seconds=5)).isoformat()
    assert store._computer_power(camera) is None
    assert client.get('/public/fields/demo-field-02').json()['computer_battery_low'] is False

    # A report without the health part keeps what was last said.
    _report({'on_battery': True, 'battery_percent': 12, 'battery_saver': False})
    response = client.post('/agent/heartbeat', json={
        'device_id': 'CV-PTZ-002', 'observed_at': datetime.now(timezone.utc).isoformat(),
        'camera_status': 'online', 'agent_version': '0.9.21',
    }, headers=AGENT)
    assert response.status_code == 204 and store._computer_unplugged(camera) is True
    _report({'on_battery': False, 'battery_percent': 41, 'battery_saver': False})


def test_on_battery_with_charge_left_the_club_keeps_playing() -> None:
    """Garza (21 Dec 2026): over 50% it works and warns; under 30% it stops until plugged in."""
    _end_matches()
    for percent in (90, 50, 30):
        _report({'on_battery': True, 'battery_percent': percent, 'battery_saver': False})
        context = client.get('/public/fields/demo-field-02').json()
        assert context['computer_on_battery'] is True and context['computer_battery_low'] is False
        started = _start(f'battery-{percent}')
        assert started.status_code == 201, percent
        _end_matches()
    _report({'on_battery': True, 'battery_percent': 29, 'battery_saver': False})
    assert _start('battery-29').status_code == 409
    # On battery without a level said: never blocked.
    _report({'on_battery': True, 'battery_saver': False})
    assert _start('battery-unknown').status_code == 201
    _end_matches()
    _report({'on_battery': False, 'battery_percent': 40, 'battery_saver': False})
