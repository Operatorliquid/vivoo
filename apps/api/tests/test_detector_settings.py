from uuid import uuid4

from fastapi.testclient import TestClient

from db.configuration import decode_detector_settings, encode_detector_settings
from main import app
from services.detector_presets import DETECTOR_PRESETS, detector_settings, validate_overrides


client = TestClient(app)


def _admin() -> dict[str, str]:
    response = client.post("/admin/auth/login", json={"email": "admin@tveo.local", "password": "tveo-admin-demo"})
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _club(admin: dict[str, str]) -> dict[str, object]:
    email = f"detector-{uuid4().hex[:8]}@example.com"
    created = client.post(
        "/admin/customers",
        json={"display_name": "Dueño", "email": email, "password": "club-secure-2026", "club_name": "Club Detector", "city": ""},
        headers=admin,
    )
    owner = {"Authorization": f"Bearer {client.post('/auth/login', json={'email': email, 'password': 'club-secure-2026'}).json()['access_token']}"}
    field = client.post("/owner/fields", json={"name": "Cancha 1", "sport_code": "padel", "detection_mode": "arms_up"}, headers=owner)
    camera = client.post("/owner/cameras", json={"field_id": field.json()["id"], "name": "Cámara 1", "stream_url": "rtsp://edge.local/c1"}, headers=owner)
    return {
        "customer_id": created.json()["id"],
        "owner": owner,
        "camera_id": camera.json()["id"],
        "agent": {"Authorization": f"Bearer {camera.json()['agent_token']}"},
    }


def test_agent_receives_the_recommended_detector_settings_by_default() -> None:
    club = _club(_admin())
    config = client.get(f"/agent/cameras/{club['camera_id']}/config", headers=club["agent"])
    assert config.status_code == 200
    assert config.json()["detector"] == {**DETECTOR_PRESETS["balanced"], "pose_far_zone": None}


def test_owner_changes_sensitivity_and_the_agent_sees_it() -> None:
    club = _club(_admin())
    updated = client.patch(f"/owner/cameras/{club['camera_id']}", json={"detector_preset": "strict"}, headers=club["owner"])
    assert updated.status_code == 200
    assert updated.json()["detector_preset"] == "strict"
    config = client.get(f"/agent/cameras/{club['camera_id']}/config", headers=club["agent"]).json()
    assert config["detector"]["gesture_hold_seconds"] == DETECTOR_PRESETS["strict"]["gesture_hold_seconds"]
    assert client.patch(
        f"/owner/cameras/{club['camera_id']}", json={"detector_preset": "ultra"}, headers=club["owner"]
    ).status_code == 422


def test_admin_tunes_a_camera_remotely_with_validated_overrides() -> None:
    admin = _admin()
    club = _club(admin)
    path = f"/admin/customers/{club['customer_id']}/cameras/{club['camera_id']}/detector"
    tuned = client.patch(
        path,
        json={"preset": "sensitive", "far_zone": [0.19, 0.0, 0.81, 0.38], "overrides": {"gesture_hold_seconds": 1.1, "pose_far_zoom": True}},
        headers=admin,
    )
    assert tuned.status_code == 200
    detector = client.get(f"/agent/cameras/{club['camera_id']}/config", headers=club["agent"]).json()["detector"]
    assert detector["gesture_hold_seconds"] == 1.1
    assert detector["pose_far_zone"] == [0.19, 0.0, 0.81, 0.38]
    assert detector["pose_person_confidence"] == DETECTOR_PRESETS["sensitive"]["pose_person_confidence"]

    for bad in (
        {"overrides": {"gesture_hold_seconds": 99}},
        {"overrides": {"cloud_api_url": 1}},
        {"far_zone": [0.5, 0.5, 0.4, 0.9]},
    ):
        assert client.patch(path, json=bad, headers=admin).status_code == 422
    assert client.get(f"/agent/cameras/{club['camera_id']}/config", headers=club["agent"]).json()["detector"] == detector

    cleared = client.patch(path, json={"overrides": {}, "far_zone": None}, headers=admin)
    assert cleared.json()["detector"]["gesture_hold_seconds"] == DETECTOR_PRESETS["sensitive"]["gesture_hold_seconds"]
    assert cleared.json()["detector_far_zone"] is None

    assert client.patch(path, json={"preset": "strict"}, headers=club["owner"]).status_code == 403
    assert client.patch(
        f"/admin/customers/{club['customer_id']}/cameras/missing/detector", json={"preset": "strict"}, headers=admin
    ).status_code == 404


def test_detector_settings_survive_persistence_and_ignore_corrupt_values() -> None:
    camera = {"detector_preset": "strict", "detector_far_zone": [0.2, 0.0, 0.8, 0.4], "detector_overrides": {"gesture_hold_seconds": 1.2}}
    assert decode_detector_settings(encode_detector_settings(camera)) == camera
    assert encode_detector_settings({"name": "sin ajustes"}) == ""
    assert decode_detector_settings("{not json") == {}
    assert detector_settings({"detector_preset": "unknown", "detector_overrides": {"gesture_hold_seconds": 99}}) == {
        **DETECTOR_PRESETS["balanced"], "pose_far_zone": None,
    }


def test_open_arms_rule_and_second_look_are_switched_from_the_platform() -> None:
    assert DETECTOR_PRESETS["balanced"]["gesture_open_hold_seconds"] == 0.35
    assert DETECTOR_PRESETS["balanced"]["gesture_second_look"] is True
    assert DETECTOR_PRESETS["strict"]["gesture_open_hold_seconds"] == 0.0
    assert DETECTOR_PRESETS["strict"]["gesture_second_look"] is False
    admin = _admin()
    club = _club(admin)
    path = f"/admin/customers/{club['customer_id']}/cameras/{club['camera_id']}/detector"
    config = f"/agent/cameras/{club['camera_id']}/config"
    detector = client.get(config, headers=club["agent"]).json()["detector"]
    assert detector["gesture_second_look"] is True and detector["pose_open_bent_spread_ratio"] == 1.0
    # Both can be turned off for one camera without touching anything else.
    off = client.patch(
        path, json={"overrides": {"gesture_second_look": False, "gesture_open_hold_seconds": 0.0}}, headers=admin,
    )
    assert off.status_code == 200
    detector = client.get(config, headers=club["agent"]).json()["detector"]
    assert detector["gesture_second_look"] is False and detector["gesture_open_hold_seconds"] == 0.0
    assert detector["gesture_hold_seconds"] == DETECTOR_PRESETS["balanced"]["gesture_hold_seconds"]
    assert client.patch(path, json={"overrides": {"gesture_second_look": 1}}, headers=admin).status_code == 422


def test_the_second_look_has_its_own_longer_holds() -> None:
    balanced = DETECTOR_PRESETS["balanced"]
    assert balanced["second_look_hold_seconds"] == 0.7 and balanced["second_look_open_hold_seconds"] == 0.5
    assert balanced["gesture_hold_seconds"] == 0.5 and balanced["gesture_open_hold_seconds"] == 0.35   # live is untouched
    assert validate_overrides({"second_look_open_hold_seconds": 0.7}) == {"second_look_open_hold_seconds": 0.7}
