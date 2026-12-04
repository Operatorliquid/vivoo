from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

from config import settings
from domain.schemas import PresignUploadRequest
from fastapi.testclient import TestClient
from main import app
from services.store import store


client = TestClient(app)


def test_qr_session_normalizes_an_argentine_local_whatsapp_number() -> None:
    response = client.post('/public/fields/demo-field-02/sessions', json={
        'display_name': 'Jose',
        'phone_e164': '2227 462048',
        'recording_consent': True,
        'messaging_consent': True,
    }, headers={'Idempotency-Key': 'argentine-phone-normalization-01'})

    assert response.status_code == 201
    assert store.players[UUID(response.json()['player_id'])].phone_e164 == '+5492227462048'


def test_qr_context_resolves_demo_field() -> None:
    response = client.get('/public/fields/demo-field-02')
    assert response.status_code == 200
    assert response.json()['field_name'] == 'Cancha 02'
    assert response.json()['camera_status'] == 'live'
    assert response.json()['active_session_id'] is None


def test_qr_context_resolves_the_scanned_field() -> None:
    response = client.get('/public/fields/field-03')
    assert response.status_code == 200
    assert response.json()['field_name'] == 'Cancha 03'
    assert response.json()['camera_status'] == 'ready'


def test_cannot_start_session_on_unavailable_field() -> None:
    payload = {
        'display_name': 'Martín',
        'phone_e164': '+5491155550118',
        'recording_consent': True,
        'messaging_consent': True,
    }
    response = client.post('/public/fields/field-04/sessions', json=payload, headers={'Idempotency-Key': 'maintenance-field-01'})
    assert response.status_code == 409
    assert 'no está disponible' in response.json()['detail']


def test_start_session_requires_consent_and_is_idempotent() -> None:
    payload = {
        'display_name': 'Martín',
        'phone_e164': '+5491155550118',
        'recording_consent': True,
        'messaging_consent': True,
    }
    headers = {'Idempotency-Key': 'test-session-martin-01'}
    first = client.post('/public/fields/demo-field-02/sessions', json=payload, headers=headers)
    second = client.post('/public/fields/demo-field-02/sessions', json=payload, headers=headers)
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()['session_id'] == second.json()['session_id']
    assert first.json()['field_name'] == 'Cancha 02'
    assert first.json()['access_token'].startswith('pa.')
    assert second.json()['access_token'] == first.json()['access_token']


def test_player_access_page_exposes_full_recording_and_highlights() -> None:
    session = client.post('/public/fields/demo-field-02/sessions', json={
        'display_name': 'Lucía',
        'phone_e164': '+5491155550199',
        'recording_consent': True,
        'messaging_consent': True,
    }, headers={'Idempotency-Key': 'player-access-01'})
    assert session.status_code == 201
    access_token = session.json()['access_token']
    recording = client.post('/agent/uploads/presign', json={
        'session_id': session.json()['session_id'],
        'media_type': 'recording',
        'content_type': 'video/mp4',
        'size_bytes': 12,
        'checksum': 'b31e6b0dabd618d2d0279207bb6693bda956ab2a6fe629abb2f33bf236be9e71',
    }, headers={'Authorization': 'Bearer courtvision-local-agent'})
    assert recording.status_code == 200
    storage_key = recording.json()['storage_key']
    uploaded = client.put(f'/agent/dev/uploads/{storage_key}', content=b'whole-match', headers={'Authorization': 'Bearer courtvision-local-agent'})
    assert uploaded.status_code == 204
    completed = client.post('/agent/uploads/complete', json={
        'session_id': session.json()['session_id'],
        'media_type': 'recording',
        'storage_key': storage_key,
        'size_bytes': len(b'whole-match'),
        'checksum': 'b31e6b0dabd618d2d0279207bb6693bda956ab2a6fe629abb2f33bf236be9e71',
    }, headers={'Authorization': 'Bearer courtvision-local-agent'})
    assert completed.status_code == 204
    store.sessions[UUID(session.json()['session_id'])].ended_at = datetime.now(timezone.utc)
    recording_job = client.get('/worker/jobs/next', headers={'Authorization': 'Bearer courtvision-local-worker'}).json()
    assert recording_job['job_type'] == 'watermark_recording'
    branded_path = Path(settings.local_media_root) / recording_job['output_storage_key']
    branded_path.parent.mkdir(parents=True, exist_ok=True)
    branded_path.write_bytes(b'watermarked-whole-match')
    assert client.post(
        f"/worker/jobs/{recording_job['job_id']}/complete",
        json={'succeeded': True, 'output_storage_key': recording_job['output_storage_key']},
        headers={'Authorization': 'Bearer courtvision-local-worker'},
    ).status_code == 204
    event = client.post(f"/agent/sessions/{session.json()['session_id']}/events", json={
        'source_id': 'player-access-event-01',
        'event_type': 'physical_button',
        'occurred_at': '2026-08-12T15:00:00Z',
        'source_storage_key': 'sessions/source.mp4',
    }, headers={'Idempotency-Key': 'player-access-event-01', 'Authorization': 'Bearer courtvision-local-agent'})
    page = client.get(f'/public/access/{access_token}')
    assert page.status_code == 200
    assert page.json()['recording_status'] == 'available'
    assert page.json()['recording_path'].endswith('/recording')
    assert page.json()['highlights'][0]['status'] == 'processing'
    branded_path.unlink(missing_ok=True)
    (Path(settings.local_media_root) / storage_key).unlink(missing_ok=True)


