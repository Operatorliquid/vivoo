from __future__ import annotations

import base64
import hashlib
from pathlib import Path

from clipping.highlight_processor import (
    ClipRequest,
    WatermarkRequest,
    assemble_highlight,
    hold_background,
    exceeds_1080p,
    join_recording_chunks,
    make_thumbnail,
    release_background,
    thumbnail_key,
    published_video_codec,
    transcode_recording_fallback,
    video_codec,
    watermark_recording,
)
from delivery.evolution_client import EvolutionApiClient
from delivery.outbox import DeliveryOutbox, DeliveryItem
from storage.media_repository import MediaRepository
from worker_api_client import WorkerApiClient


def delivery_caption(recipient: dict) -> str:
    """Team-mates did not scan the QR themselves: tell them who added them."""
    name = str(recipient.get("display_name") or "").strip()
    invited_by = str(recipient.get("invited_by") or "").strip()
    if invited_by:
        greeting = "Hola" if not name or name.startswith("Jugador ") else f"Hola {name}"
        return f"{greeting}, {invited_by} te sumó a su partido en vivoo. Acá va tu highlight."
    return f"Hola {name}, tu highlight de vivoo ya está listo."


class HighlightWorker:
    def __init__(self, api: WorkerApiClient, media_root: Path, evolution: EvolutionApiClient | None = None, public_media_base_url: str = "", media_repository: MediaRepository | None = None, watermark_path: Path | None = None, burn_recording_watermark: bool = False) -> None:
        self.api = api
        self.media_root = media_root
        self.media = media_repository or MediaRepository(media_root)
        self.evolution = evolution
        self.public_media_base_url = public_media_base_url.rstrip("/")
        self.watermark_path = watermark_path or Path(__file__).resolve().parents[2] / "assets" / "vivoo-watermark.png"
        self.delivery_outbox = DeliveryOutbox(media_root / ".vivoo-delivery-outbox.sqlite3")
        self.burn_recording_watermark = burn_recording_watermark
        # One job per lane: "main" (highlights, full matches) and "background"
        # (1080p copies of 4K matches, which can take hours).
        self.active_jobs: dict[str, str] = {}

    @property
    def active_job_id(self) -> str | None:
        return self.active_jobs.get("main")

    @property
    def active_job_ids(self) -> list[str]:
        return list(self.active_jobs.values())

    def process_once(self, lane: str = "main") -> bool:
        if lane == "main":
            delivery = self.delivery_outbox.claim_next()
            if delivery is not None:
                self._deliver_once(delivery)
                return True
            job = self.api.lease_next_job()
        else:
            job = self.api.lease_next_job(lane)
        if job is None:
            return False
        job_id = job["job_id"]
        self.active_jobs[lane] = str(job_id)
        resource_id = job.get("resource_id", job_id)
        job_type = str(job.get("job_type") or "assemble_highlight")
        label = {
            "watermark_recording": "partido",
            "fallback_recording": "partido 1080p",
        }.get(job_type, "highlight")
        print(f"Processing {label} {resource_id} (attempt {job.get('attempts', 1)})", flush=True)
        if lane == "main":
            hold_background()
        source_key = job.get("source_storage_key")
        chunk_keys = [str(key) for key in job.get("source_chunk_keys") or []]
        source_path: Path | None = None
        output_path: Path | None = None
        joined_path: Path | None = None
        try:
            if not source_key:
                raise RuntimeError("Highlight no tiene media fuente")
            if chunk_keys:
                # Uploaded in chunks while it was played: join them first.
                joined_path = self.media.working_path(f"recordings/{resource_id}.joined.mp4")
                chunk_paths: list[Path] = []
                try:
                    for key in chunk_keys:
                        chunk_paths.append(self.media.materialize(key))
                    join_recording_chunks(chunk_paths, joined_path, int(job.get("rotation_degrees") or 0))
                finally:
                    self.media.release(*chunk_paths)
                source_path = joined_path
            else:
                # The background lane works on its own local copy so the main
                # lane can clean up the published file without touching it.
                source_path = (
                    self.media.materialize_private(source_key, lane)
                    if lane != "main" else self.media.materialize(source_key)
                )
            if not source_path.is_file():
                raise FileNotFoundError(f"Media fuente no encontrada: {source_key}")
            output_key = job["output_storage_key"]
            output_path = self.media.working_path(output_key)
            published_codec: str | None = None
            needs_downscale = False
            if job_type == "watermark_recording":
                try:
                    source_codec = video_codec(source_path)
                except Exception:
                    source_codec = ""
                watermark_recording(WatermarkRequest(source_path, output_path, self.watermark_path), self.burn_recording_watermark)
                published_codec = published_video_codec(source_codec, self.burn_recording_watermark)
                needs_downscale = job.get("video_quality") == "1080p" and exceeds_1080p(output_path)
            elif job_type == "fallback_recording":
                transcode_recording_fallback(WatermarkRequest(source_path, output_path, self.watermark_path))
            elif job_type == "assemble_highlight":
                assemble_highlight(ClipRequest(
                    source_path, output_path, 0, max(1, int(job["duration_seconds"])), self.watermark_path,
                    fit_1080=job.get("video_quality") == "1080p",
                    club_mark_path=self._club_mark(job.get("club_watermark_data_url")),
                ))
            else:
                raise RuntimeError(f"Tipo de procesamiento desconocido: {job_type}")
            self.media.publish(output_key, output_path)
            self._publish_thumbnail(output_key, output_path)
            if job_type == "assemble_highlight":
                self._enqueue_deliveries(job)
            if published_codec is not None:
                self.api.complete_job(
                    job_id, True, output_key, video_codec=published_codec,
                    **({"needs_downscale": True} if needs_downscale else {}),
                )
            else:
                self.api.complete_job(job_id, True, output_key)
            if job_type == "fallback_recording" and job.get("replace_source") and source_key != output_key:
                try:
                    self.media.delete(source_key)
                except Exception as cleanup_error:
                    print(f"Deferred 4K cleanup: {cleanup_error}", flush=True)
            if job_type == "watermark_recording" and source_key != output_key:
                try:
                    for key in chunk_keys or [source_key]:
                        self.media.delete(key)
                except Exception as cleanup_error:
                    print(f"Deferred raw recording cleanup: {cleanup_error}", flush=True)
            print(f"{label.capitalize()} {resource_id} available", flush=True)
        except Exception as error:
            print(f"{label.capitalize()} {resource_id} failed: {error}", flush=True)
            self.api.complete_job(job_id, False, error=str(error))
        finally:
            self.media.release(*(path for path in (source_path, output_path) if path is not None))
            if joined_path is not None:
                joined_path.unlink(missing_ok=True)
            self.active_jobs.pop(lane, None)
            if lane == "main":
                release_background()
        return True

    def _club_mark(self, data_url: object) -> Path | None:
        """The club's mark as a file (kept by its content, so it is written once). None when there is none."""
        try:
            text = str(data_url or "")
            if not text.startswith("data:image/") or ";base64," not in text:
                return None
            header, encoded = text.split(";base64,", 1)
            extension = {"png": "png", "jpeg": "jpg", "webp": "webp"}.get(header.rsplit("/", 1)[-1])
            if extension is None:
                return None
            content = base64.b64decode(encoded, validate=True)
            if not content:
                return None
            folder = self.media_root / ".club-marks"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{hashlib.sha256(content).hexdigest()[:24]}.{extension}"
            if not path.is_file() or path.stat().st_size != len(content):
                temporary = path.with_suffix(path.suffix + ".tmp")
                temporary.write_bytes(content)
                temporary.replace(path)
            return path
        except Exception as error:   # never the reason a highlight fails
            print(f"Club mark ignored: {error}", flush=True)
            return None

    def _publish_thumbnail(self, output_key: str, output_path: Path) -> None:
        """Still picture for the library. Never fails the video it belongs to."""
        thumbnail_path: Path | None = None
        try:
            key = thumbnail_key(output_key)
            thumbnail_path = make_thumbnail(output_path, self.media.working_path(key))
            self.media.publish(key, thumbnail_path)
        except Exception as error:
            print(f"Thumbnail skipped for {output_key}: {error}", flush=True)
        finally:
            if thumbnail_path is not None:
                self.media.release(thumbnail_path)

    def _enqueue_deliveries(self, job: dict) -> None:
        for recipient in job.get("delivery_recipients", []):
            media_url = f"{self.public_media_base_url}/public/access/{recipient['access_token']}/highlights/{job['resource_id']}"
            self.delivery_outbox.enqueue(
                str(job["job_id"]), str(job["resource_id"]), recipient["phone_e164"],
                recipient["display_name"], media_url,
                delivery_caption(recipient),
                str(job.get("evolution_instance") or (self.evolution.config.instance if self.evolution else "courtvision")),
            )

    def _deliver_once(self, item: DeliveryItem) -> None:
        if item.state == "pending":
            try:
                if self.evolution is None or not self.public_media_base_url:
                    raise RuntimeError("Evolution API no está configurada")
                self.evolution.send_video(
                    item.phone_e164, item.media_url, item.caption, instance=item.instance,
                )
                self.delivery_outbox.mark_sent(item.id)
            except Exception as error:
                self.delivery_outbox.mark_send_failure(item, str(error))
                print(f"WhatsApp delivery deferred: {error}", flush=True)
                return
            item = DeliveryItem(
                item.id, item.job_id, item.phone_e164, item.display_name, item.media_url,
                item.caption, item.instance, "sent", item.send_attempts, item.created_at, None,
            )
        try:
            self.api.report_delivery(
                item.job_id, item.phone_e164, item.display_name,
                item.state == "sent", item.last_error if item.state == "failed" else None,
            )
            self.delivery_outbox.complete(item.id)
        except Exception as error:
            # Si el envío ya salió, sólo se reintenta el callback para no duplicar el mensaje.
            self.delivery_outbox.mark_callback_failure(item.id, str(error))
