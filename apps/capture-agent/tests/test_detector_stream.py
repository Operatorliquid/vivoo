from pathlib import Path

from config import AgentConfig, CameraConfig, substream_path


def test_substream_path_for_common_cameras() -> None:
    assert substream_path("/stream1") == "/stream2"
    assert substream_path("stream1") == "/stream2"
    assert substream_path("/Streaming/Channels/101") == "/Streaming/Channels/102"
    assert substream_path("/cam/realmonitor?channel=1&subtype=0") == "/cam/realmonitor?channel=1&subtype=1"
    assert substream_path("/live") == ""
    assert substream_path("/stream2") == ""


def _runtime(tmp_path: Path, stream_path: str = "/stream1", pose_stream: int = 0):
    """``pose_stream=0`` is the behaviour up to 0.9.19: main stream unless the computer falls behind."""
    from runtime.agent import LocalAgentRuntime

    config = AgentConfig(
        agent_token="token", storage_dir=str(tmp_path / "media"), pose_stream=pose_stream,
        camera=CameraConfig(camera_id="camera-01", host="10.0.0.9", username="vivoo", password="secret",
                            stream_path=stream_path),
    )
    return LocalAgentRuntime(tmp_path / "agent.json", config)


def test_the_detector_watches_the_light_stream_from_the_first_match(tmp_path: Path) -> None:
    # A computer that keeps up never "fell behind", so it used to stay on the 4K
    # stream at 5 FPS for good. The light stream (15 FPS) is the default now.
    assert AgentConfig().pose_stream == 1
    runtime = _runtime(tmp_path, pose_stream=1)
    assert runtime._detector_source().endswith("/stream2")
    assert "stream1" in runtime.config.media_rtsp_url            # recording and second look keep the 4K one


def test_the_light_stream_is_left_when_it_does_not_answer_or_the_camera_has_none(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, pose_stream=1)
    runtime.gesture_monitor._source = runtime._detector_source()
    for _ in range(3):
        runtime._gesture_status("reconnecting", "Reconectando el detector a la cámara")
    assert runtime._detector_source() == runtime.config.media_rtsp_url
    assert _runtime(tmp_path, pose_stream=1)._detector_source() == runtime.config.media_rtsp_url     # remembered

    single = _runtime(tmp_path / "single", stream_path="/live", pose_stream=1)                        # no secondary stream
    assert single._detector_source() == single.config.media_rtsp_url


def test_the_platform_can_keep_the_detector_on_the_main_stream(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, pose_stream=2)
    runtime._set_detector_choice("sub")
    assert runtime._detector_source() == runtime.config.media_rtsp_url


