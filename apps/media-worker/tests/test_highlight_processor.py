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

import pytest  # noqa: E402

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
def test_h265_match_is_converted_to_browser_friendly_1080p(tmp_path: Path) -> None:
    source = _source(tmp_path / "match.mp4", "3840x2160", "libx265")
    assert video_codec(source) == "hevc"
    output = watermark_recording(WatermarkRequest(source, tmp_path / "out.mp4", WATERMARK))
    assert _stream(output) == {"codec_name": "h264", "width": "1920", "height": "1080"}


@needs_ffmpeg
def test_burn_option_keeps_the_previous_behaviour(tmp_path: Path) -> None:
    source = _source(tmp_path / "match.mp4", "1280x720", "libx264")
    output = watermark_recording(WatermarkRequest(source, tmp_path / "out.mp4", WATERMARK), burn_watermark=True)
    assert _stream(output) == {"codec_name": "h264", "width": "1280", "height": "720"}


@needs_ffmpeg
def test_4k_highlights_are_capped_at_1080p_and_small_ones_are_not_upscaled(tmp_path: Path) -> None:
    big = assemble_highlight(_Clip(_source(tmp_path / "big.mp4", "3840x2160", "libx264"), tmp_path / "big-out.mp4", 0, 2, WATERMARK))
    small = assemble_highlight(_Clip(_source(tmp_path / "small.mp4", "1280x720", "libx264"), tmp_path / "small-out.mp4", 0, 2, WATERMARK))
    portrait = assemble_highlight(_Clip(_source(tmp_path / "tall.mp4", "2160x3840", "libx264"), tmp_path / "tall-out.mp4", 0, 2, WATERMARK))
    assert (_stream(big)["width"], _stream(big)["height"]) == ("1920", "1080")
    assert (_stream(small)["width"], _stream(small)["height"]) == ("1280", "720")
    assert (_stream(portrait)["width"], _stream(portrait)["height"]) == ("1080", "1920")
