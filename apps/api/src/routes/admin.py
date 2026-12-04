import logging
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from auth.account_service import AuthContext, account_service
from auth.dependencies import bearer, get_current_admin
from routes.auth import LoginRequest, LoginResponse, OwnerUser
from services.admin_store import admin_store
from services.detector_presets import detector_settings
from services.health_log import health_log
from services.evolution_service import evolution_service
from services.media_storage import media_storage
from services.platform_settings import SHARED_WHATSAPP_INSTANCE, platform_settings
from services.evolution_service import EvolutionServiceError
from services.store import store


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["Platform administration"])


class CustomerCreate(BaseModel):
    display_name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    password: str = Field(min_length=10, max_length=256)
    club_name: str = Field(min_length=2, max_length=80)
    city: str = Field(default="", max_length=80)


def _login_response(token: str, context: AuthContext) -> LoginResponse:
    return LoginResponse(
        access_token=token,
        user=OwnerUser(
            id=context.user_id,
            email=context.email,
            display_name=context.display_name,
            role=context.role,
        ),
    )


@router.post("/auth/login", response_model=LoginResponse)
def admin_login(payload: LoginRequest):
    context = account_service.authenticate_admin(payload.email, payload.password)
    if context is None:
        raise HTTPException(status_code=401, detail="Email o contraseña incorrectos")
    return _login_response(account_service.issue_session(context), context)


