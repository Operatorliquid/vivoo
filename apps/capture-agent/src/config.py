from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import hashlib

from camera.rtsp import build_rtsp_url


# Generation of the detector thresholds stored in a configuration file.
DETECTOR_PROFILE = 2


@dataclass
class CameraConfig:
    camera_id: str = ""
    field_id: str = ""
    field_name: str = ""
    host: str = ""
    rtsp_port: int = 554
    username: str = ""
    password: str = ""
    stream_path: str = "/stream1"
    detection_mode: str = "arms_up"
    recording_enabled: bool = True

    @property
    def rtsp_url(self) -> str:
        return build_rtsp_url(self.host, self.rtsp_port, self.stream_path, self.username, self.password)

    @property
    def substream_rtsp_url(self) -> str:
        """The camera's light secondary stream, when its URL scheme is known."""
        path = substream_path(self.stream_path)
        if not path or not self.host:
            return ""
        return build_rtsp_url(self.host, self.rtsp_port, path, self.username, self.password)


@dataclass
class AgentConfig:
    cloud_api_url: str = "http://127.0.0.1:8000"
    agent_token: str = ""
    storage_dir: str = "~/.courtvision/media"
    heartbeat_seconds: int = 30
    relay_rtsp_url: str = ""
    pose_model: str = "yolo26n-pose.pt"
    pose_device: str = "cpu"
    pose_image_size: int = 960
    pose_near_image_size: int = 0
    pose_person_confidence: float = 0.25
    pose_keypoint_confidence: float = 0.25
    pose_shoulder_confidence_factor: float = 0.5
    pose_rotation_degrees: int = 0
    pose_roi: list[float] = field(default_factory=lambda: [0.0, 0.0, 1.0, 1.0])
    pose_far_zoom: bool = True
    pose_far_zone: list[float] | None = None
    pose_min_person_height_ratio: float = 0.03
    pose_min_wrist_spread_ratio: float = 0.30
    pose_max_arm_asymmetry_ratio: float = 0.45
    pose_min_wrist_height_ratio: float = 0.55
    gesture_hold_seconds: float = 1.0
    gesture_cooldown_seconds: float = 0.0
    gesture_release_seconds: float = 0.75
    gesture_min_wrist_lift_ratio: float = 0.10
    gesture_min_local_motion: float = 0.03
    gesture_max_gap_seconds: float = 0.9
    gesture_min_positive_ratio: float = 0.75
    gesture_merge_window_seconds: float = 5.0
    # Second rule, for arms wide open in a V: a shorter hold, and the arms may
    # be bent. Off (0) unless the platform turns it on for the camera.
    gesture_open_hold_seconds: float = 0.0
    # Doubtful gestures are judged again in the full-quality recording. Off
    # unless the platform turns it on for the camera.
    gesture_second_look: bool = False
    # The second look asks for more than the live rules: its picture is clear
    # enough to see the two arms of a smash "up" for an instant. Never less
    # than the live hold; 0 means "the same as live".
    second_look_hold_seconds: float = 0.7
    # A new gesture within this many seconds of a highlight is the same
    # celebration and makes no second video.
    gesture_repeat_seconds: float = 20.0
    second_look_open_hold_seconds: float = 0.5
    # How hard the detector may push the computer. A steady 12 frames a second
    # on three processor threads sees more than a sprint at 15 on every core
    # that the computer then throttles down to 5.
    # Engine: 0 = it chooses, 1 = processor, 2 = integrated graphics.
    pose_detector_fps: int = 15
    pose_inference_threads: int = 3
    pose_engine: int = 1
    # Which camera stream the live detector watches: 1 = the light secondary one
    # whenever the camera has it (15 FPS; the 4K recording and the second look
    # keep the main one), 0 = the main one, moving to the light one only if the
    # computer falls behind (as up to 0.9.19), 2 = always the main one.
    pose_stream: int = 1
    # Skeletons (no pictures) of every judged moment are sent as training
    # examples for the gesture judge.
    gesture_samples: bool = True
    pose_open_bent_height_ratio: float = 0.35
    pose_open_bent_spread_ratio: float = 1.0
    pose_open_high_spread_ratio: float = 0.8
    detector_profile: int = DETECTOR_PROFILE
    camera: CameraConfig = field(default_factory=CameraConfig)

    @property
    def resolved_storage_dir(self) -> Path:
        return Path(os.path.expanduser(self.storage_dir)).resolve()

    @property
    def media_rtsp_url(self) -> str:
        """Local relay when configured, otherwise the camera itself."""
        return self.relay_rtsp_url.strip() or self.camera.rtsp_url

    @property
    def detector_substream_url(self) -> str:
        """Light secondary stream for the detector (and the live view in a match).

        Through the local relay when there is one, so the camera keeps at most
        two connections (main + light) whatever reads them; "" when the camera
        has no known secondary stream.
        """
        if not self.camera.substream_rtsp_url:
            return ""
        relay = self.relay_rtsp_url.strip()
        if relay:
            parsed = urlsplit(relay)
            return urlunsplit((parsed.scheme, parsed.netloc, f"{parsed.path.rstrip('/')}{SUBSTREAM_SUFFIX}", "", ""))
        return self.camera.substream_rtsp_url


