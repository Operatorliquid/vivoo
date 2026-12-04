"""The club computer tells its own state: processor, camera link, suspensions."""
import json
import subprocess
from pathlib import Path

from runtime import health
from runtime.health import HealthMonitor, read_power_events, recording_steadiness


class Clock:
    def __init__(self, value: float = 1_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


def monitor(tmp_path: Path, wall: Clock, steady: Clock, **kwargs) -> HealthMonitor:
    return HealthMonitor(tmp_path, clock=steady, wall_clock=wall, **kwargs)


def test_a_frozen_process_is_reported_as_a_stall(tmp_path: Path) -> None:
    wall, steady = Clock(), Clock(50.0)
    watcher = monitor(tmp_path, wall, steady)
    for _ in range(5):
        watcher.tick()
        wall.value += 1
        steady.value += 1
    assert watcher.snapshot()["stall_count"] == 0
    wall.value += 42 * 60          # Windows suspended the computer for 42 minutes
    watcher.tick()
    report = watcher.snapshot()
    assert report["stall_count"] == 1
    assert 2515 <= report["stalls"][0]["seconds"] <= 2525
    assert report["stalls"][0]["at"].endswith("+00:00")
    wall.value += 1
    watcher.tick()
    assert watcher.snapshot()["stall_count"] == 1   # counted once


def test_report_names_the_computer_and_survives_missing_measurements(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(health, "cpu_times", lambda: None)
    monkeypatch.setattr(health, "memory_status", lambda: None)
    monkeypatch.setattr(health, "system_uptime_seconds", lambda: None)
    watcher = monitor(tmp_path, Clock(), Clock())
    watcher.tick()
    report = watcher.snapshot()
    assert report["cpu_percent"] is None and report["memory_percent"] is None
    assert report["cpu_model"] and report["cpu_cores"] >= 1
    assert report["camera_connect_ms"] is None and report["recording_feed"] is None
    json.dumps(report)   # it travels as JSON


def test_processor_load_is_averaged_and_the_peak_restarts_with_each_report(tmp_path: Path, monkeypatch) -> None:
    samples = iter([(0.0, 0.0), (90.0, 100.0), (110.0, 200.0), (200.0, 300.0), (200.0, 300.0)])
    monkeypatch.setattr(health, "cpu_times", lambda: next(samples))
    wall, steady = Clock(), Clock()
    watcher = monitor(tmp_path, wall, steady)   # takes the first sample
    for _ in range(3):
        wall.value += 1
        steady.value += 1
        watcher.tick()                          # loads: 10%, 80%, 10%
    report = watcher.snapshot()
    assert report["cpu_percent"] == 33.3 and report["cpu_peak_percent"] == 80.0
    assert watcher.snapshot()["cpu_peak_percent"] == 0.0


def test_camera_link_and_recording_feed_are_measured_on_their_own_schedule(tmp_path: Path, monkeypatch) -> None:
    answers = iter([3.2, None, 12.0, 8.0, 41.0])
    monkeypatch.setattr(health, "connect_milliseconds", lambda host, port: next(answers))
    measured: list[Path] = []

    def steadiness(segment: Path):
        measured.append(segment)
        return {"fps": 24.8, "burst_share": 0.57, "longest_gap_ms": 448}

    monkeypatch.setattr(health, "recording_steadiness", steadiness)
    wall, steady = Clock(), Clock()
    segments = iter([tmp_path / "segment-001.ts", tmp_path / "segment-001.ts", tmp_path / "segment-013.ts"])
    watcher = monitor(
        tmp_path, wall, steady,
        camera_address=lambda: ("192.168.1.50", 554), latest_segment=lambda: next(segments),
    )
    for _ in range(125):   # two minutes and a bit, one tick per second
        watcher.tick()
        wall.value += 1
        steady.value += 1
    report = watcher.snapshot()
    assert report["camera_connect_ms"] == 41.0 and report["camera_connect_max_ms"] == 41.0
    assert report["camera_connect_failures"] == 1
    assert report["recording_feed"] == {"fps": 24.8, "burst_share": 0.57, "longest_gap_ms": 448}
    assert [path.name for path in measured] == ["segment-001.ts", "segment-013.ts"]   # never the same twice


def test_recording_steadiness_reads_bursts_from_the_frame_times(tmp_path: Path) -> None:
    stamps = []
    for second in range(4):
        stamps += [second + index / 25 for index in range(15)]
        stamps += [second + 0.999 + index * 0.00001 for index in range(10)]

    def runner(command, **_kwargs):
        assert command[0] == "ffprobe" and command[-1].endswith("segment-007.ts")
        return subprocess.CompletedProcess(command, 0, "".join(f"{stamp:.6f},\n" for stamp in stamps), "")

    result = recording_steadiness(tmp_path / "segment-007.ts", runner)
    assert result is not None
    assert 24.0 <= result["fps"] <= 26.0
    assert 0.3 <= result["burst_share"] <= 0.45 and result["longest_gap_ms"] >= 380

    def broken(command, **_kwargs):
        raise OSError("ffprobe missing")

    assert recording_steadiness(tmp_path / "segment-007.ts", broken) is None


def test_power_events_come_from_the_desktop_app_file(tmp_path: Path) -> None:
    path = tmp_path / "power-events.json"
    assert read_power_events(path) == []
    path.write_text(json.dumps(
        [{"type": "app-started", "at": "2026-12-03T10:00:00.000Z"}]
        + [{"type": kind, "at": f"2026-12-03T20:{minute}:00.000Z"} for kind, minute in (("suspend", 13), ("resume", 55))]
    ), encoding="utf-8")
    assert [item["type"] for item in read_power_events(path)] == ["app-started", "suspend", "resume"]
    assert monitor(tmp_path, Clock(), Clock()).snapshot()["power_events"][-1]["type"] == "resume"
    path.write_text("not json", encoding="utf-8")
    assert read_power_events(path) == []


def test_power_events_are_read_from_where_the_desktop_app_says(tmp_path: Path, monkeypatch) -> None:
    elsewhere = tmp_path / "CourtVision" / "power-events.json"
    elsewhere.parent.mkdir()
    elsewhere.write_text(json.dumps([{"type": "suspend", "at": "2026-12-04T14:03:00.000Z"}]), encoding="utf-8")
    monkeypatch.setenv("COURTVISION_POWER_EVENTS", str(elsewhere))
    report = monitor(tmp_path / "media", Clock(), Clock()).snapshot()
    assert [item["type"] for item in report["power_events"]] == ["suspend"]