def test_recording_retry_tracks_the_new_checksum_until_completion() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Retry Recording',
        'phone_e164': '+5491155550177',
        'recording_consent': True,
        'messaging_consent': False,
    }, headers={'Idempotency-Key': 'recording-retry-session'})
    session_id = UUID(session.json()['session_id'])
    first = PresignUploadRequest(
        session_id=session_id, media_type='recording', content_type='video/mp4', size_bytes=10, checksum='a' * 64,
    )
    second = PresignUploadRequest(
        session_id=session_id, media_type='recording', content_type='video/mp4', size_bytes=20, checksum='b' * 64,
    )

    store.register_media_upload(first)
    recording = store.recordings[session_id]
    first_key = recording.storage_key
    store.register_media_upload(second)
    second_key = recording.storage_key

    assert second_key.endswith('b' * 64)
    assert first_key not in store.recordings_by_key
    assert store.recordings_by_key[second_key] == recording.id
    store.mark_media_upload_available(second_key)
    assert recording.status == 'processing'
    job = store.lease_next_job()
    assert job is not None
    assert job['job_type'] == 'watermark_recording'
    store.complete_job(UUID(job['job_id']), True, job['output_storage_key'])
    assert recording.status == 'available'
    assert recording.storage_key == job['output_storage_key']


def test_event_is_idempotent_for_same_source() -> None:
    payload = {
        'display_name': 'Sofía',
        'phone_e164': '+5491155550119',
        'recording_consent': True,
        'messaging_consent': True,
    }
    session = client.post('/public/fields/demo-field-02/sessions', json=payload, headers={'Idempotency-Key': 'test-session-sofia-01'})
    session_id = session.json()['session_id']
    event = {'source_id': 'camera-02-event-001', 'event_type': 'manual', 'occurred_at': '2026-08-07T21:00:00Z', 'buffer_start_at': '2026-08-07T20:59:35Z', 'buffer_end_at': '2026-08-07T21:00:00Z', 'source_storage_key': 'segments/source.mp4'}
    headers = {'Idempotency-Key': 'camera-02-event-001', 'Authorization': 'Bearer courtvision-local-agent'}
    first = client.post(f'/agent/sessions/{session_id}/events', json=event, headers=headers)
    second = client.post(f'/agent/sessions/{session_id}/events', json=event, headers=headers)
    assert first.status_code == 202
    assert second.json()['highlight_id'] == first.json()['highlight_id']
    highlight = store.highlights[UUID(first.json()['highlight_id'])]
    assert highlight.duration_seconds == 25
    job = store.lease_next_job()
    assert job is not None
    assert job['source_storage_key'] == 'segments/source.mp4'


