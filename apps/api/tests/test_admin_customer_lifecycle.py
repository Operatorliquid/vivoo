from uuid import uuid4

from fastapi.testclient import TestClient

from main import app
from services.store import store


client = TestClient(app)


def _admin_headers() -> dict[str, str]:
    response = client.post(
        "/admin/auth/login",
        json={"email": "admin@tveo.local", "password": "tveo-admin-demo"},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _create_club(admin: dict[str, str]) -> dict[str, object]:
    email = f"club-{uuid4().hex[:8]}@example.com"
    password = "club-secure-2026"
    created = client.post(
        "/admin/customers",
        json={"display_name": "Dueño Club", "email": email, "password": password, "club_name": "Club Sur", "city": "Rosario"},
        headers=admin,
    )
    assert created.status_code == 201
    login = client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    owner = {"Authorization": f"Bearer {login.json()['access_token']}"}
    field = client.post(
        "/owner/fields",
        json={"name": "Cancha 1", "sport_code": "padel", "detection_mode": "arms_up"},
        headers=owner,
    )
    assert field.status_code == 200
    camera = client.post(
        "/owner/cameras",
        json={"field_id": field.json()["id"], "name": "Cámara 1", "stream_url": "rtsp://edge.local/club-sur"},
        headers=owner,
    )
    assert camera.status_code == 200
    return {
        "id": created.json()["id"],
        "email": email,
        "password": password,
        "owner": owner,
        "field_token": field.json()["field_token"],
        "camera_id": camera.json()["id"],
        "agent": {"Authorization": f"Bearer {camera.json()['agent_token']}"},
    }


def _customer(admin: dict[str, str], customer_id: str) -> dict[str, object] | None:
    overview = client.get("/admin/overview", headers=admin).json()
    return next((item for item in overview["customers"] if item["id"] == customer_id), None)


def test_deactivation_blocks_dashboard_cameras_and_qr_until_reactivated() -> None:
    admin = _admin_headers()
    club = _create_club(admin)
    config_path = f"/agent/cameras/{club['camera_id']}/config"
    assert client.get(config_path, headers=club["agent"]).status_code == 200
    assert client.get(f"/public/fields/{club['field_token']}").status_code == 200

    deactivated = client.patch(f"/admin/customers/{club['id']}", json={"active": False}, headers=admin)
    assert deactivated.status_code == 200
    assert deactivated.json()["active"] is False
    assert deactivated.json()["status"] == "inactive"

    # Existing sessions die, new logins fail, the camera agent and the QR stop working.
    assert client.get("/owner/dashboard", headers=club["owner"]).status_code == 401
    assert client.post("/auth/login", json={"email": club["email"], "password": club["password"]}).status_code == 401
    assert client.get(config_path, headers=club["agent"]).status_code == 403
    assert client.get(f"/public/fields/{club['field_token']}").status_code == 404
    # The other clubs keep working.
    assert client.get("/public/fields/field-01").status_code == 200

    reactivated = client.patch(f"/admin/customers/{club['id']}", json={"active": True}, headers=admin)
    assert reactivated.status_code == 200
    assert reactivated.json()["active"] is True
    assert client.post("/auth/login", json={"email": club["email"], "password": club["password"]}).status_code == 200
    assert client.get(config_path, headers=club["agent"]).status_code == 200
    assert client.get(f"/public/fields/{club['field_token']}").status_code == 200


def test_permanent_deletion_requires_matching_email_and_removes_everything() -> None:
    admin = _admin_headers()
    club = _create_club(admin)

    mismatch = client.request(
        "DELETE", f"/admin/customers/{club['id']}", json={"confirm_email": "otro@example.com"}, headers=admin
    )
    assert mismatch.status_code == 422
    assert _customer(admin, str(club["id"])) is not None

    deleted = client.request(
        "DELETE", f"/admin/customers/{club['id']}", json={"confirm_email": str(club["email"]).upper()}, headers=admin
    )
    assert deleted.status_code == 204
    assert _customer(admin, str(club["id"])) is None
    assert client.post("/auth/login", json={"email": club["email"], "password": club["password"]}).status_code == 401
    assert client.get(f"/agent/cameras/{club['camera_id']}/config", headers=club["agent"]).status_code in {401, 404}
    assert client.get(f"/public/fields/{club['field_token']}").status_code == 404

    # The email is free again for a new customer.
    recreated = client.post(
        "/admin/customers",
        json={"display_name": "Dueño Club", "email": club["email"], "password": "club-secure-2027", "club_name": "Club Sur", "city": ""},
        headers=admin,
    )
    assert recreated.status_code == 201
    assert recreated.json()["metrics"]["courts"] == 0
    assert client.get("/admin/customers/missing", headers=admin).status_code == 404


def test_primary_account_and_admins_cannot_be_deleted() -> None:
    admin = _admin_headers()
    primary_id = str(store.profile["id"])
    primary = _customer(admin, primary_id)
    assert primary is not None
    refused = client.request(
        "DELETE", f"/admin/customers/{primary_id}", json={"confirm_email": primary["email"]}, headers=admin
    )
    assert refused.status_code == 409
    assert client.patch("/admin/customers/tveo-platform-admin", json={"active": False}, headers=admin).status_code == 404
    assert client.request(
        "DELETE", "/admin/customers/tveo-platform-admin", json={"confirm_email": "admin@tveo.local"}, headers=admin
    ).status_code == 404


def test_customer_management_requires_an_admin_session() -> None:
    owner = client.post("/auth/login", json={"email": "owner@courtvision.local", "password": "courtvision-demo"})
    headers = {"Authorization": f"Bearer {owner.json()['access_token']}"}
    primary_id = str(store.profile["id"])
    assert client.patch(f"/admin/customers/{primary_id}", json={"active": False}, headers=headers).status_code == 403
    assert client.request(
        "DELETE", f"/admin/customers/{primary_id}", json={"confirm_email": "owner@courtvision.local"}, headers=headers
    ).status_code == 403
