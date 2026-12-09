"""Skeletons sent by the club computer as training examples for the gesture judge."""
from datetime import datetime, timezone
import json
from pathlib import Path

from fastapi.testclient import TestClient

from main import app
from services.detector_presets import DETECTOR_PRESETS, validate_overrides
from services.gesture_samples import GestureSampleLog, gesture_samples

client = TestClient(app)
AGENT = {'Authorization': 'Bearer courtvision-local-agent'}


def sample(kind: str = 'doubt') -> dict:
    return {'kind': kind, 'at': 1796410000.5, 'center': [0.4, 0.3], 'body': 0.2, 'frames': [{'t': -0.5, 'k': [0.5] * 51}, {'t': 0.0, 'k': None}]}


def test_samples_are_kept_per_camera_and_day(tmp_path: Path) -> None:
    log = GestureSampleLog(tmp_path)
    now = datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc)
    kept = log.append('camera/../01', [sample(), sample('live'), 'not a sample', {'kind': 'x'}, {**sample(), 'frames': [{'k': [0.1] * 20000}]}], now)
    assert kept == 2                                   # malformed and oversized ones are left out
    files = list(tmp_path.glob('*/*.jsonl'))
    assert len(files) == 1 and files[0].name == '2026-12-04.jsonl' and '..' not in files[0].parent.name.replace('.._', '')
    lines = [json.loads(line) for line in files[0].read_text().splitlines()]
    assert [line['kind'] for line in lines] == ['doubt', 'live'] and lines[0]['received_at'].startswith('2026-12-04T19:00')


def test_the_agent_sends_its_examples(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gesture_samples, '_root', tmp_path)
    sent = client.post('/agent/gesture-samples', json={'device_id': 'CV-PTZ-002', 'samples': [sample(), sample('look')]}, headers=AGENT)
    assert sent.status_code == 204
    assert sum(len(path.read_text().splitlines()) for path in tmp_path.glob('*/*.jsonl')) == 2
    assert client.post('/agent/gesture-samples', json={'device_id': 'CV-PTZ-002', 'samples': []}, headers=AGENT).status_code == 422
    assert client.post('/agent/gesture-samples', json={'device_id': 'CV-PTZ-002', 'samples': [sample()]}).status_code in {401, 403}


def test_the_load_on_the_club_computer_is_set_from_the_platform() -> None:
    balanced = DETECTOR_PRESETS['balanced']
    assert (balanced['pose_detector_fps'], balanced['pose_inference_threads'], balanced['pose_engine']) == (15, 3, 1)
    assert balanced['gesture_samples'] is True
    assert balanced['pose_stream'] == 1          # the light stream when the camera has one (app 0.9.20+)
    assert balanced['gesture_repeat_seconds'] == 20.0      # arms up again this soon: the same celebration
    assert validate_overrides({'gesture_repeat_seconds': 38}) == {'gesture_repeat_seconds': 38.0}
    assert validate_overrides({'pose_stream': 0}) == {'pose_stream': 0}
    assert validate_overrides({'pose_engine': 2, 'pose_inference_threads': 0, 'gesture_samples': False}) == {
        'pose_engine': 2, 'pose_inference_threads': 0, 'gesture_samples': False,
    }
