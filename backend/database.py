"""SQLite database layer (WAL mode) and repository helpers."""

from __future__ import annotations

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
    image_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    error_message TEXT,
    refresh_sent_minutes INTEGER
);

CREATE INDEX IF NOT EXISTS idx_transfer_logs_panel_time
    ON transfer_logs(panel_id, id DESC);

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


def _row_to_photo(row: sqlite3.Row) -> dict[str, Any]:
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
            # Seed default settings if absent
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                ("palette_rgb", json.dumps(DEFAULT_PALETTE_RGB)),
            )
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value_json) VALUES (?, ?)",
                ("timezone", json.dumps(self.default_timezone)),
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

    def update_photo(
        self,
        photo_id: str,
        *,
        title: str | None = None,
        rotation_deg: int | None = None,
        crop_landscape: Any = ...,
        crop_portrait: Any = ...,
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
    ) -> int:
        now = utc_now_iso()
        with self._tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO transfer_logs (panel_id, photo_id, image_name, started_at, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                (panel_id, photo_id, image_name, now, status),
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
