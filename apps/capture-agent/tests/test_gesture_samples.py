"""Training examples: the skeleton of the player around every moment the detector judged."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from config import AgentConfig, CameraConfig
from inference.monitor import GestureMonitor
from inference.samples import SampleRecorder
from inference.yolo_pose import PosePerson
from runtime.agent import LocalAgentRuntime


def person(x: float, y: float, raised: bool = False, open_arms: bool = False, maybe: bool = False) -> PosePerson:
    keypoints = tuple((x + 0.001 * index, y - 0.002 * index, 0.9) for index in range(17))
    return PosePerson(
        raised=raised, confidence=0.9, inside_roi=True, body_height_ratio=0.3, left_wrist=(x - 0.05, y - 0.2),
        right_wrist=(x + 0.05, y - 0.2), local_motion_score=0.5, center=(x, y), open_arms=open_arms,
        maybe_raised=maybe or raised or open_arms, keypoints=keypoints,
    )


def test_an_example_holds_that_player_before_and_after_the_moment() -> None:
    made: list[dict] = []
    recorder = SampleRecorder(made.append)
    for index in range(60):                      # 5 s at 12 frames a second; a second player stands elsewhere
        at = index / 12
        recorder.frame([person(0.30 + 0.002 * index, 0.5), person(0.80, 0.4)], at)
        if index == 36:
            recorder.mark("live", at, ((0.372, 0.5), 0.3), rule="open", confidence=0.93)
    assert len(made) == 1
    sample = made[0]
    assert sample["kind"] == "live" and sample["rule"] == "open" and sample["center"] == [0.372, 0.5]
    times = [frame["t"] for frame in sample["frames"]]
    assert times[0] >= -2.5 and times[0] < -2.3 and 1.4 < times[-1] <= 1.5        # 2.5 s before, 1.5 s after
    assert all(frame["k"] is not None and len(frame["k"]) == 51 for frame in sample["frames"])
    # it is the player who was followed, never the one standing at 0.80
    assert all(0.25 < frame["k"][0] < 0.45 for frame in sample["frames"])
    json.dumps(sample)                            # plain numbers only: it goes out as JSON


def test_the_monitor_marks_highlights_and_doubts() -> None:
    made: list[dict] = []
    asked: list[tuple] = []
    look = SimpleNamespace(request=lambda c, b, at: asked.append((c, b, at)) or True, settle=lambda at, w: None, on_sample=None)
    monitor = GestureMonitor(None, lambda *_: None, lambda *_: None, hold_seconds=0.5, minimum_positive_ratio=0.75,  # type: ignore[arg-type]
                             minimum_local_motion=0.03, minimum_wrist_lift_ratio=0.0)
    monitor.attach_second_look(look)
    monitor.attach_samples(SampleRecorder(made.append))
    assert look.on_sample is not None            # the second look hands in what it saw, too
    monitor._time_of_day = lambda at: 1_800_000_000.0 + at   # type: ignore[method-assign]
    fired = None
    for index in range(72):
        at = index / 12
        up = 12 <= index < 30
        result = monitor.observe([person(0.4, 0.5, raised=up)], at)
        fired = fired or result
    assert fired is not None
    kinds = [sample["kind"] for sample in made]
    assert "live" in kinds
    live = next(sample for sample in made if sample["kind"] == "live")
    assert live["rule"] == "plain" and live["at"] > 1_800_000_000 and any(frame["t"] > 1.0 for frame in live["frames"])


def test_examples_wait_on_disk_until_the_server_takes_them(tmp_path: Path) -> None:
    config = AgentConfig(storage_dir=str(tmp_path / "media"), camera=CameraConfig(camera_id="camera-01", host="camera.local"))
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    sent: list[tuple[str, list]] = []
    for index in range(11):
        runtime._keep_gesture_sample({"kind": "doubt", "at": 1.0 + index, "frames": [{"t": 0.0, "k": [0.5] * 51}]})
    spool = runtime._sample_spool()
    assert len(spool.read_text().splitlines()) == 11

    def offline(device, samples):
        raise OSError("sin internet")
    runtime.api = SimpleNamespace(send_gesture_samples=offline)
    assert runtime.flush_gesture_samples() == 0 and len(spool.read_text().splitlines()) == 11      # nothing lost

    runtime.api = SimpleNamespace(send_gesture_samples=lambda device, samples: sent.append((device, samples)))
    assert runtime.flush_gesture_samples() == 8 and len(spool.read_text().splitlines()) == 3
    assert runtime.flush_gesture_samples() == 3 and not spool.exists()
    assert sent[0][0] == "camera-01" and [len(batch) for _, batch in sent] == [8, 3]
    assert sent[0][1][0]["app"] and sent[0][1][0]["holds"] == [config.gesture_hold_seconds, config.gesture_open_hold_seconds]
    assert runtime.flush_gesture_samples() == 0
