"""FastAPI application, REST endpoints, lifespan, and static SPA hosting."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from zoneinfo import available_timezones

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from backend.auth import AuthManager
from backend.config import AppConfig, DEFAULT_PALETTE_RGB, normalize_palette
from backend.database import Database
from backend.face_framing import compute_face_safe_framing
from backend.image_pipeline import (
    SUPPORTED_EXTENSIONS,
    ImagePipeline,
    RenderParams,
    inspect_image_bytes,
)
from backend.mqtt_service import MQTTPanelService
from backend.queue_engine import QueueEngine
from backend.quiet_hours import resolve_timezone
from backend.synology_client import (
    SynologyClient,
    SynologyConnectionStore,
    SynologyError,
    SynologySessionExpiredError,
)
from backend.synology_sync import SynologySyncService, normalize_synology_source_config

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
PANEL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ── Pydantic Request Models ──────────────────────────────────────────────────


class LoginRequest(BaseModel):
    password: str


class CropBoxModel(BaseModel):
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    w: float = Field(gt=0.0, le=1.0)
    h: float = Field(gt=0.0, le=1.0)


class PhotoUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    rotation_deg: int | None = None
    crop_landscape: CropBoxModel | None = None
    crop_portrait: CropBoxModel | None = None
    clear_crop_landscape: bool = False
    clear_crop_portrait: bool = False
    brightness: float | None = Field(default=None, ge=0.4, le=2.2)
    contrast: float | None = Field(default=None, ge=0.4, le=2.2)
    saturation: float | None = Field(default=None, ge=0.0, le=2.5)
    gamma: float | None = Field(default=None, ge=0.4, le=2.5)

    @field_validator("rotation_deg")
    @classmethod
    def check_rotation(cls, v: int | None) -> int | None:
        if v is not None and v % 90 != 0:
            raise ValueError("rotation_deg must be a multiple of 90")
        return v


class PanelCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    display_name: str | None = Field(default=None, max_length=100)
    refresh_minutes: int = Field(default=60, ge=1, le=10080)
    orientation: Literal[0, 90, 180, 270] = 0
    fit_mode: Literal["crop", "letterbox"] = "crop"
    letterbox_color: Literal["white", "black"] = "white"
    playback_mode: Literal["in_order", "shuffle", "newest_first"] = "in_order"
    quiet_hours_enabled: bool = False
    quiet_start: str = "22:00"
    quiet_end: str = "07:00"

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        s = v.strip()
        if not PANEL_NAME_RE.match(s):
            raise ValueError("Panel MQTT name may only contain letters, digits, '_', '-', and '.'")
        return s

    @field_validator("quiet_start", "quiet_end")
    @classmethod
    def check_hhmm(cls, v: str) -> str:
        if not HHMM_RE.match(v):
            raise ValueError("Time must be HH:MM (24-hour)")
        return v


class PanelUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    status: Literal["active", "pending"] | None = None
    source_type: Literal["manual", "synology_people"] | None = None
    source_config: dict[str, Any] | None = None
    playback_mode: Literal["in_order", "shuffle", "newest_first"] | None = None
    refresh_minutes: int | None = Field(default=None, ge=1, le=10080)
    quiet_hours_enabled: bool | None = None
    quiet_start: str | None = None
    quiet_end: str | None = None
    orientation: Literal[0, 90, 180, 270] | None = None
    fit_mode: Literal["crop", "letterbox"] | None = None
    letterbox_color: Literal["white", "black"] | None = None
    pinned_photo_id: str | None = None
    clear_pin: bool = False
    next_photo_id: str | None = None
    clear_next: bool = False

    @field_validator("quiet_start", "quiet_end")
    @classmethod
    def check_hhmm(cls, v: str | None) -> str | None:
        if v is not None and not HHMM_RE.match(v):
            raise ValueError("Time must be HH:MM (24-hour)")
        return v


class QueueAddRequest(BaseModel):
    photo_ids: list[str]


class QueueReorderRequest(BaseModel):
    photo_ids: list[str]


class ImageAdjustmentsModel(BaseModel):
    brightness: float = Field(default=1.0, ge=0.4, le=2.2)
    contrast: float = Field(default=1.0, ge=0.4, le=2.2)
    saturation: float = Field(default=1.0, ge=0.0, le=2.5)
    gamma: float = Field(default=1.0, ge=0.4, le=2.5)


class ShareTargetSettingsModel(BaseModel):
    mode: Literal["all_manual", "selected", "library_only"] = "all_manual"
    panel_ids: list[str] = Field(default_factory=list)


class SettingsUpdateRequest(BaseModel):
    timezone: str | None = None
    palette_rgb: dict[str, list[int]] | None = None
    reset_palette: bool = False
    synology_sync_time: str | None = None
    image_adjustments: ImageAdjustmentsModel | None = None
    reset_image_adjustments: bool = False
    share_target: ShareTargetSettingsModel | None = None

    @field_validator("synology_sync_time")
    @classmethod
    def check_sync_hhmm(cls, v: str | None) -> str | None:
        if v is not None and not HHMM_RE.match(v):
            raise ValueError("synology_sync_time must be HH:MM (24-hour)")
        return v


class SynologyLoginRequest(BaseModel):
    nas_url: str = Field(min_length=4, max_length=255)
    account: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)
    otp: str = ""
    verify_tls: bool = True


class SynologyImportRequest(BaseModel):
    panel_ids: list[str] = Field(default_factory=list)
    add_to_all: bool = False


class SynologyBrowseItemInput(BaseModel):
    item_id: int
    filename: str = ""
    taken_at: int = 0
    thumb_unit_id: int = 0
    thumb_cache_key: str = ""


class SynologyBrowseImportRequest(BaseModel):
    items: list[SynologyBrowseItemInput] = Field(min_length=1, max_length=100)
    panel_ids: list[str] = Field(default_factory=list)
    add_to_all: bool = False
    preferred_person_ids: list[int] = Field(default_factory=list)


class NoCacheStaticFiles(StaticFiles):
    """Serve static frontend assets with Cache-Control: no-cache so browsers always revalidate via ETag."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = "no-cache"
        return response


