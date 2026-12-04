from __future__ import annotations

import os
import signal
import threading
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class ClipRequest:
    source_path: Path
    output_path: Path
    start_offset_seconds: int
    duration_seconds: int
    watermark_path: Path | None = None
    # Width in pixels of the burned mark. When known, the mark is scaled once
    # instead of on every frame, which is what makes 4K highlights affordable.
    watermark_width: int | None = None
    # 1080p plan: the clip is reduced to 1080p (4K plan keeps the camera's size).
    fit_1080: bool = False
    # The club's own mark, top right. Whatever the picture it uploaded, it is
    # fitted into the same box (``club_mark_box``) so it looks alike everywhere.
    club_mark_path: Path | None = None
    club_mark_box: tuple[int, int] | None = None


@dataclass(frozen=True)
class WatermarkRequest:
    source_path: Path
    output_path: Path
    watermark_path: Path


# Highlights keep the camera's full resolution: they are what players share.
# Only full matches that must be converted from H.265 are reduced to 1080p, so
# a 90-minute 4K conversion does not take hours on the server.
FIT_1080 = "scale=w='min(iw,1920)':h='min(ih,1920)':force_original_aspect_ratio=decrease:force_divisible_by=2"

WATERMARK_FILTER = (
    "[1:v]format=rgba,colorchannelmixer=aa=0.82[mark];"
    "[mark][0:v]scale2ref=w=trunc(main_w*0.18/2)*2:h=-1[wm][base];"
    "[base][wm]overlay=x=W-w-W*0.025:y=H-h-H*0.035:format=auto:shortest=1:eof_action=endall[v]"
)


# x264 "veryfast" keeps 4K highlights at roughly 2x real time on the 2-vCPU
# server; CRF 20 is visually transparent against what the cameras deliver, so
# re-encoding with the mark does not add a visible generation loss.
# Every frame keeps its own time (fine time base, no fixed-rate grid): on a
# coarse grid the encoder drops the frames that land on the same slot.
ENCODE_ARGS = [
    "-fps_mode:v", "vfr", "-enc_time_base:v", "1/90000",
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
]


# The club's mark sits top right, inside a box of 16% of the width by 14% of the
# height: a square logo and a wide one end up with a similar weight, and the
# size never depends on the picture the club uploaded.
CLUB_MARK_WIDTH = 0.16
CLUB_MARK_HEIGHT = 0.14
CLUB_MARK_OPACITY = 0.92


