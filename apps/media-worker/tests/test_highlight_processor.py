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


# --- Even frame times ---------------------------------------------------------

from clipping.highlight_processor import (  # noqa: E402
    FrameTiming, build_publish_command, even_timestamps, even_timestamps_filter,
    frame_timing_from_stamps, measure_frame_timing,
)


def _bursty_stamps(seconds: int = 8, rate: int = 25) -> list[float]:
    """What a hiccuping network leaves: 15 frames on time, then 10 stamped together."""
    stamps: list[float] = []
    for second in range(seconds):
        stamps.extend(second + index / rate for index in range(15))
        stamps.extend(second + 0.999 + index * 0.00001 for index in range(10))
    return stamps


def _frame_times(path: Path) -> list[float]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time",
         "-of", "csv=p=0", str(path)], check=True, capture_output=True, text=True,
    ).stdout
    return sorted(float(line.split(",")[0]) for line in out.splitlines() if line.strip())


def _bursty_video(path: Path, seconds: int = 6) -> Path:
    """25 fps video whose frames carry bunched timestamps, like a real bad recording."""
    plain = path.with_suffix(".plain.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x180:d={seconds}:r=25",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-pix_fmt", "yuv420p", "-c:a", "aac", str(plain)],
        check=True,
    )
    # 15 frames on time, then the last 10 of each second stamped (almost) together.
    bunch = (
        "if(lt(mod(N\\,25)\\,15)\\,N*0.04/TB\\,"
        "(floor(N/25)*25+24)*0.04/TB+mod(N\\,25)*0.0001/TB)"
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(plain), "-c", "copy",
         "-bsf:v", f"setts=ts={bunch}", "-f", "mpegts", str(path)],
        check=True,
    )
    plain.unlink()
    return path


def test_bursty_frame_times_are_recognised() -> None:
    timing = frame_timing_from_stamps([_bursty_stamps()])
    assert timing is not None and timing.uneven
    assert abs(timing.interval - 0.04) < 0.002


def test_steady_frame_times_are_left_alone() -> None:
    timing = frame_timing_from_stamps([[index / 30 for index in range(300)]])
    assert timing is not None and not timing.uneven
    assert abs(timing.interval - 1 / 30) < 0.0005
    assert frame_timing_from_stamps([[0.0, 0.04]]) is None  # too short to tell


def test_a_real_hole_between_samples_does_not_distort_the_rate() -> None:
    first = [index / 25 for index in range(200)]
    second = [3000 + index / 25 for index in range(200)]
    timing = frame_timing_from_stamps([first, second])
    assert timing is not None and abs(timing.interval - 0.04) < 0.0005 and not timing.uneven


def test_publish_command_only_evens_frames_when_asked() -> None:
    request = WatermarkRequest(Path("in.mp4"), Path("out.mp4"), WATERMARK)
    assert "-bsf:v" not in build_publish_command(request, hevc=True)
    command = build_publish_command(request, hevc=True, even_interval=0.04)
    expression = command[command.index("-bsf:v") + 1]
    assert expression == even_timestamps_filter(0.04)
    assert expression.startswith("setts=pts=") and "0.040000" in expression
    assert command[command.index("-c:v") + 1] == "copy"


@needs_ffmpeg
def test_bursty_video_gets_evenly_spaced_frames_without_reencoding(tmp_path: Path) -> None:
    source = _bursty_video(tmp_path / "bursty.ts")
    before = _frame_times(source)
    timing = measure_frame_timing(source)
    assert timing is not None and timing.uneven and abs(timing.interval - 0.04) < 0.003
    output = even_timestamps(source, tmp_path / "even.mp4")
    assert output is not None
    after = _frame_times(output)
    assert len(after) == len(before) == 150  # every frame is kept
    steps = [later - earlier for earlier, later in zip(after, after[1:])]
    assert 0.034 <= min(steps) and max(steps) <= 0.046
    # Still in step with the original clock, hence with the sound.
    assert abs((after[-1] - after[0]) - (before[-1] - before[0])) < 0.5
    assert _stream(output)["codec_name"] == "h264"
    assert measure_frame_timing(output).uneven is False  # type: ignore[union-attr]