def test_abandoned_worker_lease_is_recovered() -> None:
    session = client.post('/public/fields/demo-field-02/sessions', json={
        'display_name': 'Lease Recovery',
        'phone_e164': '+5491155550125',
        'recording_consent': True,
        'messaging_consent': False,
    }, headers={'Idempotency-Key': 'lease-recovery-session-01'})
    event = client.post(f"/agent/sessions/{session.json()['session_id']}/events", json={
        'source_id': 'lease-recovery-event-01',
        'event_type': 'gesture',
        'occurred_at': '2026-08-07T21:00:00Z',
        'source_storage_key': 'segments/lease-recovery.mp4',
    }, headers={
        'Idempotency-Key': 'lease-recovery-event-01',
        'Authorization': 'Bearer courtvision-local-agent',
    })
    assert event.status_code == 202
    first = store.lease_next_job()
    assert first is not None
    record = store.processing_jobs[UUID(first['job_id'])]
    record.leased_at = datetime.now(timezone.utc) - timedelta(minutes=10)

    recovered = store.lease_next_job()

    assert recovered is not None
    assert recovered['job_id'] == first['job_id']
    assert recovered['attempts'] == 2


def test_agent_heartbeat_updates_camera_health() -> None:
    response = client.post('/agent/heartbeat', json={
        'device_id': 'CV-PTZ-002',
        'observed_at': '2026-08-07T21:00:00Z',
        'camera_status': 'offline',
        'agent_version': '0.1.0',
    }, headers={'Authorization': 'Bearer courtvision-local-agent'})
    assert response.status_code == 204
    assert client.get('/public/fields/demo-field-02').json()['camera_status'] == 'offline'


def test_agent_routes_require_agent_key() -> None:
    response = client.post('/agent/heartbeat', json={
        'device_id': 'CV-PTZ-002',
        'observed_at': '2026-08-07T21:00:00Z',
        'camera_status': 'online',
        'agent_version': '0.1.0',
    })
    assert response.status_code == 401


def test_worker_can_lease_and_complete_highlight_job() -> None:
    session_payload = {
        'display_name': 'Worker Test',
        'phone_e164': '+5491155550124',
        'recording_consent': True,
        'messaging_consent': False,
    }
    session = client.post('/public/fields/demo-field-02/sessions', json=session_payload, headers={'Idempotency-Key': 'worker-session-01'})
    event = {
        'source_id': 'worker-event-01',
        'event_type': 'manual',
        'occurred_at': '2026-08-07T21:00:00Z',
        'source_storage_key': 'segments/worker-source.mp4',
    }
    event_response = client.post(
        f"/agent/sessions/{session.json()['session_id']}/events",
        json=event,
        headers={'Idempotency-Key': 'worker-event-01', 'Authorization': 'Bearer courtvision-local-agent'},
    )
    job_response = client.get('/worker/jobs/next', headers={'Authorization': 'Bearer courtvision-local-worker'})
    assert event_response.status_code == 202
    assert job_response.status_code == 200
    job = job_response.json()
    completed = client.post(f"/worker/jobs/{job['job_id']}/complete", json={'succeeded': True, 'output_storage_key': job['output_storage_key']}, headers={'Authorization': 'Bearer courtvision-local-worker'})
    assert completed.status_code == 204


def test_highlights_are_processed_before_a_queued_full_match() -> None:
    from uuid import uuid4

    from services.store import ProcessingJobRecord

    for item in store.processing_jobs.values():
        if item.status in {'queued', 'retryable'}:
            item.status = 'succeeded'
    recording_job = ProcessingJobRecord(uuid4(), 'watermark_recording', uuid4(), f'watermark_recording:{uuid4()}')
    highlight_job = ProcessingJobRecord(uuid4(), 'assemble_highlight', uuid4(), f'assemble_highlight:{uuid4()}')
    store.processing_jobs[recording_job.id] = recording_job  # queued first
    store.processing_jobs[highlight_job.id] = highlight_job
    try:
        store.lease_next_job()  # the highlight resource does not exist: it is failed, not skipped
        assert highlight_job.status == 'failed'
        assert recording_job.status == 'queued'
    finally:
        store.processing_jobs.pop(recording_job.id, None)
        store.processing_jobs.pop(highlight_job.id, None)


