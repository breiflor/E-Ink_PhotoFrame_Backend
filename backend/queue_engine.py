"""Photo source abstraction and per-panel queue selection engine."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any, Protocol

from backend.database import Database


@dataclass(frozen=True)
class SelectedPhoto:
    photo: dict[str, Any]
    clear_next_override: bool = False


class PhotoSource(Protocol):
    """Abstraction for a panel's photo source (manual queue or future Synology feed)."""

    source_type: str

    def select_next(self, panel: dict[str, Any], db: Database) -> SelectedPhoto | None:
        ...


class ManualQueueSource:
    """Selects the next photo from a panel's manually curated queue."""

    source_type = "manual"

    def __init__(self, rng: random.Random | None = None) -> None:
        self._rng = rng or random.Random()

    def select_next(self, panel: dict[str, Any], db: Database) -> SelectedPhoto | None:
        # 1. Pinned photo takes absolute precedence and stays pinned
        pinned_id = panel.get("pinned_photo_id")
        if pinned_id:
            pinned = db.get_photo(pinned_id)
            if pinned is not None:
                return SelectedPhoto(photo=pinned, clear_next_override=False)

        # 2. One-shot "Show Next" override
        next_id = panel.get("next_photo_id")
        if next_id:
            next_photo = db.get_photo(next_id)
            if next_photo is not None:
                return SelectedPhoto(photo=next_photo, clear_next_override=True)

        # 3. Panel manual queue
        queue = db.get_panel_queue(panel["id"])
        if not queue:
            return None

        mode = panel.get("playback_mode") or "in_order"
        current_id = panel.get("current_photo_id")

        if len(queue) == 1:
            return SelectedPhoto(photo=queue[0])

        if mode == "shuffle":
            recent = db.get_recent_delivered_photo_ids(panel["id"], limit=len(queue) - 1)
            recent_set = set(recent)
            candidates = [p for p in queue if p["id"] not in recent_set]
            if not candidates:
                candidates = [p for p in queue if p["id"] != current_id] or queue
            return SelectedPhoto(photo=self._rng.choice(candidates))

        if mode == "newest_first":
            ordered = sorted(
                queue,
                key=lambda p: (p.get("added_at") or "", p.get("created_at") or "", p["id"]),
                reverse=True,
            )
            delivered = set(db.get_recent_delivered_photo_ids(panel["id"], limit=max(100, len(ordered) * 2)))
            unshown = [p for p in ordered if p["id"] not in delivered]
            if unshown:
                return SelectedPhoto(photo=unshown[0])
            return SelectedPhoto(photo=self._next_in_cycle(ordered, current_id))

        # Default: in_order
        return SelectedPhoto(photo=self._next_in_cycle(queue, current_id))

    @staticmethod
    def _next_in_cycle(ordered: list[dict[str, Any]], current_id: str | None) -> dict[str, Any]:
        if current_id:
            ids = [p["id"] for p in ordered]
            if current_id in ids:
                idx = (ids.index(current_id) + 1) % len(ordered)
                return ordered[idx]
        return ordered[0]


class SynologyPeopleSource:
    """Phase 2 placeholder for Synology Photos family/people feeds.

    Expected panel.source_config schema (Phase 2):
      {
        "space": "personal" | "shared",
        "person_ids": [1, 2, ...],
        "match_mode": "any" | "all",
        "max_items": 50,
        "sort": "newest"
      }
    """

    source_type = "synology_people"

    def select_next(self, panel: dict[str, Any], db: Database) -> SelectedPhoto | None:
        # Phase 2 will fetch and cache latest photos for the selected Synology people.
        # Returning None cleanly renders the panel status card until Phase 2 is configured.
        return None


class QueueEngine:
    """Dispatches next-photo selection to the panel's configured PhotoSource."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self._sources: dict[str, PhotoSource] = {
            ManualQueueSource.source_type: ManualQueueSource(rng=rng),
            SynologyPeopleSource.source_type: SynologyPeopleSource(),
        }

    def register_source(self, source: PhotoSource) -> None:
        self._sources[source.source_type] = source

    def select_next(self, panel: dict[str, Any], db: Database) -> SelectedPhoto | None:
        source_type = panel.get("source_type") or "manual"
        source = self._sources.get(source_type, self._sources["manual"])
        return source.select_next(panel, db)
