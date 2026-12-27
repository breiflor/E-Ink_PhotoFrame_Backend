"""Daily Synology Photos Shared Space feed sync, burst dedup, eager cache, and library import."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import uuid
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any

from backend.database import Database, utc_now_iso
from backend.face_framing import compute_face_safe_framing
from backend.image_pipeline import ImagePipeline, RenderParams, inspect_image_bytes, open_source_image
from backend.quiet_hours import parse_hhmm, resolve_timezone
from backend.synology_client import (
    SynologyClient,
    SynologyError,
    SynologySessionExpiredError,
    is_raw_filename,
    parse_additional_person_faces,
)

logger = logging.getLogger(__name__)

MAX_INSPECTED_ITEMS = 1000


def normalize_synology_source_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    raw_ids = src.get("person_ids") or []
    person_ids: list[int] = []
    if isinstance(raw_ids, list):
        seen: set[int] = set()
        for pid in raw_ids:
            try:
                ival = int(pid)
            except (TypeError, ValueError):
                continue
            if ival not in seen:
                seen.add(ival)
                person_ids.append(ival)

    match_mode = "and" if src.get("match_mode") == "and" else "or"
    try:
        max_items = max(1, min(200, int(src.get("max_items", 30))))
    except (TypeError, ValueError):
        max_items = 30

    orient_filter = str(src.get("orientation_filter") or "both")
    if orient_filter not in ("both", "landscape", "portrait"):
        orient_filter = "both"

    try:
        burst_dedup = max(0, min(3600, int(src.get("burst_dedup_seconds", 120))))
    except (TypeError, ValueError):
        burst_dedup = 120

    face_safe = bool(src.get("face_safe_framing", True))
    return {
        "person_ids": person_ids,
        "match_mode": match_mode,
        "max_items": max_items,
        "orientation_filter": orient_filter,
        "burst_dedup_seconds": burst_dedup,
        "face_safe_framing": face_safe,
    }


def _oriented_dimensions(item: dict[str, Any]) -> tuple[int, int, int]:
    extra = item.get("additional") or {}
    res = extra.get("resolution") or {}
    w = int(res.get("width") or 0)
    h = int(res.get("height") or 0)
    exif_orient = int(extra.get("orientation") or 1)
    if exif_orient in (5, 6, 7, 8):
        return h, w, exif_orient
    return w, h, exif_orient


def _matches_orientation_filter(w: int, h: int, orientation_filter: str) -> bool:
    if orientation_filter == "both" or w <= 0 or h <= 0:
        return True
    if orientation_filter == "landscape":
        return w >= h
    if orientation_filter == "portrait":
        return h > w
    return True


class SynologySyncService:
    """Synchronizes Shared Space people & latest family feeds into local SQLite + eager disk cache."""

    def __init__(
        self,
        *,
        db: Database,
        client: SynologyClient,
        pipeline: ImagePipeline,
        originals_dir: Path,
        synology_cache_dir: Path,
    ) -> None:
        self.db = db
        self.client = client
        self.pipeline = pipeline
        self.originals_dir = originals_dir
        self.synology_cache_dir = synology_cache_dir
        self.synology_cache_dir.mkdir(parents=True, exist_ok=True)
        self._sync_lock = asyncio.Lock()
        self._last_scheduled_date: str | None = None

    async def sync_people(self) -> list[dict[str, Any]]:
        people = await self.client.list_people()
        return self.db.replace_synology_people(people)

    async def sync_panel(self, panel_id: str) -> dict[str, Any]:
        async with self._sync_lock:
            return await self._sync_panel_unlocked(panel_id)

    async def _sync_panel_unlocked(self, panel_id: str) -> dict[str, Any]:
        panel = self.db.get_panel(panel_id)
        if panel is None:
            raise ValueError("Panel not found")

        cfg = normalize_synology_source_config(panel.get("source_config"))
        person_ids = cfg["person_ids"]
        if not person_ids:
            self.db.replace_panel_synology_items(panel_id, [])
            self._prune_unused_cache()
            return {
                "panel_id": panel_id,
                "synced": 0,
                "skipped_raw": 0,
                "skipped_excluded": 0,
                "skipped_orientation": 0,
                "skipped_burst": 0,
            }

        existing_map = {
            it["item_id"]: it
            for it in self.db.get_panel_synology_items(panel_id, include_excluded=True)
        }
        excluded_ids = {int(e["item_id"]) for e in self.db.list_synology_exclusions(panel_id)}

        selected: list[dict[str, Any]] = []
        skipped_raw = 0
        skipped_excluded = 0
        skipped_orientation = 0
        skipped_burst = 0
        inspected = 0
        last_kept_time: int | None = None
        seen_ids: set[int] = set()

        offset = 0
        page_size = 100
        while len(selected) < cfg["max_items"] and inspected < MAX_INSPECTED_ITEMS:
            batch = await self.client.list_filtered_items(
                person_ids=person_ids,
                match_mode=cfg["match_mode"],
                offset=offset,
                limit=page_size,
            )
            if not batch:
                break
            for item in batch:
                inspected += 1
                if not isinstance(item, dict) or item.get("id") is None:
                    continue
                item_id = int(item["id"])
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)

                filename = str(item.get("filename") or f"photo_{item_id}.jpg")
                if is_raw_filename(filename):
                    skipped_raw += 1
                    continue
                if item_id in excluded_ids:
                    skipped_excluded += 1
                    continue

                eff_w, eff_h, exif_orient = _oriented_dimensions(item)
                if not _matches_orientation_filter(eff_w, eff_h, cfg["orientation_filter"]):
                    skipped_orientation += 1
                    continue

                taken_at = int(item.get("time") or 0)
                if (
                    cfg["burst_dedup_seconds"] > 0
                    and last_kept_time is not None
                    and taken_at > 0
                    and abs(last_kept_time - taken_at) <= cfg["burst_dedup_seconds"]
                ):
                    skipped_burst += 1
                    continue

                selected.append(
                    {
                        "raw": item,
                        "item_id": item_id,
                        "filename": filename,
                        "taken_at": taken_at,
                        "width": eff_w,
                        "height": eff_h,
                        "exif_orientation": exif_orient,
                    }
                )
                if taken_at > 0:
                    last_kept_time = taken_at
                if len(selected) >= cfg["max_items"]:
                    break

            if len(batch) < page_size:
                break
            offset += page_size

        now_iso = utc_now_iso()
        palette = self.db.get_palette()
        records: list[dict[str, Any]] = []
        predithered = 0
        for entry in selected:
            item_id = entry["item_id"]
            item = entry["raw"]
            thumb = (item.get("additional") or {}).get("thumbnail") or {}
            unit_id = int(thumb.get("unit_id") or item_id)
            cache_key = str(thumb.get("cache_key") or "")
            cache_file = self.synology_cache_dir / f"{item_id}.jpg"
            prev = existing_map.get(item_id)

            # Eagerly download & cache xl thumbnail if missing on disk
            if not cache_file.is_file():
                try:
                    img_bytes, _ = await self.client.download_thumbnail(
                        unit_id=unit_id,
                        cache_key=cache_key,
                        sizes=("xl", "m", "sm"),
                        thumb_type="unit",
                    )
                except SynologySessionExpiredError:
                    raise
                except SynologyError as exc:
                    logger.warning("Skipping Synology item %s: %s", item_id, exc)
                    continue
                tmp = cache_file.with_suffix(".jpg.tmp")
                tmp.write_bytes(img_bytes)
                tmp.replace(cache_file)

            # Determine exact upright dimensions of the cached JPEG
            width, height = entry["width"], entry["height"]
            if cache_file.is_file():
                try:
                    im = open_source_image(cache_file)
                    width, height = im.width, im.height
                except Exception:
                    pass

            # Reuse face boxes if already fetched for this item, otherwise fetch via list_face
            if prev and prev.get("faces") and prev.get("cached_path") == str(cache_file):
                faces = prev["faces"]
            else:
                faces = await self.client.list_faces(item_id)
                if not faces:
                    faces = parse_additional_person_faces(item)

            # Pre-dither & pack 4bpp .bin + preview .png off the event loop so ESP32 wake-ups
            # get an instant (<5 ms) cache hit without keeping Wi-Fi awake.
            if cfg["face_safe_framing"]:
                decision = compute_face_safe_framing(
                    img_width=width,
                    img_height=height,
                    orientation=panel["orientation"],
                    default_fit_mode=panel["fit_mode"],
                    faces=faces,
                    preferred_person_ids=cfg["person_ids"],
                )
                fit_mode = decision.fit_mode
                crop_box = decision.crop_box
            else:
                fit_mode = panel["fit_mode"]
                crop_box = None

            global_adj = self.db.get_image_adjustments()
            render_params = RenderParams(
                orientation=panel["orientation"],
                fit_mode=fit_mode,
                letterbox_color=panel["letterbox_color"],
                rotation_deg=0,
                crop_box=crop_box,
                palette_rgb=palette,
                brightness=global_adj["brightness"],
                contrast=global_adj["contrast"],
                saturation=global_adj["saturation"],
                gamma=global_adj["gamma"],
            )
            try:
                await asyncio.to_thread(
                    self.pipeline.render_for_panel,
                    photo_id=f"syno_{item_id}",
                    original_path=cache_file,
                    params=render_params,
                )
                predithered += 1
            except Exception as exc:
                logger.warning("Pre-dither failed for Synology item %s: %s", item_id, exc)

            records.append(
                {
                    "item_id": item_id,
                    "filename": entry["filename"],
                    "taken_at": entry["taken_at"],
                    "width": width,
                    "height": height,
                    "exif_orientation": entry["exif_orientation"],
                    "thumb_unit_id": unit_id,
                    "thumb_cache_key": cache_key,
                    "faces": faces,
                    "cached_path": str(cache_file),
                    "synced_at": now_iso,
                }
            )

        self.db.replace_panel_synology_items(panel_id, records)
        self._prune_unused_cache()
        self.db.set_setting("synology_last_sync_at", now_iso)
        self.db.set_setting("synology_last_sync_error", None)
        return {
            "panel_id": panel_id,
            "synced": len(records),
            "predithered": predithered,
            "skipped_raw": skipped_raw,
            "skipped_excluded": skipped_excluded,
            "skipped_orientation": skipped_orientation,
            "skipped_burst": skipped_burst,
        }

    async def sync_all_panels(self) -> dict[str, Any]:
        """Sync Shared Space people and every active Synology-backed panel."""
        async with self._sync_lock:
            status = self.client.store.public_status()
            if not status["connected"]:
                return {"skipped": True, "reason": status["status"]}
            try:
                await self.sync_people()
                panels = [
                    p
                    for p in self.db.list_panels()
                    if p["status"] == "active" and p["source_type"] == "synology_people"
                ]
                results = []
                for panel in panels:
                    results.append(await self._sync_panel_unlocked(panel["id"]))
                self.db.set_setting("synology_last_sync_at", utc_now_iso())
                self.db.set_setting("synology_last_sync_error", None)
                return {"skipped": False, "panels": results}
            except SynologySessionExpiredError as exc:
                self.db.set_setting("synology_last_sync_error", str(exc))
                logger.warning("Synology daily sync paused (session expired): %s", exc)
                return {"skipped": False, "error": str(exc), "expired": True}
            except Exception as exc:
                self.db.set_setting("synology_last_sync_error", str(exc))
                logger.exception("Synology daily sync failed: %s", exc)
                return {"skipped": False, "error": str(exc)}

    async def import_item_to_library(
        self,
        *,
        item_id: int,
        panel_ids: list[str] | None = None,
        add_to_all: bool = False,
    ) -> dict[str, Any]:
        """Promote a synced Synology photo into the permanent local Photo Library."""
        existing = self.db.find_photo_by_external_id("synology", str(item_id))
        if existing is None:
            feed_item = self.db.find_synology_item_any_panel(item_id)
            filename = feed_item["filename"] if feed_item else f"synology_{item_id}.jpg"
            raw_bytes: bytes | None = None

            # Prefer full original when DSM session is active; fall back gracefully to cached xl JPEG
            if self.client.store.public_status()["connected"]:
                try:
                    raw_bytes, dl_name = await self.client.download_original(item_id)
                    if dl_name:
                        filename = dl_name
                except SynologyError as exc:
                    logger.info("Original download unavailable for %s (%s); using cached xl thumbnail.", item_id, exc)

            if raw_bytes is None:
                cached_path = Path(feed_item["cached_path"]) if (feed_item and feed_item.get("cached_path")) else (self.synology_cache_dir / f"{item_id}.jpg")
                if not cached_path.is_file():
                    raise SynologyError("Cached image is not available locally and NAS original could not be downloaded.")
                raw_bytes = cached_path.read_bytes()
                if not Path(filename).suffix:
                    filename = f"{filename}.jpg"

            width, height, taken_at = inspect_image_bytes(raw_bytes)
            if taken_at is None and feed_item and feed_item.get("taken_at"):
                taken_at = datetime.fromtimestamp(int(feed_item["taken_at"]), tz=timezone.utc).isoformat()

            ext = Path(filename).suffix.lower() or ".jpg"
            if ext not in (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"):
                ext = ".jpg"
            photo_id = uuid.uuid4().hex
            dest = self.originals_dir / f"{photo_id}{ext}"
            dest.write_bytes(raw_bytes)
            mime_type = mimetypes.guess_type(filename)[0] or "image/jpeg"
            title = Path(filename).stem or f"Synology {item_id}"

            existing = self.db.create_photo(
                photo_id=photo_id,
                source="synology",
                external_id=str(item_id),
                title=title,
                original_filename=filename,
                storage_path=str(dest),
                mime_type=mime_type,
                width=width,
                height=height,
                taken_at=taken_at,
            )
            # Pre-warm landscape preview
            self.pipeline.render_for_panel(
                photo_id=existing["id"],
                original_path=dest,
                params=RenderParams(orientation=0, palette_rgb=self.db.get_palette()),
            )
            created_new = True
        else:
            created_new = False

        if add_to_all:
            self.db.add_photos_to_all_active_panels([existing["id"]])
        elif panel_ids:
            for pid in panel_ids:
                if self.db.get_panel(pid) is not None:
                    self.db.add_photos_to_panel(pid, [existing["id"]])

        refreshed = self.db.get_photo(existing["id"])
        assert refreshed is not None
        return {"photo": refreshed, "created": created_new}

    async def browse_items(
        self,
        *,
        person_ids: list[int] | None = None,
        match_mode: str = "or",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Browse newest Shared Space photos (optionally filtered by people), skipping RAW files."""
        clean_ids = [int(pid) for pid in (person_ids or [])]
        limit = max(1, min(100, int(limit)))
        cursor = max(0, int(offset))
        items: list[dict[str, Any]] = []
        has_more = False

        for _ in range(5):
            remaining = limit - len(items)
            if remaining <= 0:
                break
            fetch_limit = min(100, max(remaining, 50))
            if clean_ids:
                batch = await self.client.list_filtered_items(
                    person_ids=clean_ids,
                    match_mode=match_mode,
                    offset=cursor,
                    limit=fetch_limit,
                )
            else:
                batch = await self.client.list_recent_items(offset=cursor, limit=fetch_limit)

            if not batch:
                has_more = False
                break

            consumed = 0
            for raw in batch:
                consumed += 1
                if not isinstance(raw, dict) or raw.get("id") is None:
                    continue
                item_id = int(raw["id"])
                filename = str(raw.get("filename") or f"photo_{item_id}.jpg")
                if is_raw_filename(filename):
                    continue
                thumb = (raw.get("additional") or {}).get("thumbnail") or {}
                eff_w, eff_h, _ = _oriented_dimensions(raw)
                in_lib = self.db.find_photo_by_external_id("synology", str(item_id)) is not None
                items.append(
                    {
                        "item_id": item_id,
                        "filename": filename,
                        "taken_at": int(raw.get("time") or 0),
                        "width": eff_w,
                        "height": eff_h,
                        "thumb_unit_id": int(thumb.get("unit_id") or item_id),
                        "thumb_cache_key": str(thumb.get("cache_key") or ""),
                        "in_library": in_lib,
                    }
                )
                if len(items) >= limit:
                    break

            cursor += consumed
            if len(items) >= limit:
                has_more = (consumed < len(batch)) or (len(batch) == fetch_limit)
                break
            if len(batch) < fetch_limit:
                has_more = False
                break

        return {
            "items": items,
            "next_offset": cursor,
            "has_more": has_more,
        }

    async def import_browse_items(
        self,
        *,
        items: list[dict[str, Any]],
        panel_ids: list[str] | None = None,
        add_to_all: bool = False,
        preferred_person_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Batch-import selected Synology Photos into the local Library using fast xl thumbnails."""
        imported_ids: list[str] = []
        created_count = 0
        reused_count = 0
        errors: list[dict[str, Any]] = []
        palette = self.db.get_palette()
        global_adj = self.db.get_image_adjustments()

        for entry in items:
            try:
                item_id = int(entry["item_id"])
            except (KeyError, TypeError, ValueError):
                continue

            filename = str(entry.get("filename") or f"synology_{item_id}.jpg")
            existing = self.db.find_photo_by_external_id("synology", str(item_id))
            if existing is not None:
                imported_ids.append(existing["id"])
                reused_count += 1
                continue

            unit_id = int(entry.get("thumb_unit_id") or item_id)
            cache_key = str(entry.get("thumb_cache_key") or "")
            try:
                img_bytes, _ = await self.client.download_thumbnail(
                    unit_id=unit_id,
                    cache_key=cache_key,
                    sizes=("xl", "m", "sm"),
                    thumb_type="unit",
                )
            except SynologySessionExpiredError:
                raise
            except SynologyError as exc:
                errors.append({"item_id": item_id, "filename": filename, "error": str(exc)})
                continue

            try:
                width, height, taken_iso = await asyncio.to_thread(inspect_image_bytes, img_bytes)
            except Exception as exc:
                errors.append({"item_id": item_id, "filename": filename, "error": f"Invalid image: {exc}"})
                continue

            if taken_iso is None and entry.get("taken_at"):
                taken_iso = datetime.fromtimestamp(int(entry["taken_at"]), tz=timezone.utc).isoformat()

            # Pre-populate face-safe initial crops for both landscape & portrait frames (editable later)
            faces = await self.client.list_faces(item_id)
            crop_landscape = None
            crop_portrait = None
            if faces:
                dec_land = compute_face_safe_framing(
                    img_width=width,
                    img_height=height,
                    orientation=0,
                    default_fit_mode="crop",
                    faces=faces,
                    preferred_person_ids=preferred_person_ids,
                )
                if dec_land.crop_box is not None:
                    crop_landscape = dec_land.crop_box

                dec_port = compute_face_safe_framing(
                    img_width=width,
                    img_height=height,
                    orientation=90,
                    default_fit_mode="crop",
                    faces=faces,
                    preferred_person_ids=preferred_person_ids,
                )
                if dec_port.crop_box is not None:
                    crop_portrait = dec_port.crop_box

            photo_id = uuid.uuid4().hex
            dest = self.originals_dir / f"{photo_id}.jpg"
            dest.write_bytes(img_bytes)
            title = Path(filename).stem or f"Synology {item_id}"

            created = self.db.create_photo(
                photo_id=photo_id,
                source="synology",
                external_id=str(item_id),
                title=title,
                original_filename=filename,
                storage_path=str(dest),
                mime_type="image/jpeg",
                width=width,
                height=height,
                taken_at=taken_iso,
                crop_landscape=crop_landscape,
                crop_portrait=crop_portrait,
            )
            # Pre-warm default landscape preview off the event loop
            await asyncio.to_thread(
                self.pipeline.render_for_panel,
                photo_id=created["id"],
                original_path=dest,
                params=RenderParams(
                    orientation=0,
                    crop_box=crop_landscape,
                    palette_rgb=palette,
                    brightness=global_adj["brightness"],
                    contrast=global_adj["contrast"],
                    saturation=global_adj["saturation"],
                    gamma=global_adj["gamma"],
                ),
            )
            imported_ids.append(created["id"])
            created_count += 1

        if imported_ids:
            if add_to_all:
                self.db.add_photos_to_all_active_panels(imported_ids)
            elif panel_ids:
                for pid in panel_ids:
                    if self.db.get_panel(pid) is not None:
                        self.db.add_photos_to_panel(pid, imported_ids)

        photos = [self.db.get_photo(pid) for pid in imported_ids]
        return {
            "imported": [p for p in photos if p is not None],
            "created_count": created_count,
            "reused_count": reused_count,
            "errors": errors,
        }

    def _prune_unused_cache(self) -> None:
        referenced = self.db.get_all_referenced_synology_cache_paths()
        active_item_ids = {Path(p).stem for p in referenced}
        for f in self.synology_cache_dir.glob("*.jpg"):
            if str(f) not in referenced:
                try:
                    f.unlink()
                except OSError:
                    pass
        # Also prune orphaned pre-dithered .bin/.png renders for Synology items no longer in any feed
        for f in self.pipeline.cache_dir.glob("syno_*"):
            if not f.is_file():
                continue
            parts = f.stem.split("_")
            if len(parts) >= 3 and parts[0] == "syno" and parts[1] not in active_item_ids:
                try:
                    f.unlink()
                except OSError:
                    pass

    async def run_daily_scheduler(self, stop_event: asyncio.Event) -> None:
        """Background task that runs sync_all_panels() once per day at synology_sync_time."""
        while not stop_event.is_set():
            try:
                tz = resolve_timezone(self.db.get_timezone())
                now_local = datetime.now(tz)
                today_key = now_local.date().isoformat()
                sync_hhmm = str(self.db.get_setting("synology_sync_time", "03:00") or "03:00")
                target_t = parse_hhmm(sync_hhmm, time(3, 0))

                if self._last_scheduled_date != today_key and now_local.time() >= target_t:
                    # Also skip if we already synced today before a container restart
                    last_sync_iso = self.db.get_setting("synology_last_sync_at")
                    already_synced_today = False
                    if isinstance(last_sync_iso, str) and last_sync_iso:
                        try:
                            last_dt = datetime.fromisoformat(last_sync_iso).astimezone(tz)
                            already_synced_today = last_dt.date().isoformat() == today_key
                        except ValueError:
                            pass
                    self._last_scheduled_date = today_key
                    if not already_synced_today and self.client.store.public_status()["connected"]:
                        logger.info("Running scheduled daily Synology Photos sync (%s %s)", today_key, sync_hhmm)
                        await self.sync_all_panels()
            except Exception as exc:
                logger.exception("Error in Synology daily scheduler tick: %s", exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                pass
