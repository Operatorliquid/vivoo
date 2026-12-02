"""Progressive upload of full matches.

While a match is played, every minute of closed recorder segments is joined
(copy only, no re-encoding) into a chunk that goes up to the server at once.
When the match ends only the last chunk is left, so the full match is ready
about a minute later, and a power cut or crash loses at most the last minutes
that were not uploaded yet.

The state of each match lives next to its chunks in ``progress.json`` so an
app restart in the middle of a match continues where it was. If a chunk can
ever not be built, the match falls back to the classic whole-file upload.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Callable


LOW_PRIORITY = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)


class ProgressiveRecording:
    SEGMENTS_PER_CHUNK = 12  # 12 x 5 s = one minute per chunk

    def __init__(self, storage_dir: Path, runner: Callable = subprocess.run) -> None:
        self.root = storage_dir / "recordings" / "progressive"
        self.runner = runner

    def session_dir(self, session_id: str) -> Path:
        return self.root / f"session-{session_id}"

    def _progress_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "progress.json"

    def progress(self, session_id: str) -> dict:
        try:
            data = json.loads(self._progress_path(session_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {
            "next_segment": int(data.get("next_segment", 0)),
            "next_index": int(data.get("next_index", 0)),
            "rotation_degrees": int(data.get("rotation_degrees", 0)),
            "disabled": bool(data.get("disabled", False)),
            "finalized": bool(data.get("finalized", False)),
        }

    def _save(self, session_id: str, progress: dict) -> None:
        path = self._progress_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(progress), encoding="utf-8")
        temporary.replace(path)

    def active(self, session_id: str) -> bool:
        """True when this match is being uploaded in chunks."""
        progress = self.progress(session_id)
        return progress["next_index"] > 0 and not progress["disabled"]

    def disable(self, session_id: str) -> None:
        progress = self.progress(session_id)
        progress["disabled"] = True
        self._save(session_id, progress)

    @staticmethod
    def _segment_number(path: Path) -> int:
        try:
            return int(path.stem.split("-")[-1])
        except ValueError:
            return -1

    def cut(
        self, session_id: str, segments: list[Path], final: bool, rotation_degrees: int = 0,
    ) -> list[tuple[int, Path]]:
        """Build the chunks that are ready and return ``(index, path)`` for each.

        While recording, the newest segment is still being written and is left
        for the next cut; ``final`` takes everything that is left.
        """
        progress = self.progress(session_id)
        if progress["disabled"] or progress["finalized"]:
            return []
        numbered = sorted(
            (self._segment_number(path), path) for path in segments
            if self._segment_number(path) >= progress["next_segment"]
        )
        if not final and numbered:
            numbered = numbered[:-1]
        created: list[tuple[int, Path]] = []
        while numbered and (final or len(numbered) >= self.SEGMENTS_PER_CHUNK):
            group, numbered = numbered[: self.SEGMENTS_PER_CHUNK], numbered[self.SEGMENTS_PER_CHUNK:]
            index = progress["next_index"]
            chunk = self.session_dir(session_id) / f"chunk-{index:05d}.ts"
            try:
                self._join(group, chunk)
            except (OSError, subprocess.SubprocessError, ValueError):
                # Never risk the match: from here on it is uploaded whole.
                progress["disabled"] = True
                self._save(session_id, progress)
                return created
            progress["next_segment"] = group[-1][0] + 1
            progress["next_index"] = index + 1
            progress["rotation_degrees"] = rotation_degrees
            self._save(session_id, progress)
            created.append((index, chunk))
        return created

    def mark_finalized(self, session_id: str) -> None:
        progress = self.progress(session_id)
        progress["finalized"] = True
        self._save(session_id, progress)

    def remove(self, session_id: str) -> None:
        shutil.rmtree(self.session_dir(session_id), ignore_errors=True)

    def _join(self, group: list[tuple[int, Path]], chunk: Path) -> None:
        chunk.parent.mkdir(parents=True, exist_ok=True)
        files = [path for _, path in group if path.is_file() and path.stat().st_size > 0]
        if not files:
            raise ValueError("No hay segmentos para esta parte")
        listing = chunk.with_suffix(".txt")
        listing.write_text(
            "".join("file '" + str(path.resolve()).replace("'", "'\\''") + "'\n" for path in files),
            encoding="utf-8",
        )
        temporary = chunk.with_suffix(".part.ts")
        try:
            self.runner(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "concat", "-safe", "0", "-i", str(listing),
                    "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "mpegts", str(temporary),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=120,
                # Below the detector: the AI keeps its frames per second.
                **({"creationflags": LOW_PRIORITY} if LOW_PRIORITY else {}),
            )
            if not temporary.is_file() or temporary.stat().st_size == 0:
                raise ValueError("FFmpeg no generó la parte del partido")
            temporary.replace(chunk)
        finally:
            listing.unlink(missing_ok=True)
            temporary.unlink(missing_ok=True)