def club_mark_box_for(width: int, height: int, fit_1080: bool = False) -> tuple[int, int]:
    """Box (even width and height) the club's mark is fitted into, for a source of that size."""
    if fit_1080:
        factor = min(1.0, 1920 / max(width, 1), 1920 / max(height, 1))
        width, height = int(width * factor), int(height * factor)
    return max(2, int(width * CLUB_MARK_WIDTH) // 2 * 2), max(2, int(height * CLUB_MARK_HEIGHT) // 2 * 2)


def _watermark_args(
    watermark_path: Path,
    duration_seconds: int | None = None,
    fit_1080: bool = False,
    mark_width: int | None = None,
    club_mark_path: Path | None = None,
    club_mark_box: tuple[int, int] | None = None,
) -> list[str]:
    if not watermark_path.is_file():
        raise FileNotFoundError(f"Marca de agua no encontrada: {watermark_path}")
    if mark_width:
        # Fast path: one still image scaled a single time; overlay repeats it
        # for the whole clip. Measured on the server with a 4K clip this cuts
        # a third of the processing time compared to scale2ref.
        source = f"[0:v]{FIT_1080}[src];" if fit_1080 else ""
        base = "[src]" if fit_1080 else "[0:v]"
        args = ["-i", str(watermark_path)]
        club = club_mark_path is not None and club_mark_box is not None and club_mark_path.is_file()
        filter_graph = (
            f"{source}[1:v]scale={int(mark_width)}:-2,format=rgba,colorchannelmixer=aa=0.82[wm];"
            f"{base}[wm]overlay=x=W-w-W*0.025:y=H-h-H*0.035:format=yuv420[{'marked' if club else 'v'}]"
        )
        if club:
            box_width, box_height = club_mark_box  # type: ignore[misc]
            args.extend(["-i", str(club_mark_path)])
            # A soft dark halo under the mark keeps white lettering readable
            # over a bright wall; it is the mark's own shape, blurred.
            blur = max(2.0, box_height * 0.03)
            pad = int(blur * 3) // 2 * 2 + 2
            filter_graph += (
                f";[2:v]scale=w={int(box_width)}:h={int(box_height)}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"format=rgba,pad=w=iw+{2 * pad}:h=ih+{2 * pad}:x={pad}:y={pad}:color=black@0,split[clubA][clubB];"
                f"[clubB]colorchannelmixer=rr=0:gg=0:bb=0:aa=0.55,gblur=sigma={blur:.1f}[halo];"
                f"[clubA]colorchannelmixer=aa={CLUB_MARK_OPACITY}[club];"
                f"[marked][halo]overlay=x=W-w-W*0.025+{pad}:y=H*0.035-{pad}:format=yuv420[shaded];"
                f"[shaded][club]overlay=x=W-w-W*0.025+{pad}:y=H*0.035-{pad}:format=yuv420[v]"
            )
        args.extend(["-filter_complex", filter_graph, "-map", "[v]", "-map", "0:a?"])
        if duration_seconds is not None:
            args.extend(["-t", str(duration_seconds)])
        args.extend(ENCODE_ARGS)
        return args
    args = [
        "-loop", "1", "-framerate", "1", "-i", str(watermark_path),
    ]
    if duration_seconds is not None:
        args.extend(["-t", str(duration_seconds)])
    args.extend([
        "-filter_complex", f"[0:v]{FIT_1080}[src];" + WATERMARK_FILTER.replace("[mark][0:v]", "[mark][src]", 1)
        if fit_1080 else WATERMARK_FILTER,
        "-map", "[v]", "-map", "0:a?",
        *ENCODE_ARGS,
        "-shortest",
    ])
    return args


def mark_width_for(width: int, height: int, fit_1080: bool = False) -> int:
    """Mark width (18% of the output width, even) for a source of ``width``x``height``."""
    if fit_1080:
        factor = min(1.0, 1920 / max(width, 1), 1920 / max(height, 1))
        width = int(width * factor)
    return max(2, int(width * 0.18) // 2 * 2)


def build_ffmpeg_command(request: ClipRequest) -> list[str]:
    if request.start_offset_seconds < 0:
        raise ValueError("start_offset_seconds cannot be negative")
    if request.duration_seconds <= 0:
        raise ValueError("duration_seconds must be positive")
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        str(request.start_offset_seconds),
        "-i",
        str(request.source_path),
    ]
    if request.watermark_path is not None:
        command.extend(_watermark_args(
            request.watermark_path, request.duration_seconds, mark_width=request.watermark_width,
            fit_1080=request.fit_1080, club_mark_path=request.club_mark_path, club_mark_box=request.club_mark_box,
        ))
    else:
        command.extend([
            "-t", str(request.duration_seconds),
            "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
            "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
        ])
    command.append(str(request.output_path))
    return command


def build_publish_command(
    request: WatermarkRequest, hevc: bool = False, even_interval: float | None = None,
) -> list[str]:
    """Publish a match as-is: a remux takes seconds instead of a full re-encode.

    H.265 is tagged ``hvc1`` so Safari and Chrome's hardware decoders accept it.
    ``even_interval`` (seconds per frame) also spaces the frames evenly, still
    without re-encoding (see ``even_timestamps_filter``).
    """
    if request.source_path.resolve() == request.output_path.resolve():
        raise ValueError("La salida debe ser distinta del archivo fuente")
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(request.source_path),
        "-map", "0:v:0", "-map", "0:a?", "-c:v", "copy", *(["-tag:v", "hvc1"] if hevc else []),
        *(["-bsf:v", even_timestamps_filter(even_interval)] if even_interval else []),
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(request.output_path),
    ]


