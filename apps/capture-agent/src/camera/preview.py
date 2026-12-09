from __future__ import annotations

import shutil
import subprocess
from collections.abc import Iterator
from threading import Lock


_preview_lock = Lock()
_active_preview: subprocess.Popen[bytes] | None = None


def _start_preview(command: list[str]) -> subprocess.Popen[bytes]:
    """Keep a single camera preview connection alive at a time.

    Tapo cameras expose only a small number of concurrent RTSP sessions. Replacing
    the low-frequency thumbnail before opening live view reserves those sessions
    for recording and pose inference.
    """
    global _active_preview
    with _preview_lock:
        previous = _active_preview
        _active_preview = None
        if previous is not None and previous.poll() is None:
            previous.terminate()
            try:
                previous.wait(timeout=2)
            except subprocess.TimeoutExpired:
                previous.kill()
                previous.wait(timeout=2)
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        _active_preview = process
        return process


# Full HD with high-quality scaling and near-lossless JPEG: the live view on the
# club screen should look like the camera's own app. Costs more CPU on the club
# PC, which is acceptable there.
PREVIEW_SCALE = "scale='min(1920,iw)':-2:flags=lanczos"
PREVIEW_JPEG_QUALITY = "2"
# During a match the detector has priority: a light preview costs little.
LIGHT_PREVIEW_SCALE = "scale='min(1280,iw)':-2:flags=fast_bilinear"
LIGHT_PREVIEW_JPEG_QUALITY = "5"


def stream_mjpeg(rtsp_url: str, fps: int, rotation_degrees: int = 0, light: bool = False) -> Iterator[bytes]:
    if fps not in (1, 15):
        raise ValueError("Velocidad de preview inválida")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise OSError("ffmpeg no está instalado en el equipo local")
    rotations = {
        0: "",
        90: "transpose=1,",
        180: "hflip,vflip,",
        270: "transpose=2,",
    }
    if rotation_degrees not in rotations:
        raise ValueError("La rotación debe ser 0, 90, 180 o 270 grados")
    # The panel's still picture (one a second) only needs the camera's key
    # pictures: decoding all 25 a second of a 4K stream to show one took a
    # whole core of the club computer around the clock.
    still = ["-skip_frame", "nokey"] if fps == 1 else []
    process = _start_preview(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-timeout", "8000000", *still, "-i", rtsp_url, "-an", "-vf", f"fps={fps},{rotations[rotation_degrees]}{LIGHT_PREVIEW_SCALE if light else PREVIEW_SCALE}", "-q:v", LIGHT_PREVIEW_JPEG_QUALITY if light else PREVIEW_JPEG_QUALITY, "-f", "mpjpeg", "-boundary_tag", "ffmpeg", "pipe:1"],
    )
    try:
        if process.stdout is None:
            return
        while True:
            chunk = process.stdout.read(64 * 1024)
            if not chunk:
                return
            yield chunk
    finally:
        global _active_preview
        with _preview_lock:
            if _active_preview is process:
                _active_preview = None
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