def substream_path(stream_path: str) -> str:
    """Secondary (low-resolution) stream for common camera URL schemes.

    Tapo ``/stream1`` -> ``/stream2``; Hikvision ``/Streaming/Channels/101``
    -> ``102``; Dahua ``subtype=0`` -> ``subtype=1``. Unknown schemes return "".
    """
    path = (stream_path or "").strip()
    if not path:
        return ""
    if not path.startswith("/"):
        path = f"/{path}"
    lowered = path.lower()
    if lowered.rstrip("/").endswith("/stream1"):
        return path.rstrip("/")[: -len("stream1")] + "stream2"
    if "subtype=0" in lowered:
        index = lowered.index("subtype=0")
        return path[:index] + "subtype=1" + path[index + len("subtype=0"):]
    stripped = path.rstrip("/")
    if lowered.rstrip("/").split("/")[-2:-1] == ["channels"] and stripped.endswith("01"):
        return stripped[:-2] + "02"
    return ""


# Relay path of a camera's light stream: "<main relay path>-sub".
SUBSTREAM_SUFFIX = "-sub"


def relay_path_name(camera_id: str) -> str:
    """Return the stable, credential-free MediaMTX path for one camera."""
    digest = hashlib.sha256(camera_id.encode("utf-8")).hexdigest()[:20]
    return f"tveo-{digest}"


def camera_relay_url(base_url: str, camera_id: str) -> str:
    """Give every camera its own relay path while sharing one local server."""
    value = base_url.strip()
    if not value or not camera_id:
        return ""
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{relay_path_name(camera_id)}", "", ""))


# Thresholds of the first detector generation. They were tuned for a tracker
# that followed players by identity and are too strict (or, for the rescue
# presets, too loose) for the place-based engine, so an installation that still
# carries them is moved to the current defaults once.
_LEGACY_DETECTOR_KEYS = (
    "pose_image_size", "pose_person_confidence", "pose_keypoint_confidence",
    "pose_min_person_height_ratio", "pose_min_wrist_spread_ratio", "gesture_hold_seconds",
    "gesture_min_wrist_lift_ratio", "gesture_min_local_motion",
)


