"""Face-safe full-FOV framing calculator (zero zoom-in, zero cut-off faces)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from backend.config import DISPLAY_HEIGHT, DISPLAY_WIDTH

# Comfortable framing margins expressed as fractions of each face bounding box
HEADROOM_TOP_FACTOR = 0.35
CHIN_BOTTOM_FACTOR = 0.20
SIDE_MARGIN_FACTOR = 0.15


@dataclass(frozen=True)
class FramingDecision:
    fit_mode: Literal["crop", "letterbox"]
    crop_box: dict[str, float] | None
    reason: str


def _valid_face_box(face: dict[str, Any]) -> tuple[float, float, float, float] | None:
    try:
        x = float(face["x"])
        y = float(face["y"])
        w = float(face["w"])
        h = float(face["h"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (w > 0.0 and h > 0.0 and 0.0 <= x < 1.0 and 0.0 <= y < 1.0):
        return None
    w = min(w, 1.0 - x)
    h = min(h, 1.0 - y)
    if w <= 0.0 or h <= 0.0:
        return None
    return x, y, w, h


def _select_target_faces(
    faces: list[dict[str, Any]],
    preferred_person_ids: list[int] | None,
) -> list[tuple[float, float, float, float]]:
    if not faces:
        return []
    pref_set = {int(pid) for pid in (preferred_person_ids or [])}
    preferred_boxes: list[tuple[float, float, float, float]] = []
    all_boxes: list[tuple[float, float, float, float]] = []

    for face in faces:
        box = _valid_face_box(face)
        if box is None:
            continue
        all_boxes.append(box)
        raw_pid = face.get("person_id")
        if pref_set and raw_pid is not None:
            try:
                if int(raw_pid) in pref_set:
                    preferred_boxes.append(box)
            except (TypeError, ValueError):
                pass

    return preferred_boxes or all_boxes


def compute_face_safe_framing(
    *,
    img_width: int,
    img_height: int,
    orientation: int,
    default_fit_mode: str = "crop",
    faces: list[dict[str, Any]] | None = None,
    preferred_person_ids: list[int] | None = None,
) -> FramingDecision:
    """Compute a full-FOV crop or smart letterbox fallback that keeps faces uncut.

    Never zooms into faces: the crop window always keeps w=1.0 or h=1.0 (maximum
    possible field of view for the panel's aspect ratio) and only slides along the
    overflow axis so every face + headroom fits inside. If the faces physically span
    wider/taller than the maximum crop window, automatically falls back to letterbox
    for that single photo so nobody is cut off.
    """
    norm_default: Literal["crop", "letterbox"] = "letterbox" if default_fit_mode == "letterbox" else "crop"
    if norm_default == "letterbox":
        return FramingDecision(fit_mode="letterbox", crop_box=None, reason="panel_letterbox")

    if img_width <= 0 or img_height <= 0:
        return FramingDecision(fit_mode="crop", crop_box=None, reason="unknown_dimensions")

    target_w, target_h = (
        (DISPLAY_HEIGHT, DISPLAY_WIDTH) if orientation in (90, 270) else (DISPLAY_WIDTH, DISPLAY_HEIGHT)
    )
    src_ar = img_width / img_height
    dst_ar = target_w / target_h

    if abs(src_ar - dst_ar) < 1e-3:
        return FramingDecision(fit_mode="crop", crop_box=None, reason="exact_aspect_match")

    boxes = _select_target_faces(faces or [], preferred_person_ids)
    if not boxes:
        return FramingDecision(fit_mode="crop", crop_box=None, reason="no_faces_center_crop")

    # Compute union of padded face boxes (extra headroom on top so hair/heads stay uncut)
    min_x = 1.0
    max_x = 0.0
    min_y = 1.0
    max_y = 0.0
    for fx, fy, fw, fh in boxes:
        x0 = max(0.0, fx - SIDE_MARGIN_FACTOR * fw)
        x1 = min(1.0, fx + fw + SIDE_MARGIN_FACTOR * fw)
        y0 = max(0.0, fy - HEADROOM_TOP_FACTOR * fh)
        y1 = min(1.0, fy + fh + CHIN_BOTTOM_FACTOR * fh)
        min_x = min(min_x, x0)
        max_x = max(max_x, x1)
        min_y = min(min_y, y0)
        max_y = max(max_y, y1)

    if src_ar > dst_ar:
        # Source is wider than panel -> full height (h=1.0), slide horizontally along x
        crop_w = dst_ar / src_ar
        span_x = max_x - min_x
        if span_x > crop_w + 1e-6:
            return FramingDecision(fit_mode="letterbox", crop_box=None, reason="faces_exceed_crop_width")
        center_x = (1.0 - crop_w) / 2.0
        low = max(0.0, max_x - crop_w)
        high = min(1.0 - crop_w, min_x)
        chosen_x = max(low, min(high, center_x))
        return FramingDecision(
            fit_mode="crop",
            crop_box={"x": round(chosen_x, 5), "y": 0.0, "w": round(crop_w, 5), "h": 1.0},
            reason="face_safe_slide_x",
        )

    # Source is taller than panel -> full width (w=1.0), slide vertically along y
    crop_h = src_ar / dst_ar
    span_y = max_y - min_y
    if span_y > crop_h + 1e-6:
        return FramingDecision(fit_mode="letterbox", crop_box=None, reason="faces_exceed_crop_height")
    center_y = (1.0 - crop_h) / 2.0
    low = max(0.0, max_y - crop_h)
    high = min(1.0 - crop_h, min_y)
    chosen_y = max(low, min(high, center_y))
    return FramingDecision(
        fit_mode="crop",
        crop_box={"x": 0.0, "y": round(chosen_y, 5), "w": 1.0, "h": round(crop_h, 5)},
        reason="face_safe_slide_y",
    )
