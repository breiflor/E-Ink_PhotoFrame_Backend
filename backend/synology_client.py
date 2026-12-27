"""Synology Photos (Shared Space / SYNO.FotoTeam) async DSM API client and 0600 session store."""

from __future__ import annotations

import io
import json
import os
import secrets
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.database import utc_now_iso

SHARED_API_PREFIX = "SYNO.FotoTeam"
SESSION_APP_NAME = "EinkPhotoFrame"

# DSM error codes indicating an invalid or expired API session
SESSION_EXPIRED_CODES = {106, 107, 119}

RAW_EXTENSIONS = {
    "raw", "raf", "nef", "nrw", "cr2", "cr3", "crw", "arw", "sr2", "srf",
    "dng", "rw2", "rwl", "orf", "ori", "pef", "ptx", "srw", "x3f", "3fr",
    "fff", "iiq", "mos", "mrw", "erf", "mef", "kdc", "dcr", "k25", "r3d", "rwz",
}


class SynologyError(Exception):
    """Base error for Synology DSM API failures."""


class SynologySessionExpiredError(SynologyError):
    """Raised when DSM reports that the saved session token has expired."""


def validate_nas_url(raw: str) -> str:
    """Validate and normalize a direct local/DSM URL (http:// or https://, no path/credentials)."""
    text = (raw or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Enter a complete NAS address starting with http:// or https:// (e.g. http://192.168.1.10:5000).")
    if parsed.username or parsed.password:
        raise ValueError("Do not embed credentials in the NAS URL.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Use only the NAS scheme, host, and port without a URL path or query.")
    port_part = f":{parsed.port}" if parsed.port else ""
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return f"{parsed.scheme}://{host}{port_part}"


def is_raw_filename(filename: str | None) -> bool:
    if not filename:
        return False
    ext = Path(filename).suffix.lower().lstrip(".")
    return ext in RAW_EXTENSIONS


def _looks_like_image(data: bytes, content_type: str) -> bool:
    if content_type.lower().startswith("image/"):
        return True
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"GIF8")
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        or data.startswith(b"BM")
        or data[4:8] == b"ftyp"
    )