def load_config(path: Path) -> AgentConfig:
    payload = json.loads(path.read_text(encoding="utf-8"))
    camera = CameraConfig(**payload.get("camera", {}))
    if int(payload.get("detector_profile", 0) or 0) < DETECTOR_PROFILE:
        payload = {key: value for key, value in payload.items() if key not in _LEGACY_DETECTOR_KEYS}
    defaults = AgentConfig()
    far_zone = payload.get("pose_far_zone")
    return AgentConfig(
        cloud_api_url=payload.get("cloud_api_url", "http://127.0.0.1:8000"),
        agent_token=payload.get("agent_token", ""),
        storage_dir=payload.get("storage_dir", "~/.courtvision/media"),
        heartbeat_seconds=int(payload.get("heartbeat_seconds", 30)),
        relay_rtsp_url=str(payload.get("relay_rtsp_url", "")),
        pose_model=str(payload.get("pose_model", "yolo26n-pose.pt")),
        pose_device=str(payload.get("pose_device", "cpu")),
        pose_image_size=int(payload.get("pose_image_size", defaults.pose_image_size)),
        pose_near_image_size=int(payload.get("pose_near_image_size", defaults.pose_near_image_size)),
        pose_person_confidence=float(payload.get("pose_person_confidence", defaults.pose_person_confidence)),
        pose_keypoint_confidence=float(payload.get("pose_keypoint_confidence", defaults.pose_keypoint_confidence)),
        pose_shoulder_confidence_factor=float(
            payload.get("pose_shoulder_confidence_factor", defaults.pose_shoulder_confidence_factor)
        ),
        pose_rotation_degrees=int(payload.get("pose_rotation_degrees", 0)),
        pose_roi=normalize_roi(payload.get("pose_roi", [0.0, 0.0, 1.0, 1.0])),
        pose_far_zoom=bool(payload.get("pose_far_zoom", True)),
        pose_far_zone=normalize_roi(far_zone) if far_zone else None,
        pose_min_person_height_ratio=float(
            payload.get("pose_min_person_height_ratio", defaults.pose_min_person_height_ratio)
        ),
        pose_min_wrist_spread_ratio=float(
            payload.get("pose_min_wrist_spread_ratio", defaults.pose_min_wrist_spread_ratio)
        ),
        pose_max_arm_asymmetry_ratio=float(
            payload.get("pose_max_arm_asymmetry_ratio", defaults.pose_max_arm_asymmetry_ratio)
        ),
        gesture_hold_seconds=float(payload.get("gesture_hold_seconds", defaults.gesture_hold_seconds)),
        # Migrate the original conservative defaults. Rearming now depends on a
        # clear down/up cycle, so a valid second gesture is no longer hidden for
        # 15 seconds and 0.75 s of neutral pose is enough to start another one.
        gesture_cooldown_seconds=(
            0.0
            if float(payload.get("gesture_cooldown_seconds", 15.0)) == 15.0
            else float(payload.get("gesture_cooldown_seconds", 0.0))
        ),
        gesture_release_seconds=(
            0.75
            if float(payload.get("gesture_release_seconds", 1.5)) == 1.5
            else float(payload.get("gesture_release_seconds", 0.75))
        ),
        gesture_min_wrist_lift_ratio=float(
            payload.get("gesture_min_wrist_lift_ratio", defaults.gesture_min_wrist_lift_ratio)
        ),
        gesture_min_local_motion=float(payload.get("gesture_min_local_motion", defaults.gesture_min_local_motion)),
        gesture_max_gap_seconds=float(payload.get("gesture_max_gap_seconds", 0.9)),
        pose_min_wrist_height_ratio=float(
            payload.get("pose_min_wrist_height_ratio", defaults.pose_min_wrist_height_ratio)
        ),
        gesture_min_positive_ratio=float(
            payload.get("gesture_min_positive_ratio", defaults.gesture_min_positive_ratio)
        ),
        gesture_merge_window_seconds=float(
            payload.get("gesture_merge_window_seconds", defaults.gesture_merge_window_seconds)
        ),
        gesture_open_hold_seconds=float(
            payload.get("gesture_open_hold_seconds", defaults.gesture_open_hold_seconds)
        ),
        gesture_second_look=bool(payload.get("gesture_second_look", defaults.gesture_second_look)),
        second_look_hold_seconds=float(payload.get("second_look_hold_seconds", defaults.second_look_hold_seconds)),
        gesture_repeat_seconds=float(payload.get("gesture_repeat_seconds", defaults.gesture_repeat_seconds)),
        second_look_open_hold_seconds=float(
            payload.get("second_look_open_hold_seconds", defaults.second_look_open_hold_seconds)
        ),
        pose_detector_fps=int(payload.get("pose_detector_fps", defaults.pose_detector_fps)),
        pose_inference_threads=int(payload.get("pose_inference_threads", defaults.pose_inference_threads)),
        pose_engine=int(payload.get("pose_engine", defaults.pose_engine)),
        pose_stream=int(payload.get("pose_stream", defaults.pose_stream)),
        gesture_samples=bool(payload.get("gesture_samples", defaults.gesture_samples)),
        pose_open_bent_height_ratio=float(
            payload.get("pose_open_bent_height_ratio", defaults.pose_open_bent_height_ratio)
        ),
        pose_open_bent_spread_ratio=float(
            payload.get("pose_open_bent_spread_ratio", defaults.pose_open_bent_spread_ratio)
        ),
        pose_open_high_spread_ratio=float(
            payload.get("pose_open_high_spread_ratio", defaults.pose_open_high_spread_ratio)
        ),
        detector_profile=DETECTOR_PROFILE,
        camera=camera,
    )