def test_slow_detector_moves_to_the_light_stream_and_remembers_it(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    main = runtime.config.media_rtsp_url
    assert runtime._detector_source() == main

    runtime._watch_detector_speed(1.0, now=100.0)
    runtime._watch_detector_speed(1.1, now=110.0)
    assert runtime._detector_source() == main  # not yet: needs a sustained slowdown
    runtime._watch_detector_speed(0.9, now=116.0)

    assert runtime._detector_source().endswith("/stream2")
    assert "stream1" in runtime.config.camera.rtsp_url  # the recording keeps the main stream
    assert runtime.config.media_rtsp_url == main
    # A new process (next day) starts directly on the light stream.
    assert _runtime(tmp_path)._detector_source().endswith("/stream2")


def test_brief_slowdowns_do_not_switch(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    runtime._watch_detector_speed(1.0, now=0.0)
    runtime._watch_detector_speed(4.5, now=30.0)
    runtime._watch_detector_speed(1.0, now=40.0)
    runtime._watch_detector_speed(1.0, now=50.0)
    assert runtime._detector_source() == runtime.config.media_rtsp_url


def test_unanswering_light_stream_returns_to_the_main_one(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    runtime._set_detector_choice("sub")
    runtime.gesture_monitor._source = runtime.config.camera.substream_rtsp_url
    for _ in range(3):
        runtime._gesture_status("reconnecting", "Reconectando el detector a la cámara")
    assert runtime._detector_source() == runtime.config.media_rtsp_url
    runtime.gesture_monitor._source = runtime.config.media_rtsp_url
    runtime._watch_detector_speed(0.5, now=0.0)
    runtime._watch_detector_speed(0.5, now=100.0)
    assert runtime._detector_source() == runtime.config.media_rtsp_url  # never retried


def test_cameras_without_a_known_light_stream_stay_on_the_main_one(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, stream_path="/live")
    runtime._watch_detector_speed(0.5, now=0.0)
    runtime._watch_detector_speed(0.5, now=100.0)
    assert runtime._detector_source() == runtime.config.media_rtsp_url


def test_live_view_is_light_while_a_match_records(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    assert runtime.preview_source() == (runtime.config.media_rtsp_url, False)
    runtime.state.update(recording=True)
    url, light = runtime.preview_source()
    assert light is True and url.endswith("/stream2")


def test_light_stream_goes_through_the_relay(tmp_path: Path) -> None:
    from runtime.agent import LocalAgentRuntime

    config = AgentConfig(
        agent_token="token", storage_dir=str(tmp_path / "media"),
        relay_rtsp_url="rtsp://127.0.0.1:8554/tveo-abc",
        camera=CameraConfig(camera_id="camera-01", host="10.0.0.9", stream_path="/stream1"),
    )
    runtime = LocalAgentRuntime(tmp_path / "agent.json", config)
    assert config.detector_substream_url == "rtsp://127.0.0.1:8554/tveo-abc-sub"
    runtime._set_detector_choice("sub")
    assert runtime._detector_source() == "rtsp://127.0.0.1:8554/tveo-abc-sub"


def test_live_frames_feed_the_view_without_a_second_decoder() -> None:
    import threading

    from local.live_frames import LiveFrames

    frames = LiveFrames()
    assert frames.active is False
    received = []

    def consume():
        for frame in frames.frames(fps=50):
            received.append(frame)
            if len(received) == 2:
                return

    reader = threading.Thread(target=consume)
    reader.start()
    import time
    for value in ("a", "b"):
        time.sleep(0.05)
        frames.publish(value)
    reader.join(timeout=2)
    assert received == ["a", "b"]
    assert frames.active is True


def test_gesture_highlight_keeps_seconds_after_the_gesture() -> None:
    from runtime.agent import HIGHLIGHT_AFTER_SECONDS, HIGHLIGHT_BEFORE_SECONDS

    assert HIGHLIGHT_BEFORE_SECONDS == 30
    assert 5 <= HIGHLIGHT_AFTER_SECONDS <= 10


def test_gesture_clip_waits_after_the_gesture_and_includes_it(tmp_path: Path) -> None:
    import threading
    from datetime import datetime, timezone

    runtime = _runtime(tmp_path)
    runtime.state.update(active_session_id="00000000-0000-0000-0000-000000000001")
    runtime.flush_outbox = lambda: None
    runtime.highlight_after_seconds = 0.3
    captured = {}
    done = threading.Event()

    def clip(event, seconds=30, end_at=None):
        captured["seconds"] = seconds
        captured["after"] = (event.buffer_end_at - event.occurred_at).total_seconds()
        captured["ends_with_the_window"] = end_at == event.buffer_end_at.timestamp()
        done.set()

    runtime._queue_event_with_media = clip
    runtime._handle_gesture(0.95, datetime.now(timezone.utc))
    assert done.wait(timeout=3)
    assert captured["after"] == 0.3
    assert captured["seconds"] == 30.3
    assert captured["ends_with_the_window"]      # the clip is cut around the gesture, whenever it is cut


def test_a_gesture_confirmed_late_is_cut_at_once_around_the_gesture(tmp_path: Path) -> None:
    """The second look confirms 20 s after the gesture: nothing left to wait for."""
    import threading
    import time
    from datetime import datetime, timedelta, timezone

    runtime = _runtime(tmp_path)
    runtime.state.update(active_session_id="00000000-0000-0000-0000-000000000001")
    runtime.flush_outbox = lambda: None
    captured = {}
    done = threading.Event()

    def clip(event, seconds=30, end_at=None):
        captured["end_at"] = end_at
        done.set()

    runtime._queue_event_with_media = clip
    gesture = datetime.now(timezone.utc) - timedelta(seconds=20)
    started = time.monotonic()
    runtime._handle_gesture(0.95, gesture)
    assert done.wait(timeout=3)
    assert time.monotonic() - started < 2                       # it did not wait the 8 seconds again
    assert abs(captured["end_at"] - (gesture.timestamp() + runtime.highlight_after_seconds)) < 0.01


def test_decoded_frames_reach_the_live_view(tmp_path: Path) -> None:
    import shutil
    import subprocess
    import threading

    import pytest

    pytest.importorskip("numpy")
    if shutil.which("ffmpeg") is None:
        pytest.skip("FFmpeg no está instalado")
    from camera.frames import stream_bgr_frames

    video = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720:d=2:r=15",
         "-c:v", "libx264", "-preset", "ultrafast", str(video)],
        check=True,
    )
    tapped = []
    consumed = list(stream_bgr_frames(
        str(video), threading.Event(), width=1280, height=720, fps=15, on_frame=tapped.append,
    ))
    assert len(consumed) >= 25
    assert len(tapped) == len(consumed)
    assert tapped[0].shape == (720, 1280, 3)


def test_live_view_endpoint_streams_detector_frames_during_a_match(tmp_path: Path) -> None:
    import threading
    import time
    import urllib.request

    import pytest

    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    from local.live_frames import LiveFrames
    from local.server import serve_local_agent

    class Runtime:
        live_frames = LiveFrames()

        def shares_detector_frames(self):
            return True

    runtime = Runtime()
    server = serve_local_agent(runtime, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stop = threading.Event()

    def feed():
        while not stop.is_set():
            runtime.live_frames.publish(np.zeros((720, 1280, 3), dtype=np.uint8))
            time.sleep(0.03)

    threading.Thread(target=feed, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/preview.mjpeg?mode=live"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.headers["Content-Type"].startswith("multipart/x-mixed-replace")
            chunk = response.read(4096)
        assert chunk.startswith(b"--ffmpeg\r\nContent-Type: image/jpeg\r\nContent-Length: ")
        assert b"\xff\xd8" in chunk  # JPEG start marker
    finally:
        stop.set()
        server.shutdown()