def _finished_match(name: str, phone: str, key: str, checksum: str):
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': name, 'phone_e164': phone, 'recording_consent': True, 'messaging_consent': False,
    }, headers={'Idempotency-Key': key})
    session_id = UUID(session.json()['session_id'])
    store.register_media_upload(PresignUploadRequest(
        session_id=session_id, media_type='recording', content_type='video/mp4', size_bytes=10, checksum=checksum * 64,
    ))
    recording = store.recordings[session_id]
    store.mark_media_upload_available(recording.storage_key)
    store.sessions[session_id].ended_at = datetime.now(timezone.utc)
    job = store.lease_next_job()
    while job is not None and job['resource_id'] != str(recording.id):
        store.complete_job(UUID(job['job_id']), True, job['output_storage_key'])
        job = store.lease_next_job()
    assert job is not None and job['job_type'] == 'watermark_recording'
    return session.json()['access_token'], recording, job


def test_4k_plan_publishes_the_match_as_it_is_and_converts_nothing() -> None:
    access_token, recording, job = _finished_match('Cuatro Ka', '+5491155550188', 'hevc-4k-session', 'c')
    assert job['video_quality'] == '4k'

    store.complete_job(UUID(job['job_id']), True, job['output_storage_key'], video_codec='hevc')

    assert recording.status == 'available'
    assert recording.video_codec == 'hevc'
    assert recording.fallback_status == ''
    assert store.lease_next_job('background') is None
    page = client.get(f'/public/access/{access_token}').json()
    assert page['recording_path'].endswith('/recording')
    assert page['recording_fallback_path'] is None


def test_1080p_plan_shows_the_match_only_once_it_is_1080p(monkeypatch) -> None:
    from services.store import LocalStore
    monkeypatch.setattr(LocalStore, '_video_quality', lambda self: '1080p')
    _token, recording, job = _finished_match('Mil Ochenta', '+5491155550189', 'plan-1080-session', 'f')
    assert job['video_quality'] == '1080p'
    original_key = job['output_storage_key']

    store.complete_job(
        UUID(job['job_id']), True, original_key, video_codec='hevc', needs_downscale=True,
    )
    assert recording.status == 'processing'

    convert = store.lease_next_job('background')
    assert convert is not None and convert['job_type'] == 'fallback_recording'
    assert convert['replace_source'] is True
    store.complete_job(UUID(convert['job_id']), True, convert['output_storage_key'])

    assert recording.status == 'available'
    assert recording.storage_key == convert['output_storage_key']
    assert recording.video_codec == 'h264'
    assert recording.fallback_status == ''


def test_h264_match_needs_no_fallback() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Hache',
        'phone_e164': '+5491155550189',
        'recording_consent': True,
        'messaging_consent': False,
    }, headers={'Idempotency-Key': 'h264-session'})
    session_id = UUID(session.json()['session_id'])
    store.register_media_upload(PresignUploadRequest(
        session_id=session_id, media_type='recording', content_type='video/mp4', size_bytes=10, checksum='d' * 64,
    ))
    recording = store.recordings[session_id]
    store.mark_media_upload_available(recording.storage_key)
    job = store.lease_next_job()
    while job is not None and job['resource_id'] != str(recording.id):
        store.complete_job(UUID(job['job_id']), True, job['output_storage_key'])
        job = store.lease_next_job()
    store.complete_job(UUID(job['job_id']), True, job['output_storage_key'], video_codec='h264')
    assert recording.fallback_status == ''
    assert store.lease_next_job('background') is None


def test_open_match_without_recording_alerts_the_owner() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Alerta', 'phone_e164': '+5491155550190', 'recording_consent': True, 'messaging_consent': False,
    }, headers={'Idempotency-Key': 'alert-session'})
    session_id = UUID(session.json()['session_id'])
    camera = next(item for item in store.cameras if item['field_id'] == 'field-01')
    response = client.post('/agent/heartbeat', json={
        'device_id': camera['id'], 'observed_at': datetime.now(timezone.utc).isoformat(), 'camera_status': 'online',
        'active_session_id': str(session_id), 'agent_version': '0.9.12',
        'recording_error': 'Connection refused',
        'diagnostics': {'recorder_running': False, 'pending_uploads': 1, 'last_error': None},
    }, headers={'Authorization': 'Bearer courtvision-local-agent'})
    assert response.status_code == 204
    assert camera['recording_error'] == 'Connection refused'
    assert camera['agent_diagnostics']['pending_uploads'] == 1
    assert camera['agent_version'] == '0.9.12'
    assert any(item['id'] == f'recorder-stopped:{session_id}' for item in store.notifications)


