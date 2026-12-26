"""Fast 7-color ACeP E-Ink image processing pipeline (Pillow + pillow-heif + NumPy)."""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover - optional fallback if libheif unavailable
    pass

from backend.config import (
    DEFAULT_PALETTE_RGB,
    DISPLAY_HEIGHT,
    DISPLAY_WIDTH,
    IMAGE_PART_COUNT,
    IMAGE_PART_HEX_LENGTH,
    PALETTE_COLOR_NAMES,
    normalize_palette,
)

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}


@dataclass(frozen=True)
class RenderParams:
    orientation: int = 0  # 0, 90, 180, 270 (panel mounting orientation)
    fit_mode: str = "crop"  # "crop" or "letterbox"
    letterbox_color: str = "white"  # "white" or "black"
    rotation_deg: int = 0  # per-photo user rotation (0, 90, 180, 270 clockwise)
    crop_box: dict[str, float] | None = None  # normalized {x, y, w, h} in [0..1]
    palette_rgb: dict[str, list[int]] | None = None
    brightness: float = 1.0  # 0.4..2.2
    contrast: float = 1.0    # 0.4..2.2
    saturation: float = 1.0  # 0.0..2.5
    gamma: float = 1.0       # 0.4..2.5 (>1 lifts shadows without clipping highlights)

    @property
    def is_portrait_panel(self) -> bool:
        return self.orientation in (90, 270)

    @property
    def canvas_size(self) -> tuple[int, int]:
        """Logical upright canvas size (width, height) as viewed by a human."""
        if self.is_portrait_panel:
            return (DISPLAY_HEIGHT, DISPLAY_WIDTH)  # 480x800
        return (DISPLAY_WIDTH, DISPLAY_HEIGHT)  # 800x480

    def cache_key(self, photo_id: str) -> str:
        payload = {
            "v": 2,
            "photo_id": photo_id,
            "orientation": self.orientation,
            "fit_mode": self.fit_mode,
            "letterbox_color": self.letterbox_color,
            "rotation_deg": self.rotation_deg % 360,
            "crop_box": self.crop_box,
            "palette": normalize_palette(self.palette_rgb),
            "brightness": round(float(self.brightness), 3),
            "contrast": round(float(self.contrast), 3),
            "saturation": round(float(self.saturation), 3),
            "gamma": round(float(self.gamma), 3),
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:20]
        return f"{photo_id}_{digest}"


def _build_palette_image(palette_rgb: dict[str, list[int]] | None) -> Image.Image:
    norm = normalize_palette(palette_rgb)
    flat: list[int] = []
    for name in PALETTE_COLOR_NAMES:
        flat.extend(norm[name])
    # Pillow's quantize(palette=...) maps to all 256 palette slots; fill unused slots
    # with black (index 0) and clamp indices >= 7 back to 0 after quantization.
    flat.extend([0, 0, 0] * (256 - len(PALETTE_COLOR_NAMES)))
    pal_img = Image.new("P", (1, 1))
    pal_img.putpalette(flat)
    return pal_img


def open_source_image(path: Path) -> Image.Image:
    """Open an image file, apply EXIF orientation, and convert to RGB."""
    with Image.open(path) as img:
        transposed = ImageOps.exif_transpose(img)
        if transposed.mode in ("RGBA", "LA") or (transposed.mode == "P" and "transparency" in transposed.info):
            rgba = transposed.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            return bg
        return transposed.convert("RGB")


def inspect_image_bytes(data: bytes) -> tuple[int, int, str | None]:
    """Validate uploaded image bytes and return (width, height, taken_at_iso)."""
    with Image.open(io.BytesIO(data)) as img:
        exif = img.getexif()
        taken_at: str | None = None
        if exif:
            # 36867 = DateTimeOriginal, 306 = DateTime
            raw_dt = exif.get(36867) or exif.get(306)
            if isinstance(raw_dt, str) and len(raw_dt) >= 19:
                # Convert "YYYY:MM:DD HH:MM:SS" -> "YYYY-MM-DDTHH:MM:SS"
                taken_at = raw_dt[:10].replace(":", "-") + "T" + raw_dt[11:19]
        transposed = ImageOps.exif_transpose(img)
        return transposed.width, transposed.height, taken_at


def _apply_user_rotation(img: Image.Image, rotation_deg: int) -> Image.Image:
    deg = rotation_deg % 360
    if deg == 90:
        return img.transpose(Image.Transpose.ROTATE_270)  # 90 deg clockwise
    if deg == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return img.transpose(Image.Transpose.ROTATE_90)  # 270 deg clockwise
    return img


