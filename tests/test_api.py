"""End-to-end REST API, auth, upload, crop/preview, queue, and legacy migration tests."""

from __future__ import annotations

import io
import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.app import create_app
from backend.config import AppConfig


def _jpeg_bytes(size=(1000, 600), color=(40, 120, 210)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_client(tmp_path: Path, admin_password: str = "") -> TestClient:
    cfg = AppConfig(
        data_dir=tmp_path / "data",
        config_dir=tmp_path / "config",
        legacy_panel_dir=tmp_path / "legacy_panels",
        admin_password=admin_password,
        mqtt_enabled=False,
    )
    app = create_app(cfg)
    return TestClient(app)


def test_full_photo_panel_queue_workflow(tmp_path: Path) -> None:
    # Seed a legacy panel JSON to verify automatic one-time import
    legacy_dir = tmp_path / "legacy_panels"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "eink1.json").write_text(json.dumps({"name": "eink1", "refresh": 45}), encoding="utf-8")

    with _make_client(tmp_path) as client:
        # Health & SPA index
        assert client.get("/api/health").status_code == 200
        assert "E-Ink PhotoFrame Studio" in client.get("/").text

        # Legacy panel was imported
        panels = client.get("/api/panels").json()
        assert len(panels) == 1
        assert panels[0]["name"] == "eink1"
        assert panels[0]["refresh_minutes"] == 45
        panel1_id = panels[0]["id"]

        # Create a second portrait panel
        res = client.post(
            "/api/panels",
            json={
                "name": "hallway",
                "display_name": "Hallway Frame",
                "refresh_minutes": 120,
                "orientation": 90,
                "quiet_hours_enabled": True,
                "quiet_start": "22:30",
                "quiet_end": "06:30",
            },
        )
        assert res.status_code == 201
        panel2_id = res.json()["id"]

        # Duplicate name rejected
        dup = client.post("/api/panels", json={"name": "hallway"})
        assert dup.status_code == 409

        # Bulk upload 2 photos with add_to_all=true
        upload_res = client.post(
            "/api/photos/upload",
            data={"add_to_all": "true"},
            files=[
                ("files", ("beach.jpg", _jpeg_bytes((1200, 800), (250, 200, 40)), "image/jpeg")),
                ("files", ("forest.jpg", _jpeg_bytes((800, 1200), (30, 200, 50)), "image/jpeg")),
            ],
        )
        assert upload_res.status_code == 200
        uploaded = upload_res.json()["uploaded"]
        assert len(uploaded) == 2
        p1_id, p2_id = uploaded[0]["id"], uploaded[1]["id"]
        assert set(uploaded[0]["panel_ids"]) == {panel1_id, panel2_id}

        # Both panels have both photos in queue
        q1 = client.get(f"/api/panels/{panel1_id}/queue").json()
        assert [p["id"] for p in q1] == [p1_id, p2_id]

        # Reorder queue
        reordered = client.put(
            f"/api/panels/{panel1_id}/queue/order",
            json={"photo_ids": [p2_id, p1_id]},
        ).json()
        assert [p["id"] for p in reordered] == [p2_id, p1_id]

        # Update crop & rotation on photo 1 and fetch live & cached E-Ink previews
        old_ver = uploaded[0]["preview_version"]
        patch_res = client.patch(
            f"/api/photos/{p1_id}",
            json={
                "title": "Summer Beach",
                "rotation_deg": 90,
                "crop_landscape": {"x": 0.1, "y": 0.1, "w": 0.7, "h": 0.7},
                "crop_portrait": {"x": 0.2, "y": 0.0, "w": 0.6, "h": 1.0},
            },
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["title"] == "Summer Beach"
        assert patch_res.json()["preview_version"] != old_ver

        prev_land = client.get(f"/api/photos/{p1_id}/preview?orientation=0")
        assert prev_land.status_code == 200
        assert prev_land.headers["content-type"] == "image/png"
        assert prev_land.headers.get("cache-control") == "no-store"
        with Image.open(io.BytesIO(prev_land.content)) as img:
            assert img.size == (800, 480)

        prev_port = client.get(f"/api/photos/{p1_id}/preview?orientation=90")
        assert prev_port.status_code == 200
        with Image.open(io.BytesIO(prev_port.content)) as img:
            assert img.size == (480, 800)

        # Live editor preview override
        crop_qs = json.dumps({"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5})
        live_prev = client.get(
            f"/api/photos/{p1_id}/preview",
            params={"orientation": 0, "rotation_deg": 180, "crop": crop_qs},
        )
        assert live_prev.status_code == 200

        # Pin / Show Next / Settings update
        upd_panel = client.patch(
            f"/api/panels/{panel1_id}",
            json={"pinned_photo_id": p1_id, "playback_mode": "shuffle"},
        )
        assert upd_panel.status_code == 200
        assert upd_panel.json()["pinned_photo_id"] == p1_id

        # Remove from queue also clears pin
        q_after = client.delete(f"/api/panels/{panel1_id}/queue/{p1_id}").json()
        assert [p["id"] for p in q_after] == [p2_id]
        assert client.get(f"/api/panels/{panel1_id}").json()["pinned_photo_id"] is None

        # Delete photo removes original file
        del_res = client.delete(f"/api/photos/{p2_id}")
        assert del_res.status_code == 200
        assert len(client.get("/api/photos").json()) == 1

        # Update timezone, global image adjustments, & palette settings
        s_res = client.patch(
            "/api/settings",
            json={
                "timezone": "Europe/Berlin",
                "image_adjustments": {"gamma": 1.25, "brightness": 1.1, "contrast": 1.05, "saturation": 1.2},
            },
        )
        assert s_res.status_code == 200
        assert s_res.json()["timezone"] == "Europe/Berlin"
        assert s_res.json()["image_adjustments"]["gamma"] == 1.25

        # Reset global image adjustments & update Android Share Target setting
        s_reset = client.patch(
            "/api/settings",
            json={
                "reset_image_adjustments": True,
                "share_target": {"mode": "selected", "panel_ids": [panel1_id]},
            },
        )
        assert s_reset.status_code == 200
        assert s_reset.json()["image_adjustments"] == {"brightness": 1.0, "contrast": 1.0, "saturation": 1.0, "gamma": 1.0}
        assert s_reset.json()["share_target"] == {"mode": "selected", "panel_ids": [panel1_id]}

        s_lib = client.patch("/api/settings", json={"share_target": {"mode": "library_only"}})
        assert s_lib.status_code == 200
        assert s_lib.json()["share_target"] == {"mode": "library_only", "panel_ids": []}

        # Per-photo tone sliders update preview_version & live preview endpoint accepts slider query params
        before_tone_ver = client.get(f"/api/photos/{p1_id}").json()["preview_version"]
        tone_patch = client.patch(
            f"/api/photos/{p1_id}",
            json={"gamma": 1.4, "brightness": 1.15, "contrast": 1.05, "saturation": 1.2},
        )
        assert tone_patch.status_code == 200
        assert tone_patch.json()["gamma"] == 1.4
        assert tone_patch.json()["preview_version"] != before_tone_ver
        assert (
            client.get(
                f"/api/photos/{p1_id}/preview",
                params={"orientation": 0, "gamma": 1.5, "brightness": 1.2, "contrast": 1.1, "saturation": 1.3},
            ).status_code
            == 200
        )

        bad_tz = client.patch("/api/settings", json={"timezone": "Mars/Olympus"})
        assert bad_tz.status_code == 400


def test_optional_password_auth(tmp_path: Path) -> None:
    with _make_client(tmp_path, admin_password="super-secret-password") as client:
        status_res = client.get("/api/auth/status").json()
        assert status_res == {"auth_enabled": True, "authenticated": False}

        # Protected endpoints reject unauthenticated requests
        assert client.get("/api/panels").status_code == 401
        assert client.get("/api/photos").status_code == 401
        fb_unauth = client.post("/share-target", follow_redirects=False)
        assert fb_unauth.status_code == 303
        assert fb_unauth.headers["location"] == "/?share=sw_missing"

        # Wrong password fails
        bad = client.post("/api/auth/login", json={"password": "wrong"})
        assert bad.status_code == 401

        # Correct password sets HttpOnly session cookie
        ok = client.post("/api/auth/login", json={"password": "super-secret-password"})
        assert ok.status_code == 200
        assert ok.json()["authenticated"] is True

        # Now protected endpoints work
        assert client.get("/api/panels").status_code == 200

        # Logout invalidates access
        client.post("/api/auth/logout")
        assert client.get("/api/panels").status_code == 401


def test_heic_upload_and_static_assets_and_pending_approve(tmp_path: Path) -> None:
    import pillow_heif

    pillow_heif.register_heif_opener()
    heif_buf = io.BytesIO()
    Image.new("RGB", (600, 400), (255, 200, 0)).save(heif_buf, format="HEIF")

    with _make_client(tmp_path) as client:
        # Static UI modules, favicons, manifest, and service worker all serve 200
        for asset in (
            "styles.css",
            "api.js",
            "app.js",
            "cropper.js",
            "panels.js",
            "photos.js",
            "share_target.js",
            "settings.js",
            "favicon.svg",
            "icons/favicon-32.png",
            "icons/icon-192.png",
            "icons/icon-512.png",
            "icons/apple-touch-icon.png",
        ):
            r = client.get(f"/static/{asset}")
            assert r.status_code == 200, asset
            assert r.headers.get("cache-control") == "no-cache", asset

        assert client.get("/favicon.ico").status_code == 200
        manifest = client.get("/manifest.webmanifest")
        assert manifest.status_code == 200
        m_json = manifest.json()
        assert m_json["display"] == "standalone"
        assert m_json["share_target"]["action"] == "/share-target"
        assert m_json["share_target"]["method"] == "POST"
        assert m_json["share_target"]["enctype"] == "multipart/form-data"
        assert m_json["share_target"]["params"]["files"][0]["name"] == "files"
        sw = client.get("/sw.js")
        assert sw.status_code == 200
        assert sw.headers.get("service-worker-allowed") == "/"
        fb_empty = client.post("/share-target", follow_redirects=False)
        assert fb_empty.status_code == 303
        assert fb_empty.headers["location"] == "/?share=empty"

        # Direct server-side fallback uploads cleanly when auth is disabled (e.g. SW not yet active)
        p_manual = client.post("/api/panels", json={"name": "share_manual", "display_name": "Manual Frame"}).json()
        fb_upload = client.post(
            "/share-target",
            files=[("files", ("android_share.jpg", _jpeg_bytes((800, 600), (20, 190, 80)), "image/jpeg"))],
            follow_redirects=False,
        )
        assert fb_upload.status_code == 303
        assert fb_upload.headers["location"].startswith("/?share=done&ids=")
        assert len(client.get(f"/api/panels/{p_manual['id']}/queue").json()) == 1

        # Upload HEIC photo
        up = client.post(
            "/api/photos/upload",
            files=[("files", ("iphone.heic", heif_buf.getvalue(), "image/heic"))],
        )
        assert up.status_code == 200
        pid = up.json()["uploaded"][0]["id"]

        # /original transcodes HEIC to browser-compatible JPEG
        orig = client.get(f"/api/photos/{pid}/original")
        assert orig.status_code == 200
        assert orig.headers["content-type"] == "image/jpeg"

        # Invalid orientation returns 400
        assert client.get(f"/api/photos/{pid}/preview?orientation=45").status_code == 400

        # Auto-discovered pending panel can be approved via API
        pending, _ = client.app.state.db.get_or_create_pending_panel("eink_new")
        assert pending["status"] == "pending"
        approved = client.post(f"/api/panels/{pending['id']}/approve")
        assert approved.status_code == 200
        assert approved.json()["status"] == "active"