# Detector settings the cloud may push to an installation: (type, minimum, maximum).
DETECTOR_SETTINGS: dict[str, tuple[type, float, float]] = {
    "pose_image_size": (int, 320, 1600),
    "pose_near_image_size": (int, 0, 1600),
    "pose_person_confidence": (float, 0.05, 0.9),
    "pose_keypoint_confidence": (float, 0.05, 0.9),
    "pose_shoulder_confidence_factor": (float, 0.0, 1.0),
    "pose_far_zoom": (bool, 0, 1),
    "pose_min_person_height_ratio": (float, 0.0, 0.5),
    "pose_min_wrist_spread_ratio": (float, 0.0, 2.0),
    "pose_max_arm_asymmetry_ratio": (float, 0.0, 2.0),
    "gesture_hold_seconds": (float, 0.4, 5.0),
    "gesture_release_seconds": (float, 0.2, 5.0),
    "gesture_min_wrist_lift_ratio": (float, 0.0, 1.0),
    "gesture_min_local_motion": (float, 0.0, 1.0),
    "gesture_max_gap_seconds": (float, 0.2, 3.0),
    "pose_min_wrist_height_ratio": (float, 0.0, 1.5),
    "gesture_min_positive_ratio": (float, 0.0, 1.0),
    "gesture_merge_window_seconds": (float, 0.0, 60.0),
    # 0 turns the open-arms rule off; it can never be shorter than 0.25 s.
    "gesture_open_hold_seconds": (float, 0.0, 5.0),
    "gesture_second_look": (bool, 0, 1),
    "second_look_hold_seconds": (float, 0.0, 5.0),
    "gesture_repeat_seconds": (float, 0.0, 120.0),
    "second_look_open_hold_seconds": (float, 0.0, 5.0),
    "pose_detector_fps": (int, 5, 25),
    "pose_inference_threads": (int, 0, 16),
    "pose_engine": (int, 0, 2),
    "pose_stream": (int, 0, 2),
    "gesture_samples": (bool, 0, 1),
    "pose_open_bent_height_ratio": (float, 0.1, 1.5),
    "pose_open_bent_spread_ratio": (float, 0.5, 3.0),
    "pose_open_high_spread_ratio": (float, 0.3, 3.0),
}


def apply_detector_settings(config: AgentConfig, values: object) -> bool:
    """Apply validated detector settings; return True when anything changed.

    Unknown keys and values of the wrong type or out of range are ignored, so a
    newer server can never leave an older installation without a detector.
    """
    if not isinstance(values, dict):
        return False
    changed = False
    for key, (kind, minimum, maximum) in DETECTOR_SETTINGS.items():
        if key not in values:
            continue
        raw = values[key]
        if kind is bool:
            if not isinstance(raw, bool):
                continue
            value: object = raw
        else:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                continue
            if not minimum <= float(raw) <= maximum:
                continue
            value = int(raw) if kind is int else float(raw)
        if getattr(config, key) != value:
            setattr(config, key, value)
            changed = True
    if "pose_far_zone" in values:
        raw_zone = values["pose_far_zone"]
        try:
            zone = normalize_roi(raw_zone) if raw_zone else None
        except (TypeError, ValueError):
            zone = config.pose_far_zone
        if zone != config.pose_far_zone:
            config.pose_far_zone = zone
            changed = True
    return changed


def normalize_roi(value: object) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("La zona del detector debe tener cuatro coordenadas")
    left, top, right, bottom = (max(0.0, min(1.0, float(item))) for item in value)
    if right - left < 0.1 or bottom - top < 0.1:
        raise ValueError("La zona del detector es demasiado pequeña")
    return [left, top, right, bottom]


def save_config(path: Path, config: AgentConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(json.dumps(asdict(config), indent=2), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def write_example(
    path: Path,
    *,
    cloud_api_url: str | None = None,
    storage_dir: str | None = None,
    relay_rtsp_url: str | None = None,
) -> None:
    config = AgentConfig()
    if cloud_api_url:
        config.cloud_api_url = cloud_api_url.rstrip("/")
    if storage_dir:
        config.storage_dir = storage_dir
    if relay_rtsp_url:
        config.relay_rtsp_url = relay_rtsp_url
    save_config(path, config)