def _apply_crop_or_fit(img: Image.Image, params: RenderParams) -> Image.Image:
    target_w, target_h = params.canvas_size
    w, h = img.size

    if params.crop_box is not None:
        x = max(0.0, min(1.0, float(params.crop_box.get("x", 0.0))))
        y = max(0.0, min(1.0, float(params.crop_box.get("y", 0.0))))
        cw = max(0.01, min(1.0 - x, float(params.crop_box.get("w", 1.0))))
        ch = max(0.01, min(1.0 - y, float(params.crop_box.get("h", 1.0))))
        left = int(round(x * w))
        top = int(round(y * h))
        right = max(left + 1, int(round((x + cw) * w)))
        bottom = max(top + 1, int(round((y + ch) * h)))
        cropped = img.crop((left, top, min(w, right), min(h, bottom)))
        return cropped.resize((target_w, target_h), Image.Resampling.LANCZOS)

    if params.fit_mode == "letterbox":
        bg_rgb = (0, 0, 0) if params.letterbox_color == "black" else (255, 255, 255)
        return ImageOps.pad(
            img,
            (target_w, target_h),
            method=Image.Resampling.LANCZOS,
            color=bg_rgb,
            centering=(0.5, 0.5),
        )

    # Default: aspect-preserving center crop
    return ImageOps.fit(
        img,
        (target_w, target_h),
        method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.5),
    )


def _rotate_for_hardware(img: Image.Image, orientation: int) -> Image.Image:
    """Rotate upright logical canvas into the hardware's 800x480 framebuffer."""
    if orientation == 90:
        # Panel rotated 90 deg CW: rotate image 90 deg CCW (Pillow ROTATE_90) to map 480x800 -> 800x480
        return img.transpose(Image.Transpose.ROTATE_90)
    if orientation == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if orientation == 270:
        # Panel rotated 270 deg CW: rotate image 90 deg CW (Pillow ROTATE_270) to map 480x800 -> 800x480
        return img.transpose(Image.Transpose.ROTATE_270)
    return img


def apply_enhancements(
    img_rgb: Image.Image,
    *,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
    gamma: float = 1.0,
) -> Image.Image:
    """Apply fast pre-dither tone/color adjustments (gamma > 1 lifts dark shadows)."""
    out = img_rgb
    g = max(0.3, min(3.0, float(gamma)))
    if abs(g - 1.0) > 1e-3:
        inv_g = 1.0 / g
        lut = [int(round(((i / 255.0) ** inv_g) * 255.0)) for i in range(256)]
        out = out.point(lut * 3)
    b = max(0.3, min(2.5, float(brightness)))
    if abs(b - 1.0) > 1e-3:
        out = ImageEnhance.Brightness(out).enhance(b)
    c = max(0.3, min(2.5, float(contrast)))
    if abs(c - 1.0) > 1e-3:
        out = ImageEnhance.Contrast(out).enhance(c)
    s = max(0.0, min(3.0, float(saturation)))
    if abs(s - 1.0) > 1e-3:
        out = ImageEnhance.Color(out).enhance(s)
    return out


def dither_to_7color(
    img_rgb: Image.Image,
    palette_rgb: dict[str, list[int]] | None = None,
) -> tuple[Image.Image, np.ndarray]:
    """Floyd-Steinberg dither an RGB image into the calibrated 7-color palette.

    Returns (preview_rgb_image, index_array_uint8) where indices are strictly in 0..6.
    """
    norm = normalize_palette(palette_rgb)
    pal_img = _build_palette_image(norm)
    quantized = img_rgb.quantize(palette=pal_img, dither=Image.Dither.FLOYDSTEINBERG)
    indices = np.asarray(quantized, dtype=np.uint8)
    # Clamp any unused palette slot (>= 7) back to index 0 (black)
    if indices.max() >= len(PALETTE_COLOR_NAMES):
        indices = np.where(indices >= len(PALETTE_COLOR_NAMES), 0, indices).astype(np.uint8)
    lut = np.array([norm[name] for name in PALETTE_COLOR_NAMES], dtype=np.uint8)
    preview_rgb = Image.fromarray(lut[indices], mode="RGB")
    return preview_rgb, indices


def pack_nibbles(indices: np.ndarray) -> bytes:
    """Pack a (480, 800) uint8 palette-index array into 192,000 bytes (4bpp).

    Matches GxEPD2_730c / EInkPic.cpp:
      HIGH nibble = even column pixel (2*ic)
      LOW nibble  = odd column pixel  (2*ic + 1)
    """
    if indices.shape != (DISPLAY_HEIGHT, DISPLAY_WIDTH):
        raise ValueError(f"Expected ({DISPLAY_HEIGHT}, {DISPLAY_WIDTH}), got {indices.shape}")
    if indices.max() >= len(PALETTE_COLOR_NAMES):
        raise ValueError("Palette index out of range 0..6")
    even = indices[:, 0::2].astype(np.uint8)
    odd = indices[:, 1::2].astype(np.uint8)
    packed = ((even << 4) | odd).astype(np.uint8)
    return packed.tobytes()


