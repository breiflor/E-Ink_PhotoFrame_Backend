"""Tests for the single-client MQTT protocol state machine (matching EInkPic.cpp)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image

from backend.config import IMAGE_PART_HEX_LENGTH
from backend.database import Database
from backend.image_pipeline import ImagePipeline
from backend.mqtt_service import MQTTPanelService
from backend.queue_engine import QueueEngine


class RecordingMQTTService(MQTTPanelService):
    """Captures outgoing MQTT publishes in memory for deterministic protocol verification."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.published: list[tuple[str, dict[str, Any], int]] = []

    def _publish(self, topic: str, payload_dict: dict[str, Any], qos: int = 1) -> None:
        self.published.append((topic, payload_dict, qos))


def _create_photo_file(db: Database, tmp_path: Path, name: str, color=(10, 180, 40)) -> dict:
    path = tmp_path / f"{name}.jpg"
    Image.new("RGB", (800, 480), color).save(path, format="JPEG")
    return db.create_photo(
        title=name,
        original_filename=f"{name}.jpg",
        storage_path=str(path),
        mime_type="image/jpeg",
        width=800,
        height=480,
    )


def test_full_esp32_9_part_handshake_and_quiet_hours(tmp_path: Path) -> None:
    db = Database(tmp_path / "mqtt.db", default_timezone="UTC")
    pipeline = ImagePipeline(tmp_path / "cache")
    engine = QueueEngine()

    panel = db.create_panel(
        name="eink1",
        display_name="Living Room",
        refresh_minutes=60,
        quiet_hours_enabled=True,
        quiet_start="22:00",
        quiet_end="07:00",
    )
    p1 = _create_photo_file(db, tmp_path, "sunset")
    p2 = _create_photo_file(db, tmp_path, "mountains", color=(30, 80, 220))
    db.add_photos_to_panel(panel["id"], [p1["id"], p2["id"]])
    db.update_panel(panel["id"], {"next_photo_id": p2["id"]})

    # Wake up at 21:30 UTC -> +60m enters 22:00..07:00 -> should return refresh=570
    fixed_now = datetime(2026, 6, 1, 21, 30, tzinfo=timezone.utc)
    svc = RecordingMQTTService(
        db=db,
        pipeline=pipeline,
        queue_engine=engine,
        mqtt_config=None,
        now_fn=lambda: fixed_now,
    )

    # 1. ESP32 sends get_image
    svc.handle_message("Eink_frame/eink1/get_image", "hi_guys")
    assert len(svc.published) == 1
    topic, msg, qos = svc.published[-1]
    assert topic == "Eink_frame/eink1/send_image"
    assert qos == 1
    assert msg["part"] == 1
    assert len(msg["img"]) == IMAGE_PART_HEX_LENGTH

    # 2. ESP32 ACKs parts 1..7 -> receives parts 2..8
    for part in range(1, 8):
        svc.handle_message("Eink_frame/eink1/ack", str(part))
        topic, msg, qos = svc.published[-1]
        assert msg["part"] == part + 1
        assert len(msg["img"]) == IMAGE_PART_HEX_LENGTH

    # 3. ESP32 ACKs part 8 -> receives part 9 config JSON
    svc.handle_message("Eink_frame/eink1/ack", "8")
    topic, msg, qos = svc.published[-1]
    assert msg == {"part": 9, "refresh": 570, "image_name": "mountains"}

    # 4. Out-of-order / duplicate ACK is ignored
    svc.handle_message("Eink_frame/eink1/ack", "8")
    assert len(svc.published) == 9

    # 5. ESP32 ACKs part 9 -> state saved, next_photo_id cleared, transfer logged
    svc.handle_message("Eink_frame/eink1/ack", "9")
    updated = db.get_panel(panel["id"])
    assert updated["current_photo_id"] == p2["id"]
    assert updated["current_image_name"] == "mountains"
    assert updated["next_photo_id"] is None
    assert updated["last_transfer_status"] == "ok"
    assert updated["next_expected_wake_at"] == datetime(2026, 6, 2, 7, 0, tzinfo=timezone.utc).isoformat()

    logs = db.get_panel_transfer_logs(panel["id"])
    assert len(logs) == 1
    assert logs[0]["status"] == "ok"
    assert logs[0]["refresh_sent_minutes"] == 570


def test_auto_discover_unknown_panel_serves_status_card(tmp_path: Path) -> None:
    db = Database(tmp_path / "discover.db")
    pipeline = ImagePipeline(tmp_path / "cache")
    svc = RecordingMQTTService(
        db=db,
        pipeline=pipeline,
        queue_engine=QueueEngine(),
        mqtt_config=None,
    )

    svc.handle_message("Eink_frame/kitchen_frame/get_image", "hi")
    panel = db.get_panel_by_name("kitchen_frame")
    assert panel is not None
    assert panel["status"] == "pending"

    # Still serves valid 9-part status card so ESP32 doesn't hang or error
    assert len(svc.published) == 1
    assert svc.published[0][1]["part"] == 1
    assert len(svc.published[0][1]["img"]) == IMAGE_PART_HEX_LENGTH

    for part in range(1, 9):
        svc.handle_message("Eink_frame/kitchen_frame/ack", str(part))
    assert svc.published[-1][1]["part"] == 9
    assert svc.published[-1][1]["image_name"] == "pending:kitchen_frame"
    svc.handle_message("Eink_frame/kitchen_frame/ack", "9")

    logs = db.get_panel_transfer_logs(panel["id"])
    assert logs[0]["status"] == "ok"


def test_interrupted_transfer_recovers_cleanly_on_new_get_image(tmp_path: Path) -> None:
    db = Database(tmp_path / "recover.db")
    pipeline = ImagePipeline(tmp_path / "cache")
    panel = db.create_panel(name="eink1")
    svc = RecordingMQTTService(
        db=db,
        pipeline=pipeline,
        queue_engine=QueueEngine(),
        mqtt_config=None,
    )

    # First transfer starts and gets interrupted after part 2
    svc.handle_message("Eink_frame/eink1/get_image", "hi")
    svc.handle_message("Eink_frame/eink1/ack", "1")
    assert svc.published[-1][1]["part"] == 2

    # Panel reconnects and restarts cleanly
    svc.handle_message("Eink_frame/eink1/get_image", "hi")
    assert svc.published[-1][1]["part"] == 1

    logs = db.get_panel_transfer_logs(panel["id"])
    statuses = [l["status"] for l in logs]
    assert "interrupted" in statuses
    assert "in_progress" in statuses

    # Reset clears session
    svc.handle_message("Eink_frame/eink1/reset", "")
    logs = db.get_panel_transfer_logs(panel["id"])
    assert logs[0]["status"] == "reset"
