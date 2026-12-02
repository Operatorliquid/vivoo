from pathlib import Path

from config import AgentConfig, CameraConfig, substream_path


def test_substream_path_for_common_cameras() -> None:
    assert substream_path("/stream1") == "/stream2"
    assert substream_path("stream1") == "/stream2"
    assert substream_path("/Streaming/Channels/101") == "/Streaming/Channels/102"
    assert substream_path("/cam/realmonitor?channel=1&subtype=0") == "/cam/realmonitor?channel=1&subtype=1"
    assert substream_path("/live") == ""
    assert substream_path("/stream2") == ""


def _runtime(tmp_path: Path, stream_path: str = "/stream1"):
    from runtime.agent import LocalAgentRuntime

    config = AgentConfig(
        agent_token="token", storage_dir=str(tmp_path / "media"),
        camera=CameraConfig(camera_id="camera-01", host="10.0.0.9", username="vivoo", password="secret",
                            stream_path=stream_path),
    )
    return LocalAgentRuntime(tmp_path / "agent.json", config)


def test_slow_detector_moves_to_the_light_stream_and_remembers_it(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    main = runtime.config.media_rtsp_url
    assert runtime._detector_source() == main

    runtime._watch_detector_speed(1.0, now=100.0)
    runtime._watch_detector_speed(1.1, now=120.0)
    assert runtime._detector_source() == main  # not yet: needs a sustained slowdown
    runtime._watch_detector_speed(0.9, now=141.0)

    assert runtime._detector_source().endswith("/stream2")
    assert "stream1" in runtime.config.camera.rtsp_url  # the recording keeps the main stream
    assert runtime.config.media_rtsp_url == main
    # A new process (next day) starts directly on the light stream.
    assert _runtime(tmp_path)._detector_source().endswith("/stream2")


def test_brief_slowdowns_do_not_switch(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    runtime._watch_detector_speed(1.0, now=0.0)
    runtime._watch_detector_speed(4.5, now=30.0)
    runtime._watch_detector_speed(1.0, now=50.0)
    runtime._watch_detector_speed(1.0, now=80.0)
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
