"""End-to-end tests for Synology sync, burst dedup, exclusions, offline MQTT playback, and Save-to-Library."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import create_app
from backend.config import AppConfig, IMAGE_PART_HEX_LENGTH
from backend.mqtt_service import MQTTPanelService


class RecordingMQTT(MQTTPanelService):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.published: list[tuple[str, dict[str, Any], int]] = []

    def _publish(self, topic: str, payload_dict: dict[str, Any], qos: int = 1) -> None:
        self.published.append((topic, payload_dict, qos))


def _make_jpeg(size: tuple[int, int], color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_synology_sync_exclusions_offline_mqtt_and_import_to_library(tmp_path: Path) -> None:
    landscape_jpg = _make_jpeg((1200, 800), (20, 180, 60))
    portrait_jpg = _make_jpeg((900, 1200), (230, 80, 30))
    avatar_jpg = _make_jpeg((160, 160), (40, 100, 230))
    state = {"expired": False}

    # Simulated Shared Space catalog sorted newest-first:
    #  201: RAW file (must be skipped)
    #  202: landscape photo at t=2000 (kept)
    #  203: burst shot 30s earlier at t=1970 (skipped by 120s burst dedup!)
    #  204: portrait photo at t=1500 (kept when orientation=both, faces spread -> auto-letterbox)
    #  205: landscape photo at t=1000 (kept)
    catalog = [
        {"id": 201, "filename": "shot.DNG", "time": 2100, "additional": {"resolution": {"width": 4000, "height": 3000}, "orientation": 1}},
        {"id": 202, "filename": "beach_family.jpg", "time": 2000, "additional": {"resolution": {"width": 1200, "height": 800}, "orientation": 1, "thumbnail": {"unit_id": 202, "cache_key": "c202"}}},
        {"id": 203, "filename": "beach_burst.jpg", "time": 1970, "additional": {"resolution": {"width": 1200, "height": 800}, "orientation": 1, "thumbnail": {"unit_id": 203, "cache_key": "c203"}}},
        {"id": 204, "filename": "tall_group.jpg", "time": 1500, "additional": {"resolution": {"width": 900, "height": 1200}, "orientation": 1, "thumbnail": {"unit_id": 204, "cache_key": "c204"}}},
        {"id": 205, "filename": "garden_kids.jpg", "time": 1000, "additional": {"resolution": {"width": 1200, "height": 800}, "orientation": 1, "thumbnail": {"unit_id": 205, "cache_key": "c205"}}},
    ]

    faces_by_item = {
        202: [{"person_id": 1, "face_bounding_box": {"top_left": {"x": 0.4, "y": 0.2}, "bottom_right": {"x": 0.55, "y": 0.4}}}],
        204: [
            {"person_id": 1, "face_bounding_box": {"top_left": {"x": 0.3, "y": 0.05}, "bottom_right": {"x": 0.5, "y": 0.22}}},
            {"person_id": 2, "face_bounding_box": {"top_left": {"x": 0.4, "y": 0.68}, "bottom_right": {"x": 0.6, "y": 0.85}}},
        ],
        205: [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            api, method = form.get("api"), form.get("method")
            if api == "SYNO.API.Auth" and method == "login":
                return httpx.Response(200, json={"success": True, "data": {"sid": "SID_OK"}})
            if state["expired"]:
                return httpx.Response(200, json={"success": False, "error": {"code": 119}})
            if api == "SYNO.FotoTeam.Browse.Person" and method == "list":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "list": [
                                {"id": 1, "name": "Mia", "item_count": 88, "additional": {"thumbnail": {"unit_id": 1, "cache_key": "p1"}}},
                                {"id": 2, "name": "Leo", "item_count": 54, "additional": {"thumbnail": {"unit_id": 2, "cache_key": "p2"}}},
                            ]
                        },
                    },
                )
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list_with_filter":
                return httpx.Response(200, json={"success": True, "data": {"list": catalog}})
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list_face":
                item_id = int(form["id_item"])
                return httpx.Response(200, json={"success": True, "data": {"list": faces_by_item.get(item_id, [])}})
        else:
            if state["expired"]:
                return httpx.Response(401)
            api = request.url.params.get("api")
            if api == "SYNO.FotoTeam.Thumbnail":
                if request.url.params.get("type") == "person":
                    return httpx.Response(200, content=avatar_jpg, headers={"content-type": "image/jpeg"})
                uid = int(request.url.params.get("id", "0"))
                img_bytes = portrait_jpg if uid == 204 else landscape_jpg
                return httpx.Response(200, content=img_bytes, headers={"content-type": "image/jpeg"})
            if api == "SYNO.FotoTeam.Download":
                return httpx.Response(200, content=landscape_jpg, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    cfg = AppConfig(
        data_dir=tmp_path / "data",
        config_dir=tmp_path / "config",
        legacy_panel_dir=tmp_path / "legacy",
        mqtt_enabled=False,
    )
    app = create_app(cfg, synology_transport=httpx.MockTransport(handler))

    with TestClient(app) as client:
        # 1. Connect to Synology Photos Shared Space
        login = client.post(
            "/api/synology/login",
            json={"nas_url": "http://192.168.1.50:5000", "account": "dad", "password": "pw", "verify_tls": True},
        )
        assert login.status_code == 200
        assert login.json()["connected"] is True
        assert login.json()["people_count"] == 2

        # People list & avatar proxy work
        people = client.get("/api/synology/people").json()
        assert [p["name"] for p in people] == ["Mia", "Leo"]
        assert client.get("/api/synology/person-thumb/1").status_code == 200

        # 2. Create a Synology-driven panel + a static manual panel
        p_syno = client.post("/api/panels", json={"name": "family_wall", "display_name": "Family Wall"}).json()
        p_static = client.post("/api/panels", json={"name": "desk_frame", "display_name": "Desk Frame"}).json()

        client.patch(
            f"/api/panels/{p_syno['id']}",
            json={
                "source_type": "synology_people",
                "source_config": {
                    "person_ids": [1, 2],
                    "match_mode": "or",
                    "max_items": 10,
                    "orientation_filter": "both",
                    "burst_dedup_seconds": 120,
                    "face_safe_framing": True,
                },
            },
        )

        # 3. Sync panel feed
        sync_res = client.post(f"/api/panels/{p_syno['id']}/synology/sync")
        assert sync_res.status_code == 200
        summary = sync_res.json()
        assert summary["synced"] == 3
        assert summary["predithered"] == 3
        assert summary["skipped_raw"] == 1
        assert summary["skipped_burst"] == 1

        # Verify all 3 synced items were eagerly pre-dithered into .bin + .png cache files
        cached_bins = sorted(app.state.pipeline.cache_dir.glob("syno_*.bin"))
        assert len(cached_bins) == 3
        assert all(f.stat().st_size == 192_000 for f in cached_bins)

        # Verify items, framing decisions, and 7-color E-Ink previews
        feed = client.get(f"/api/panels/{p_syno['id']}/synology/items").json()
        by_id = {it["item_id"]: it for it in feed["items"]}
        assert set(by_id.keys()) == {202, 204, 205}
        assert by_id[202]["framing_mode"] == "crop"
        assert by_id[204]["framing_mode"] == "letterbox"  # smart auto-letterbox for tall group photo!

        prev = client.get(f"/api/panels/{p_syno['id']}/synology/items/204/preview")
        assert prev.status_code == 200
        assert prev.headers["content-type"] == "image/png"

        # 4. Hide item 205 locally -> excluded from feed; restore works
        assert client.post(f"/api/panels/{p_syno['id']}/synology/items/205/exclude").status_code == 200
        feed_after_hide = client.get(f"/api/panels/{p_syno['id']}/synology/items").json()
        assert {it["item_id"] for it in feed_after_hide["items"]} == {202, 204}
        assert len(feed_after_hide["exclusions"]) == 1

        # 5. Promote Synology photo 202 to permanent Photo Library + add to Desk Frame manual queue
        imp = client.post("/api/synology/items/202/import", json={"panel_ids": [p_static["id"]]})
        assert imp.status_code == 200
        assert imp.json()["created"] is True
        imported_photo_id = imp.json()["photo"]["id"]
        # Second import deduplicates cleanly
        imp2 = client.post("/api/synology/items/202/import", json={"panel_ids": [p_static["id"]]})
        assert imp2.json()["created"] is False
        assert imp2.json()["photo"]["id"] == imported_photo_id
        # Desk frame manual queue now has it
        desk_q = client.get(f"/api/panels/{p_static['id']}/queue").json()
        assert [p["id"] for p in desk_q] == [imported_photo_id]

        # 6. Simulate DSM session expiring -> MQTT panel STILL serves eagerly cached family photos!
        state["expired"] = True
        assert client.post(f"/api/panels/{p_syno['id']}/synology/sync").status_code == 401
        assert client.get("/api/synology/status").json()["status"] == "expired"

        mqtt = RecordingMQTT(
            db=app.state.db,
            pipeline=app.state.pipeline,
            queue_engine=app.state.queue_engine,
            mqtt_config=None,
        )
        mqtt.handle_message("Eink_frame/family_wall/get_image", "hi")
        assert len(mqtt.published) == 1
        assert mqtt.published[0][1]["part"] == 1
        assert len(mqtt.published[0][1]["img"]) == IMAGE_PART_HEX_LENGTH
        for part in range(1, 10):
            mqtt.handle_message("Eink_frame/family_wall/ack", str(part))

        updated_panel = app.state.db.get_panel(p_syno["id"])
        assert updated_panel["last_transfer_status"] == "ok"
        assert updated_panel["current_synology_item_id"] in (202, 204)
        assert updated_panel["current_photo_id"] is None

        # 7. Restore excluded item 205
        assert client.delete(f"/api/panels/{p_syno['id']}/synology/exclusions/205").status_code == 200
        assert len(client.get(f"/api/panels/{p_syno['id']}/synology/items").json()["exclusions"]) == 0

        # 8. Clearing person_ids & syncing prunes orphaned Synology thumbnails and pre-dithered renders
        client.patch(f"/api/panels/{p_syno['id']}", json={"source_config": {"person_ids": []}})
        assert client.post(f"/api/panels/{p_syno['id']}/synology/sync").json()["synced"] == 0
        assert list(app.state.pipeline.cache_dir.glob("syno_*")) == []
        assert list(cfg.synology_cache_dir.glob("*.jpg")) == []
