"""Photo source abstraction and per-panel queue selection engine."""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from backend.database import Database
from backend.face_framing import compute_face_safe_framing
from backend.synology_sync import normalize_synology_source_config


@dataclass(frozen=True)
class RenderCandidate:
    """Unified image candidate produced by either ManualQueueSource or SynologyPeopleSource."""

    cache_id: str
    title: str
    storage_path: Path
    photo_id: str | None = None
    synology_item_id: int | None = None
    rotation_deg: int = 0
    fit_mode: str = "crop"
    crop_box: dict[str, float] | None = None
    brightness: float = 1.0
    contrast: float = 1.0
    saturation: float = 1.0
    gamma: float = 1.0
    clear_next_override: bool = False
    # Backwards-friendly accessor for tests/callers inspecting manual photos
    photo: dict[str, Any] | None = None


class PhotoSource(Protocol):
    """Abstraction for a panel's photo source (manual queue or Synology Shared Space people feed)."""

    source_type: str

    def select_next(self, panel: dict[str, Any], db: Database) -> RenderCandidate | None:
        ...


class ManualQueueSource:
    """Selects the next photo from a panel's manually curated queue."""

    source_type = "manual"

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng or random.Random()

    @staticmethod
    def _to_candidate(
        photo: dict[str, Any],
        panel: dict[str, Any],
        *,
        clear_next_override: bool = False,
    ) -> RenderCandidate:
        is_portrait = panel["orientation"] in (90, 270)
        crop_box = photo["crop_portrait"] if is_portrait else photo["crop_landscape"]
        return RenderCandidate(
            cache_id=photo["id"],
            title=photo["title"] or photo["original_filename"],
            storage_path=Path(photo["storage_path"]),
            photo_id=photo["id"],
            synology_item_id=None,
            rotation_deg=int(photo.get("rotation_deg") or 0),
            fit_mode=panel.get("fit_mode") or "crop",
            crop_box=crop_box,
            brightness=float(photo.get("brightness", 1.0)),
            contrast=float(photo.get("contrast", 1.0)),
            saturation=float(photo.get("saturation", 1.0)),
            gamma=float(photo.get("gamma", 1.0)),
            clear_next_override=clear_next_override,
            photo=photo,
        )

    def select_next(self, panel: dict[str, Any], db: Database) -> RenderCandidate | None:
        # 1. Pinned photo takes absolute precedence and stays pinned
        pinned_id = panel.get("pinned_photo_id")
        if pinned_id:
            pinned = db.get_photo(pinned_id)
            if pinned is not None:
                return self._to_candidate(pinned, panel, clear_next_override=False)

        # 2. One-shot "Show Next" override
        next_id = panel.get("next_photo_id")
        if next_id:
            next_photo = db.get_photo(next_id)
            if next_photo is not None:
                return self._to_candidate(next_photo, panel, clear_next_override=True)

        # 3. Panel manual queue
        queue = db.get_panel_queue(panel["id"])
        if not queue:
            return None

        mode = panel.get("playback_mode") or "in_order"
        current_id = panel.get("current_photo_id")

        if len(queue) == 1:
            return self._to_candidate(queue[0], panel)

        if mode == "shuffle":
            recent = db.get_recent_delivered_photo_ids(panel["id"], limit=len(queue) - 1)
            recent_set = set(recent)
            candidates = [p for p in queue if p["id"] not in recent_set]
            if not candidates:
                candidates = [p for p in queue if p["id"] != current_id] or queue
            return self._to_candidate(self._rng.choice(candidates), panel)

        if mode == "newest_first":
            ordered = sorted(
                queue,
                key=lambda p: (p.get("added_at") or "", p.get("created_at") or "", p["id"]),
                reverse=True,
            )
            delivered = set(db.get_recent_delivered_photo_ids(panel["id"], limit=max(100, len(ordered) * 2)))
            unshown = [p for p in ordered if p["id"] not in delivered]
            if unshown:
                return self._to_candidate(unshown[0], panel)
            return self._to_candidate(self._next_in_cycle(ordered, current_id), panel)

        # Default: in_order
        return self._to_candidate(self._next_in_cycle(queue, current_id), panel)

    @staticmethod
    def _next_in_cycle(ordered: list[dict[str, Any]], current_id: str | None) -> dict[str, Any]:
        if current_id:
            ids = [p["id"] for p in ordered]
            if current_id in ids:
                idx = (ids.index(current_id) + 1) % len(ordered)
                return ordered[idx]
        return ordered[0]


class SynologyPeopleSource:
    """Shuffles through the latest N synced Shared Space family photos with face-safe framing."""

    source_type = "synology_people"

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng or random.Random()

    def select_next(self, panel: dict[str, Any], db: Database) -> RenderCandidate | None:
        items = [
            it
            for it in db.get_panel_synology_items(panel["id"], include_excluded=False)
            if it.get("cached_path") and Path(it["cached_path"]).is_file()
        ]
        if not items:
            return None

        if len(items) == 1:
            chosen = items[0]
        else:
            recent = db.get_recent_delivered_synology_item_ids(panel["id"], limit=len(items) - 1)
            recent_set = set(recent)
            candidates = [it for it in items if it["item_id"] not in recent_set]
            if not candidates:
                last_id = recent[0] if recent else None
                candidates = [it for it in items if it["item_id"] != last_id] or items
            chosen = self._rng.choice(candidates)

        cfg = normalize_synology_source_config(panel.get("source_config"))
        if cfg["face_safe_framing"]:
            decision = compute_face_safe_framing(
                img_width=chosen["width"],
                img_height=chosen["height"],
                orientation=panel["orientation"],
                default_fit_mode=panel.get("fit_mode") or "crop",
                faces=chosen.get("faces") or [],
                preferred_person_ids=cfg["person_ids"],
            )
            fit_mode = decision.fit_mode
            crop_box = decision.crop_box
        else:
            fit_mode = panel.get("fit_mode") or "crop"
            crop_box = None

        return RenderCandidate(
            cache_id=f"syno_{chosen['item_id']}",
            title=Path(chosen["filename"]).stem or f"Synology {chosen['item_id']}",
            storage_path=Path(chosen["cached_path"]),
            photo_id=None,
            synology_item_id=chosen["item_id"],
            rotation_deg=0,
            fit_mode=fit_mode,
            crop_box=crop_box,
            clear_next_override=False,
            photo=None,
        )


class QueueEngine:
    """Dispatches next-photo selection to the panel's configured PhotoSource."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self._sources: dict[str, PhotoSource] = {
            ManualQueueSource.source_type: ManualQueueSource(rng=rng),
            SynologyPeopleSource.source_type: SynologyPeopleSource(rng=rng),
        }

    def register_source(self, source: PhotoSource) -> None:
        self._sources[source.source_type] = source

    def select_next(self, panel: dict[str, Any], db: Database) -> RenderCandidate | None:
        source_type = panel.get("source_type") or "manual"
        source = self._sources.get(source_type, self._sources["manual"])
        return source.select_next(panel, db)
