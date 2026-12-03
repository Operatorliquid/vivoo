from uuid import UUID

from auth.dependencies import get_current_worker
from domain.schemas import WorkerDeliveryResultRequest, WorkerJobCompleteRequest
from fastapi import APIRouter, Body, Depends, Response, status
from services.health_service import health_service
from services.media_storage import media_storage
from services.store import store

router = APIRouter(prefix="/worker", tags=["Media Worker"])


@router.post("/heartbeat", status_code=204)
def worker_heartbeat(
    metadata: dict[str, object] = Body(default_factory=dict),
    _: dict[str, str] = Depends(get_current_worker),
):
    active = metadata.get("active_job_ids")
    active_ids = list(active) if isinstance(active, list) else []
    if metadata.get("active_job_id"):
        active_ids.append(metadata.get("active_job_id"))
    for active_job_id in dict.fromkeys(str(value) for value in active_ids if value):
        try:
            store.renew_job_lease(UUID(active_job_id))
        except (ValueError, TypeError):
            pass
    deleted = store.purge_expired_recordings(media_storage.delete)
    try:
        store.check_missing_recordings()
    except Exception:  # alerts must never break the worker heartbeat
        pass
    health_service.record_worker({
        "state": "running", "expired_recordings_deleted": deleted,
        "delivery_queue_depth": int(metadata.get("delivery_queue_depth", 0)),
    })


@router.get("/jobs/next")
def lease_next_job(lane: str = "main", _: dict[str, str] = Depends(get_current_worker)):
    job = store.lease_next_job("background" if lane == "background" else "main")
    if job is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return job


@router.post("/jobs/{job_id}/complete", status_code=204)
def complete_job(job_id: UUID, payload: WorkerJobCompleteRequest, _: dict[str, str] = Depends(get_current_worker)):
    store.complete_job(job_id, payload.succeeded, payload.output_storage_key, payload.error, payload.video_codec, payload.needs_downscale)


@router.post("/jobs/{job_id}/delivery", status_code=204)
def record_delivery(job_id: UUID, payload: WorkerDeliveryResultRequest, _: dict[str, str] = Depends(get_current_worker)):
    store.record_delivery(job_id, payload.phone_e164, payload.display_name, payload.succeeded, payload.error)