def _unpack_single_zip(data: bytes) -> tuple[bytes, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            if not info.is_dir():
                return zf.read(info), Path(info.filename).name
    raise SynologyError("Synology download archive did not contain an image file.")


def parse_synology_faces(raw_faces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize faces from SYNO.FotoTeam.Browse.Item.list_face (v7)."""
    out: list[dict[str, Any]] = []
    for face in raw_faces or []:
        box = face.get("face_bounding_box")
        if not isinstance(box, dict):
            continue
        tl = box.get("top_left")
        br = box.get("bottom_right")
        if not isinstance(tl, dict) or not isinstance(br, dict):
            continue
        try:
            x0, y0 = float(tl["x"]), float(tl["y"])
            x1, y1 = float(br["x"]), float(br["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (0.0 <= x0 < x1 <= 1.001 and 0.0 <= y0 < y1 <= 1.001):
            continue
        raw_pid = face.get("person_id")
        pid: int | None = None
        if raw_pid is not None:
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                pid = None
        out.append(
            {
                "person_id": pid,
                "x": round(max(0.0, x0), 5),
                "y": round(max(0.0, y0), 5),
                "w": round(min(1.0, x1) - max(0.0, x0), 5),
                "h": round(min(1.0, y1) - max(0.0, y0), 5),
            }
        )
    return out


def parse_additional_person_faces(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Fallback face parser from item.additional.person when list_face returns nothing."""
    extra = item.get("additional") or {}
    people = extra.get("person")
    if not isinstance(people, list):
        return []
    res = extra.get("resolution") or {}
    img_w = res.get("width")
    img_h = res.get("height")
    orientation = extra.get("orientation")
    out: list[dict[str, Any]] = []
    for p in people:
        if not isinstance(p, dict):
            continue
        box = p.get("position") or p.get("region") or p.get("box")
        if not isinstance(box, dict):
            continue
        try:
            x = float(box.get("x", box.get("left")))
            y = float(box.get("y", box.get("top")))
            w = float(box.get("width", float(box.get("right", 0)) - x))
            h = float(box.get("height", float(box.get("bottom", 0)) - y))
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        if max(x + w, y + h) > 1.001:
            if not img_w or not img_h or (orientation and orientation != 1):
                continue
            x /= float(img_w)
            w /= float(img_w)
            y /= float(img_h)
            h /= float(img_h)
        if 0.0 <= x and 0.0 <= y and x + w <= 1.001 and y + h <= 1.001:
            raw_pid = p.get("person_id", p.get("id"))
            try:
                pid = int(raw_pid) if raw_pid is not None else None
            except (TypeError, ValueError):
                pid = None
            out.append(
                {
                    "person_id": pid,
                    "x": round(x, 5),
                    "y": round(y, 5),
                    "w": round(min(1.0 - x, w), 5),
                    "h": round(min(1.0 - y, h), 5),
                }
            )
    return out


@dataclass
class SynologyConnection:
    nas_url: str
    verify_tls: bool
    account: str
    sid: str
    status: str = "connected"  # "connected" | "expired"
    last_verified_at: str = ""

    def public_dict(self) -> dict[str, Any]:
        """Safe status payload for browser clients (never includes sid)."""
        return {
            "connected": self.status == "connected" and bool(self.sid),
            "status": self.status,
            "nas_url": self.nas_url,
            "verify_tls": self.verify_tls,
            "account": self.account,
            "space": "shared",
            "last_verified_at": self.last_verified_at or None,
        }


class SynologyConnectionStore:
    """Owner-only (0600) persistence for Synology DSM session tokens (never stores passwords)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> SynologyConnection | None:
        with self._lock:
            if not self.path.is_file():
                return None
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return SynologyConnection(
                    nas_url=str(data["nas_url"]),
                    verify_tls=bool(data.get("verify_tls", True)),
                    account=str(data.get("account", "")),
                    sid=str(data.get("sid", "")),
                    status=str(data.get("status", "connected")),
                    last_verified_at=str(data.get("last_verified_at", "")),
                )
            except (OSError, KeyError, json.JSONDecodeError):
                return None

    def save(self, conn: SynologyConnection) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".synology-conn-{secrets.token_hex(6)}.tmp"
            payload = json.dumps(
                {
                    "nas_url": conn.nas_url,
                    "verify_tls": conn.verify_tls,
                    "account": conn.account,
                    "sid": conn.sid,
                    "status": conn.status,
                    "last_verified_at": conn.last_verified_at,
                }
            ).encode("utf-8")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as fp:
                    fp.write(payload)
                    fp.flush()
                    os.fsync(fp.fileno())
                os.replace(tmp, self.path)
            except Exception:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
                raise

    def mark_expired(self) -> None:
        conn = self.load()
        if conn is None:
            return
        conn.status = "expired"
        conn.sid = ""
        self.save(conn)

    def clear(self) -> None:
        with self._lock:
            self.path.unlink(missing_ok=True)

    def public_status(self) -> dict[str, Any]:
        conn = self.load()
        if conn is None:
            return {
                "connected": False,
                "status": "disconnected",
                "nas_url": "",
                "verify_tls": True,
                "account": "",
                "space": "shared",
                "last_verified_at": None,
            }
        return conn.public_dict()


class SynologyClient:
    """Async client for Synology Photos Shared Space (SYNO.FotoTeam.*)."""

    def __init__(
        self,
        store: SynologyConnectionStore,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.store = store
        self._transport = transport
        self._timeout = timeout_seconds

    def _http_client(self, verify_tls: bool) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "verify": verify_tls,
            "timeout": httpx.Timeout(self._timeout),
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    def _require_connection(self) -> SynologyConnection:
        conn = self.store.load()
        if conn is None or not conn.sid or conn.status != "connected":
            raise SynologySessionExpiredError("Synology Photos is not connected or your session expired. Please sign in again.")
        return conn

    async def login(
        self,
        *,
        nas_url: str,
        account: str,
        password: str,
        otp: str = "",
        verify_tls: bool = True,
    ) -> SynologyConnection:
        clean_url = validate_nas_url(nas_url)
        clean_account = account.strip()
        if not clean_account or not password:
            raise SynologyError("Account and password are required.")

        form: dict[str, str] = {
            "api": "SYNO.API.Auth",
            "method": "login",
            "version": "6",
            "account": clean_account,
            "passwd": password,
            "format": "sid",
            "session": SESSION_APP_NAME,
        }
        if otp.strip():
            form["otp_code"] = otp.strip()

        endpoint = f"{clean_url}/webapi/entry.cgi"
        try:
            async with self._http_client(verify_tls) as client:
                resp = await client.post(endpoint, data=form)
        except httpx.HTTPError as exc:
            raise SynologyError(
                f"Could not reach DSM at {clean_url}. Check address, port, and TLS settings ({exc.__class__.__name__})."
            ) from exc

        if resp.status_code >= 400:
            raise SynologyError(f"DSM login failed with HTTP {resp.status_code}.")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise SynologyError("DSM did not return valid JSON during login.") from exc

        if not payload.get("success"):
            code = (payload.get("error") or {}).get("code")
            if code == 403:
                raise SynologyError("Two-factor authentication code required (DSM error 403).")
            if code == 404:
                raise SynologyError("Invalid two-factor authentication code (DSM error 404).")
            raise SynologyError(f"Synology login rejected (error {code}). Check username, password, OTP, and Photos permissions.")

        sid = str((payload.get("data") or {}).get("sid") or "").strip()
        if not sid:
            raise SynologyError("Synology login succeeded but did not return a session token.")

        conn = SynologyConnection(
            nas_url=clean_url,
            verify_tls=verify_tls,
            account=clean_account,
            sid=sid,
            status="connected",
            last_verified_at=utc_now_iso(),
        )
        self.store.save(conn)
        return conn

    async def logout(self) -> None:
        conn = self.store.load()
        self.store.clear()
        if conn is None or not conn.sid:
            return
        endpoint = f"{conn.nas_url}/webapi/entry.cgi"
        try:
            async with self._http_client(conn.verify_tls) as client:
                await client.post(
                    endpoint,
                    data={
                        "api": "SYNO.API.Auth",
                        "method": "logout",
                        "version": "6",
                        "session": SESSION_APP_NAME,
                        "_sid": conn.sid,
                    },
                    timeout=5.0,
                )
        except Exception:
            pass

    async def _api_post(
        self,
        api_name: str,
        method: str,
        version: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        conn = self._require_connection()
        form = {k: str(v) for k, v in params.items() if v is not None}
        form.update(
            {
                "api": api_name,
                "method": method,
                "version": version,
                "_sid": conn.sid,
            }
        )
        endpoint = f"{conn.nas_url}/webapi/entry.cgi"
        try:
            async with self._http_client(conn.verify_tls) as client:
                resp = await client.post(endpoint, data=form)
        except httpx.HTTPError as exc:
            raise SynologyError(f"DSM could not be reached ({exc.__class__.__name__}).") from exc

        if resp.status_code == 401:
            self.store.mark_expired()
            raise SynologySessionExpiredError("Your Synology session has expired. Please sign in again.")
        if resp.status_code >= 400:
            raise SynologyError(f"{api_name}.{method} returned HTTP {resp.status_code}.")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise SynologyError(f"{api_name}.{method} returned invalid JSON.") from exc

        if not payload.get("success"):
            code = (payload.get("error") or {}).get("code")
            if code in SESSION_EXPIRED_CODES:
                self.store.mark_expired()
                raise SynologySessionExpiredError("Your Synology session has expired. Please sign in again.")
            raise SynologyError(f"{api_name}.{method} failed with DSM error {code}.")

        return payload.get("data") or {}

    async def list_people(self) -> list[dict[str, Any]]:
        """List all recognized people in Synology Photos Shared Space."""
        people: list[dict[str, Any]] = []
        offset = 0
        limit = 100
        while True:
            data = await self._api_post(
                f"{SHARED_API_PREFIX}.Browse.Person",
                "list",
                "1",
                {"offset": offset, "limit": limit},
            )
            batch = data.get("list") or []
            if not isinstance(batch, list):
                break
            for p in batch:
                if not isinstance(p, dict) or p.get("id") is None:
                    continue
                thumb = (p.get("additional") or {}).get("thumbnail") or {}
                people.append(
                    {
                        "person_id": int(p["id"]),
                        "name": str(p.get("name") or f"Unnamed Person {p['id']}"),
                        "item_count": int(p.get("item_count") or 0),
                        "cover_unit_id": int(thumb.get("unit_id") or p["id"]),
                        "cover_cache_key": str(thumb.get("cache_key") or ""),
                    }
                )
            if len(batch) < limit:
                break
            offset += limit
        # Update verification timestamp on successful query
        conn = self.store.load()
        if conn and conn.status == "connected":
            conn.last_verified_at = utc_now_iso()
            self.store.save(conn)
        return people

    async def list_recent_items(
        self,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Fetch newest photos across the entire Shared Space (no person filter)."""
        data = await self._api_post(
            f"{SHARED_API_PREFIX}.Browse.Item",
            "list",
            "1",
            {
                "offset": max(0, int(offset)),
                "limit": max(1, min(100, int(limit))),
                "type": "photo",
                "sort_by": "takentime",
                "sort_direction": "desc",
                "additional": json.dumps(["thumbnail", "person", "resolution", "orientation"]),
            },
        )
        items = data.get("list") or []
        return items if isinstance(items, list) else []

    async def list_filtered_items(
        self,
        *,
        person_ids: list[int],
        match_mode: str = "or",
        offset: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch newest photos from Shared Space filtered by selected people."""
        if not person_ids:
            return []
        policy = "and" if match_mode == "and" else "or"
        data = await self._api_post(
            f"{SHARED_API_PREFIX}.Browse.Item",
            "list_with_filter",
            "2",
            {
                "offset": offset,
                "limit": max(1, min(100, limit)),
                "sort_by": "takentime",
                "sort_direction": "desc",
                "person": json.dumps([int(pid) for pid in person_ids]),
                "person_policy": policy,
                "item_type": "[-1]",
                "additional": json.dumps(["thumbnail", "person", "resolution", "orientation"]),
            },
        )
        items = data.get("list") or []
        return items if isinstance(items, list) else []

    async def list_faces(self, item_id: int) -> list[dict[str, Any]]:
        """Fetch normalized face bounding boxes for a Shared Space photo."""
        try:
            data = await self._api_post(
                f"{SHARED_API_PREFIX}.Browse.Item",
                "list_face",
                "7",
                {"id_item": int(item_id)},
            )
        except SynologySessionExpiredError:
            raise
        except SynologyError:
            return []
        return parse_synology_faces(data.get("list") or [])

    async def download_thumbnail(
        self,
        *,
        unit_id: int,
        cache_key: str = "",
        sizes: tuple[str, ...] = ("xl", "m", "sm"),
        thumb_type: str = "unit",
    ) -> tuple[bytes, str]:
        """Download a JPEG/WebP preview thumbnail from Synology Photos Shared Space."""
        conn = self._require_connection()
        endpoint = f"{conn.nas_url}/webapi/entry.cgi"

        async with self._http_client(conn.verify_tls) as client:
            for size in sizes:
                params = {
                    "api": f"{SHARED_API_PREFIX}.Thumbnail",
                    "method": "get",
                    "version": "1",
                    "id": str(unit_id),
                    "type": thumb_type,
                    "size": size,
                }
                if cache_key:
                    params["cache_key"] = cache_key
                try:
                    resp = await client.get(
                        endpoint,
                        params=params,
                        headers={"cookie": f"id={conn.sid}"},
                    )
                except httpx.HTTPError as exc:
                    raise SynologyError(f"Thumbnail download failed ({exc.__class__.__name__}).") from exc

                if resp.status_code == 401:
                    self.store.mark_expired()
                    raise SynologySessionExpiredError("Your Synology session has expired. Please sign in again.")
                if resp.status_code == 404:
                    continue
                if resp.status_code >= 400:
                    continue
                ct = resp.headers.get("content-type", "")
                if _looks_like_image(resp.content, ct):
                    return resp.content, ct or "image/jpeg"
                # Check if DSM returned a session-expired JSON error body with HTTP 200
                try:
                    err_json = resp.json()
                    if not err_json.get("success") and (err_json.get("error") or {}).get("code") in SESSION_EXPIRED_CODES:
                        self.store.mark_expired()
                        raise SynologySessionExpiredError("Your Synology session has expired. Please sign in again.")
                except ValueError:
                    pass

        raise SynologyError(f"Thumbnail unavailable for item {unit_id}.")

    async def download_original(self, item_id: int) -> tuple[bytes, str]:
        """Download original photo bytes from Synology Photos Shared Space (unpacks ZIP if needed)."""
        conn = self._require_connection()
        endpoint = f"{conn.nas_url}/webapi/entry.cgi"
        params = {
            "api": f"{SHARED_API_PREFIX}.Download",
            "method": "download",
            "version": "1",
            "item_id": f"[{int(item_id)}]",
            "force_download": "true",
        }
        try:
            async with self._http_client(conn.verify_tls) as client:
                resp = await client.get(
                    endpoint,
                    params=params,
                    headers={"cookie": f"id={conn.sid}"},
                )
        except httpx.HTTPError as exc:
            raise SynologyError(f"Original download failed ({exc.__class__.__name__}).") from exc

        if resp.status_code == 401:
            self.store.mark_expired()
            raise SynologySessionExpiredError("Your Synology session has expired. Please sign in again.")
        if resp.status_code >= 400:
            raise SynologyError(f"Original download returned HTTP {resp.status_code}.")

        data = resp.content
        ct = resp.headers.get("content-type", "")
        if data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06"):
            data, inner_name = _unpack_single_zip(data)
            if is_raw_filename(inner_name):
                raise SynologyError("Camera RAW files are not supported.")
            return data, inner_name

        if _looks_like_image(data, ct):
            return data, ""

        try:
            err_json = resp.json()
            code = (err_json.get("error") or {}).get("code")
            if code in SESSION_EXPIRED_CODES:
                self.store.mark_expired()
                raise SynologySessionExpiredError("Your Synology session has expired. Please sign in again.")
            raise SynologyError(f"Synology original download failed (error {code}).")
        except ValueError as exc:
            raise SynologyError("Synology returned unexpected data for original download.") from exc
