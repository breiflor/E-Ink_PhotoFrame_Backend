"""Tests for face-safe full-FOV framing (zero zoom-in, headroom preservation, auto-letterbox)."""

from __future__ import annotations

from backend.face_framing import compute_face_safe_framing


def test_portrait_photo_on_landscape_slides_up_without_zoom() -> None:
    # 900x1200 (AR=0.75) on 800x480 landscape (AR=1.6667) -> full-width crop_h = 0.75 / 1.6667 = 0.45
    # Face near top (y=0.08..0.22): center crop would start at y=0.275 and slice the entire face off!
    decision = compute_face_safe_framing(
        img_width=900,
        img_height=1200,
        orientation=0,
        default_fit_mode="crop",
        faces=[{"person_id": 1, "x": 0.4, "y": 0.08, "w": 0.2, "h": 0.14}],
        preferred_person_ids=[1],
    )
    assert decision.fit_mode == "crop"
    assert decision.crop_box is not None
    # Full width preserved (never zooms in!)
    assert decision.crop_box["w"] == 1.0
    assert abs(decision.crop_box["h"] - 0.45) < 1e-4
    # Slid up to include top headroom (0.08 - 0.35*0.14 = 0.031)
    assert decision.crop_box["y"] <= 0.032
    assert decision.crop_box["y"] + decision.crop_box["h"] >= 0.22 + 0.2 * 0.14


def test_portrait_photo_with_spread_faces_auto_letterboxes() -> None:
    # Two faces spanning y=0.08 to y=0.80 -> span > 0.45 max full-FOV crop height -> auto-letterbox!
    decision = compute_face_safe_framing(
        img_width=900,
        img_height=1200,
        orientation=0,
        default_fit_mode="crop",
        faces=[
            {"person_id": 1, "x": 0.3, "y": 0.08, "w": 0.18, "h": 0.14},
            {"person_id": 2, "x": 0.5, "y": 0.65, "w": 0.18, "h": 0.14},
        ],
        preferred_person_ids=[1, 2],
    )
    assert decision.fit_mode == "letterbox"
    assert decision.crop_box is None
    assert decision.reason == "faces_exceed_crop_height"


def test_wide_photo_slides_horizontally_without_zoom() -> None:
    # 2000x600 (AR=3.3333) on 800x480 (AR=1.6667) -> full-height crop_w = 0.5
    # Face on far left (x=0.05..0.15) -> slides left so face isn't cut off
    decision = compute_face_safe_framing(
        img_width=2000,
        img_height=600,
        orientation=0,
        default_fit_mode="crop",
        faces=[{"person_id": 5, "x": 0.05, "y": 0.2, "w": 0.1, "h": 0.2}],
    )
    assert decision.fit_mode == "crop"
    assert decision.crop_box is not None
    assert decision.crop_box["h"] == 1.0
    assert abs(decision.crop_box["w"] - 0.5) < 1e-4
    assert decision.crop_box["x"] <= 0.036


def test_landscape_photo_on_portrait_panel_spread_faces_auto_letterboxes() -> None:
    # 1200x800 (AR=1.5) on 480x800 portrait (AR=0.6) -> max crop_w = 0.4
    # Two people on left and right sides -> span_x > 0.4 -> auto-letterbox
    decision = compute_face_safe_framing(
        img_width=1200,
        img_height=800,
        orientation=90,
        default_fit_mode="crop",
        faces=[
            {"person_id": 1, "x": 0.1, "y": 0.2, "w": 0.12, "h": 0.18},
            {"person_id": 2, "x": 0.72, "y": 0.2, "w": 0.12, "h": 0.18},
        ],
    )
    assert decision.fit_mode == "letterbox"
    assert decision.crop_box is None
    assert decision.reason == "faces_exceed_crop_width"


def test_prefers_selected_family_members_over_bystanders() -> None:
    # Selected person (id=1) is at top; bystander (id=99) is at bottom.
    # Should keep selected person cleanly inside crop without triggering letterbox for bystander.
    decision = compute_face_safe_framing(
        img_width=900,
        img_height=1200,
        orientation=0,
        default_fit_mode="crop",
        faces=[
            {"person_id": 1, "x": 0.4, "y": 0.1, "w": 0.15, "h": 0.12},
            {"person_id": 99, "x": 0.4, "y": 0.8, "w": 0.15, "h": 0.12},
        ],
        preferred_person_ids=[1],
    )
    assert decision.fit_mode == "crop"
    assert decision.crop_box is not None
    assert decision.crop_box["w"] == 1.0


def test_respects_panel_explicit_letterbox_mode() -> None:
    decision = compute_face_safe_framing(
        img_width=900,
        img_height=1200,
        orientation=0,
        default_fit_mode="letterbox",
        faces=[{"person_id": 1, "x": 0.4, "y": 0.1, "w": 0.15, "h": 0.12}],
    )
    assert decision.fit_mode == "letterbox"
    assert decision.crop_box is None
