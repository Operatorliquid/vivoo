import json
from pathlib import Path

from config import DETECTOR_PROFILE, AgentConfig, CameraConfig, apply_detector_settings, load_config, save_config
from runtime.agent import LocalAgentRuntime


def test_cloud_settings_are_validated_before_they_reach_the_detector() -> None:
    config = AgentConfig()
    changed = apply_detector_settings(config, {
        "gesture_hold_seconds": 1.4,
        "pose_image_size": 1280,
        "pose_far_zoom": False,
        "pose_far_zone": [0.2, 0.0, 0.8, 0.4],
        "pose_person_confidence": 7,          # out of range
        "pose_keypoint_confidence": "0.1",    # wrong type
        "gesture_min_local_motion": True,     # a boolean is not a number
        "cloud_api_url": "https://evil.example",  # never a detector setting
    })
    assert changed is True
    assert config.gesture_hold_seconds == 1.4
    assert config.pose_image_size == 1280
    assert config.pose_far_zoom is False
    assert config.pose_far_zone == [0.2, 0.0, 0.8, 0.4]
    assert config.pose_person_confidence == AgentConfig().pose_person_confidence
    assert config.pose_keypoint_confidence == AgentConfig().pose_keypoint_confidence
    assert config.gesture_min_local_motion == AgentConfig().gesture_min_local_motion
    assert config.cloud_api_url == AgentConfig().cloud_api_url

    assert apply_detector_settings(config, {"gesture_hold_seconds": 1.4}) is False
    assert apply_detector_settings(config, None) is False
    assert apply_detector_settings(config, {"pose_far_zone": [0.5, 0.5, 0.5, 0.5]}) is False
    assert apply_detector_settings(config, {"pose_far_zone": None}) is True
    assert config.pose_far_zone is None


def test_first_generation_thresholds_are_replaced_once(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    path.write_text(json.dumps({
        "agent_token": "token",
        "pose_image_size": 1280,
        "pose_person_confidence": 0.15,
        "gesture_min_local_motion": 0.10,
        "gesture_hold_seconds": 1.2,
        "pose_roi": [0.1, 0.0, 0.9, 1.0],
        "camera": {"camera_id": "camera-01", "host": "192.168.0.10"},
    }), encoding="utf-8")
    migrated = load_config(path)
    assert migrated.pose_image_size == 960
    assert migrated.pose_person_confidence == 0.25
    assert migrated.gesture_min_local_motion == 0.03
    assert migrated.gesture_hold_seconds == 1.0
    assert migrated.pose_roi == [0.1, 0.0, 0.9, 1.0]  # the calibrated zone is kept
    assert migrated.camera.host == "192.168.0.10"

    migrated.gesture_hold_seconds = 1.5
    save_config(path, migrated)
    assert json.loads(path.read_text(encoding="utf-8"))["detector_profile"] == DETECTOR_PROFILE
    assert load_config(path).gesture_hold_seconds == 1.5  # later changes survive


def test_runtime_applies_detector_settings_sent_by_the_cloud(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    config = AgentConfig(
        agent_token="token",
        storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="camera.local"),
    )
    runtime = LocalAgentRuntime(path, config)
    payload = {"camera_id": "camera-01", "host": "camera.local", "active_session_id": None}

    class Api:
        def get_camera_config(self, camera_id: str) -> dict:
            return dict(payload)

    runtime.api = Api()
    runtime.sync_recording = lambda: None
    original_monitor = runtime.gesture_monitor

    runtime.sync_cloud_config()  # an older server sends no detector block
    assert runtime.gesture_monitor is original_monitor

    payload["detector"] = {"gesture_hold_seconds": 1.3, "pose_far_zone": [0.19, 0.0, 0.81, 0.38]}
    runtime.sync_cloud_config()
    assert runtime.config.gesture_hold_seconds == 1.3
    assert runtime.gesture_monitor is not original_monitor
    assert runtime.gesture_monitor.hold_seconds == 1.3
    assert runtime.gesture_monitor.detector.far_zone == (0.19, 0.0, 0.81, 0.38)
    assert load_config(path).gesture_hold_seconds == 1.3

    rebuilt = runtime.gesture_monitor
    runtime.sync_cloud_config()  # unchanged settings never restart the detector
    assert runtime.gesture_monitor is rebuilt


def test_new_rules_stay_off_until_the_platform_turns_them_on(tmp_path: Path) -> None:
    path = tmp_path / "agent.json"
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="cam-1", host="10.0.0.5"))
    save_config(path, config)
    runtime = LocalAgentRuntime(path, config)
    assert config.gesture_open_hold_seconds == 0.0 and config.gesture_second_look is False
    assert runtime.gesture_monitor._open_engine is None and runtime.gesture_monitor.second_look is None

    assert apply_detector_settings(config, {
        "gesture_open_hold_seconds": 0.35, "pose_open_bent_height_ratio": 0.35,
        "pose_open_bent_spread_ratio": 1.0, "pose_open_high_spread_ratio": 0.8, "gesture_second_look": True,
    }) is True
    runtime._restart_gesture_monitor()
    monitor = runtime.gesture_monitor
    assert monitor.open_hold_seconds == 0.35 and monitor._open_engine is not None
    assert monitor.second_look is not None and monitor._doubt_engine is not None
    assert monitor.detector.new_builder().open_bent_spread_ratio == 1.0
    assert "second_look" in runtime._health_report()
    save_config(path, config)
    assert load_config(path).gesture_second_look is True and load_config(path).gesture_open_hold_seconds == 0.35

    # A rotated picture does not match the recording: no second look there.
    config.pose_rotation_degrees = 90
    runtime._restart_gesture_monitor()
    assert runtime.gesture_monitor.second_look is None
    # And the platform can turn both off again.
    assert apply_detector_settings(config, {"gesture_second_look": False, "gesture_open_hold_seconds": 0.0}) is True
    assert apply_detector_settings(config, {"gesture_second_look": "yes"}) is False
