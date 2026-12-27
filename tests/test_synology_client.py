"""Tests for Synology Photos Shared Space DSM API client & 0600 session store."""

from __future__ import annotations

import io
import os
import stat
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image

from backend.synology_client import (
    SynologyClient,
    SynologyConnectionStore,
    SynologyError,
    SynologySessionExpiredError,
    is_raw_filename,
    validate_nas_url,
)


def _jpeg_bytes(color=(30, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (600, 400), color).save(buf, format="JPEG")
    return buf.getvalue()


def test_validate_nas_url_and_raw_detection() -> None:
    assert validate_nas_url("http://192.168.1.10:5000/") == "http://192.168.1.10:5000"
    assert validate_nas_url("https://bsave.synology.me:5001") == "https://bsave.synology.me:5001"
    for bad in ("my-quickconnect", "ftp://nas:21", "https://u:p@nas:5001", "https://nas:5001/photo"):
        with pytest.raises(ValueError):
            validate_nas_url(bad)

    assert is_raw_filename("DSC001.ARW") is True
    assert is_raw_filename("IMG_1234.dng") is True
    assert is_raw_filename("IMG_1234.heic") is False
    assert is_raw_filename("family.jpg") is False


@pytest.mark.anyio
async def test_login_people_items_faces_thumbnails_and_expiry(tmp_path: Path) -> None:
    session_expired = False
    jpeg = _jpeg_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            api = form.get("api")
            method = form.get("method")
            if api == "SYNO.API.Auth" and method == "login":
                assert form["account"] == "family"
                assert form["otp_code"] == "123456"
                return httpx.Response(200, json={"success": True, "data": {"sid": "SECRET_SID_42"}})
            if api == "SYNO.API.Auth" and method == "logout":
                return httpx.Response(200, json={"success": True})
            if session_expired:
                return httpx.Response(200, json={"success": False, "error": {"code": 119}})
            assert form.get("_sid") == "SECRET_SID_42"
            if api == "SYNO.FotoTeam.Browse.Person" and method == "list":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "list": [
                                {"id": 1, "name": "Anna", "item_count": 42, "additional": {"thumbnail": {"unit_id": 11, "cache_key": "k1"}}},
                                {"id": 2, "name": "Ben", "item_count": 19},
                            ]
                        },
                    },
                )
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list_with_filter":
                assert form["person"] == "[1, 2]"
                assert form["person_policy"] == "or"
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {"list": [{"id": 100, "filename": "park.jpg", "time": 1750000000}]},
                    },
                )
            if api == "SYNO.FotoTeam.Browse.Item" and method == "list_face":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "list": [
                                {
                                    "person_id": 1,
                                    "face_bounding_box": {
                                        "top_left": {"x": 0.2, "y": 0.1},
                                        "bottom_right": {"x": 0.4, "y": 0.35},
                                    },
                                }
                            ]
                        },
                    },
                )
        else:
            api = request.url.params.get("api")
            assert request.headers.get("cookie") == "id=SECRET_SID_42"
            if api == "SYNO.FotoTeam.Thumbnail":
                # Simulate xl missing (404) and m succeeding
                if request.url.params.get("size") == "xl":
                    return httpx.Response(404)
                return httpx.Response(200, content=jpeg, headers={"content-type": "image/jpeg"})
            if api == "SYNO.FotoTeam.Download":
                # Return a ZIP archive wrapping the JPEG (Synology behavior)
                zbuf = io.BytesIO()
                with zipfile.ZipFile(zbuf, "w") as zf:
                    zf.writestr("park_original.jpg", jpeg)
                return httpx.Response(200, content=zbuf.getvalue(), headers={"content-type": "application/zip"})
        return httpx.Response(400, json={"success": False, "error": {"code": 100}})

    store = SynologyConnectionStore(tmp_path / "synology_connection.json")
    client = SynologyClient(store, transport=httpx.MockTransport(handler))

    conn = await client.login(
        nas_url="http://192.168.1.10:5000",
        account="family",
        password="secret",
        otp="123456",
        verify_tls=True,
    )
    assert conn.status == "connected"
    assert "sid" not in store.public_status()
    mode = stat.S_IMODE(os.stat(store.path).st_mode)
    assert mode == 0o600

    people = await client.list_people()
    assert len(people) == 2
    assert people[0]["name"] == "Anna"

    items = await client.list_filtered_items(person_ids=[1, 2], match_mode="or")
    assert len(items) == 1 and items[0]["id"] == 100

    faces = await client.list_faces(100)
    assert len(faces) == 1
    assert faces[0]["person_id"] == 1
    assert abs(faces[0]["w"] - 0.2) < 1e-5

    thumb, _ = await client.download_thumbnail(unit_id=100, cache_key="abc")
    assert thumb == jpeg

    orig, orig_name = await client.download_original(100)
    assert orig == jpeg
    assert orig_name == "park_original.jpg"

    # Simulate DSM error 119 -> marks session expired while preserving nas_url & account
    session_expired = True
    with pytest.raises(SynologySessionExpiredError):
        await client.list_people()
    pub = store.public_status()
    assert pub["status"] == "expired"
    assert pub["connected"] is False
    assert pub["nas_url"] == "http://192.168.1.10:5000"
    assert pub["account"] == "family"