def build_fallback_command(request: WatermarkRequest) -> list[str]:
    """1080p H.264 copy of a 4K H.265 match, at the lowest CPU priority."""
    if request.source_path.resolve() == request.output_path.resolve():
        raise ValueError("La salida debe ser distinta del archivo fuente")
    nice = shutil.which("nice")
    return [
        *([nice, "-n", "19"] if nice else []),
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(request.source_path),
        "-map", "0:v:0", "-map", "0:a?", "-vf", FIT_1080,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(request.output_path),
    ]


def build_watermark_command(
    request: WatermarkRequest, fit_1080: bool = False, mark_width: int | None = None,
) -> list[str]:
    if request.source_path.resolve() == request.output_path.resolve():
        raise ValueError("La salida marcada debe ser distinta del archivo fuente")
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(request.source_path),
        *_watermark_args(request.watermark_path, fit_1080=fit_1080, mark_width=mark_width),
        str(request.output_path),
    ]


def video_codec(path: Path) -> str:
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,pix_fmt",
            "-of", "default=noprint_wrappers=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    values = dict(line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line)
    codec = values.get("codec_name", "")
    # Every browser plays 8-bit H.264; 10-bit or H.265 must be converted.
    return codec if values.get("pix_fmt", "yuv420p") in {"yuv420p", "yuvj420p"} else f"{codec}/{values.get('pix_fmt')}"


def video_size(path: Path) -> tuple[int, int] | None:
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                "-of", "csv=p=0:s=x", str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        width, height = probe.stdout.strip().splitlines()[0].split("x")[:2]
        return int(width), int(height)
    except (subprocess.SubprocessError, ValueError, IndexError, OSError):
        return None


def _media_duration(path: Path) -> float:
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return max(1.0, float(probe.stdout.strip()))


def _run(command: list[str], timeout: int, label: str) -> None:
    try:
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or str(error)).strip()[-1000:]
        raise RuntimeError(f"FFmpeg no pudo procesar {label}: {detail}") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"FFmpeg excedió el tiempo máximo procesando {label}") from error


# The server is small: a highlight or a new match must never fight for CPU and
# memory with the hours-long 1080p copy, so that one is frozen meanwhile.
_background_lock = threading.Lock()
_background: dict[str, object] = {"process": None, "holds": 0}


def _signal_background(sig: int) -> None:
    process = _background["process"]
    if process is not None and process.poll() is None:  # type: ignore[union-attr]
        try:
            os.kill(process.pid, sig)  # type: ignore[union-attr]
        except OSError:
            pass


def hold_background() -> None:
    """Freeze the background transcode while foreground work runs."""
    with _background_lock:
        _background["holds"] = int(_background["holds"]) + 1  # type: ignore[call-overload]
        _signal_background(signal.SIGSTOP)


def release_background() -> None:
    with _background_lock:
        _background["holds"] = max(0, int(_background["holds"]) - 1)  # type: ignore[call-overload]
        if not _background["holds"]:
            _signal_background(signal.SIGCONT)


def _run_background(command: list[str], timeout: int, label: str) -> None:
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    with _background_lock:
        _background["process"] = process
        if _background["holds"]:
            _signal_background(signal.SIGSTOP)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.communicate()
        raise RuntimeError(f"FFmpeg excedió el tiempo máximo procesando {label}") from error
    finally:
        with _background_lock:
            _background["process"] = None
    if process.returncode:
        detail = (stderr or stdout or "").strip()[-1000:]
        raise RuntimeError(f"FFmpeg no pudo procesar {label}: {detail}")