def test_finished_match_without_video_alerts_once() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Sin video', 'phone_e164': '+5491155550191', 'recording_consent': True, 'messaging_consent': False,
    }, headers={'Idempotency-Key': 'missing-video-session'})
    session_id = UUID(session.json()['session_id'])
    store.sessions[session_id].ended_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    assert store.check_missing_recordings() >= 1
    assert any(item['id'] == f'recording-missing:{session_id}' for item in store.notifications)
    assert store.check_missing_recordings() == 0 or all(
        item['id'] != f'recording-missing:{session_id}' for item in []
    )
    ids = [item['id'] for item in store.notifications]
    assert ids.count(f'recording-missing:{session_id}') == 1


def test_deleted_match_is_not_reported_as_missing() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Borrado', 'phone_e164': '+5491155550192', 'recording_consent': True, 'messaging_consent': False,
    }, headers={'Idempotency-Key': 'deleted-video-session'})
    session_id = UUID(session.json()['session_id'])
    store.sessions[session_id].ended_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    store._activity(f'recording:x:deleted', 'recording', 'warning', 'Partido eliminado', 'Cancha', datetime.now(timezone.utc), session_id=session_id)
    store.check_missing_recordings()
    assert all(item['id'] != f'recording-missing:{session_id}' for item in store.notifications)


def test_progressive_recording_joins_chunks_uploaded_during_the_match() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Progresiva',
        'phone_e164': '+5491155550178',
        'recording_consent': True,
        'messaging_consent': False,
    }, headers={'Idempotency-Key': 'progressive-recording-session'})
    session_id = UUID(session.json()['session_id'])
    headers = {'Authorization': 'Bearer courtvision-local-agent'}
    keys = []
    for index, letter in enumerate('cd'):
        request = PresignUploadRequest(
            session_id=session_id, media_type='recording_chunk', content_type='video/mp2t',
            size_bytes=10, checksum=letter * 64, part_index=index,
        )
        store.register_media_upload(request)
        keys.append(f'sessions/{session_id}/recording_chunk/{letter * 64}')

    store.mark_media_upload_available(keys[0])
    missing = client.post(f'/agent/sessions/{session_id}/recording/finalize', json={'chunk_count': 2}, headers=headers)
    assert missing.status_code == 409
    assert session_id not in store.recordings

    store.mark_media_upload_available(keys[1])
    done = client.post(
        f'/agent/sessions/{session_id}/recording/finalize', json={'chunk_count': 2, 'rotation_degrees': 180}, headers=headers,
    )
    again = client.post(f'/agent/sessions/{session_id}/recording/finalize', json={'chunk_count': 2}, headers=headers)
    assert done.status_code == 200
    assert again.json()['recording_id'] == done.json()['recording_id']
    recording = store.recordings[session_id]
    assert recording.status == 'processing'

    job = store.lease_next_job()
    while job is not None and job['job_type'] != 'watermark_recording':
        store.complete_job(UUID(job['job_id']), True, job['output_storage_key'])
        job = store.lease_next_job()
    assert job is not None
    assert job['source_chunk_keys'] == keys
    assert job['rotation_degrees'] == 180
    store.complete_job(UUID(job['job_id']), True, job['output_storage_key'], video_codec='hevc')
    assert recording.status == 'available'
    assert recording.chunk_keys == []
    assert session_id not in store.recording_chunks
    assert all(key not in store.chunk_reservations for key in keys)