@router.post("/auth/refresh", response_model=LoginResponse)
def admin_refresh(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    rotated = account_service.rotate_session(credentials.credentials)
    if rotated is None or rotated[1].role != "platform_admin":
        raise HTTPException(status_code=401, detail="La sesión ya no es válida")
    return _login_response(rotated[0], rotated[1])


@router.post("/auth/logout", status_code=204)
def admin_logout(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    account_service.revoke_session(credentials.credentials)


def _with_whatsapp(customer: dict) -> dict:
    owner_id = account_service.customer_owner_id(str(customer.get("id")))
    try:
        customer["whatsapp_paused"] = bool(owner_id and platform_settings.whatsapp_paused(owner_id))
    except Exception:
        customer["whatsapp_paused"] = False
    try:
        customer["video_quality"] = platform_settings.video_quality(owner_id) if owner_id else "4k"
    except Exception:
        customer["video_quality"] = "4k"
    return customer


@router.get("/overview")
def admin_overview(_current_admin: dict[str, str] = Depends(get_current_admin)):
    overview = admin_store.overview()
    overview["customers"] = [_with_whatsapp(item) for item in overview.get("customers", [])]
    return overview


@router.get("/customers/{customer_id}")
def admin_customer(customer_id: str, _current_admin: dict[str, str] = Depends(get_current_admin)):
    customer = admin_store.customer(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    return _with_whatsapp(customer)


@router.post("/customers", status_code=201)
def create_customer(payload: CustomerCreate, _current_admin: dict[str, str] = Depends(get_current_admin)):
    try:
        context = account_service.create_owner_account(payload.email, payload.password, payload.display_name)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    tenant = store.register_owner(context.owner_id, context.email, context.display_name)
    tenant.update_owner_club(context.owner_id, {"name": payload.club_name.strip(), "city": payload.city.strip()})
    customer = admin_store.customer(context.user_id)
    if customer is None:
        raise HTTPException(status_code=500, detail="El usuario se creó, pero no pudimos leer su ficha")
    return customer


class CustomerStatusUpdate(BaseModel):
    active: bool


class CustomerDeletion(BaseModel):
    confirm_email: str = Field(min_length=3, max_length=320)


def _customer_or_404(customer_id: str) -> tuple[dict, str]:
    customer = admin_store.customer(customer_id)
    owner_id = account_service.customer_owner_id(customer_id)
    if customer is None or owner_id is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    return customer, owner_id


@router.patch("/customers/{customer_id}")
def update_customer_status(
    customer_id: str,
    payload: CustomerStatusUpdate,
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    """Deactivate (block dashboard, cameras and QR) or reactivate a club without losing data."""
    _customer_or_404(customer_id)
    account_service.set_customer_active(customer_id, payload.active)
    customer = admin_store.customer(customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")
    return customer


@router.delete("/customers/{customer_id}", status_code=204)
def delete_customer(
    customer_id: str,
    payload: CustomerDeletion,
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    """Permanently remove a club: account, configuration, media and WhatsApp session."""
    customer, owner_id = _customer_or_404(customer_id)
    if payload.confirm_email.strip().casefold() != str(customer["email"]).casefold():
        raise HTTPException(status_code=422, detail="El email de confirmación no coincide con el del cliente")
    if store.is_primary_owner(owner_id):
        raise HTTPException(status_code=409, detail="La cuenta principal no puede eliminarse; podés desactivarla")
    if store.owner_has_active_recording(owner_id):
        raise HTTPException(status_code=409, detail="El cliente tiene una grabación en curso. Detenela antes de eliminarlo")

    # Block every access first so nothing new is written while the data is removed.
    account_service.set_customer_active(customer_id, False)
    for storage_key in store.owner_storage_keys(owner_id):
        media_storage.delete(storage_key)
    try:
        evolution_service.disconnect(owner_id)
    except Exception:  # A missing WhatsApp session must not keep the account alive.
        logger.warning("No se pudo cerrar la sesión de WhatsApp del cliente %s", owner_id, exc_info=True)
    store.remove_owner(owner_id)
    account_service.delete_customer_account(customer_id)


class CameraDetectorUpdate(BaseModel):
    preset: Literal["balanced", "strict", "sensitive"] | None = None
    far_zone: list[float] | None = None
    overrides: dict[str, float | bool] | None = None


@router.patch("/customers/{customer_id}/cameras/{camera_id}/detector")
def update_camera_detector(
    customer_id: str,
    camera_id: str,
    payload: CameraDetectorUpdate,
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    """Tune one camera's gesture detector remotely; its agent applies it within seconds."""
    _customer, owner_id = _customer_or_404(customer_id)
    camera = store.update_camera_detector(owner_id, camera_id, payload.model_dump(exclude_unset=True))
    return {
        "id": camera["id"],
        "detector_preset": camera["detector_preset"],
        "detector_far_zone": camera["detector_far_zone"],
        "detector_overrides": camera["detector_overrides"],
        "detector": detector_settings(camera),
    }


@router.get("/customers/{customer_id}/cameras/{camera_id}/health")
def camera_health_history(
    customer_id: str,
    camera_id: str,
    hours: int = 24,
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    """Health history of a club computer: one sample per minute plus its silences."""
    _customer_or_404(customer_id)
    since = datetime.now(timezone.utc) - timedelta(hours=max(1, min(hours, 24 * 14)))
    entries = health_log.read(camera_id, since)
    return {
        "camera_id": camera_id,
        "since": since.isoformat(timespec="seconds"),
        "events": [entry for entry in entries if entry.get("event")],
        "samples": [entry for entry in entries if not entry.get("event")],
    }


# -- vivoo's shared WhatsApp number -------------------------------------------


class WhatsAppKeyUpdate(BaseModel):
    key: str = Field(min_length=6, max_length=128)


class CustomerWhatsAppUpdate(BaseModel):
    paused: bool


def _admin_whatsapp() -> dict[str, object]:
    connection = evolution_service.status_instance(SHARED_WHATSAPP_INSTANCE).as_dict()
    if connection.get("status") == "connected" and not platform_settings.shared_whatsapp_enabled():
        # From the first successful connection every club sends through it.
        platform_settings.set_shared_whatsapp_enabled(True)
    paused = []
    for customer in admin_store.overview().get("customers", []):
        owner_id = account_service.customer_owner_id(str(customer.get("id")))
        if owner_id and platform_settings.whatsapp_paused(owner_id):
            club = customer.get("club") or {}
            paused.append({"customer_id": customer.get("id"), "club_name": club.get("name") or customer.get("display_name")})
    connection.update(
        shared_enabled=platform_settings.shared_whatsapp_enabled(),
        key_configured=platform_settings.disconnect_key_configured(),
        key_updated_at=platform_settings.disconnect_key_updated_at(),
        paused_clubs=paused,
    )
    return connection


@router.get("/whatsapp")
def admin_whatsapp(_current_admin: dict[str, str] = Depends(get_current_admin)):
    try:
        return _admin_whatsapp()
    except EvolutionServiceError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.post("/whatsapp/connect")
def admin_whatsapp_connect(_current_admin: dict[str, str] = Depends(get_current_admin)):
    """Connect vivoo's number: returns the QR to scan from the phone."""
    try:
        connection = evolution_service.connect_instance(SHARED_WHATSAPP_INSTANCE).as_dict()
        if connection.get("status") == "connected":
            platform_settings.set_shared_whatsapp_enabled(True)
        status = _admin_whatsapp()
        status["qr_base64"] = connection.get("qr_base64") or status.get("qr_base64")
        status["pairing_code"] = connection.get("pairing_code") or status.get("pairing_code")
        return status
    except EvolutionServiceError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.delete("/whatsapp")
def admin_whatsapp_disconnect(_current_admin: dict[str, str] = Depends(get_current_admin)):
    """Log vivoo's number out (every club stops sending until it is reconnected)."""
    try:
        evolution_service.disconnect_instance(SHARED_WHATSAPP_INSTANCE)
        return _admin_whatsapp()
    except EvolutionServiceError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.put("/whatsapp/key", status_code=204)
def admin_whatsapp_key(payload: WhatsAppKeyUpdate, _current_admin: dict[str, str] = Depends(get_current_admin)):
    try:
        platform_settings.set_disconnect_key(payload.key)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


class CustomerVideoQualityUpdate(BaseModel):
    quality: Literal["4k", "1080p"]


@router.patch("/customers/{customer_id}/video-quality")
def admin_customer_video_quality(
    customer_id: str,
    payload: CustomerVideoQualityUpdate,
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    _, owner_id = _customer_or_404(customer_id)
    platform_settings.set_video_quality(owner_id, payload.quality)
    return {"customer_id": customer_id, "quality": payload.quality}


@router.patch("/customers/{customer_id}/whatsapp")
def admin_customer_whatsapp(
    customer_id: str,
    payload: CustomerWhatsAppUpdate,
    _current_admin: dict[str, str] = Depends(get_current_admin),
):
    _, owner_id = _customer_or_404(customer_id)
    platform_settings.set_whatsapp_paused(owner_id, payload.paused)
    return {"customer_id": customer_id, "paused": payload.paused}
