from pathlib import Path

import pytest

from clipping.highlight_processor import ClipRequest, build_ffmpeg_command


def test_builds_ffmpeg_command_for_a_30_second_highlight() -> None:
    command = build_ffmpeg_command(ClipRequest(Path("source.mp4"), Path("out.mp4"), 90, 30))
    assert command[:9] == ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "90", "-i", "source.mp4"]
    assert "-t" in command
    assert command[command.index("-t") + 1] == "30"
    assert command[command.index("-c") + 1] == "copy"
    assert command[-1] == "out.mp4"


def test_rejects_invalid_clip_boundaries() -> None:
    with pytest.raises(ValueError):
        build_ffmpeg_command(ClipRequest(Path("source.mp4"), Path("out.mp4"), -1, 30))
    with pytest.raises(ValueError):
        build_ffmpeg_command(ClipRequest(Path("source.mp4"), Path("out.mp4"), 0, 0))


def test_watermarked_highlight_is_baked_with_h264_instead_of_stream_copy(tmp_path: Path) -> None:
    watermark = tmp_path / "vivoo.png"
    watermark.write_bytes(b"png")

    command = build_ffmpeg_command(ClipRequest(
        Path("source.mp4"), Path("out.mp4"), 0, 30, watermark,
    ))

    assert "-filter_complex" in command
    assert "overlay=" in command[command.index("-filter_complex") + 1]
    assert "shortest=1" in command[command.index("-filter_complex") + 1]
    assert command[command.index("-c:v") + 1] == "libx264"
    assert "copy" not in command


import shutil  # noqa: E402
import subprocess  # noqa: E402


from clipping.highlight_processor import ClipRequest as _Clip, WatermarkRequest, assemble_highlight, video_codec, watermark_recording  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg no está instalado")
WATERMARK = Path(__file__).resolve().parents[1] / "assets" / "vivoo-watermark.png"


def _source(path: Path, size: str, codec: str, seconds: int = 2) -> Path:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:d={seconds}:r=10",
         "-c:v", codec, "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path


def _stream(path: Path) -> dict[str, str]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height",
         "-of", "default=noprint_wrappers=1", str(path)], check=True, capture_output=True, text=True,
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


@needs_ffmpeg
def test_h264_match_is_published_without_reencoding(tmp_path: Path) -> None:
    source = _source(tmp_path / "match.mp4", "3840x2160", "libx264")
    output = watermark_recording(WatermarkRequest(source, tmp_path / "out.mp4", WATERMARK))
    assert _stream(output) == {"codec_name": "h264", "width": "3840", "height": "2160"}


@needs_ffmpeg
def test_h265_match_is_published_untouched_in_4k(tmp_path: Path) -> None:
    source = _source(tmp_path / "match.mp4", "3840x2160", "libx265")
    assert video_codec(source) == "hevc"
    output = watermark_recording(WatermarkRequest(source, tmp_path / "out.mp4", WATERMARK))
    assert _stream(output) == {"codec_name": "hevc", "width": "3840", "height": "2160"}
    tag = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_tag_string",
         "-of", "default=nw=1:nk=1", str(output)], check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert tag == "hvc1"


@needs_ffmpeg
def test_h265_match_gets_a_1080p_h264_copy(tmp_path: Path) -> None:
    from clipping.highlight_processor import transcode_recording_fallback

    source = _source(tmp_path / "match.mp4", "3840x2160", "libx265")
    output = transcode_recording_fallback(WatermarkRequest(source, tmp_path / "out-1080p.mp4", WATERMARK))
    assert _stream(output) == {"codec_name": "h264", "width": "1920", "height": "1080"}


def test_published_codec_follows_the_source() -> None:
    from clipping.highlight_processor import published_video_codec

    assert published_video_codec("h264") == "h264"
    assert published_video_codec("hevc") == "hevc"
    assert published_video_codec("hevc/yuv420p10le") == "hevc"
    assert published_video_codec("hevc", burn_watermark=True) == "h264"
    assert published_video_codec("mjpeg") == "h264"


@needs_ffmpeg
def test_burn_option_keeps_the_previous_behaviour(tmp_path: Path) -> None:
    source = _source(tmp_path / "match.mp4", "1280x720", "libx264")
    output = watermark_recording(WatermarkRequest(source, tmp_path / "out.mp4", WATERMARK), burn_watermark=True)
    assert _stream(output) == {"codec_name": "h264", "width": "1280", "height": "720"}


@needs_ffmpeg
def test_highlights_keep_the_camera_resolution(tmp_path: Path) -> None:
    big = assemble_highlight(_Clip(_source(tmp_path / "big.mp4", "3840x2160", "libx264"), tmp_path / "big-out.mp4", 0, 2, WATERMARK))
    small = assemble_highlight(_Clip(_source(tmp_path / "small.mp4", "1280x720", "libx264"), tmp_path / "small-out.mp4", 0, 2, WATERMARK))
    assert (_stream(big)["width"], _stream(big)["height"]) == ("3840", "2160")
    assert (_stream(small)["width"], _stream(small)["height"]) == ("1280", "720")


def test_known_mark_width_scales_the_mark_once(tmp_path: Path) -> None:
    watermark = tmp_path / "vivoo.png"
    watermark.write_bytes(b"png")
    command = build_ffmpeg_command(ClipRequest(Path("source.mp4"), Path("out.mp4"), 0, 30, watermark, 690))
    graph = command[command.index("-filter_complex") + 1]
    assert "scale=690:-2" in graph
    assert "scale2ref" not in graph
    assert "-loop" not in command
    assert command[command.index("-t") + 1] == "30"
    assert command[command.index("-preset") + 1] == "veryfast"


def test_mark_width_follows_the_output_size() -> None:
    from clipping.highlight_processor import mark_width_for

    assert mark_width_for(3840, 2160) == 690
    assert mark_width_for(3840, 2160, fit_1080=True) == 344
    assert mark_width_for(1280, 720) == 230


@needs_ffmpeg
def test_4k_highlight_keeps_resolution_and_duration(tmp_path: Path) -> None:
    source = _source(tmp_path / "big.mp4", "3840x2160", "libx264", seconds=4)
    output = assemble_highlight(_Clip(source, tmp_path / "out.mp4", 1, 2, WATERMARK))
    assert (_stream(output)["width"], _stream(output)["height"]) == ("3840", "2160")
    duration = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(output)],
        check=True, capture_output=True, text=True,
    ).stdout)
    assert 1.5 <= duration <= 2.6
