"""Tests for the 7-color ACeP image pipeline and ESP32 nibble-packing compatibility."""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from backend.config import (
    DEFAULT_PALETTE_RGB,
    DISPLAY_HEIGHT,
    DISPLAY_WIDTH,
    IMAGE_PART_COUNT,
    IMAGE_PART_HEX_LENGTH,
    PALETTE_COLOR_NAMES,
)
from backend.image_pipeline import (
    ImagePipeline,
    RenderParams,
    dither_to_7color,
    inspect_image_bytes,
    pack_nibbles,
    split_hex_parts,
)


def _make_sample_jpeg(path: Path, size: tuple[int, int] = (1200, 900), color=(20, 140, 220)) -> Path:
    img = Image.new("RGB", size, color)
    # Draw distinct colored stripes so dithering uses multiple palette colors
    arr = np.asarray(img).copy()
    arr[:, : size[0] // 3] = [255, 13, 13]  # red
    arr[:, size[0] // 3 : 2 * size[0] // 3] = [25, 250, 38]  # green
    arr[:, 2 * size[0] // 3 :] = [0, 89, 255]  # blue
    Image.fromarray(arr).save(path, format="JPEG", quality=95)
    return path


def test_pack_nibbles_matches_firmware_layout() -> None:
    """Verify HIGH nibble = even pixel, LOW nibble = odd pixel, exact 192,000 bytes & 8x48,000 hex."""
    indices = np.zeros((DISPLAY_HEIGHT, DISPLAY_WIDTH), dtype=np.uint8)
    # Row 0: pixel 0 = red (4), pixel 1 = yellow (5), pixel 2 = green (2), pixel 3 = orange (6)
    indices[0, 0] = 4
    indices[0, 1] = 5
    indices[0, 2] = 2
    indices[0, 3] = 6
    # Last pixel pair on bottom row: white (1), blue (3)
    indices[DISPLAY_HEIGHT - 1, DISPLAY_WIDTH - 2] = 1
    indices[DISPLAY_HEIGHT - 1, DISPLAY_WIDTH - 1] = 3

    packed = pack_nibbles(indices)
    assert len(packed) == DISPLAY_HEIGHT * (DISPLAY_WIDTH // 2) == 192_000
    assert packed[0] == ((4 << 4) | 5) == 0x45
    assert packed[1] == ((2 << 4) | 6) == 0x26
    assert packed[-1] == ((1 << 4) | 3) == 0x13

    parts = split_hex_parts(packed)
    assert len(parts) == IMAGE_PART_COUNT == 8
    assert all(len(p) == IMAGE_PART_HEX_LENGTH == 48_000 for p in parts)
    assert parts[0].startswith("4526")
    assert parts[-1].endswith("13")
    assert all(ch in "0123456789ABCDEF" for p in parts for ch in p)


def test_dither_only_uses_valid_7color_indices() -> None:
    """All quantized indices must be strictly in 0..6 (never leaking into Pillow slots 7..255)."""
    # Create image with pure black, pure white, and smooth gradients
    grad = np.zeros((DISPLAY_HEIGHT, DISPLAY_WIDTH, 3), dtype=np.uint8)
    grad[:, :, 0] = np.linspace(0, 255, DISPLAY_WIDTH, dtype=np.uint8)[None, :]
    grad[:, :, 1] = np.linspace(0, 255, DISPLAY_HEIGHT, dtype=np.uint8)[:, None]
    grad[:, :, 2] = 128
    grad[:50, :50] = [0, 0, 0]  # pure black region
    grad[50:100, :50] = [255, 255, 255]  # pure white region

    preview, indices = dither_to_7color(Image.fromarray(grad), DEFAULT_PALETTE_RGB)
    assert preview.size == (DISPLAY_WIDTH, DISPLAY_HEIGHT)
    assert indices.shape == (DISPLAY_HEIGHT, DISPLAY_WIDTH)
    assert int(indices.min()) >= 0
    assert int(indices.max()) < len(PALETTE_COLOR_NAMES)
    # Pure black region should map to index 0, pure white to index 1
    assert int(indices[10, 10]) == 0
    assert int(indices[60, 10]) == 1


@pytest.mark.parametrize("orientation", [0, 90, 180, 270])
def test_render_for_panel_all_orientations_and_cache(tmp_path: Path, orientation: int) -> None:
    src = _make_sample_jpeg(tmp_path / "sample.jpg")
    pipeline = ImagePipeline(tmp_path / "cache")
    params = RenderParams(
        orientation=orientation,
        fit_mode="crop",
        crop_box={"x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8},
        palette_rgb=DEFAULT_PALETTE_RGB,
    )

    png_path, packed = pipeline.render_for_panel(photo_id="p1", original_path=src, params=params)
    assert png_path.is_file()
    assert len(packed) == 192_000
    parts = split_hex_parts(packed)
    assert len(parts) == 8
    assert all(len(p) == 48_000 for p in parts)

    with Image.open(png_path) as preview:
        if orientation in (90, 270):
            assert preview.size == (480, 800)
        else:
            assert preview.size == (800, 480)

    # Second call hits cache identically
    png_path2, packed2 = pipeline.render_for_panel(photo_id="p1", original_path=src, params=params)
    assert png_path2 == png_path
    assert packed2 == packed

    # Invalidation removes cached artifacts
    pipeline.invalidate_photo("p1")
    assert not png_path.exists()


def test_letterbox_mode_and_exif_transpose(tmp_path: Path) -> None:
    # Build a portrait image with EXIF orientation tag = 6 (90 deg CW rotation)
    img = Image.new("RGB", (400, 200), (255, 13, 13))
    exif = img.getexif()
    exif[274] = 6  # Orientation = Rotate 90 CW -> transposed becomes 200x400
    exif[36867] = "2026:05:10 14:30:00"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    raw = buf.getvalue()

    w, h, taken_at = inspect_image_bytes(raw)
    assert (w, h) == (200, 400)
    assert taken_at == "2026-05-10T14:30:00"

    src = tmp_path / "exif.jpg"
    src.write_bytes(raw)
    pipeline = ImagePipeline(tmp_path / "cache")
    png_path, packed = pipeline.render_for_panel(
        photo_id="p_exif",
        original_path=src,
        params=RenderParams(orientation=0, fit_mode="letterbox", letterbox_color="black"),
    )
    assert len(packed) == 192_000
    with Image.open(png_path) as prev:
        # Left edge should be black letterbox padding
        assert prev.getpixel((5, 240)) == (0, 0, 0)


def test_status_card_generation(tmp_path: Path) -> None:
    pipeline = ImagePipeline(tmp_path / "cache")
    for orientation in (0, 90, 180, 270):
        packed = pipeline.render_status_card(
            title="Panel eink1",
            subtitle="No photos yet",
            orientation=orientation,
        )
        assert len(packed) == 192_000
        parts = split_hex_parts(packed)
        assert len(parts) == 8
        assert all(len(p) == 48_000 for p in parts)


def test_gamma_and_brightness_lift_dark_photo_and_bust_cache(tmp_path: Path) -> None:
    dark_path = tmp_path / "dark.jpg"
    Image.new("RGB", (800, 480), (55, 55, 55)).save(dark_path, format="JPEG", quality=95)
    pipeline = ImagePipeline(tmp_path / "cache")

    base_params = RenderParams(orientation=0, brightness=1.0, gamma=1.0)
    lifted_params = RenderParams(orientation=0, brightness=1.2, gamma=1.5, contrast=1.05, saturation=1.15)
    assert base_params.cache_key("dark1") != lifted_params.cache_key("dark1")

    png_base, packed_base = pipeline.render_for_panel(photo_id="dark1", original_path=dark_path, params=base_params)
    png_lift, packed_lift = pipeline.render_for_panel(photo_id="dark1", original_path=dark_path, params=lifted_params)
    assert packed_base != packed_lift

    # Lifted render must have visibly higher mean brightness (fewer black dither dots)
    mean_base = float(np.asarray(Image.open(png_base)).mean())
    mean_lift = float(np.asarray(Image.open(png_lift)).mean())
    assert mean_lift > mean_base + 30.0