@needs_ffmpeg
def test_steady_video_is_not_touched(tmp_path: Path) -> None:
    source = _source(tmp_path / "steady.mp4", "320x180", "libx264", seconds=6)
    assert even_timestamps(source, tmp_path / "even.mp4") is None
    assert not (tmp_path / "even.mp4").exists()


@needs_ffmpeg
def test_highlight_from_a_bursty_clip_keeps_every_frame(tmp_path: Path) -> None:
    source = _bursty_video(tmp_path / "bursty.ts")
    output = assemble_highlight(_Clip(source, tmp_path / "out.mp4", 0, 6, WATERMARK))
    times = _frame_times(output)
    assert len(times) == 150  # before the fix about 40% of the frames were dropped
    steps = [later - earlier for earlier, later in zip(times, times[1:])]
    assert 0.034 <= min(steps) and max(steps) <= 0.046
    assert not list(tmp_path.glob("*.even.mp4"))


@needs_ffmpeg
def test_bursty_match_is_published_with_even_frames(tmp_path: Path) -> None:
    source = _bursty_video(tmp_path / "match.ts", seconds=8)
    output = watermark_recording(WatermarkRequest(source, tmp_path / "out.mp4", WATERMARK))
    times = _frame_times(output)
    steps = [later - earlier for earlier, later in zip(times, times[1:])]
    assert len(times) == 200 and max(steps) <= 0.046 and min(steps) >= 0.034


def test_frame_timing_flags() -> None:
    assert FrameTiming(0.04, 0.5).uneven and not FrameTiming(0.04, 0.01).uneven


def test_the_club_mark_goes_top_right_in_a_box_of_its_own(tmp_path: Path) -> None:
    from clipping.highlight_processor import club_mark_box_for

    vivoo = tmp_path / "vivoo.png"; vivoo.write_bytes(b"png")
    club = tmp_path / "club.png"; club.write_bytes(b"png")
    assert club_mark_box_for(3840, 2160) == (614, 302)
    assert club_mark_box_for(3840, 2160, fit_1080=True) == (306, 150)      # the same share of a 1080p clip
    command = build_ffmpeg_command(ClipRequest(
        tmp_path / "in.mp4", tmp_path / "out.mp4", 0, 38, vivoo, watermark_width=690,
        club_mark_path=club, club_mark_box=club_mark_box_for(3840, 2160),
    ))
    graph = command[command.index("-filter_complex") + 1]
    assert command.count("-i") == 3 and str(club) in command
    # fitted into the box whatever its own size, and laid over the top-right corner
    assert "[2:v]scale=w=614:h=302:force_original_aspect_ratio=decrease" in graph
    assert "y=H*0.035" in graph and graph.endswith("[v]")
    assert "overlay=x=W-w-W*0.025:y=H-h-H*0.035" in graph                  # vivoo's stays bottom right

    # no club mark: exactly the command as it was
    plain = build_ffmpeg_command(ClipRequest(tmp_path / "in.mp4", tmp_path / "out.mp4", 0, 38, vivoo, watermark_width=690))
    assert plain.count("-i") == 2 and "[club]" not in plain[plain.index("-filter_complex") + 1]


def test_the_worker_keeps_the_club_mark_as_a_file(tmp_path: Path) -> None:
    import base64
    from jobs.highlight_worker import HighlightWorker

    worker = HighlightWorker(api=None, media_root=tmp_path)  # type: ignore[arg-type]
    content = b"\\x89PNG fake picture"
    first = worker._club_mark("data:image/png;base64," + base64.b64encode(content).decode())
    assert first is not None and first.read_bytes() == content and first.suffix == ".png"
    assert worker._club_mark("data:image/png;base64," + base64.b64encode(content).decode()) == first    # written once
    assert worker._club_mark("") is None and worker._club_mark(None) is None
    assert worker._club_mark("data:text/html;base64,AAAA") is None and worker._club_mark("data:image/png;base64,***") is None