# --- Even frame times -------------------------------------------------------
# The camera films at a steady rate, but when the club's network hiccups the
# frames reach the PC in bursts and get stamped with their arrival time: ten
# frames "at the same instant", then half a second of nothing. Every frame is
# there, yet players show it as a stutter (and a re-encode drops the frames
# that share a timestamp). The fix is to write the frames back at an even pace,
# following the original clock closely enough to stay in step with the sound.
TIMING_GAIN = 0.2          # share of the pace corrected per second of lag
TIMING_MAX_CORRECTION = 0.10   # the pace never changes more than 10%
TIMING_LEAD = 0.12         # bursts arrive late: aim this far ahead of their stamp
TIMING_JUMP = 1.5          # a hole this long is real (frames lost): keep it
IRREGULAR_SHARE = 0.05     # below this share of uneven steps a video is left alone


@dataclass(frozen=True)
class FrameTiming:
    interval: float    # seconds between frames at the camera's real rate
    irregular: float   # share of frames that are not one interval apart

    @property
    def uneven(self) -> bool:
        return self.irregular > IRREGULAR_SHARE


def frame_timing_from_stamps(runs: list[list[float]]) -> FrameTiming | None:
    """Real frame interval and unevenness from the frame times of one or more stretches."""
    window = 50
    means: list[float] = []
    steps: list[float] = []
    for run in runs:
        steps.extend(later - earlier for earlier, later in zip(run, run[1:]))
        means.extend(
            (run[index + window] - run[index]) / window for index in range(0, len(run) - window, 5)
        )
    if not means or not steps:
        return None
    means.sort()
    interval = means[len(means) // 2]
    if not 1 / 120 <= interval <= 1 / 5:
        return None
    uneven = sum(1 for step in steps if step < interval * 0.8 or step > interval * 1.25)
    return FrameTiming(interval, uneven / len(steps))


def measure_frame_timing(path: Path, duration: float | None = None) -> FrameTiming | None:
    """Sample the frame times of ``path``; ``None`` when they cannot be trusted."""
    command = ["ffprobe", "-v", "error", "-select_streams", "v:0"]
    if duration is not None and duration > 240:
        # A long match: three 40-second samples tell the same story as the whole file.
        command.extend([
            "-read_intervals", ",".join(f"{duration * share:.0f}%+40" for share in (0.1, 0.5, 0.85)),
        ])
    command.extend(["-show_entries", "packet=pts_time,dts_time", "-of", "csv=p=0", str(path)])
    try:
        probe = subprocess.run(command, check=True, capture_output=True, text=True, timeout=180)
    except (subprocess.SubprocessError, OSError):
        return None
    runs: list[list[float]] = [[]]
    for line in probe.stdout.splitlines():
        parts = line.strip().split(",")
        try:
            pts, dts = float(parts[0]), float(parts[1])
        except (ValueError, IndexError):
            continue
        if abs(pts - dts) > 0.0005:
            return None  # frames stored out of order (B-frames): leave the video alone
        if runs[-1] and not 0 <= pts - runs[-1][-1] < 5:
            runs.append([])
        runs[-1].append(pts)
    return frame_timing_from_stamps(runs)


def even_timestamps_filter(interval: float) -> str:
    """FFmpeg bitstream filter that spaces the frames ``interval`` seconds apart.

    Each frame goes one interval after the previous one, a little faster or
    slower (never more than 10%) to follow the original clock. Only a hole
    longer than ``TIMING_JUMP`` seconds is kept, because there the frames were
    really lost. Nothing is decoded: it works on a plain copy.
    """
    def expression(stamp: str, previous: str) -> str:
        lag = f"(({stamp}-{previous})*TB-{interval:.6f}-{TIMING_LEAD})"
        return (
            f"if(eq(N,0),{stamp},if(gt({lag},{TIMING_JUMP}),{stamp}-{TIMING_LEAD}/TB,"
            f"{previous}+({interval:.6f}/TB)*(1+clip({TIMING_GAIN}*{lag},"
            f"-{TIMING_MAX_CORRECTION},{TIMING_MAX_CORRECTION}))))"
        ).replace(",", "\\,")
    return f"setts=pts={expression('PTS', 'PREV_OUTPTS')}:dts={expression('DTS', 'PREV_OUTDTS')}"


def build_even_timestamps_command(source: Path, output_path: Path, interval: float) -> list[str]:
    if source.resolve() == output_path.resolve():
        raise ValueError("La salida debe ser distinta del archivo fuente")
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
        "-bsf:v", even_timestamps_filter(interval), str(output_path),
    ]


