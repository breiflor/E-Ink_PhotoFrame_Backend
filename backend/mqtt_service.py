"""Single shared MQTT panel service compatible with existing ESP32 firmware."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from paho.mqtt import client as mqtt_client

from backend.config import MqttConfig
from backend.database import Database, utc_now_iso
from backend.image_pipeline import ImagePipeline, RenderParams, split_hex_parts
from backend.queue_engine import QueueEngine
from backend.quiet_hours import compute_sleep_schedule

logger = logging.getLogger(__name__)

TOPIC_GET_IMAGE = "Eink_frame/+/get_image"
TOPIC_ACK = "Eink_frame/+/ack"
TOPIC_RESET = "Eink_frame/+/reset"


@dataclass
class TransferSession:
    panel_id: str
    panel_name: str
    photo_id: str | None
    synology_item_id: int | None
    image_name: str
    parts: list[str]
    part_index: int  # 1..8 while sending chunks, 9 while waiting for config ACK
    refresh_minutes: int
    next_wake_utc: datetime
    log_id: int
    clear_next_override: bool
    started_at: float
    last_activity_at: float


class MQTTPanelService:
    """Handles all ESP32 E-Ink panels through one shared MQTT connection.

    Wire protocol (matches Eink_Foto_Frame/src/EInkPic.cpp):
      - Subscribe: Eink_frame/+/get_image, Eink_frame/+/ack, Eink_frame/+/reset
      - Publish:   Eink_frame/<name>/send_image (QoS 1)
          Parts 1..8: {"part": N, "img": "<48000 uppercase hex chars>"}
          Part 9:     {"part": 9, "refresh": <minutes>, "image_name": "<name>"}
    """

    def __init__(
        self,
        *,
        db: Database,
        pipeline: ImagePipeline,
        queue_engine: QueueEngine,
        mqtt_config: MqttConfig | None,
        enabled: bool = True,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.pipeline = pipeline
        self.queue_engine = queue_engine
        self.mqtt_config = mqtt_config
        self.enabled = enabled
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

        self._lock = threading.Lock()
        self._sessions: dict[str, TransferSession] = {}
        self._client: mqtt_client.Client | None = None
        self._connected = False
        self._last_error: str | None = None

    def start(self) -> None:
        if not self.enabled or self.mqtt_config is None:
            logger.info("MQTT service disabled or not configured; running web-only mode.")
            return

        cfg = self.mqtt_config
        client = mqtt_client.Client(
            callback_api_version=mqtt_client.CallbackAPIVersion.VERSION2,
            client_id="Eink_PhotoFrame_Backend_v2",
        )
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        if cfg.user:
            client.username_pw_set(cfg.user, cfg.password)
        if cfg.tls:
            if cfg.ca_certs:
                client.tls_set(ca_certs=cfg.ca_certs, tls_version=ssl.PROTOCOL_TLSv1_2)
            else:
                client.tls_set(tls_version=ssl.PROTOCOL_TLSv1_2)

        client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client = client
        try:
            client.connect_async(cfg.broker, cfg.port, keepalive=60)
            client.loop_start()
            logger.info("MQTT service connecting to %s:%s (tls=%s)", cfg.broker, cfg.port, cfg.tls)
        except Exception as exc:  # pragma: no cover - network error path
            self._last_error = str(exc)
            logger.exception("Failed to start MQTT client: %s", exc)

    def stop(self) -> None:
        client = self._client
        self._client = None
        self._connected = False
        if client is not None:
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:  # pragma: no cover
                pass

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = list(self._sessions.keys())
        return {
            "enabled": self.enabled,
            "configured": self.mqtt_config is not None,
            "connected": self._connected,
            "broker": self.mqtt_config.broker if self.mqtt_config else None,
            "port": self.mqtt_config.port if self.mqtt_config else None,
            "tls": self.mqtt_config.tls if self.mqtt_config else False,
            "active_transfers": active,
            "last_error": self._last_error,
        }

    # ── Paho Callbacks ───────────────────────────────────────────────────────

    def _on_connect(self, client: mqtt_client.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        if getattr(reason_code, "is_failure", False) or (isinstance(reason_code, int) and reason_code != 0):
            self._connected = False
            self._last_error = f"Broker rejected connection: {reason_code}"
            logger.error("MQTT connect failed: %s", reason_code)
            return
        self._connected = True
        self._last_error = None
        client.subscribe([(TOPIC_GET_IMAGE, 1), (TOPIC_ACK, 1), (TOPIC_RESET, 1)])
        logger.info("MQTT connected and subscribed to Eink_frame/+/{get_image,ack,reset}")

    def _on_disconnect(self, client: mqtt_client.Client, userdata: Any, disconnect_flags: Any, reason_code: Any, properties: Any = None) -> None:
        self._connected = False
        if getattr(reason_code, "is_failure", False):
            self._last_error = f"Disconnected: {reason_code}"
            logger.warning("MQTT disconnected unexpectedly: %s", reason_code)

    def _on_message(self, client: mqtt_client.Client, userdata: Any, msg: Any) -> None:
        try:
            payload = msg.payload.decode("utf-8", errors="replace").strip()
            self.handle_message(msg.topic, payload)
        except Exception as exc:
            logger.exception("Error handling MQTT message on %s: %s", getattr(msg, "topic", "?"), exc)

    # ── Protocol State Machine (directly unit-testable) ──────────────────────

    def _publish(self, topic: str, payload_dict: dict[str, Any], qos: int = 1) -> None:
        payload_str = json.dumps(payload_dict, separators=(",", ":"))
        if self._client is not None:
            self._client.publish(topic, payload_str, qos=qos)

    @staticmethod
    def _parse_topic(topic: str) -> tuple[str, str] | None:
        parts = topic.split("/")
        if len(parts) != 3 or parts[0] != "Eink_frame":
            return None
        panel_name, action = parts[1].strip(), parts[2].strip()
        if not panel_name or action not in ("get_image", "ack", "reset"):
            return None
        return panel_name, action

    def handle_message(self, topic: str, payload: str) -> None:
        parsed = self._parse_topic(topic)
        if parsed is None:
            return
        panel_name, action = parsed
        if action == "get_image":
            self._handle_get_image(panel_name)
        elif action == "ack":
            self._handle_ack(panel_name, payload)
        elif action == "reset":
            self._handle_reset(panel_name)

    def _handle_reset(self, panel_name: str) -> None:
        with self._lock:
            stale = self._sessions.pop(panel_name, None)
        if stale is not None:
            self.db.finish_transfer_log(stale.log_id, status="reset", error_message="Reset received from panel")
        panel = self.db.get_panel_by_name(panel_name)
        if panel is not None:
            self.db.update_panel(panel["id"], {"last_seen_at": utc_now_iso()})

    def _handle_get_image(self, panel_name: str) -> None:
        now = self._now_fn()
        now_iso = now.isoformat()
        panel, created = self.db.get_or_create_pending_panel(panel_name)
        if created:
            logger.info("Auto-discovered pending panel '%s' via MQTT", panel_name)

        self.db.update_panel(panel["id"], {"last_seen_at": now_iso})

        # Cancel any stale previous transfer session
        with self._lock:
            stale = self._sessions.pop(panel_name, None)
        if stale is not None:
            self.db.finish_transfer_log(
                stale.log_id,
                status="interrupted",
                error_message="Superseded by new get_image request",
            )

        palette = self.db.get_palette()
        tz_name = self.db.get_timezone()
        schedule = compute_sleep_schedule(
            now_utc=now,
            refresh_minutes=panel["refresh_minutes"],
            quiet_hours_enabled=panel["quiet_hours_enabled"],
            quiet_start=panel["quiet_start"],
            quiet_end=panel["quiet_end"],
            tz_name=tz_name,
        )

        photo_id: str | None = None
        synology_item_id: int | None = None
        image_name: str
        clear_next_override = False
        packed_bytes: bytes

        try:
            if panel["status"] != "active":
                image_name = f"pending:{panel_name}"
                packed_bytes = self.pipeline.render_status_card(
                    title=f"Panel '{panel_name}' Connected",
                    subtitle="Approve this panel in the PhotoFrame Web UI",
                    orientation=panel["orientation"],
                    palette_rgb=palette,
                )
            else:
                selection = self.queue_engine.select_next(panel, self.db)
                if selection is None:
                    msg = (
                        "Synology feed has no synced photos yet"
                        if panel.get("source_type") == "synology_people"
                        else "No photos in queue yet — add photos in Web UI"
                    )
                    image_name = f"empty:{panel_name}"
                    packed_bytes = self.pipeline.render_status_card(
                        title=panel["display_name"],
                        subtitle=msg,
                        orientation=panel["orientation"],
                        palette_rgb=palette,
                    )
                else:
                    photo_id = selection.photo_id
                    synology_item_id = selection.synology_item_id
                    image_name = selection.title
                    clear_next_override = selection.clear_next_override
                    global_adj = self.db.get_image_adjustments()
                    params = RenderParams(
                        orientation=panel["orientation"],
                        fit_mode=selection.fit_mode,
                        letterbox_color=panel["letterbox_color"],
                        rotation_deg=selection.rotation_deg,
                        crop_box=selection.crop_box,
                        palette_rgb=palette,
                        brightness=global_adj["brightness"] * selection.brightness,
                        contrast=global_adj["contrast"] * selection.contrast,
                        saturation=global_adj["saturation"] * selection.saturation,
                        gamma=global_adj["gamma"] * selection.gamma,
                    )
                    _, packed_bytes = self.pipeline.render_for_panel(
                        photo_id=selection.cache_id,
                        original_path=selection.storage_path,
                        params=params,
                    )
            parts = split_hex_parts(packed_bytes)
        except Exception as exc:
            err = f"Image render error: {exc}"
            logger.exception("Failed preparing image for panel '%s': %s", panel_name, exc)
            log_id = self.db.create_transfer_log(
                panel_id=panel["id"],
                photo_id=photo_id,
                synology_item_id=synology_item_id,
                image_name="error",
                status="error",
            )
            self.db.finish_transfer_log(log_id, status="error", error_message=err)
            self.db.update_panel(
                panel["id"],
                {"last_transfer_status": "error", "last_error": err},
            )
            return

        log_id = self.db.create_transfer_log(
            panel_id=panel["id"],
            photo_id=photo_id,
            synology_item_id=synology_item_id,
            image_name=image_name,
            status="in_progress",
        )
        now_mono = time.monotonic()
        session = TransferSession(
            panel_id=panel["id"],
            panel_name=panel_name,
            photo_id=photo_id,
            synology_item_id=synology_item_id,
            image_name=image_name,
            parts=parts,
            part_index=1,
            refresh_minutes=schedule.refresh_minutes,
            next_wake_utc=schedule.next_wake_utc,
            log_id=log_id,
            clear_next_override=clear_next_override,
            started_at=now_mono,
            last_activity_at=now_mono,
        )
        with self._lock:
            self._sessions[panel_name] = session

        self._publish(
            f"Eink_frame/{panel_name}/send_image",
            {"part": 1, "img": parts[0]},
            qos=1,
        )

    def _handle_ack(self, panel_name: str, payload: str) -> None:
        try:
            ack_part = int(payload)
        except ValueError:
            return

        with self._lock:
            session = self._sessions.get(panel_name)
            if session is None or ack_part != session.part_index:
                return
            session.last_activity_at = time.monotonic()

            if 1 <= ack_part < 8:
                next_part = ack_part + 1
                session.part_index = next_part
                chunk = session.parts[next_part - 1]
                send_action = ("chunk", next_part, chunk)
            elif ack_part == 8:
                session.part_index = 9
                send_action = ("config", session.refresh_minutes, session.image_name)
            elif ack_part == 9:
                self._sessions.pop(panel_name, None)
                send_action = ("done", session)
            else:
                return

        topic = f"Eink_frame/{panel_name}/send_image"
        if send_action[0] == "chunk":
            _, part_num, chunk = send_action
            self._publish(topic, {"part": part_num, "img": chunk}, qos=1)
        elif send_action[0] == "config":
            _, refresh_minutes, image_name = send_action
            self._publish(
                topic,
                {"part": 9, "refresh": refresh_minutes, "image_name": image_name},
                qos=1,
            )
        elif send_action[0] == "done":
            done_session: TransferSession = send_action[1]
            now_iso = self._now_fn().isoformat()
            self.db.finish_transfer_log(
                done_session.log_id,
                status="ok",
                refresh_sent_minutes=done_session.refresh_minutes,
            )
            update_fields: dict[str, Any] = {
                "current_image_name": done_session.image_name,
                "last_seen_at": now_iso,
                "last_transfer_at": now_iso,
                "last_transfer_status": "ok",
                "last_error": None,
                "next_expected_wake_at": done_session.next_wake_utc.isoformat(),
            }
            if done_session.photo_id is not None:
                update_fields["current_photo_id"] = done_session.photo_id
                update_fields["current_synology_item_id"] = None
            elif done_session.synology_item_id is not None:
                update_fields["current_photo_id"] = None
                update_fields["current_synology_item_id"] = done_session.synology_item_id
            if done_session.clear_next_override:
                latest_panel = self.db.get_panel(done_session.panel_id)
                if latest_panel and latest_panel.get("next_photo_id") == done_session.photo_id:
                    update_fields["next_photo_id"] = None
            self.db.update_panel(done_session.panel_id, update_fields)
