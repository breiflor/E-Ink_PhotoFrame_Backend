"""Tests for browsing Synology Shared Space photos (last 50 + pagination + people filter) and xl batch import."""

from __future__ import annotations

import io
from pathlib import Path
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import create_app
from backend.config import AppConfig


def _jpeg_bytes(size=(900, 1200), color=(40, 150, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_synology_browse_pagination_people_filter_and_xl_import(tmp_path: Path) -> None:
    portrait_jpg = _jpeg_bytes((900, 1200), (240, 180, 60))
    landscape_jpg = _jpeg_bytes((1200, 800), (30, 170, 80))
    calls: list[dict] = []
    state = {"expired": False}

    # Build 62 Shared Space items (including 2 RAW files that must be skipped cleanly)
    catalog = []
    for idx in range(62):
        item_id = 1000 + idx
        is_raw = idx in (5, 20)
        is_portrait = idx == 0
        catalog.append(
            {
                "id": item_id,
                "filename": f"RAW_{idx}.DNG" if is_raw else f"IMG_{idx:03d}.jpg",
                "time": 1_760_000_000 - idx * 3600,
                "additional": {
                    "resolution": {"width": 900 if is_portrait else 1200, "height": 1200 if is_portrait else 800},
                    "orientation": 1,
                    "thumbnail": {"unit_id": item_id, "cache_key": f"ck_{item_id}"},
                },
            }
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            api, method = form.get("api"), form.get("method")
            calls.append({"method": "POST", "api": api, "rpc": method, "form": form})
            if api == "SYNO.API.Auth" and method == "login":
                return httpx.Response(200, json={"success": True, "data": {"sid": "SID_BROWSE"}})
            if state["expired"]:
                return httpx.Response(200, json={"success": False, "error": {"code": 119}})
            if api == "SYNO.FotoTeam.Browse.Person" and method == "list":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "list": [
                                {"id": 1, "name": "Anna", "item_count": 30},
                                {"id": 2, "name": "Max", "item_count": 20},
                            ]
                        },
                    },
                )
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list":
                off = int(form["offset"])
                lim = int(form["limit"])
                return httpx.Response(200, json={"success": True, "data": {"list": catalog[off : off + lim]}})
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list_with_filter":
                off = int(form["offset"])
                lim = int(form["limit"])
                # Subset of even-numbered items when filtered by people
                filtered = [c for i, c in enumerate(catalog) if i % 2 == 0]
                return httpx.Response(200, json={"success": True, "data": {"list": filtered[off : off + lim]}})
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list_face":
                item_id = int(form["id_item"])
                if item_id == 1000:
                    # Portrait photo with face near top -> should pre-populate face-safe crop_landscape!
                    return httpx.Response(
                        200,
                        json={
                            "success": True,
                            "data": {
                                "list": [
                                    {
                                        "person_id": 1,
                                        "face_bounding_box": {
                                            "top_left": {"x": 0.35, "y": 0.08},
                                            "bottom_right": {"x": 0.55, "y": 0.22},
                                        },
                                    }
                                ]
                            },
                        },
                    )
                return httpx.Response(200, json={"success": True, "data": {"list": []}})
        else:
            if state["expired"]:
                return httpx.Response(401)
            api = request.url.params.get("api")
            size = request.url.params.get("size")
            uid = int(request.url.params.get("id", "0"))
            calls.append({"method": "GET", "api": api, "size": size, "id": uid})
            if api == "SYNO.FotoTeam.Thumbnail":
                data = portrait_jpg if uid == 1000 else landscape_jpg
                return httpx.Response(200, content=data, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    cfg = AppConfig(
        data_dir=tmp_path / "data",
        config_dir=tmp_path / "config",
        legacy_panel_dir=tmp_path / "legacy",
        mqtt_enabled=False,
    )
    app = create_app(cfg, synology_transport=httpx.MockTransport(handler))

    with TestClient(app) as client:
        assert client.get("/static/synology_picker.js").status_code == 200

        # Login first
        assert (
            client.post(
                "/api/synology/login",
                json={"nas_url": "http://192.168.1.50:5000", "account": "user", "password": "pw"},
            ).status_code
            == 200
        )

        # 1. Browse latest 50 (no people filter) -> RAW files skipped, exactly 50 returned, has_more=True
        page1 = client.get("/api/synology/browse?limit=50").json()
        assert len(page1["items"]) == 50
        assert page1["has_more"] is True
        assert all(not it["filename"].endswith(".DNG") for it in page1["items"])
        assert page1["items"][0]["item_id"] == 1000
        assert page1["items"][0]["in_library"] is False

        # 2. Load 50 more -> gets remaining 10 non-RAW items cleanly with zero overlap
        page2 = client.get(f"/api/synology/browse?limit=50&offset={page1['next_offset']}").json()
        assert len(page2["items"]) == 10
        assert page2["has_more"] is False
        ids1 = {it["item_id"] for it in page1["items"]}
        ids2 = {it["item_id"] for it in page2["items"]}
        assert ids1.isdisjoint(ids2)
        assert len(ids1 | ids2) == 60  # 62 total - 2 RAW files

        # 3. Browse with people filter (OR / AND)
        filtered = client.get("/api/synology/browse?person_ids=1,2&match_mode=and&limit=50").json()
        assert len(filtered["items"]) == 30  # 31 even items minus 1 RAW at idx=20
        filter_calls = [c for c in calls if c.get("rpc") == "list_with_filter"]
        assert filter_calls[-1]["form"]["person_policy"] == "and"
        assert filter_calls[-1]["form"]["person"] == "[1, 2]"

        # 4. Thumbnail proxy works
        thumb = client.get("/api/synology/browse/thumb/1000?cache_key=ck_1000&size=m")
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/jpeg"

        # 5. Batch import 2 photos via xl thumbnail into Panel 1
        panel1 = client.post("/api/panels", json={"name": "p1", "display_name": "Living Room"}).json()
        panel2 = client.post("/api/panels", json={"name": "p2", "display_name": "Office"}).json()

        imp = client.post(
            "/api/synology/browse/import",
            json={
                "items": [
                    {"item_id": 1000, "filename": "IMG_000.jpg", "taken_at": 1_760_000_000, "thumb_unit_id": 1000, "thumb_cache_key": "ck_1000"},
                    {"item_id": 1001, "filename": "IMG_001.jpg", "taken_at": 1_759_996_400, "thumb_unit_id": 1001, "thumb_cache_key": "ck_1001"},
                ],
                "panel_ids": [panel1["id"]],
                "preferred_person_ids": [1],
            },
        )
        assert imp.status_code == 200
        body = imp.json()
        assert body["created_count"] == 2
        assert body["reused_count"] == 0
        assert body["errors"] == []

        # Verify xl thumbnail was used (NOT SYNO.FotoTeam.Download)
        assert any(c.get("api") == "SYNO.FotoTeam.Thumbnail" and c.get("size") == "xl" and c.get("id") == 1000 for c in calls)
        assert not any(c.get("api") == "SYNO.FotoTeam.Download" for c in calls)

        # Verify face-safe initial crop_landscape was pre-populated on portrait photo 1000 (full width, slid up!)
        photo_1000 = next(p for p in body["imported"] if p["external_id"] == "1000")
        assert photo_1000["crop_landscape"] is not None
        assert photo_1000["crop_landscape"]["w"] == 1.0
        assert photo_1000["crop_landscape"]["y"] <= 0.04

        # Verify browse now marks item 1000 & 1001 as in_library=True
        refreshed_page = client.get("/api/synology/browse?limit=5").json()
        assert refreshed_page["items"][0]["in_library"] is True
        assert refreshed_page["items"][1]["in_library"] is True
        assert refreshed_page["items"][2]["in_library"] is False

        # 6. Re-importing item 1000 into Panel 2 reuses existing photo without duplicating
        imp2 = client.post(
            "/api/synology/browse/import",
            json={
                "items": [{"item_id": 1000, "filename": "IMG_000.jpg"}],
                "panel_ids": [panel2["id"]],
            },
        )
        assert imp2.status_code == 200
        assert imp2.json()["created_count"] == 0
        assert imp2.json()["reused_count"] == 1
        assert len(client.get("/api/photos").json()) == 2
        assert [p["id"] for p in client.get(f"/api/panels/{panel2['id']}/queue").json()] == [photo_1000["id"]]

        # 7. Expired session returns 401 cleanly
        state["expired"] = True
        assert client.get("/api/synology/browse").status_code == 401
