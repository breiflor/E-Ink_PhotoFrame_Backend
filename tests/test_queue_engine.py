"""Tests for per-panel queue selection modes and overrides."""

from __future__ import annotations

import random
from pathlib import Path

from backend.database import Database
from backend.queue_engine import QueueEngine


def _seed_db(tmp_path: Path) -> tuple[Database, dict, list[dict]]:
    db = Database(tmp_path / "test.db")
    panel = db.create_panel(name="eink1", display_name="Living Room")
    photos = []
    for i in range(3):
        p = db.create_photo(
            title=f"photo_{i}",
            original_filename=f"photo_{i}.jpg",
            storage_path=str(tmp_path / f"photo_{i}.jpg"),
            mime_type="image/jpeg",
            width=800,
            height=480,
        )
        photos.append(p)
    db.add_photos_to_panel(panel["id"], [p["id"] for p in photos])
    return db, db.get_panel(panel["id"]), photos


def test_in_order_cycles_and_wraps(tmp_path: Path) -> None:
    db, panel, photos = _seed_db(tmp_path)
    engine = QueueEngine()

    sel1 = engine.select_next(panel, db)
    assert sel1 is not None and sel1.photo["id"] == photos[0]["id"]

    panel = db.update_panel(panel["id"], {"current_photo_id": photos[0]["id"]})
    sel2 = engine.select_next(panel, db)
    assert sel2 is not None and sel2.photo["id"] == photos[1]["id"]

    panel = db.update_panel(panel["id"], {"current_photo_id": photos[2]["id"]})
    sel3 = engine.select_next(panel, db)
    assert sel3 is not None and sel3.photo["id"] == photos[0]["id"]


def test_pin_and_show_next_precedence(tmp_path: Path) -> None:
    db, panel, photos = _seed_db(tmp_path)
    engine = QueueEngine()

    # Show next triggers clear_next_override=True
    panel = db.update_panel(panel["id"], {"next_photo_id": photos[2]["id"]})
    sel = engine.select_next(panel, db)
    assert sel is not None
    assert sel.photo["id"] == photos[2]["id"]
    assert sel.clear_next_override is True

    # Pin overrides even next_photo_id and does NOT clear anything
    panel = db.update_panel(panel["id"], {"pinned_photo_id": photos[1]["id"]})
    sel_pin = engine.select_next(panel, db)
    assert sel_pin is not None
    assert sel_pin.photo["id"] == photos[1]["id"]
    assert sel_pin.clear_next_override is False


def test_shuffle_avoids_repeats_until_cycle_complete(tmp_path: Path) -> None:
    db, panel, photos = _seed_db(tmp_path)
    panel = db.update_panel(panel["id"], {"playback_mode": "shuffle"})
    engine = QueueEngine(rng=random.Random(42))

    seen = []
    for _ in range(3):
        sel = engine.select_next(panel, db)
        assert sel is not None
        pid = sel.photo["id"]
        seen.append(pid)
        log_id = db.create_transfer_log(panel_id=panel["id"], photo_id=pid, image_name=sel.photo["title"])
        db.finish_transfer_log(log_id, status="ok", refresh_sent_minutes=60)
        panel = db.update_panel(panel["id"], {"current_photo_id": pid})

    # Every photo in the 3-photo queue was shown exactly once before repeating
    assert set(seen) == {p["id"] for p in photos}


def test_newest_first_prioritizes_unshown(tmp_path: Path) -> None:
    db, panel, photos = _seed_db(tmp_path)
    panel = db.update_panel(panel["id"], {"playback_mode": "newest_first"})
    engine = QueueEngine()

    # Mark photos[0] and photos[1] as already delivered
    for p in photos[:2]:
        lid = db.create_transfer_log(panel_id=panel["id"], photo_id=p["id"], image_name=p["title"])
        db.finish_transfer_log(lid, status="ok", refresh_sent_minutes=60)

    sel = engine.select_next(panel, db)
    assert sel is not None
    assert sel.photo["id"] == photos[2]["id"]


def test_empty_queue_and_synology_placeholder_return_none(tmp_path: Path) -> None:
    db = Database(tmp_path / "empty.db")
    panel = db.create_panel(name="eink_empty")
    engine = QueueEngine()

    assert engine.select_next(panel, db) is None

    panel = db.update_panel(panel["id"], {"source_type": "synology_people"})
    assert engine.select_next(panel, db) is None