def split_hex_parts(packed_bytes: bytes) -> list[str]:
    """Convert 192,000 packed bytes into 8 uppercase hex strings of 48,000 chars each."""
    expected_bytes = DISPLAY_HEIGHT * (DISPLAY_WIDTH // 2)
    if len(packed_bytes) != expected_bytes:
        raise ValueError(f"Expected {expected_bytes} packed bytes, got {len(packed_bytes)}")
    hex_str = packed_bytes.hex().upper()
    return [
        hex_str[i * IMAGE_PART_HEX_LENGTH : (i + 1) * IMAGE_PART_HEX_LENGTH]
        for i in range(IMAGE_PART_COUNT)
    ]


class ImagePipeline:
    """Renders and caches E-Ink previews and packed firmware buffers."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def render_for_panel(
        self,
        *,
        photo_id: str,
        original_path: Path,
        params: RenderParams,
    ) -> tuple[Path, bytes]:
        """Render (or load cached) upright preview PNG and hardware-oriented packed bytes."""
        key = params.cache_key(photo_id)
        png_path = self.cache_dir / f"{key}.png"
        bin_path = self.cache_dir / f"{key}.bin"
        if png_path.is_file() and bin_path.is_file():
            return png_path, bin_path.read_bytes()

        src = open_source_image(original_path)
        rotated = _apply_user_rotation(src, params.rotation_deg)
        fitted = _apply_crop_or_fit(rotated, params)
        enhanced = apply_enhancements(
            fitted,
            brightness=params.brightness,
            contrast=params.contrast,
            saturation=params.saturation,
            gamma=params.gamma,
        )

        # Dither upright so preview looks crisp and natural
        preview_rgb, upright_indices = dither_to_7color(enhanced, params.palette_rgb)
        # Rotate index plane for hardware framebuffer if panel is rotated
        if params.orientation == 90:
            hw_indices = np.rot90(upright_indices, k=1)  # 90 deg CCW
        elif params.orientation == 180:
            hw_indices = np.rot90(upright_indices, k=2)
        elif params.orientation == 270:
            hw_indices = np.rot90(upright_indices, k=3)  # 90 deg CW
        else:
            hw_indices = upright_indices

        packed = pack_nibbles(hw_indices)
        tmp_png = png_path.with_suffix(".png.tmp")
        tmp_bin = bin_path.with_suffix(".bin.tmp")
        preview_rgb.save(tmp_png, format="PNG", optimize=True)
        tmp_bin.write_bytes(packed)
        tmp_png.replace(png_path)
        tmp_bin.replace(bin_path)
        return png_path, packed

    def render_preview_bytes(
        self,
        *,
        photo_id: str,
        original_path: Path,
        params: RenderParams,
        use_cache: bool = True,
    ) -> bytes:
        """Render an upright 7-color E-Ink preview PNG (bytes)."""
        if use_cache:
            png_path, _ = self.render_for_panel(
                photo_id=photo_id,
                original_path=original_path,
                params=params,
            )
            return png_path.read_bytes()

        src = open_source_image(original_path)
        rotated = _apply_user_rotation(src, params.rotation_deg)
        fitted = _apply_crop_or_fit(rotated, params)
        enhanced = apply_enhancements(
            fitted,
            brightness=params.brightness,
            contrast=params.contrast,
            saturation=params.saturation,
            gamma=params.gamma,
        )
        preview_rgb, _ = dither_to_7color(enhanced, params.palette_rgb)
        buf = io.BytesIO()
        preview_rgb.save(buf, format="PNG")
        return buf.getvalue()

    def invalidate_photo(self, photo_id: str) -> None:
        for f in self.cache_dir.glob(f"{photo_id}_*"):
            try:
                f.unlink()
            except OSError:
                pass

    def invalidate_all(self) -> None:
        for f in self.cache_dir.glob("*"):
            if f.is_file():
                try:
                    f.unlink()
                except OSError:
                    pass

    def render_status_card(
        self,
        *,
        title: str,
        subtitle: str,
        orientation: int = 0,
        palette_rgb: dict[str, list[int]] | None = None,
    ) -> bytes:
        """Generate an 800x480 7-color fallback status card when a panel has no queued photos."""
        params = RenderParams(orientation=orientation, palette_rgb=palette_rgb)
        w, h = params.canvas_size
        img = Image.new("RGB", (w, h), (255, 255, 255))
        draw = ImageDraw.Draw(img)

        # Clean framed accent border using calibrated palette colors
        norm = normalize_palette(palette_rgb or DEFAULT_PALETTE_RGB)
        blue = tuple(norm["blue"])
        orange = tuple(norm["orange"])
        black = tuple(norm["black"])
        draw.rectangle([16, 16, w - 17, h - 17], outline=blue, width=6)
        draw.rectangle([30, 30, w - 31, h - 31], outline=orange, width=2)

        try:
            font_lg = ImageFont.load_default(size=34)
            font_sm = ImageFont.load_default(size=22)
        except TypeError:  # pragma: no cover - older Pillow fallback
            font_lg = ImageFont.load_default()
            font_sm = ImageFont.load_default()

        draw.text((w // 2, h // 2 - 36), title, fill=black, font=font_lg, anchor="mm")
        draw.text((w // 2, h // 2 + 24), subtitle, fill=blue, font=font_sm, anchor="mm")

        _, upright_indices = dither_to_7color(img, norm)
        if orientation == 90:
            hw_indices = np.rot90(upright_indices, k=1)
        elif orientation == 180:
            hw_indices = np.rot90(upright_indices, k=2)
        elif orientation == 270:
            hw_indices = np.rot90(upright_indices, k=3)
        else:
            hw_indices = upright_indices
        return pack_nibbles(hw_indices)