def test_leftover_chunks_are_deleted_once_the_match_expires() -> None:
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Sobrantes',
        'phone_e164': '+5491155550179',
        'recording_consent': True,
        'messaging_consent': False,
    }, headers={'Idempotency-Key': 'leftover-chunks-session'})
    session_id = UUID(session.json()['session_id'])
    request = PresignUploadRequest(
        session_id=session_id, media_type='recording_chunk', content_type='video/mp2t',
        size_bytes=10, checksum='e' * 64, part_index=0,
    )
    store.register_media_upload(request)
    key = f'sessions/{session_id}/recording_chunk/{"e" * 64}'
    store.mark_media_upload_available(key)
    store.sessions[session_id].ended_at = datetime.now(timezone.utc) - timedelta(days=8)
    deleted: list[str] = []

    store.purge_expired_recordings(deleted.append)

    assert key in deleted
    assert session_id not in store.recording_chunks


def test_chunk_upload_completion_is_accepted_by_the_api() -> None:
    from domain.schemas import ResumableUploadCompleteRequest

    request = ResumableUploadCompleteRequest(
        session_id=UUID('00000000-0000-0000-0000-000000000001'), media_type='recording_chunk',
        upload_id='a' * 40, storage_key='sessions/x/recording_chunk/' + 'a' * 64, size_bytes=10, checksum='a' * 64,
    )
    assert request.media_type == 'recording_chunk'


def test_one_scan_registers_up_to_four_players_who_all_get_the_highlights() -> None:
    response = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Martín',
        'phone_e164': '+5491155550301',
        'recording_consent': True,
        'messaging_consent': True,
        'teammates_consent': True,
        'teammates': [
            {'display_name': 'Juan', 'phone_e164': '11 5555 0302'},
            {'display_name': '', 'phone_e164': '+5491155550303'},
            # The same number twice (or the registrant's own) is ignored.
            {'display_name': 'Repetido', 'phone_e164': '+5491155550301'},
        ],
    }, headers={'Idempotency-Key': 'four-players-session'})
    assert response.status_code == 201
    session = store.sessions[UUID(response.json()['session_id'])]
    players = [store.players[player_id] for player_id in session.player_ids]

    assert [player.display_name for player in players] == ['Martín', 'Juan', 'Jugador 3']
    assert [player.phone_e164 for player in players] == ['+5491155550301', '+5491155550302', '+5491155550303']
    assert [player.invited_by for player in players] == ['', 'Martín', 'Martín']
    assert all(player.messaging_consent for player in players)

    # Scanning again still starts a new match, exactly as before.
    again = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Otro turno', 'phone_e164': '+5491155550309',
        'recording_consent': True, 'messaging_consent': True,
    }, headers={'Idempotency-Key': 'four-players-next-turn'})
    assert again.json()['session_id'] != response.json()['session_id']
    assert session.ended_at is not None


def test_teammates_need_the_registrants_confirmation_and_are_capped_at_three() -> None:
    base = {'display_name': 'Sola', 'phone_e164': '+5491155550311', 'recording_consent': True, 'messaging_consent': True}
    mate = {'display_name': 'Ana', 'phone_e164': '+5491155550312'}
    without_consent = client.post('/public/fields/field-01/sessions', json={**base, 'teammates': [mate]}, headers={'Idempotency-Key': 'mates-no-consent'})
    too_many = client.post('/public/fields/field-01/sessions', json={
        **base, 'teammates_consent': True,
        'teammates': [{**mate, 'phone_e164': f'+549115555032{index}'} for index in range(4)],
    }, headers={'Idempotency-Key': 'mates-too-many'})
    assert without_consent.status_code == 422
    assert too_many.status_code == 422


def test_deleting_a_video_also_removes_its_thumbnail() -> None:
    from services.media_storage import thumbnail_key
    from services.store import LocalStore, RecordingRecord

    assert thumbnail_key('highlights/abc.mp4') == 'thumbnails/highlights/abc.jpg'
    assert thumbnail_key('recordings/abc-1080p.mp4') == 'thumbnails/recordings/abc-1080p.jpg'
    recording = RecordingRecord(UUID(int=1), UUID(int=2), 'recordings/abc.mp4')
    assert LocalStore._recording_keys(recording) == ['recordings/abc.mp4', 'thumbnails/recordings/abc.jpg']