def even_timestamps(source: Path, output_path: Path, timing: FrameTiming | None = None) -> Path | None:
    """Copy of ``source`` with evenly spaced frames, or ``None`` when it needs none.

    It never raises: a video with uneven frames is still better than no video.
    """
    try:
        timing = timing or measure_frame_timing(source)
        if timing is None or not timing.uneven:
            return None
        output_path.parent.mkdir(parents=True, exist_ok=True)
        _run(build_even_timestamps_command(source, output_path, timing.interval), 900, "los tiempos del video")
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg no generó el video con tiempos parejos")
        return output_path
    except Exception as error:
        print(f"Frame times left as recorded: {error}", flush=True)
        output_path.unlink(missing_ok=True)
        return None


def assemble_highlight(request: ClipRequest) -> Path:
    request.output_path.parent.mkdir(parents=True, exist_ok=True)
    if request.watermark_path is not None and request.watermark_width is None:
        size = video_size(request.source_path)
        if size is not None:
            request = replace(
                request, watermark_width=mark_width_for(*size, fit_1080=request.fit_1080),
                club_mark_box=club_mark_box_for(*size, fit_1080=request.fit_1080) if request.club_mark_path else None,
            )
    # Frames that arrived in bursts are spaced evenly first; otherwise the
    # encoder drops the ones that share a timestamp and the clip stutters.
    evened = even_timestamps(
        request.source_path, request.output_path.with_name(request.output_path.stem + ".even.mp4"),
    )
    if evened is not None:
        request = replace(request, source_path=evened)
    try:
        # 4K re-encoding runs near 2x real time on the server; leave ample margin.
        try:
            _run(build_ffmpeg_command(request), max(900, request.duration_seconds * 30), "el highlight")
        except RuntimeError as error:
            if request.club_mark_path is None:
                raise
            # A club picture FFmpeg cannot read must never cost the players their highlight.
            print(f"Club mark left out: {error}", flush=True)
            request = replace(request, club_mark_path=None, club_mark_box=None)
            _run(build_ffmpeg_command(request), max(900, request.duration_seconds * 30), "el highlight")
    finally:
        if evened is not None:
            evened.unlink(missing_ok=True)
    return request.output_path


def published_video_codec(source_codec: str, burn_watermark: bool = False) -> str:
    """Codec of the published full match for a source in ``source_codec``."""
    if not burn_watermark and source_codec == "h264":
        return "h264"
    if not burn_watermark and source_codec.startswith("hevc"):
        return "hevc"
    return "h264"


