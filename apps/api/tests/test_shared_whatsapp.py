from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from main import app
from services.evolution_service import WhatsAppConnection, evolution_service
from services.platform_settings import SHARED_WHATSAPP_INSTANCE, platform_settings
from services.store import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def fake_evolution(monkeypatch):
    calls: list[tuple[str, str]] = []
    state = {"status": "connected"}

    def status_instance(name):
        calls.append(("status", name))
        return WhatsAppConnection(state["status"], name, "5491100000000", "vivoo")

    def connect_instance(name):
        calls.append(("connect", name))
        return WhatsAppConnection("connecting", name, qr_base64="data:image/png;base64,QR")

    def disconnect_instance(name):
        calls.append(("disconnect", name))
        return WhatsAppConnection("disconnected", name)

    monkeypatch.setattr(evolution_service, "status_instance", status_instance)
    monkeypatch.setattr(evolution_service, "connect_instance", connect_instance)
    monkeypatch.setattr(evolution_service, "disconnect_instance", disconnect_instance)
    monkeypatch.setattr(evolution_service, "status", lambda owner_id: status_instance(f"own-{owner_id}"))
    monkeypatch.setattr(evolution_service, "disconnect", lambda owner_id: disconnect_instance(f"own-{owner_id}"))
    platform_settings._memory.clear()
    platform_settings._attempts.clear()
    yield calls, state
    platform_settings._memory.clear()
    platform_settings._attempts.clear()


def _admin() -> dict[str, str]:
    response = client.post("/admin/auth/login", json={"email": "admin@tveo.local", "password": "tveo-admin-demo"})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _club(admin: dict[str, str]) -> tuple[dict[str, str], str, str]:
    email = f"wsp-{uuid4().hex[:8]}@example.com"
    created = client.post("/admin/customers", json={
        "display_name": "Dueño", "email": email, "password": "club-secure-2026", "club_name": "Club WSP", "city": "",
    }, headers=admin)
    login = client.post("/auth/login", json={"email": email, "password": "club-secure-2026"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}, created.json()["id"], login.json()["user"]["id"]


def test_admin_connects_the_shared_number_and_every_club_uses_it(fake_evolution) -> None:
    calls, _ = fake_evolution
    admin = _admin()
    owner, _, _ = _club(admin)

    status = client.get("/admin/whatsapp", headers=admin).json()
    assert status["shared_enabled"] is True  # connected => enabled for every club
    assert ("status", SHARED_WHATSAPP_INSTANCE) in calls

    club_view = client.get("/owner/whatsapp", headers=owner).json()
    assert club_view["mode"] == "shared"
    assert club_view["phone"] == "5491100000000"
    assert club_view["qr_base64"] is None  # clubs never see vivoo's QR

    connect = client.post("/admin/whatsapp/connect", headers=admin).json()
    assert connect["qr_base64"] == "data:image/png;base64,QR"


def test_club_needs_the_admin_key_to_pause_whatsapp(fake_evolution) -> None:
    admin = _admin()
    owner, customer_id, _ = _club(admin)
    client.get("/admin/whatsapp", headers=admin)

    assert client.request("DELETE", "/owner/whatsapp", json={"key": "x"}, headers=owner).status_code == 409
    assert client.put("/admin/whatsapp/key", json={"key": "vivoo-123"}, headers=admin).status_code == 204
    assert client.request("DELETE", "/owner/whatsapp", json={"key": "wrong-key"}, headers=owner).status_code == 403
    paused = client.request("DELETE", "/owner/whatsapp", json={"key": "vivoo-123"}, headers=owner)
    assert paused.status_code == 200
    assert paused.json()["paused"] is True
    # Pausing one club never logs vivoo's number out.
    calls, _ = fake_evolution
    assert ("disconnect", SHARED_WHATSAPP_INSTANCE) not in calls

    admin_view = client.get("/admin/whatsapp", headers=admin).json()
    assert admin_view["key_configured"] is True
    assert [item["customer_id"] for item in admin_view["paused_clubs"]] == [customer_id]

    resumed = client.post("/owner/whatsapp/connect", headers=owner).json()
    assert resumed["paused"] is False


def test_key_attempts_are_rate_limited(fake_evolution) -> None:
    admin = _admin()
    owner, _, _ = _club(admin)
    client.put("/admin/whatsapp/key", json={"key": "vivoo-123"}, headers=admin)
    codes = [client.request("DELETE", "/owner/whatsapp", json={"key": "nope"}, headers=owner).status_code for _ in range(6)]
    assert codes[:5] == [403] * 5
    assert codes[5] == 429


def test_short_keys_are_rejected(fake_evolution) -> None:
    assert client.put("/admin/whatsapp/key", json={"key": "123"}, headers=_admin()).status_code == 422


def test_paused_club_sends_no_whatsapp_and_others_use_the_shared_number(fake_evolution) -> None:
    platform_settings.set_shared_whatsapp_enabled(True)
    owner_id = str(store.profile["id"])
    session = client.post('/public/fields/field-01/sessions', json={
        'display_name': 'Mensajes', 'phone_e164': '+5491155550193', 'recording_consent': True, 'messaging_consent': True,
    }, headers={'Idempotency-Key': f'wsp-{uuid4().hex}'})
    session_id = session.json()['session_id']
    event = {'source_id': f'wsp-{uuid4().hex[:8]}', 'event_type': 'manual', 'occurred_at': '2026-08-07T21:00:00Z',
             'source_storage_key': 'segments/source.mp4'}
    accepted = client.post(f'/agent/sessions/{session_id}/events', json=event, headers={
        'Idempotency-Key': event['source_id'], 'Authorization': 'Bearer courtvision-local-agent'})
    highlight_id = accepted.json()['highlight_id']

    def lease_for(highlight: str):
        job = store.lease_next_job()
        while job is not None and job['resource_id'] != highlight:
            store.complete_job(UUID(job['job_id']), True, job['output_storage_key'])
            job = store.lease_next_job()
        return job

    platform_settings.set_whatsapp_paused(owner_id, True)
    job = lease_for(highlight_id)
    assert job['delivery_recipients'] == []
    assert job['evolution_instance'] == SHARED_WHATSAPP_INSTANCE
    store.complete_job(UUID(job['job_id']), False, error='retry')

    platform_settings.set_whatsapp_paused(owner_id, False)
    store.processing_jobs[UUID(job['job_id'])].status = 'retryable'
    job = lease_for(highlight_id)
    assert [item['phone_e164'] for item in job['delivery_recipients']] == ['+5491155550193']