# ── App Factory ──────────────────────────────────────────────────────────────


def create_app(
    config: AppConfig | None = None,
    synology_transport: Any = None,
) -> FastAPI:
    cfg = config or AppConfig()
    cfg.ensure_dirs()

    db = Database(cfg.db_path, default_timezone=cfg.default_timezone)
    pipeline = ImagePipeline(cfg.cache_dir)
    queue_engine = QueueEngine()
    auth = AuthManager(cfg.admin_password, db)
    syno_store = SynologyConnectionStore(cfg.synology_connection_path)
    syno_client = SynologyClient(syno_store, transport=synology_transport)
    syno_sync = SynologySyncService(
        db=db,
        client=syno_client,
        pipeline=pipeline,
        originals_dir=cfg.originals_dir,
        synology_cache_dir=cfg.synology_cache_dir,
    )
    mqtt_cfg = cfg.load_mqtt_config() if cfg.mqtt_enabled else None
    mqtt_service = MQTTPanelService(
        db=db,
        pipeline=pipeline,
        queue_engine=queue_engine,
        mqtt_config=mqtt_cfg,
        enabled=cfg.mqtt_enabled,
    )
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="img-worker")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        imported = db.import_legacy_panels(cfg.legacy_panel_dir)
        if imported:
            logger.info("Imported legacy panel configs: %s", imported)
        mqtt_service.start()
        stop_event = asyncio.Event()
        scheduler_task = asyncio.create_task(syno_sync.run_daily_scheduler(stop_event))
        try:
            yield
        finally:
            stop_event.set()
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
            mqtt_service.stop()
            executor.shutdown(wait=False)

    app = FastAPI(title="E-Ink PhotoFrame Backend", version="2.1.0", lifespan=lifespan)
    app.state.config = cfg
    app.state.db = db
    app.state.pipeline = pipeline
    app.state.queue_engine = queue_engine
    app.state.auth = auth
    app.state.mqtt = mqtt_service
    app.state.synology_store = syno_store
    app.state.synology_client = syno_client
    app.state.synology_sync = syno_sync

    def require_auth(request: Request) -> None:
        auth.require(request)

    # ── Health & Auth ────────────────────────────────────────────────────────

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "mqtt": mqtt_service.status()}

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        return auth.status_payload(request)

    @app.post("/api/auth/login")
    def auth_login(body: LoginRequest, response: Response) -> dict[str, Any]:
        if not auth.verify_password(body.password):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password")
        if auth.enabled:
            auth.set_cookie(response)
        return {"auth_enabled": auth.enabled, "authenticated": True}

    @app.post("/api/auth/logout")
    def auth_logout(response: Response) -> dict[str, Any]:
        auth.clear_cookie(response)
        return {"auth_enabled": auth.enabled, "authenticated": not auth.enabled}

    # ── Photos ───────────────────────────────────────────────────────────────

    @app.get("/api/photos", dependencies=[Depends(require_auth)])
    def list_photos() -> list[dict[str, Any]]:
        return db.list_photos()

    @app.post("/api/photos/upload", dependencies=[Depends(require_auth)])
    async def upload_photos(
        files: list[UploadFile] = File(...),
        add_to_all: bool = Form(False),
        panel_ids: str = Form("[]"),
    ) -> dict[str, Any]:
        if not files:
            raise HTTPException(status_code=400, detail="No files provided")

        try:
            target_panel_ids = json.loads(panel_ids) if panel_ids else []
            if not isinstance(target_panel_ids, list):
                target_panel_ids = []
        except json.JSONDecodeError:
            target_panel_ids = []

        loop = asyncio.get_running_loop()
        created: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []

        for upload in files:
            orig_name = Path(upload.filename or "photo.jpg").name
            ext = Path(orig_name).suffix.lower() or ".jpg"
            if ext not in SUPPORTED_EXTENSIONS:
                errors.append({"filename": orig_name, "error": f"Unsupported file type '{ext}'"})
                continue
            raw_bytes = await upload.read()
            if not raw_bytes:
                errors.append({"filename": orig_name, "error": "Empty file"})
                continue

            try:
                width, height, taken_at = await loop.run_in_executor(
                    executor, inspect_image_bytes, raw_bytes
                )
            except Exception as exc:
                errors.append({"filename": orig_name, "error": f"Invalid image: {exc}"})
                continue

            photo_id = uuid.uuid4().hex
            dest = cfg.originals_dir / f"{photo_id}{ext}"
            dest.write_bytes(raw_bytes)
            mime_type = upload.content_type or mimetypes.guess_type(orig_name)[0] or "image/jpeg"
            title = Path(orig_name).stem or photo_id[:8]

            photo = db.create_photo(
                photo_id=photo_id,
                title=title,
                original_filename=orig_name,
                storage_path=str(dest),
                mime_type=mime_type,
                width=width,
                height=height,
                taken_at=taken_at,
            )
            # Pre-warm default landscape preview in background thread
            palette = db.get_palette()
            await loop.run_in_executor(
                executor,
                lambda p=photo, pal=palette: pipeline.render_for_panel(
                    photo_id=p["id"],
                    original_path=Path(p["storage_path"]),
                    params=RenderParams(orientation=0, palette_rgb=pal),
                ),
            )
            created.append(photo)

        created_ids = [p["id"] for p in created]
        if created_ids:
            if add_to_all:
                db.add_photos_to_all_active_panels(created_ids)
            elif target_panel_ids:
                for pid in target_panel_ids:
                    if db.get_panel(str(pid)) is not None:
                        db.add_photos_to_panel(str(pid), created_ids)

        # Reload with updated panel_ids
        refreshed = [db.get_photo(pid) for pid in created_ids]
        return {
            "uploaded": [p for p in refreshed if p is not None],
            "errors": errors,
        }

    @app.get("/api/photos/{photo_id}", dependencies=[Depends(require_auth)])
    def get_photo(photo_id: str) -> dict[str, Any]:
        photo = db.get_photo(photo_id)
        if photo is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        return photo

    @app.patch("/api/photos/{photo_id}", dependencies=[Depends(require_auth)])
    def update_photo(photo_id: str, body: PhotoUpdateRequest) -> dict[str, Any]:
        existing = db.get_photo(photo_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Photo not found")

        crop_land: Any = ...
        if body.clear_crop_landscape:
            crop_land = None
        elif body.crop_landscape is not None:
            crop_land = body.crop_landscape.model_dump()

        crop_port: Any = ...
        if body.clear_crop_portrait:
            crop_port = None
        elif body.crop_portrait is not None:
            crop_port = body.crop_portrait.model_dump()

        updated = db.update_photo(
            photo_id,
            title=body.title,
            rotation_deg=body.rotation_deg,
            crop_landscape=crop_land,
            crop_portrait=crop_port,
            brightness=body.brightness,
            contrast=body.contrast,
            saturation=body.saturation,
            gamma=body.gamma,
        )
        pipeline.invalidate_photo(photo_id)
        assert updated is not None
        return updated

    @app.delete("/api/photos/{photo_id}", dependencies=[Depends(require_auth)])
    def delete_photo(photo_id: str) -> dict[str, Any]:
        deleted = db.delete_photo(photo_id)
        if deleted is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        pipeline.invalidate_photo(photo_id)
        orig = Path(deleted["storage_path"])
        if orig.is_file():
            try:
                orig.unlink()
            except OSError:
                pass
        return {"deleted": photo_id}

    @app.get("/api/photos/{photo_id}/original", dependencies=[Depends(require_auth)])
    async def get_photo_original(photo_id: str) -> Response:
        photo = db.get_photo(photo_id)
        if photo is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        path = Path(photo["storage_path"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Original file missing")
        # Convert HEIC/TIFF to JPEG on the fly so every browser can render it in <img>
        if path.suffix.lower() in (".heic", ".heif", ".tif", ".tiff", ".bmp"):
            loop = asyncio.get_running_loop()

            def _to_jpeg() -> bytes:
                import io
                from backend.image_pipeline import open_source_image

                img = open_source_image(path)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=92)
                return buf.getvalue()

            data = await loop.run_in_executor(executor, _to_jpeg)
            return Response(content=data, media_type="image/jpeg")
        return FileResponse(path, media_type=photo["mime_type"])

    @app.get("/api/photos/{photo_id}/preview", dependencies=[Depends(require_auth)])
    async def get_photo_preview(
        photo_id: str,
        orientation: int = Query(0),
        fit_mode: Literal["crop", "letterbox"] = Query("crop"),
        letterbox_color: Literal["white", "black"] = Query("white"),
        rotation_deg: int | None = Query(None),
        crop: str | None = Query(None, description="Optional JSON {x,y,w,h} override for live editor preview"),
        brightness: float | None = Query(None, ge=0.4, le=2.2),
        contrast: float | None = Query(None, ge=0.4, le=2.2),
        saturation: float | None = Query(None, ge=0.0, le=2.5),
        gamma: float | None = Query(None, ge=0.4, le=2.5),
    ) -> Response:
        if orientation not in (0, 90, 180, 270):
            raise HTTPException(status_code=400, detail="orientation must be 0, 90, 180, or 270")
        photo = db.get_photo(photo_id)
        if photo is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        path = Path(photo["storage_path"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Original file missing")

        has_override = any(v is not None for v in (rotation_deg, crop, brightness, contrast, saturation, gamma))
        use_cache = not has_override
        eff_rotation = photo["rotation_deg"] if rotation_deg is None else (rotation_deg % 360)
        is_portrait = orientation in (90, 270)
        if crop is not None:
            try:
                eff_crop = json.loads(crop) if crop else None
            except json.JSONDecodeError:
                raise HTTPException(status_code=400, detail="Invalid crop JSON")
        else:
            eff_crop = photo["crop_portrait"] if is_portrait else photo["crop_landscape"]

        global_adj = db.get_image_adjustments()
        p_brightness = photo["brightness"] if brightness is None else brightness
        p_contrast = photo["contrast"] if contrast is None else contrast
        p_saturation = photo["saturation"] if saturation is None else saturation
        p_gamma = photo["gamma"] if gamma is None else gamma

        params = RenderParams(
            orientation=orientation,
            fit_mode=fit_mode,
            letterbox_color=letterbox_color,
            rotation_deg=eff_rotation,
            crop_box=eff_crop,
            palette_rgb=db.get_palette(),
            brightness=global_adj["brightness"] * p_brightness,
            contrast=global_adj["contrast"] * p_contrast,
            saturation=global_adj["saturation"] * p_saturation,
            gamma=global_adj["gamma"] * p_gamma,
        )
        loop = asyncio.get_running_loop()
        png_bytes = await loop.run_in_executor(
            executor,
            lambda: pipeline.render_preview_bytes(
                photo_id=photo_id,
                original_path=path,
                params=params,
                use_cache=use_cache,
            ),
        )
        headers = {"Cache-Control": "no-store"}
        return Response(content=png_bytes, media_type="image/png", headers=headers)

    # ── Panels & Queues ──────────────────────────────────────────────────────

    @app.get("/api/panels", dependencies=[Depends(require_auth)])
    def list_panels() -> list[dict[str, Any]]:
        return db.list_panels()

    @app.post("/api/panels", status_code=201, dependencies=[Depends(require_auth)])
    def create_panel(body: PanelCreateRequest) -> dict[str, Any]:
        if db.get_panel_by_name(body.name) is not None:
            raise HTTPException(status_code=409, detail=f"Panel '{body.name}' already exists")
        return db.create_panel(
            name=body.name,
            display_name=body.display_name or body.name,
            refresh_minutes=body.refresh_minutes,
            orientation=body.orientation,
            fit_mode=body.fit_mode,
            letterbox_color=body.letterbox_color,
            playback_mode=body.playback_mode,
            quiet_hours_enabled=body.quiet_hours_enabled,
            quiet_start=body.quiet_start,
            quiet_end=body.quiet_end,
        )

    @app.get("/api/panels/{panel_id}", dependencies=[Depends(require_auth)])
    def get_panel(panel_id: str) -> dict[str, Any]:
        panel = db.get_panel(panel_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        panel["queue"] = db.get_panel_queue(panel_id)
        panel["logs"] = db.get_panel_transfer_logs(panel_id, limit=25)
        return panel

    @app.patch("/api/panels/{panel_id}", dependencies=[Depends(require_auth)])
    def update_panel(panel_id: str, body: PanelUpdateRequest) -> dict[str, Any]:
        existing = db.get_panel(panel_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        fields = body.model_dump(exclude_none=True, exclude={"clear_pin", "clear_next"})
        if body.clear_pin:
            fields["pinned_photo_id"] = None
        if body.clear_next:
            fields["next_photo_id"] = None
        if "source_config" in fields:
            fields["source_config"] = normalize_synology_source_config(fields["source_config"])
        if "pinned_photo_id" in fields and fields["pinned_photo_id"] is not None:
            if db.get_photo(fields["pinned_photo_id"]) is None:
                raise HTTPException(status_code=404, detail="Pinned photo not found")
        if "next_photo_id" in fields and fields["next_photo_id"] is not None:
            if db.get_photo(fields["next_photo_id"]) is None:
                raise HTTPException(status_code=404, detail="Next photo not found")
        updated = db.update_panel(panel_id, fields)
        assert updated is not None
        return updated

    @app.post("/api/panels/{panel_id}/approve", dependencies=[Depends(require_auth)])
    def approve_panel(panel_id: str) -> dict[str, Any]:
        panel = db.get_panel(panel_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        updated = db.update_panel(panel_id, {"status": "active"})
        assert updated is not None
        return updated

    @app.delete("/api/panels/{panel_id}", dependencies=[Depends(require_auth)])
    def delete_panel(panel_id: str) -> dict[str, Any]:
        if not db.delete_panel(panel_id):
            raise HTTPException(status_code=404, detail="Panel not found")
        return {"deleted": panel_id}

    @app.get("/api/panels/{panel_id}/queue", dependencies=[Depends(require_auth)])
    def get_panel_queue(panel_id: str) -> list[dict[str, Any]]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        return db.get_panel_queue(panel_id)

    @app.post("/api/panels/{panel_id}/queue", dependencies=[Depends(require_auth)])
    def add_to_panel_queue(panel_id: str, body: QueueAddRequest) -> list[dict[str, Any]]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        valid_ids = [pid for pid in body.photo_ids if db.get_photo(pid) is not None]
        return db.add_photos_to_panel(panel_id, valid_ids)

    @app.put("/api/panels/{panel_id}/queue/order", dependencies=[Depends(require_auth)])
    def reorder_panel_queue(panel_id: str, body: QueueReorderRequest) -> list[dict[str, Any]]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        return db.reorder_panel_queue(panel_id, body.photo_ids)

    @app.delete("/api/panels/{panel_id}/queue/{photo_id}", dependencies=[Depends(require_auth)])
    def remove_from_panel_queue(panel_id: str, photo_id: str) -> list[dict[str, Any]]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        return db.remove_photo_from_panel(panel_id, photo_id)

    @app.get("/api/panels/{panel_id}/logs", dependencies=[Depends(require_auth)])
    def get_panel_logs(panel_id: str, limit: int = Query(30, ge=1, le=200)) -> list[dict[str, Any]]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        return db.get_panel_transfer_logs(panel_id, limit=limit)

    # ── Synology Photos (Shared Space) ───────────────────────────────────────

    def _synology_status_payload() -> dict[str, Any]:
        payload = syno_store.public_status()
        payload["sync_time"] = str(db.get_setting("synology_sync_time", "03:00") or "03:00")
        payload["last_sync_at"] = db.get_setting("synology_last_sync_at")
        payload["last_sync_error"] = db.get_setting("synology_last_sync_error")
        return payload

    @app.get("/api/synology/status", dependencies=[Depends(require_auth)])
    def synology_status() -> dict[str, Any]:
        return _synology_status_payload()

    @app.post("/api/synology/login", dependencies=[Depends(require_auth)])
    async def synology_login(body: SynologyLoginRequest) -> dict[str, Any]:
        try:
            await syno_client.login(
                nas_url=body.nas_url,
                account=body.account,
                password=body.password,
                otp=body.otp,
                verify_tls=body.verify_tls,
            )
            people = await syno_sync.sync_people()
            db.set_setting("synology_last_sync_error", None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except SynologySessionExpiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except SynologyError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        payload = _synology_status_payload()
        payload["people_count"] = len(people)
        return payload

    @app.post("/api/synology/logout", dependencies=[Depends(require_auth)])
    async def synology_logout() -> dict[str, Any]:
        await syno_client.logout()
        return _synology_status_payload()

    @app.get("/api/synology/people", dependencies=[Depends(require_auth)])
    async def synology_people(refresh: bool = Query(False)) -> list[dict[str, Any]]:
        if refresh:
            try:
                return await syno_sync.sync_people()
            except SynologySessionExpiredError as exc:
                raise HTTPException(status_code=401, detail=str(exc))
            except SynologyError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        cached = db.list_synology_people()
        if cached or not syno_store.public_status()["connected"]:
            return cached
        try:
            return await syno_sync.sync_people()
        except SynologyError:
            return cached

    @app.get("/api/synology/person-thumb/{person_id}", dependencies=[Depends(require_auth)])
    async def synology_person_thumb(person_id: int) -> Response:
        person = db.get_synology_person(person_id)
        if person is None:
            raise HTTPException(status_code=404, detail="Person not found")
        try:
            data, ct = await syno_client.download_thumbnail(
                unit_id=int(person["cover_unit_id"] or person_id),
                cache_key=str(person.get("cover_cache_key") or ""),
                sizes=("sm", "m"),
                thumb_type="person",
            )
        except SynologySessionExpiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except SynologyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return Response(content=data, media_type=ct, headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/synology/sync", dependencies=[Depends(require_auth)])
    async def synology_sync_all() -> dict[str, Any]:
        return await syno_sync.sync_all_panels()

    @app.get("/api/synology/browse", dependencies=[Depends(require_auth)])
    async def synology_browse(
        person_ids: str = Query("", description="Optional comma-separated Synology person IDs"),
        match_mode: Literal["or", "and"] = Query("or"),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, Any]:
        parsed_ids: list[int] = []
        if person_ids.strip():
            for part in person_ids.split(","):
                part = part.strip()
                if part:
                    try:
                        parsed_ids.append(int(part))
                    except ValueError:
                        raise HTTPException(status_code=400, detail=f"Invalid person_id '{part}'")
        try:
            return await syno_sync.browse_items(
                person_ids=parsed_ids,
                match_mode=match_mode,
                offset=offset,
                limit=limit,
            )
        except SynologySessionExpiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except SynologyError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/synology/browse/thumb/{unit_id}", dependencies=[Depends(require_auth)])
    async def synology_browse_thumb(
        unit_id: int,
        cache_key: str = Query(""),
        size: Literal["sm", "m", "xl"] = Query("m"),
    ) -> Response:
        size_order = ("m", "sm") if size == "m" else (("sm", "m") if size == "sm" else ("xl", "m", "sm"))
        try:
            data, ct = await syno_client.download_thumbnail(
                unit_id=unit_id,
                cache_key=cache_key,
                sizes=size_order,
                thumb_type="unit",
            )
        except SynologySessionExpiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except SynologyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return Response(content=data, media_type=ct, headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/synology/browse/import", dependencies=[Depends(require_auth)])
    async def synology_browse_import(body: SynologyBrowseImportRequest) -> dict[str, Any]:
        try:
            return await syno_sync.import_browse_items(
                items=[it.model_dump() for it in body.items],
                panel_ids=body.panel_ids,
                add_to_all=body.add_to_all,
                preferred_person_ids=body.preferred_person_ids,
            )
        except SynologySessionExpiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except SynologyError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/panels/{panel_id}/synology/items", dependencies=[Depends(require_auth)])
    def get_panel_synology_items(panel_id: str) -> dict[str, Any]:
        panel = db.get_panel(panel_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        cfg_norm = normalize_synology_source_config(panel.get("source_config"))
        items = db.get_panel_synology_items(panel_id, include_excluded=False)
        exclusions = db.list_synology_exclusions(panel_id)
        enriched = []
        for it in items:
            in_lib = db.find_photo_by_external_id("synology", str(it["item_id"])) is not None
            decision = (
                compute_face_safe_framing(
                    img_width=it["width"],
                    img_height=it["height"],
                    orientation=panel["orientation"],
                    default_fit_mode=panel["fit_mode"],
                    faces=it.get("faces") or [],
                    preferred_person_ids=cfg_norm["person_ids"],
                )
                if cfg_norm["face_safe_framing"]
                else None
            )
            enriched.append(
                {
                    **it,
                    "in_library": in_lib,
                    "framing_mode": decision.fit_mode if decision else panel["fit_mode"],
                    "framing_reason": decision.reason if decision else "panel_default",
                }
            )
        return {
            "source_config": cfg_norm,
            "items": enriched,
            "exclusions": exclusions,
        }

    @app.post("/api/panels/{panel_id}/synology/sync", dependencies=[Depends(require_auth)])
    async def sync_panel_synology(panel_id: str) -> dict[str, Any]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        try:
            return await syno_sync.sync_panel(panel_id)
        except SynologySessionExpiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        except SynologyError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/panels/{panel_id}/synology/items/{item_id}/preview", dependencies=[Depends(require_auth)])
    async def get_synology_item_preview(panel_id: str, item_id: int) -> Response:
        panel = db.get_panel(panel_id)
        if panel is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        item = db.get_panel_synology_item(panel_id, item_id)
        if item is None or not item.get("cached_path"):
            raise HTTPException(status_code=404, detail="Synology feed item not found")
        cached_path = Path(item["cached_path"])
        if not cached_path.is_file():
            raise HTTPException(status_code=404, detail="Cached thumbnail missing")

        cfg_norm = normalize_synology_source_config(panel.get("source_config"))
        if cfg_norm["face_safe_framing"]:
            decision = compute_face_safe_framing(
                img_width=item["width"],
                img_height=item["height"],
                orientation=panel["orientation"],
                default_fit_mode=panel["fit_mode"],
                faces=item.get("faces") or [],
                preferred_person_ids=cfg_norm["person_ids"],
            )
            fit_mode = decision.fit_mode
            crop_box = decision.crop_box
        else:
            fit_mode = panel["fit_mode"]
            crop_box = None

        global_adj = db.get_image_adjustments()
        params = RenderParams(
            orientation=panel["orientation"],
            fit_mode=fit_mode,
            letterbox_color=panel["letterbox_color"],
            rotation_deg=0,
            crop_box=crop_box,
            palette_rgb=db.get_palette(),
            brightness=global_adj["brightness"],
            contrast=global_adj["contrast"],
            saturation=global_adj["saturation"],
            gamma=global_adj["gamma"],
        )
        loop = asyncio.get_running_loop()
        png_bytes = await loop.run_in_executor(
            executor,
            lambda: pipeline.render_preview_bytes(
                photo_id=f"syno_{item_id}",
                original_path=cached_path,
                params=params,
                use_cache=True,
            ),
        )
        return Response(content=png_bytes, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/panels/{panel_id}/synology/items/{item_id}/exclude", dependencies=[Depends(require_auth)])
    def exclude_panel_synology_item(panel_id: str, item_id: int) -> dict[str, Any]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        item = db.get_panel_synology_item(panel_id, item_id)
        fname = item["filename"] if item else f"item_{item_id}"
        db.exclude_synology_item(panel_id, item_id, fname)
        return {"excluded": item_id}

    @app.delete("/api/panels/{panel_id}/synology/exclusions/{item_id}", dependencies=[Depends(require_auth)])
    def restore_panel_synology_item(panel_id: str, item_id: int) -> dict[str, Any]:
        if db.get_panel(panel_id) is None:
            raise HTTPException(status_code=404, detail="Panel not found")
        db.unexclude_synology_item(panel_id, item_id)
        return {"restored": item_id}

    @app.post("/api/synology/items/{item_id}/import", dependencies=[Depends(require_auth)])
    async def import_synology_item(item_id: int, body: SynologyImportRequest) -> dict[str, Any]:
        try:
            return await syno_sync.import_item_to_library(
                item_id=item_id,
                panel_ids=body.panel_ids,
                add_to_all=body.add_to_all,
            )
        except SynologyError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ── Settings ─────────────────────────────────────────────────────────────

    @app.get("/api/settings", dependencies=[Depends(require_auth)])
    def get_settings() -> dict[str, Any]:
        return {
            "timezone": db.get_timezone(),
            "palette_rgb": db.get_palette(),
            "default_palette_rgb": DEFAULT_PALETTE_RGB,
            "image_adjustments": db.get_image_adjustments(),
            "share_target": db.get_share_target_config(),
            "mqtt": mqtt_service.status(),
            "synology": _synology_status_payload(),
        }

    @app.patch("/api/settings", dependencies=[Depends(require_auth)])
    def update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        if body.timezone is not None:
            tz_clean = body.timezone.strip()
            if tz_clean not in available_timezones() and tz_clean != "UTC":
                raise HTTPException(status_code=400, detail=f"Unknown timezone '{tz_clean}'")
            resolve_timezone(tz_clean)
            db.set_timezone(tz_clean)
        if body.synology_sync_time is not None:
            db.set_setting("synology_sync_time", body.synology_sync_time)
        if body.share_target is not None:
            db.set_share_target_config(body.share_target.model_dump())
        if body.reset_image_adjustments:
            db.set_image_adjustments({"brightness": 1.0, "contrast": 1.0, "saturation": 1.0, "gamma": 1.0})
            pipeline.invalidate_all()
        elif body.image_adjustments is not None:
            db.set_image_adjustments(body.image_adjustments.model_dump())
            pipeline.invalidate_all()
        if body.reset_palette:
            db.set_palette(DEFAULT_PALETTE_RGB)
            pipeline.invalidate_all()
        elif body.palette_rgb is not None:
            db.set_palette(normalize_palette(body.palette_rgb))
            pipeline.invalidate_all()
        return get_settings()

    # ── Static Frontend SPA ──────────────────────────────────────────────────

    if STATIC_DIR.is_dir():
        app.mount("/static", NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/favicon.ico", include_in_schema=False)
        def serve_favicon() -> Response:
            ico_png = STATIC_DIR / "icons" / "favicon-32.png"
            if ico_png.is_file():
                return FileResponse(ico_png, media_type="image/png")
            return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")

        @app.get("/manifest.webmanifest", include_in_schema=False)
        def serve_manifest() -> FileResponse:
            return FileResponse(
                STATIC_DIR / "manifest.webmanifest",
                media_type="application/manifest+json",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/sw.js", include_in_schema=False)
        def serve_service_worker() -> FileResponse:
            return FileResponse(
                STATIC_DIR / "sw.js",
                media_type="application/javascript",
                headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
            )

        @app.post("/share-target", include_in_schema=False)
        async def share_target_fallback(
            request: Request,
            files: list[UploadFile] = File(default=[]),
        ) -> RedirectResponse:
            """Direct server-side fallback if Android Chrome hits /share-target before /sw.js activates."""
            if not auth.is_authenticated(request):
                return RedirectResponse(url="/?share=sw_missing", status_code=303)
            if not files:
                return RedirectResponse(url="/?share=empty", status_code=303)

            loop = asyncio.get_running_loop()
            created_ids: list[str] = []
            palette = db.get_palette()
            global_adj = db.get_image_adjustments()
            for upload in files:
                orig_name = Path(upload.filename or "shared_photo.jpg").name
                ext = Path(orig_name).suffix.lower() or ".jpg"
                if ext not in SUPPORTED_EXTENSIONS:
                    continue
                raw_bytes = await upload.read()
                if not raw_bytes:
                    continue
                try:
                    width, height, taken_at = await loop.run_in_executor(
                        executor, inspect_image_bytes, raw_bytes
                    )
                except Exception:
                    continue
                photo_id = uuid.uuid4().hex
                dest = cfg.originals_dir / f"{photo_id}{ext}"
                dest.write_bytes(raw_bytes)
                mime_type = upload.content_type or mimetypes.guess_type(orig_name)[0] or "image/jpeg"
                title = Path(orig_name).stem or photo_id[:8]
                photo = db.create_photo(
                    photo_id=photo_id,
                    title=title,
                    original_filename=orig_name,
                    storage_path=str(dest),
                    mime_type=mime_type,
                    width=width,
                    height=height,
                    taken_at=taken_at,
                )
                await loop.run_in_executor(
                    executor,
                    lambda p=photo, pal=palette, adj=global_adj: pipeline.render_for_panel(
                        photo_id=p["id"],
                        original_path=Path(p["storage_path"]),
                        params=RenderParams(
                            orientation=0,
                            palette_rgb=pal,
                            brightness=adj["brightness"],
                            contrast=adj["contrast"],
                            saturation=adj["saturation"],
                            gamma=adj["gamma"],
                        ),
                    ),
                )
                created_ids.append(photo["id"])

            if not created_ids:
                return RedirectResponse(url="/?share=empty", status_code=303)

            share_cfg = db.get_share_target_config()
            active_panels = [p for p in db.list_panels() if p["status"] == "active"]
            mode = share_cfg.get("mode", "all_manual")
            if mode == "all_manual":
                targets = [p["id"] for p in active_panels if p["source_type"] == "manual"]
            elif mode == "selected":
                allowed = set(share_cfg.get("panel_ids") or [])
                targets = [p["id"] for p in active_panels if p["id"] in allowed]
            else:
                targets = []
            for pid in targets:
                db.add_photos_to_panel(pid, created_ids)

            return RedirectResponse(url=f"/?share=done&ids={','.join(created_ids)}", status_code=303)

        @app.get("/", include_in_schema=False)
        def serve_index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

        @app.get("/{full_path:path}", include_in_schema=False)
        def serve_spa_fallback(full_path: str) -> Response:
            if full_path.startswith("api/"):
                return JSONResponse({"detail": "Not found"}, status_code=404)
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app