def watermark_recording(request: WatermarkRequest, burn_watermark: bool = False) -> Path:
    """Prepare the full match for the dashboard and the players.

    H.264 and H.265 matches are published untouched, in the camera's full
    resolution, almost instantly (the dashboard draws the vivoo mark over the
    player). H.265 later gets a 1080p H.264 copy for devices that cannot play
    it (see ``transcode_recording_fallback``). Other codecs, or
    ``burn_watermark``, are re-encoded to H.264 at up to 1080p with the mark.
    """
    request.output_path.parent.mkdir(parents=True, exist_ok=True)
    duration = _media_duration(request.source_path)
    codec = video_codec(request.source_path)
    if not burn_watermark and (codec == "h264" or codec.startswith("hevc")):
        timing = measure_frame_timing(request.source_path, duration)
        timeout = max(300, int(duration / 10) + 120)
        hevc = codec.startswith("hevc")
        if timing is not None and timing.uneven:
            try:
                _run(build_publish_command(request, hevc, timing.interval), timeout, "el partido completo")
                return request.output_path
            except RuntimeError as error:
                # Publishing matters more than the even pace: go on as recorded.
                print(f"Frame times left as recorded: {error}", flush=True)
        _run(build_publish_command(request, hevc), timeout, "el partido completo")
        return request.output_path
    browser_ready = codec == "h264"
    timeout = min(21_600, max(600, int(duration * 4) + 300))
    fit_1080 = not browser_ready
    size = video_size(request.source_path)
    mark_width = mark_width_for(*size, fit_1080=fit_1080) if size else None
    _run(
        build_watermark_command(request, fit_1080=fit_1080, mark_width=mark_width),
        timeout,
        "el partido completo",
    )
    return request.output_path


def thumbnail_key(storage_key: str) -> str:
    """Where the still picture of a published video lives (the API uses the same rule)."""
    name = storage_key.rsplit("/", 1)[-1]
    stem = storage_key.rsplit(".", 1)[0] if "." in name else storage_key
    return f"thumbnails/{stem}.jpg"


def build_thumbnail_command(video: Path | str, output_path: Path, at_seconds: float = 1.0) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{at_seconds:.2f}", "-i", str(video),
        "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "5", str(output_path),
    ]


def make_thumbnail(video: Path | str, output_path: Path, at_seconds: float = 1.0) -> Path:
    """One small JPEG so the library shows a picture instead of opening the 4K video."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    _run(build_thumbnail_command(video, output_path, at_seconds), 120, "la miniatura")
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError("FFmpeg no generó la miniatura")
    return output_path


def exceeds_1080p(path: Path) -> bool:
    size = video_size(path)
    return size is not None and max(size) > 1920


def build_join_chunks_command(list_path: Path, output_path: Path, rotation_degrees: int = 0) -> list[str]:
    """Join the chunks of a progressively uploaded match without re-encoding."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "concat", "-safe", "0",
        *(["-display_rotation:v:0", str(rotation_degrees)] if rotation_degrees else []),
        "-i", str(list_path),
        "-map", "0:v:0", "-map", "0:a?", "-c", "copy", str(output_path),
    ]


def join_recording_chunks(chunk_paths: list[Path], output_path: Path, rotation_degrees: int = 0) -> Path:
    """Rebuild the full match from the chunks the club PC uploaded while it was played."""
    if not chunk_paths:
        raise ValueError("El partido no tiene partes para unir")
    missing = [path for path in chunk_paths if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"Falta una parte del partido: {missing[0].name}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    list_path = output_path.with_suffix(".chunks.txt")
    list_path.write_text(
        "".join("file '" + str(path.resolve()).replace("'", "'\\''") + "'\n" for path in chunk_paths),
        encoding="utf-8",
    )
    try:
        # Copy only: about a minute for a 4K match, whatever its length.
        _run(build_join_chunks_command(list_path, output_path, rotation_degrees), 1800, "las partes del partido")
    finally:
        list_path.unlink(missing_ok=True)
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError("FFmpeg no generó el partido a partir de sus partes")
    return output_path


def transcode_recording_fallback(request: WatermarkRequest) -> Path:
    """Build the 1080p H.264 copy of a 4K H.265 match (runs in the background)."""
    request.output_path.parent.mkdir(parents=True, exist_ok=True)
    duration = _media_duration(request.source_path)
    timeout = min(8 * 3600, max(1800, int(duration * 6) + 600))
    _run_background(build_fallback_command(request), timeout, "la versión 1080p del partido")
    return request.output_path
