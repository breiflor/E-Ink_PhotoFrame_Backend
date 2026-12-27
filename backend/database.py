"""SQLite database layer (WAL mode) and repository helpers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from backend.config import DEFAULT_PALETTE_RGB, normalize_palette

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS photos (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'upload',
    external_id TEXT,
    title TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'image/jpeg',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    taken_at TEXT,
    created_at TEXT NOT NULL,
    rotation_deg INTEGER NOT NULL DEFAULT 0,
    crop_landscape_json TEXT,
    crop_portrait_json TEXT,
    brightness REAL NOT NULL DEFAULT 1.0,
    contrast REAL NOT NULL DEFAULT 1.0,
    saturation REAL NOT NULL DEFAULT 1.0,
    gamma REAL NOT NULL DEFAULT 1.0,
    processing_status TEXT NOT NULL DEFAULT 'ready'
);

CREATE TABLE IF NOT EXISTS panels (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    source_type TEXT NOT NULL DEFAULT 'manual',
    source_config_json TEXT NOT NULL DEFAULT '{}',
    playback_mode TEXT NOT NULL DEFAULT 'in_order',
    refresh_minutes INTEGER NOT NULL DEFAULT 60,
    quiet_hours_enabled INTEGER NOT NULL DEFAULT 0,
    quiet_start TEXT NOT NULL DEFAULT '22:00',
    quiet_end TEXT NOT NULL DEFAULT '07:00',
    orientation INTEGER NOT NULL DEFAULT 0,
    fit_mode TEXT NOT NULL DEFAULT 'crop',
    letterbox_color TEXT NOT NULL DEFAULT 'white',
    pinned_photo_id TEXT REFERENCES photos(id) ON DELETE SET NULL,
    next_photo_id TEXT REFERENCES photos(id) ON DELETE SET NULL,
    current_photo_id TEXT REFERENCES photos(id) ON DELETE SET NULL,
    current_synology_item_id INTEGER,
    current_image_name TEXT,
    last_seen_at TEXT,
    last_transfer_at TEXT,
    last_transfer_status TEXT,
    last_error TEXT,
    next_expected_wake_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS panel_queue_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    panel_id TEXT NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    added_at TEXT NOT NULL,
    UNIQUE(panel_id, photo_id)
);

CREATE INDEX IF NOT EXISTS idx_queue_panel_pos
    ON panel_queue_items(panel_id, position, id);

CREATE TABLE IF NOT EXISTS transfer_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    panel_id TEXT NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    photo_id TEXT REFERENCES photos(id) ON DELETE SET NULL,
    synology_item_id INTEGER,
    image_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    error_message TEXT,
    refresh_sent_minutes INTEGER
);

CREATE INDEX IF NOT EXISTS idx_transfer_logs_panel_time
    ON transfer_logs(panel_id, id DESC);

CREATE TABLE IF NOT EXISTS synology_people_cache (
    person_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    cover_unit_id INTEGER NOT NULL DEFAULT 0,
    cover_cache_key TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS synology_feed_items (
    panel_id TEXT NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    taken_at INTEGER NOT NULL DEFAULT 0,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    exif_orientation INTEGER NOT NULL DEFAULT 1,
    thumb_unit_id INTEGER NOT NULL DEFAULT 0,
    thumb_cache_key TEXT NOT NULL DEFAULT '',
    faces_json TEXT NOT NULL DEFAULT '[]',
    cached_path TEXT,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (panel_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_synology_feed_panel_taken
    ON synology_feed_items(panel_id, taken_at DESC, item_id DESC);

CREATE TABLE IF NOT EXISTS synology_exclusions (
    panel_id TEXT NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    excluded_at TEXT NOT NULL,
    PRIMARY KEY (panel_id, item_id)
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_json(raw: str | None, default: Any = None) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _photo_preview_version(
    rotation_deg: int,
    crop_landscape_json: str | None,
    crop_portrait_json: str | None,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
    gamma: float = 1.0,
) -> str:
    raw = (
        f"{rotation_deg}|{crop_landscape_json or ''}|{crop_portrait_json or ''}|"
        f"{brightness:.3f}|{contrast:.3f}|{saturation:.3f}|{gamma:.3f}"
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _row_to_photo(row: sqlite3.Row) -> dict[str, Any]:
    brightness = float(row["brightness"]) if row["brightness"] is not None else 1.0
    contrast = float(row["contrast"]) if row["contrast"] is not None else 1.0
    saturation = float(row["saturation"]) if row["saturation"] is not None else 1.0
    gamma = float(row["gamma"]) if row["gamma"] is not None else 1.0
    return {
        "id": row["id"],
        "source": row["source"],
        "external_id": row["external_id"],
        "title": row["title"],
        "original_filename": row["original_filename"],
        "storage_path": row["storage_path"],
        "mime_type": row["mime_type"],
        "width": row["width"],
        "height": row["height"],
        "taken_at": row["taken_at"],
        "created_at": row["created_at"],
        "rotation_deg": row["rotation_deg"],
        "crop_landscape": _parse_json(row["crop_landscape_json"], None),
        "crop_portrait": _parse_json(row["crop_portrait_json"], None),
        "brightness": brightness,
        "contrast": contrast,
        "saturation": saturation,
        "gamma": gamma,
        "preview_version": _photo_preview_version(
            row["rotation_deg"],
            row["crop_landscape_json"],
            row["crop_portrait_json"],
            brightness,
            contrast,
            saturation,
            gamma,
        ),
        "processing_status": row["processing_status"],
    }


def _row_to_panel(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "display_name": row["display_name"],
        "status": row["status"],
        "source_type": row["source_type"],
        "source_config": _parse_json(row["source_config_json"], {}),
        "playback_mode": row["playback_mode"],
        "refresh_minutes": row["refresh_minutes"],
        "quiet_hours_enabled": bool(row["quiet_hours_enabled"]),
        "quiet_start": row["quiet_start"],
        "quiet_end": row["quiet_end"],
        "orientation": row["orientation"],
        "fit_mode": row["fit_mode"],
        "letterbox_color": row["letterbox_color"],
        "pinned_photo_id": row["pinned_photo_id"],
        "next_photo_id": row["next_photo_id"],
        "current_photo_id": row["current_photo_id"],
        "current_synology_item_id": row["current_synology_item_id"],
        "current_image_name": row["current_image_name"],
        "last_seen_at": row["last_seen_at"],
        "last_transfer_at": row["last_transfer_at"],
        "last_transfer_status": row["last_transfer_status"],
        "last_error": row["last_error"],
        "next_expected_wake_at": row["next_expected_wake_at"],
        "created_at": row["created_at"],
    }


class Database:
    """Thread-safe SQLite repository for panels, photos, queues, logs, and settings."""

    def __init__(self, db_path: Path, default_timezone: str = "UTC") -> None:
        self.db_path = db_path
        self.default_timezone = default_timezone
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._tx() as conn:
            conn.executescript(SCHEMA_SQL)
            # Safe additive migration for existing v1 databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(transfer_logs)").fetchall()}
            if "synology_item_id" not in cols:
                conn.execute("ALTER TABLE transfer_logs ADD COLUMN synology_item_id INTEGER")
            panel_cols = {r["name"] for r in conn.execute("PRAGMA table_info(panels)").fetchall()}
            if "current_synology_item_id" not in panel_cols:
                conn.execute("ALTER TABLE panels ADD COLUMN current_synology_item_id INTEGER")
            photo_cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
            for col in ("brightness", "contrast", "saturation", "gamma"):
                if col not in photo_cols:
                    conn.execute(f"ALTER TABLE photos ADD COLUMN {col} REAL NOT NULL DEFAULT 1.0")
            # Seed default settings if absent
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                ("palette_rgb", json.dumps(DEFAULT_PALETTE_RGB)),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                ("timezone", json.dumps(self.default_timezone)),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                ("synology_sync_time", json.dumps("03:00")),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                (
                    "image_adjustments",
                    json.dumps({"brightness": 1.0, "contrast": 1.0, "saturation": 1.0, "gamma": 1.0}),
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                (
                    "share_target",
                    json.dumps({"mode": "all_manual", "panel_ids": []}),
                ),
            )

    # ── Settings ─────────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._tx() as conn:
            row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
            if row is None:
                return default
            return _parse_json(row["value_json"], default)

    def set_setting(self, key: str, value: Any) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value_json) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (key, json.dumps(value)),
            )

    def get_palette(self) -> dict[str, list[int]]:
        return normalize_palette(self.get_setting("palette_rgb", DEFAULT_PALETTE_RGB))

    def set_palette(self, palette: dict[str, Any]) -> dict[str, list[int]]:
        normalized = normalize_palette(palette)
        self.set_setting("palette_rgb", normalized)
        return normalized

    def get_timezone(self) -> str:
        tz = self.get_setting("timezone", self.default_timezone)
        return str(tz or "UTC")

    def set_timezone(self, tz_name: str) -> str:
        self.set_setting("timezone", tz_name)
        return tz_name

    def get_image_adjustments(self) -> dict[str, float]:
        raw = self.get_setting("image_adjustments", {})
        if not isinstance(raw, dict):
            raw = {}
        return {
            "brightness": max(0.4, min(2.2, float(raw.get("brightness", 1.0)))),
            "contrast": max(0.4, min(2.2, float(raw.get("contrast", 1.0)))),
            "saturation": max(0.0, min(2.5, float(raw.get("saturation", 1.0)))),
            "gamma": max(0.4, min(2.5, float(raw.get("gamma", 1.0)))),
        }

    def set_image_adjustments(self, adj: dict[str, Any]) -> dict[str, float]:
        cur = self.get_image_adjustments()
        merged = {
            "brightness": round(max(0.4, min(2.2, float(adj.get("brightness", cur["brightness"])))), 2),
            "contrast": round(max(0.4, min(2.2, float(adj.get("contrast", cur["contrast"])))), 2),
            "saturation": round(max(0.0, min(2.5, float(adj.get("saturation", cur["saturation"])))), 2),
            "gamma": round(max(0.4, min(2.5, float(adj.get("gamma", cur["gamma"])))), 2),
        }
        self.set_setting("image_adjustments", merged)
        return merged

    def get_share_target_config(self) -> dict[str, Any]:
        raw = self.get_setting("share_target", {})
        if not isinstance(raw, dict):
            raw = {}
        mode = str(raw.get("mode") or "all_manual")
        if mode not in ("all_manual", "selected", "library_only"):
            mode = "all_manual"
        raw_ids = raw.get("panel_ids") or []
        panel_ids: list[str] = []
        if isinstance(raw_ids, list):
            seen: set[str] = set()
            for pid in raw_ids:
                s = str(pid).strip()
                if s and s not in seen:
                    seen.add(s)
                    panel_ids.append(s)
        return {"mode": mode, "panel_ids": panel_ids}

    def set_share_target_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        mode = str(cfg.get("mode") or "all_manual")
        if mode not in ("all_manual", "selected", "library_only"):
            mode = "all_manual"
        raw_ids = cfg.get("panel_ids") or []
        panel_ids: list[str] = []
        if isinstance(raw_ids, list):
            seen: set[str] = set()
            for pid in raw_ids:
                s = str(pid).strip()
                if s and s not in seen:
                    seen.add(s)
                    panel_ids.append(s)
        normalized = {"mode": mode, "panel_ids": panel_ids if mode == "selected" else []}
        self.set_setting("share_target", normalized)
        return normalized

    # ── Photos ───────────────────────────────────────────────────────────────

    def create_photo(
        self,
        *,
        photo_id: str | None = None,
        title: str,
        original_filename: str,
        storage_path: str,
        mime_type: str,
        width: int,
        height: int,
        taken_at: str | None = None,
        source: str = "upload",
        external_id: str | None = None,
        rotation_deg: int = 0,
        crop_landscape: dict[str, float] | None = None,
        crop_portrait: dict[str, float] | None = None,
        processing_status: str = "ready",
    ) -> dict[str, Any]:
        pid = photo_id or uuid.uuid4().hex
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO photos (
                    id, source, external_id, title, original_filename, storage_path,
                    mime_type, width, height, taken_at, created_at, rotation_deg,
                    crop_landscape_json, crop_portrait_json, processing_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    source,
                    external_id,
                    title,
                    original_filename,
                    storage_path,
                    mime_type,
                    width,
                    height,
                    taken_at,
                    now,
                    rotation_deg % 360,
                    json.dumps(crop_landscape) if crop_landscape is not None else None,
                    json.dumps(crop_portrait) if crop_portrait is not None else None,
                    processing_status,
                ),
            )
            row = conn.execute("SELECT * FROM photos WHERE id = ?", (pid,)).fetchone()
            return _row_to_photo(row)

    def list_photos(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM photos ORDER BY created_at DESC, rowid DESC").fetchall()
            photos = [_row_to_photo(r) for r in rows]
            memberships = conn.execute(
                "SELECT photo_id, panel_id FROM panel_queue_items"
            ).fetchall()
            by_photo: dict[str, list[str]] = {}
            for m in memberships:
                by_photo.setdefault(m["photo_id"], []).append(m["panel_id"])
            for p in photos:
                p["panel_ids"] = by_photo.get(p["id"], [])
            return photos

    def get_photo(self, photo_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
            if row is None:
                return None
            photo = _row_to_photo(row)
            memberships = conn.execute(
                "SELECT panel_id FROM panel_queue_items WHERE photo_id = ?",
                (photo_id,),
            ).fetchall()
            photo["panel_ids"] = [m["panel_id"] for m in memberships]
            return photo

    def find_photo_by_external_id(self, source: str, external_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM photos WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            if row is None:
                return None
            photo = _row_to_photo(row)
            memberships = conn.execute(
                "SELECT panel_id FROM panel_queue_items WHERE photo_id = ?",
                (photo["id"],),
            ).fetchall()
            photo["panel_ids"] = [m["panel_id"] for m in memberships]
            return photo

    def update_photo(
        self,
        photo_id: str,
        *,
        title: str | None = None,
        rotation_deg: int | None = None,
        crop_landscape: Any = ...,
        crop_portrait: Any = ...,
        brightness: float | None = None,
        contrast: float | None = None,
        saturation: float | None = None,
        gamma: float | None = None,
    ) -> dict[str, Any] | None:
        updates: list[str] = []
        params: list[Any] = []
        if title is not None:
            updates.append("title = ?")
            params.append(title)
        if rotation_deg is not None:
            updates.append("rotation_deg = ?")
            params.append(rotation_deg % 360)
        if crop_landscape is not ...:
            updates.append("crop_landscape_json = ?")
            params.append(json.dumps(crop_landscape) if crop_landscape is not None else None)
        if crop_portrait is not ...:
            updates.append("crop_portrait_json = ?")
            params.append(json.dumps(crop_portrait) if crop_portrait is not None else None)
        if brightness is not None:
            updates.append("brightness = ?")
            params.append(round(max(0.4, min(2.2, float(brightness))), 2))
        if contrast is not None:
            updates.append("contrast = ?")
            params.append(round(max(0.4, min(2.2, float(contrast))), 2))
        if saturation is not None:
            updates.append("saturation = ?")
            params.append(round(max(0.0, min(2.5, float(saturation))), 2))
        if gamma is not None:
            updates.append("gamma = ?")
            params.append(round(max(0.4, min(2.5, float(gamma))), 2))
        if not updates:
            return self.get_photo(photo_id)
        params.append(photo_id)
        with self._tx() as conn:
            conn.execute(f"UPDATE photos SET {', '.join(updates)} WHERE id = ?", params)
        return self.get_photo(photo_id)

    def delete_photo(self, photo_id: str) -> dict[str, Any] | None:
        photo = self.get_photo(photo_id)
        if photo is None:
            return None
        with self._tx() as conn:
            conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))
        return photo

    # ── Panels ───────────────────────────────────────────────────────────────

    def create_panel(
        self,
        *,
        name: str,
        display_name: str | None = None,
        status: str = "active",
        refresh_minutes: int = 60,
        orientation: int = 0,
        fit_mode: str = "crop",
        letterbox_color: str = "white",
        playback_mode: str = "in_order",
        source_type: str = "manual",
        source_config: dict[str, Any] | None = None,
        quiet_hours_enabled: bool = False,
        quiet_start: str = "22:00",
        quiet_end: str = "07:00",
    ) -> dict[str, Any]:
        pid = uuid.uuid4().hex
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO panels (
                    id, name, display_name, status, source_type, source_config_json,
                    playback_mode, refresh_minutes, quiet_hours_enabled, quiet_start,
                    quiet_end, orientation, fit_mode, letterbox_color, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    name.strip(),
                    (display_name or name).strip(),
                    status,
                    source_type,
                    json.dumps(source_config or {}),
                    playback_mode,
                    max(1, int(refresh_minutes)),
                    1 if quiet_hours_enabled else 0,
                    quiet_start,
                    quiet_end,
                    orientation if orientation in (0, 90, 180, 270) else 0,
                    fit_mode if fit_mode in ("crop", "letterbox") else "crop",
                    letterbox_color if letterbox_color in ("black", "white") else "white",
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM panels WHERE id = ?", (pid,)).fetchone()
            return self._enrich_panel(conn, row)

    def _enrich_panel(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        panel = _row_to_panel(row)
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM panel_queue_items WHERE panel_id = ?",
            (panel["id"],),
        ).fetchone()
        panel["queue_count"] = int(cnt["c"]) if cnt else 0
        syno_cnt = conn.execute(
            """
            SELECT COUNT(*) AS c FROM synology_feed_items f
            WHERE f.panel_id = ?
              AND NOT EXISTS (
                SELECT 1 FROM synology_exclusions e
                WHERE e.panel_id = f.panel_id AND e.item_id = f.item_id
              )
            """,
            (panel["id"],),
        ).fetchone()
        panel["synology_feed_count"] = int(syno_cnt["c"]) if syno_cnt else 0
        panel["current_photo_version"] = None
        if panel["current_photo_id"]:
            prow = conn.execute(
                "SELECT rotation_deg, crop_landscape_json, crop_portrait_json, brightness, contrast, saturation, gamma FROM photos WHERE id = ?",
                (panel["current_photo_id"],),
            ).fetchone()
            if prow is not None:
                panel["current_photo_version"] = _photo_preview_version(
                    prow["rotation_deg"],
                    prow["crop_landscape_json"],
                    prow["crop_portrait_json"],
                    float(prow["brightness"] if prow["brightness"] is not None else 1.0),
                    float(prow["contrast"] if prow["contrast"] is not None else 1.0),
                    float(prow["saturation"] if prow["saturation"] is not None else 1.0),
                    float(prow["gamma"] if prow["gamma"] is not None else 1.0),
                )
        return panel

    def list_panels(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM panels ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at ASC"
            ).fetchall()
            return [self._enrich_panel(conn, r) for r in rows]

    def get_panel(self, panel_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM panels WHERE id = ?", (panel_id,)).fetchone()
            return self._enrich_panel(conn, row) if row else None

    def get_panel_by_name(self, name: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM panels WHERE name = ?", (name,)).fetchone()
            return self._enrich_panel(conn, row) if row else None

    def get_or_create_pending_panel(self, name: str) -> tuple[dict[str, Any], bool]:
        """Return existing panel by MQTT name, or register a new 'pending' panel."""
        existing = self.get_panel_by_name(name)
        if existing is not None:
            return existing, False
        panel = self.create_panel(name=name, display_name=name, status="pending")
        return panel, True

    def update_panel(self, panel_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "display_name",
            "status",
            "source_type",
            "source_config_json",
            "playback_mode",
            "refresh_minutes",
            "quiet_hours_enabled",
            "quiet_start",
            "quiet_end",
            "orientation",
            "fit_mode",
            "letterbox_color",
            "pinned_photo_id",
            "next_photo_id",
            "current_photo_id",
            "current_synology_item_id",
            "current_image_name",
            "last_seen_at",
            "last_transfer_at",
            "last_transfer_status",
            "last_error",
            "next_expected_wake_at",
        }
        payload = dict(fields)
        if "source_config" in payload:
            payload["source_config_json"] = json.dumps(payload.pop("source_config") or {})
        if "quiet_hours_enabled" in payload:
            payload["quiet_hours_enabled"] = 1 if payload["quiet_hours_enabled"] else 0

        updates: list[str] = []
        params: list[Any] = []
        for k, v in payload.items():
            if k in allowed:
                updates.append(f"{k} = ?")
                params.append(v)
        if not updates:
            return self.get_panel(panel_id)
        params.append(panel_id)
        with self._tx() as conn:
            conn.execute(f"UPDATE panels SET {', '.join(updates)} WHERE id = ?", params)
        return self.get_panel(panel_id)

    def delete_panel(self, panel_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM panels WHERE id = ?", (panel_id,))
            return cur.rowcount > 0

    # ── Queue Management ─────────────────────────────────────────────────────

    def get_panel_queue(self, panel_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT q.position, q.added_at, p.*
                FROM panel_queue_items q
                JOIN photos p ON p.id = q.photo_id
                WHERE q.panel_id = ?
                ORDER BY q.position ASC, q.id ASC
                """,
                (panel_id,),
            ).fetchall()
            items = []
            for r in rows:
                photo = _row_to_photo(r)
                photo["position"] = r["position"]
                photo["added_at"] = r["added_at"]
                items.append(photo)
            return items

    def add_photos_to_panel(self, panel_id: str, photo_ids: list[str]) -> list[dict[str, Any]]:
        if not photo_ids:
            return self.get_panel_queue(panel_id)
        now = utc_now_iso()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS max_pos FROM panel_queue_items WHERE panel_id = ?",
                (panel_id,),
            ).fetchone()
            next_pos = int(row["max_pos"]) + 1 if row else 0
            for pid in photo_ids:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO panel_queue_items (panel_id, photo_id, position, added_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (panel_id, pid, next_pos, now),
                )
                if cur.rowcount > 0:
                    next_pos += 1
        return self.get_panel_queue(panel_id)

    def add_photos_to_all_active_panels(self, photo_ids: list[str]) -> None:
        if not photo_ids:
            return
        panels = [p for p in self.list_panels() if p["status"] == "active"]
        for panel in panels:
            self.add_photos_to_panel(panel["id"], photo_ids)

    def remove_photo_from_panel(self, panel_id: str, photo_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM panel_queue_items WHERE panel_id = ? AND photo_id = ?",
                (panel_id, photo_id),
            )
            conn.execute(
                "UPDATE panels SET pinned_photo_id = NULL WHERE id = ? AND pinned_photo_id = ?",
                (panel_id, photo_id),
            )
            conn.execute(
                "UPDATE panels SET next_photo_id = NULL WHERE id = ? AND next_photo_id = ?",
                (panel_id, photo_id),
            )
            self._reindex_queue(conn, panel_id)
        return self.get_panel_queue(panel_id)

    def reorder_panel_queue(self, panel_id: str, ordered_photo_ids: list[str]) -> list[dict[str, Any]]:
        with self._tx() as conn:
            existing_rows = conn.execute(
                "SELECT photo_id FROM panel_queue_items WHERE panel_id = ? ORDER BY position ASC, id ASC",
                (panel_id,),
            ).fetchall()
            existing = [r["photo_id"] for r in existing_rows]
            existing_set = set(existing)
            # Keep only valid IDs in requested order, then append any omitted existing items
            seen: set[str] = set()
            final_order: list[str] = []
            for pid in ordered_photo_ids:
                if pid in existing_set and pid not in seen:
                    final_order.append(pid)
                    seen.add(pid)
            for pid in existing:
                if pid not in seen:
                    final_order.append(pid)
                    seen.add(pid)
            for pos, pid in enumerate(final_order):
                conn.execute(
                    "UPDATE panel_queue_items SET position = ? WHERE panel_id = ? AND photo_id = ?",
                    (pos, panel_id, pid),
                )
        return self.get_panel_queue(panel_id)

    def _reindex_queue(self, conn: sqlite3.Connection, panel_id: str) -> None:
        rows = conn.execute(
            "SELECT id FROM panel_queue_items WHERE panel_id = ? ORDER BY position ASC, id ASC",
            (panel_id,),
        ).fetchall()
        for pos, r in enumerate(rows):
            conn.execute("UPDATE panel_queue_items SET position = ? WHERE id = ?", (pos, r["id"]))

    # ── Transfer Logs ────────────────────────────────────────────────────────

    def create_transfer_log(
        self,
        *,
        panel_id: str,
        photo_id: str | None,
        image_name: str,
        status: str = "in_progress",
        synology_item_id: int | None = None,
    ) -> int:
        now = utc_now_iso()
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO transfer_logs (panel_id, photo_id, synology_item_id, image_name, started_at, status)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (panel_id, photo_id, synology_item_id, image_name, now, status),
            )
            return int(cur.lastrowid)

    def finish_transfer_log(
        self,
        log_id: int,
        *,
        status: str,
        error_message: str | None = None,
        refresh_sent_minutes: int | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE transfer_logs
                SET completed_at = ?, status = ?, error_message = ?, refresh_sent_minutes = ?
                WHERE id = ?
                """,
                (now, status, error_message, refresh_sent_minutes, log_id),
            )

    def get_panel_transfer_logs(self, panel_id: str, limit: int = 30) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM transfer_logs
                WHERE panel_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (panel_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_delivered_photo_ids(self, panel_id: str, limit: int = 100) -> list[str]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT photo_id FROM transfer_logs
                WHERE panel_id = ? AND status = 'ok' AND photo_id IS NOT NULL
                ORDER BY id DESC
                LIMIT ?
                """,
                (panel_id, limit),
            ).fetchall()
            return [r["photo_id"] for r in rows]

    def get_recent_delivered_synology_item_ids(self, panel_id: str, limit: int = 100) -> list[int]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT synology_item_id FROM transfer_logs
                WHERE panel_id = ? AND status = 'ok' AND synology_item_id IS NOT NULL
                ORDER BY id DESC
                LIMIT ?
                """,
                (panel_id, limit),
            ).fetchall()
            return [int(r["synology_item_id"]) for r in rows]

    # ── Synology People, Feeds & Exclusions ──────────────────────────────────

    def replace_synology_people(self, people: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute("DELETE FROM synology_people_cache")
            for p in people:
                conn.execute(
                    """
                    INSERT INTO synology_people_cache (
                        person_id, name, item_count, cover_unit_id, cover_cache_key, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(p["person_id"]),
                        str(p["name"]),
                        int(p.get("item_count") or 0),
                        int(p.get("cover_unit_id") or p["person_id"]),
                        str(p.get("cover_cache_key") or ""),
                        now,
                    ),
                )
        return self.list_synology_people()

    def list_synology_people(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM synology_people_cache ORDER BY item_count DESC, name ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_synology_person(self, person_id: int) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM synology_people_cache WHERE person_id = ?",
                (int(person_id),),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def _row_to_synology_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "panel_id": row["panel_id"],
            "item_id": int(row["item_id"]),
            "filename": row["filename"],
            "taken_at": int(row["taken_at"]),
            "width": int(row["width"]),
            "height": int(row["height"]),
            "exif_orientation": int(row["exif_orientation"]),
            "thumb_unit_id": int(row["thumb_unit_id"]),
            "thumb_cache_key": row["thumb_cache_key"],
            "faces": _parse_json(row["faces_json"], []),
            "cached_path": row["cached_path"],
            "synced_at": row["synced_at"],
        }

    def replace_panel_synology_items(self, panel_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute("DELETE FROM synology_feed_items WHERE panel_id = ?", (panel_id,))
            for it in items:
                conn.execute(
                    """
                    INSERT INTO synology_feed_items (
                        panel_id, item_id, filename, taken_at, width, height,
                        exif_orientation, thumb_unit_id, thumb_cache_key,
                        faces_json, cached_path, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        panel_id,
                        int(it["item_id"]),
                        str(it["filename"]),
                        int(it.get("taken_at") or 0),
                        int(it.get("width") or 0),
                        int(it.get("height") or 0),
                        int(it.get("exif_orientation") or 1),
                        int(it.get("thumb_unit_id") or it["item_id"]),
                        str(it.get("thumb_cache_key") or ""),
                        json.dumps(it.get("faces") or []),
                        it.get("cached_path"),
                        it.get("synced_at") or now,
                    ),
                )
        return self.get_panel_synology_items(panel_id)

    def get_panel_synology_items(self, panel_id: str, include_excluded: bool = False) -> list[dict[str, Any]]:
        with self._tx() as conn:
            if include_excluded:
                rows = conn.execute(
                    """
                    SELECT * FROM synology_feed_items
                    WHERE panel_id = ?
                    ORDER BY taken_at DESC, item_id DESC
                    """,
                    (panel_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT f.* FROM synology_feed_items f
                    WHERE f.panel_id = ?
                      AND NOT EXISTS (
                        SELECT 1 FROM synology_exclusions e
                        WHERE e.panel_id = f.panel_id AND e.item_id = f.item_id
                      )
                    ORDER BY f.taken_at DESC, f.item_id DESC
                    """,
                    (panel_id,),
                ).fetchall()
            return [self._row_to_synology_item(r) for r in rows]

    def get_panel_synology_item(self, panel_id: str, item_id: int) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM synology_feed_items WHERE panel_id = ? AND item_id = ?",
                (panel_id, int(item_id)),
            ).fetchone()
            return self._row_to_synology_item(row) if row else None

    def find_synology_item_any_panel(self, item_id: int) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM synology_feed_items WHERE item_id = ? LIMIT 1",
                (int(item_id),),
            ).fetchone()
            return self._row_to_synology_item(row) if row else None

    def get_all_referenced_synology_cache_paths(self) -> set[str]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT DISTINCT cached_path FROM synology_feed_items WHERE cached_path IS NOT NULL"
            ).fetchall()
            return {str(r["cached_path"]) for r in rows}

    def exclude_synology_item(self, panel_id: str, item_id: int, filename: str = "") -> None:
        now = utc_now_iso()
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO synology_exclusions (panel_id, item_id, filename, excluded_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(panel_id, item_id) DO UPDATE SET filename = excluded.filename
                """,
                (panel_id, int(item_id), filename, now),
            )

    def unexclude_synology_item(self, panel_id: str, item_id: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM synology_exclusions WHERE panel_id = ? AND item_id = ?",
                (panel_id, int(item_id)),
            )

    def list_synology_exclusions(self, panel_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM synology_exclusions
                WHERE panel_id = ?
                ORDER BY excluded_at DESC
                """,
                (panel_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Legacy Import ────────────────────────────────────────────────────────

    def import_legacy_panels(self, legacy_dir: Path) -> list[str]:
        """One-time safe import of legacy eink_panel_storage/*.json panel definitions."""
        if not legacy_dir.is_dir():
            return []
        imported: list[str] = []
        for path in sorted(legacy_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            name = str(data.get("name") or path.stem).strip()
            if not name or self.get_panel_by_name(name) is not None:
                continue
            refresh = int(data.get("refresh", 60) or 60)
            self.create_panel(name=name, display_name=name, refresh_minutes=max(1, refresh))
            imported.append(name)
        return imported
