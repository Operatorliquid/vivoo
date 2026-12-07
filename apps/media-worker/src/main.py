"""Standalone media worker entrypoint for local and AWS edge deployments."""

import os
import threading
import time
from pathlib import Path

from delivery.evolution_client import EvolutionApiClient, EvolutionConfig
from jobs.highlight_worker import HighlightWorker
from storage.media_repository import MediaRepository
from worker_api_client import WorkerApiClient, WorkerApiError


def build_worker() -> HighlightWorker:
    media_root = Path(os.getenv("LOCAL_MEDIA_ROOT", "/tmp/courtvision-media"))
    evolution = EvolutionApiClient(EvolutionConfig(
        base_url=os.getenv("EVOLUTION_API_URL", ""),
        api_key=os.getenv("EVOLUTION_API_KEY", ""),
        instance=os.getenv("EVOLUTION_INSTANCE", "courtvision"),
        enabled=os.getenv("EVOLUTION_ENABLED", "false").lower() == "true",
    ))
    return HighlightWorker(
        WorkerApiClient(os.getenv("COURTVISION_API_URL", "http://127.0.0.1:8000"), os.getenv("LOCAL_WORKER_KEY", "courtvision-local-worker")),
        media_root,
        evolution=evolution,
        public_media_base_url=os.getenv(
            "EVOLUTION_MEDIA_BASE_URL",
            os.getenv("PUBLIC_MEDIA_BASE_URL", "http://127.0.0.1:8000"),
        ),
        burn_recording_watermark=os.getenv("RECORDING_BURN_WATERMARK", "false").strip().lower() in {"1", "true", "yes"},
        media_repository=MediaRepository(
            media_root,
            os.getenv("AWS_S3_MEDIA_BUCKET", ""),
            os.getenv("AWS_REGION", "sa-east-1"),
            os.getenv("AWS_S3_ENDPOINT_URL", ""),
        ),
    )


def main() -> None:
    worker = build_worker()
    print("vivoo media worker ready")

    def heartbeat_loop() -> None:
        while True:
            try:
                worker.api.heartbeat({
                    "delivery_queue_depth": worker.delivery_outbox.pending_count(),
                    "active_job_id": worker.active_job_id,
                    "active_job_ids": worker.active_job_ids,
                })
            except WorkerApiError:
                pass
            time.sleep(15)

    threading.Thread(target=heartbeat_loop, name="worker-heartbeat", daemon=True).start()

    def background_loop() -> None:
        # 1080p copies of 4K matches: slow, lowest CPU priority, never blocking
        # highlights or the next match on the main lane.
        while True:
            try:
                processed = worker.process_once("background")
            except Exception as error:  # keep the lane alive whatever happens
                print(f"Background lane error: {error}", flush=True)
                processed = False
            if not processed:
                time.sleep(10)

    threading.Thread(target=background_loop, name="worker-background", daemon=True).start()
    while True:
        try:
            processed = worker.process_once()
        except WorkerApiError:
            processed = False
        if not processed:
            time.sleep(2)


if __name__ == "__main__":
    main()
