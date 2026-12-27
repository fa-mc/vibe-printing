"""Vision rectification, deterministic local CV scoring, and diagnostic contact sheet for Phase 2 calibration.

Uses pure NumPy + Pillow (no OpenCV requirement) to:
  1. Perspective-rectify camera or phone photos of a calibration plate using 4 corner fiducials
     (explicit normalized corners or automatic denoised outer-fiducial quad detection).
  2. Score each Flow Ratio chip (surface roughness, cross-line striping, dark gaps, perimeter lip, glare).
  3. Score each Pressure Advance (K) chevron apex (with local apex refinement, outer bulge/overshoot,
     apex pinch/void, and uniformity).
  4. Render an annotated diagnostic contact sheet for user & VLM verification before preset mutation.
"""

from __future__ import annotations

import math
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from . import calibration, camera, monitor_cv
from .config import Settings

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageOps

    HAS_CV = True
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    HAS_CV = False

RECTIFIED_PX_PER_MM = 8.0
PA_CROP_PAD_MM = 1.4  # Strictly < half of pa_gap_y (3.6 mm) so adjacent chevrons never overlap


def _atomic_save_jpeg(img: "Image.Image", out_path: Path, *, quality: int = 92) -> str:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(out_path.parent), prefix=f".{out_path.stem}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            img.save(fh, format="JPEG", quality=quality)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return str(out_path.resolve())


def _solve_perspective_coeffs(
    dst_pts: list[tuple[float, float]],
    src_pts: list[tuple[float, float]],
) -> tuple[float, ...]:
    """Solve 8-DOF perspective coefficients mapping destination (x, y) -> source (u, v) for PIL.Image.transform."""
    rows: list[list[float]] = []
    rhs: list[float] = []
    for (x, y), (u, v) in zip(dst_pts, src_pts):
        rows.append([x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y])
        rhs.append(u)
        rows.append([0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y])
        rhs.append(v)
    a_mat = np.asarray(rows, dtype=np.float64)
    b_vec = np.asarray(rhs, dtype=np.float64)
    if np.linalg.matrix_rank(a_mat) < 8:
        raise ValueError("Degenerate perspective corners: matrix is rank-deficient (collinear or duplicate points).")
    cond = float(np.linalg.cond(a_mat))
    if not math.isfinite(cond) or cond > 1e10:
        raise ValueError(f"Degenerate perspective corners: ill-conditioned homography (cond={cond:.2e}).")
    coeffs, *_ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    result = tuple(float(c) for c in coeffs)
    if not all(math.isfinite(c) for c in result):
        raise ValueError("Non-finite perspective homography solution.")
    return result


def _quad_area(pts: list[tuple[float, float]]) -> float:
    area = 0.0
    for i in range(4):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % 4]
        area += x1 * y2 - x2 * y1
    return 0.5 * abs(area)


def _is_strictly_convex_cw(pts: list[tuple[float, float]]) -> bool:
    """Verify 4 points form a strictly convex clockwise quad in image coords (Y-down: TL -> TR -> BR -> BL)."""
    for i in range(4):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % 4]
        x2, y2 = pts[(i + 2) % 4]
        # In Y-down image coords, CW turn has positive 2D cross product (e1 x e2 > 0)
        cross = (x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)
        if cross <= 1.0:
            return False
    return True


def _validate_corners_norm(corners: list[list[float]], width: int, height: int) -> list[tuple[float, float]]:
    if not isinstance(corners, list) or len(corners) != 4:
        raise ValueError("plate_corners_norm must be 4 [x, y] points in TL, TR, BR, BL order.")
    pts: list[tuple[float, float]] = []
    for pt in corners:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"Invalid corner point: {pt!r}")
        nx, ny = float(pt[0]), float(pt[1])
        if not (math.isfinite(nx) and math.isfinite(ny) and 0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
            raise ValueError(f"Corner point {pt!r} must have normalized coordinates in [0.0, 1.0].")
        pts.append((nx * width, ny * height))
    if not _is_strictly_convex_cw(pts):
        raise ValueError(
            "plate_corners_norm must form a strictly convex clockwise quad in TL, TR, BR, BL order "
            "(no collinear, duplicate, or swapped corners)."
        )
    if _quad_area(pts) < 0.01 * float(width * height):
        raise ValueError("plate_corners_norm quad area is too small (< 1% of image area).")
    return pts


def _majority_denoise_3x3(mask: "np.ndarray", min_neighbors: int = 4) -> "np.ndarray":
    """Remove isolated single-pixel noise specks while keeping sharp fiducial corners intact."""
    p = np.pad(mask.astype(np.uint8), 1, mode="constant", constant_values=0)
    nbrs = (
        p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
        + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:]
        + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
    )
    return mask & (nbrs >= min_neighbors)


def _detect_plate_corners_auto(
    img_rgb: "Image.Image",
    *,
    camera_source: str,
) -> tuple[list[tuple[float, float]], str, float]:
    """Detect outer quad of the printed calibration plate (TL, TR, BR, BL) with empty-bed & noise rejection."""
    w, h = img_rgb.size
    if camera_source == "bambu_lan":
        roi_box = monitor_cv._roi_crop_box(w, h, monitor_cv.DEFAULT_P1S_ROI_NORM)
    else:
        margin_x = int(w * 0.02)
        margin_y = int(h * 0.02)
        roi_box = (margin_x, margin_y, max(margin_x + 32, w - margin_x), max(margin_y + 32, h - margin_y))

    rx0, ry0, rx1, ry1 = roi_box
    roi_w = max(1, rx1 - rx0)
    roi_h = max(1, ry1 - ry0)

    fallback = [
        (float(rx0), float(ry0)),
        (float(rx1), float(ry0)),
        (float(rx1), float(ry1)),
        (float(rx0), float(ry1)),
    ]

    # Higher resolution grid reduces quantization jitter on corner tips
    sw = min(480, roi_w)
    sh = max(64, int(round(sw * roi_h / max(1, roi_w))))
    gray_small = np.asarray(img_rgb.crop(roi_box).convert("L").resize((sw, sh)), dtype=np.float32)

    border = np.concatenate([
        gray_small[:4, :].ravel(),
        gray_small[-4:, :].ravel(),
        gray_small[:, :4].ravel(),
        gray_small[:, -4:].ravel(),
    ])
    bg_med = float(np.median(border))
    bg_mad = float(np.median(np.abs(border - bg_med)))

    # Pure intensity contrast against bed background (keeps L-fiducial corners sharp without edge halos)
    contrast = np.abs(gray_small - bg_med)
    # Require genuine contrast separation above background noise floor (rejects empty/noisy beds)
    p97_contrast = float(np.percentile(contrast, 97))
    noise_floor = max(16.0, 5.0 * bg_mad + 6.0)
    if p97_contrast < noise_floor:
        return fallback, "fallback_roi", 0.25

    thresh = max(noise_floor, 0.35 * p97_contrast)
    raw_mask = contrast >= thresh
    mask = _majority_denoise_3x3(raw_mask, min_neighbors=4)
    fg_frac = float(np.mean(mask))
    ys, xs = np.nonzero(mask)
    if len(xs) < 80 or fg_frac < 0.015 or fg_frac > 0.72:
        return fallback, "fallback_roi", 0.25

    # Pick exact outer extremal fiducial tips (top/bottom 0.05% after denoising -> eliminates 15-20 px inward bias)
    s_sum = xs.astype(np.float32) + ys.astype(np.float32)
    s_diff = xs.astype(np.float32) - ys.astype(np.float32)

    def _pick_outer_corner(scores: "np.ndarray", pick_high: bool) -> tuple[float, float]:
        q = 99.95 if pick_high else 0.05
        cutoff = float(np.percentile(scores, q))
        sel = scores >= cutoff if pick_high else scores <= cutoff
        cx = float(np.median(xs[sel]))
        cy = float(np.median(ys[sel]))
        return (rx0 + (cx + 0.5) * (roi_w / sw), ry0 + (cy + 0.5) * (roi_h / sh))

    pts = [
        _pick_outer_corner(s_sum, pick_high=False),   # TL: min(x+y)
        _pick_outer_corner(s_diff, pick_high=True),   # TR: max(x-y)
        _pick_outer_corner(s_sum, pick_high=True),    # BR: max(x+y)
        _pick_outer_corner(s_diff, pick_high=False),  # BL: min(x-y)
    ]

    area = _quad_area(pts)
    roi_area = float(roi_w * roi_h)
    if area < 0.06 * roi_area or not _is_strictly_convex_cw(pts):
        return fallback, "fallback_roi", 0.25

    conf = min(0.88, max(0.45, 0.45 + 0.43 * min(1.0, area / (0.65 * roi_area))))
    return pts, "auto_fiducial_quad", round(conf, 3)


def _bed_to_rect_px(
    x_mm: float,
    y_mm: float,
    plate_bounds: dict[str, float],
    px_per_mm: float,
) -> tuple[float, float]:
    px = (x_mm - plate_bounds["x_min"]) * px_per_mm
    py = (plate_bounds["y_max"] - y_mm) * px_per_mm
    return px, py


def _bbox_to_rect_box(
    bbox_mm: dict[str, float],
    plate_bounds: dict[str, float],
    px_per_mm: float,
    img_w: int,
    img_h: int,
    pad_mm: float = 0.0,
) -> tuple[int, int, int, int]:
    x0, y0 = _bed_to_rect_px(bbox_mm["x_min"] - pad_mm, bbox_mm["y_max"] + pad_mm, plate_bounds, px_per_mm)
    x1, y1 = _bed_to_rect_px(bbox_mm["x_max"] + pad_mm, bbox_mm["y_min"] - pad_mm, plate_bounds, px_per_mm)
    ix0 = max(0, min(img_w - 4, int(round(x0))))
    iy0 = max(0, min(img_h - 4, int(round(y0))))
    ix1 = max(ix0 + 4, min(img_w, int(round(x1))))
    iy1 = max(iy0 + 4, min(img_h, int(round(y1))))
    return (ix0, iy0, ix1, iy1)


def _box_blur_3x3(arr: "np.ndarray") -> "np.ndarray":
    p = np.pad(arr, 1, mode="edge")
    return (
        p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
        + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:]
        + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
    ) / 9.0


def _score_flow_chip(chip_img: "Image.Image") -> dict[str, Any]:
    """Compute deterministic surface uniformity & flow-artifact metrics for a single Flow Ratio chip."""
    gray = np.asarray(chip_img.convert("L").resize((96, 96)), dtype=np.float32)
    h, w = gray.shape

    c0, c1 = int(h * 0.18), int(h * 0.82)
    core = gray[c0:c1, c0:c1]

    perim_mask = np.zeros((h, w), dtype=bool)
    p0, p1 = int(h * 0.06), int(h * 0.94)
    perim_mask[p0:p1, p0:p1] = True
    perim_mask[c0:c1, c0:c1] = False

    glare_fraction = float(np.mean(core >= 246.0))

    smooth = _box_blur_3x3(core)
    high_freq = core - smooth
    roughness = float(np.std(high_freq))

    gx = np.abs(np.diff(core, axis=1))
    gy = np.abs(np.diff(core, axis=0))
    gx_m = float(np.mean(gx))
    gy_m = float(np.mean(gy))
    anisotropy = abs(gx_m - gy_m) / (gx_m + gy_m + 1.0)
    core_grad = 0.5 * (gx_m + gy_m)

    med = float(np.median(core))
    mad = float(np.median(np.abs(core - med)))
    gap_thresh = med - max(12.0, 2.2 * mad)
    gap_ratio = float(np.mean(core < gap_thresh))

    full_gx = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
    full_gy = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
    full_grad = 0.5 * (full_gx + full_gy)
    perim_grad = float(np.mean(full_grad[perim_mask]))
    edge_buildup = max(0.0, (perim_grad - core_grad) / (core_grad + 2.5))

    rough_pen = min(1.0, roughness / 18.0)
    aniso_pen = min(1.0, anisotropy / 0.45)
    gap_pen = min(1.0, gap_ratio / 0.18)
    lip_pen = min(1.0, edge_buildup / 1.4)
    glare_pen = min(0.35, glare_fraction * 0.8)

    raw_quality = 1.0 - (0.38 * rough_pen + 0.18 * aniso_pen + 0.24 * gap_pen + 0.20 * lip_pen) - glare_pen
    quality = round(max(0.0, min(1.0, raw_quality)), 4)

    if glare_fraction > 0.20:
        hint = "glare_uncertain"
    elif gap_ratio > 0.08 and edge_buildup < 0.45:
        hint = "under_extruded"
    elif edge_buildup > 0.55 or (roughness > 12.0 and gap_ratio < 0.04):
        hint = "over_extruded"
    else:
        hint = "smooth_candidate"

    return {
        "quality_score": quality,
        "hint": hint,
        "surface_roughness": round(roughness, 2),
        "directional_anisotropy": round(anisotropy, 3),
        "gap_ratio": round(gap_ratio, 4),
        "edge_buildup": round(edge_buildup, 3),
        "glare_fraction": round(glare_fraction, 4),
        "core_luma_mean": round(float(np.mean(core)), 1),
    }


def _refine_chevron_apex(
    fg: "np.ndarray",
    nom_ax: float,
    nom_ay: float,
    px_per_mm: float,
) -> tuple[int, int]:
    """Refine chevron outer apex slightly using straight-leg intersection to tolerate sub-mm rectification jitter."""
    h, w = fg.shape
    ax = max(4, min(w - 5, int(round(nom_ax))))
    ay = max(4, min(h - 5, int(round(nom_ay))))
    # Estimate horizontal symmetry center from lower straight-leg band (robust against apex bulge or pinch)
    band_y0 = min(h - 2, max(0, int(round(ay + 3.0 * px_per_mm))))
    band_y1 = min(h, max(band_y0 + 2, int(round(ay + 6.5 * px_per_mm))))
    band = fg[band_y0:band_y1, :]
    _, bxs = np.nonzero(band)
    if len(bxs) >= 12:
        cand_ax = int(round(float(np.median(bxs))))
        if abs(cand_ax - ax) <= int(round(2.0 * px_per_mm)):
            ax = max(4, min(w - 5, cand_ax))
    return ax, ay


def _score_pa_chevron(
    chev_img: "Image.Image",
    *,
    apex_rel_x: float,
    apex_rel_y: float,
    px_per_mm: float,
) -> dict[str, Any]:
    """Score a 90-degree V-chevron apex for corner bulge (K too low) vs pinch/void (K too high)."""
    gray = np.asarray(chev_img.convert("L"), dtype=np.float32)
    h, w = gray.shape
    if h < 16 or w < 16:
        return {
            "quality_score": 0.0,
            "hint": "crop_too_small",
            "apex_bulge": 0.0,
            "apex_void": 0.0,
            "width_uniformity": 0.0,
            "glare_fraction": 0.0,
        }

    border = np.concatenate([
        gray[:2, :].ravel(),
        gray[-2:, :].ravel(),
        gray[:, :2].ravel(),
        gray[:, -2:].ravel(),
    ])
    bg = float(np.median(border))
    contrast = np.abs(gray - bg)
    fg_thresh = max(12.0, float(np.percentile(contrast, 70)) * 0.55)
    fg = contrast >= fg_thresh
    glare_fraction = float(np.mean(gray >= 246.0))

    r_mm = max(2.0, px_per_mm)
    ax, ay = _refine_chevron_apex(fg, apex_rel_x, apex_rel_y, r_mm)

    # Outer overshoot zone immediately ABOVE the ideal 90-degree outer apex (y < ay)
    oy0 = max(0, int(round(ay - 1.35 * r_mm)))
    oy1 = max(oy0 + 1, int(round(ay - 0.2 * r_mm)))
    ox0 = max(0, int(round(ax - 1.6 * r_mm)))
    ox1 = min(w, int(round(ax + 1.6 * r_mm)))
    apex_bulge = float(np.mean(fg[oy0:oy1, ox0:ox1]))

    # Ideal apex body zone immediately BELOW outer apex (should be solid filament)
    iy0 = max(0, int(round(ay + 0.25 * r_mm)))
    iy1 = min(h, max(iy0 + 1, int(round(ay + 2.0 * r_mm))))
    ix0 = max(0, int(round(ax - 1.1 * r_mm)))
    ix1 = min(w, max(ix0 + 1, int(round(ax + 1.1 * r_mm))))
    apex_fill = float(np.mean(fg[iy0:iy1, ix0:ix1]))

    # Straight leg reference zones (~4-7 mm down-left and down-right along 45 deg legs)
    leg_samples: list[float] = []
    for sign in (-1.0, 1.0):
        lx = int(round(ax + sign * 4.5 * r_mm))
        ly = int(round(ay + 4.5 * r_mm))
        ly0, ly1 = max(0, ly - int(r_mm)), min(h, ly + int(r_mm))
        lx0, lx1 = max(0, lx - int(r_mm)), min(w, lx + int(r_mm))
        if ly1 > ly0 and lx1 > lx0:
            leg_samples.append(float(np.mean(fg[ly0:ly1, lx0:lx1])))
    leg_fill = float(np.mean(leg_samples)) if leg_samples else 0.5

    apex_void = max(0.0, (leg_fill - apex_fill) / max(leg_fill, 0.2))
    width_uniformity = max(0.0, 1.0 - abs(apex_fill - leg_fill) / max(leg_fill, 0.2))

    bulge_pen = min(1.0, apex_bulge / 0.40)
    void_pen = min(1.0, apex_void / 0.45)
    unif_pen = 1.0 - width_uniformity
    glare_pen = min(0.25, glare_fraction * 0.6)

    quality = round(max(0.0, min(1.0, 1.0 - (0.42 * bulge_pen + 0.40 * void_pen + 0.18 * unif_pen) - glare_pen)), 4)

    if glare_fraction > 0.25:
        hint = "glare_uncertain"
    elif apex_bulge > 0.16 and apex_bulge > apex_void:
        hint = "k_too_low"
    elif apex_void > 0.22:
        hint = "k_too_high"
    else:
        hint = "sharp_candidate"

    return {
        "quality_score": quality,
        "hint": hint,
        "apex_bulge": round(apex_bulge, 4),
        "apex_void": round(apex_void, 4),
        "width_uniformity": round(width_uniformity, 3),
        "glare_fraction": round(glare_fraction, 4),
    }


def _render_contact_sheet(
    out_path: Path,
    rectified: "Image.Image",
    manifest: dict[str, Any],
    flow_results: list[dict[str, Any]],
    pa_results: list[dict[str, Any]],
    *,
    best_flow_id: str | None,
    best_pa_id: str | None,
    hud_text: str,
    px_per_mm: float,
) -> str:
    """Render an annotated diagnostic JPEG contact sheet for user & VLM verification."""
    pb = manifest["plate_bounds_mm"]
    rw, rh = rectified.size

    overview = rectified.copy()
    draw_ov = ImageDraw.Draw(overview)
    for item in flow_results:
        box = _bbox_to_rect_box(item["bbox_mm"], pb, px_per_mm, rw, rh)
        is_best = item["id"] == best_flow_id
        color = (50, 235, 120) if is_best else (90, 175, 255)
        draw_ov.rectangle(box, outline=color, width=3 if is_best else 2)
        draw_ov.rectangle([box[0], box[1], min(rw, box[0] + 68), min(rh, box[1] + 16)], fill=(12, 16, 22))
        draw_ov.text((box[0] + 3, box[1] + 2), item["label"], fill=color)

    for item in pa_results:
        box = _bbox_to_rect_box(item["bbox_mm"], pb, px_per_mm, rw, rh, pad_mm=1.0)
        is_best = item["id"] == best_pa_id
        color = (50, 235, 120) if is_best else (255, 185, 70)
        draw_ov.rectangle(box, outline=color, width=3 if is_best else 2)
        draw_ov.rectangle([box[0], box[1], min(rw, box[0] + 66), min(rh, box[1] + 15)], fill=(12, 16, 22))
        draw_ov.text((box[0] + 3, box[1] + 2), item["label"], fill=color)

    sheet_w = 1080
    hud_h = 32
    ov_h = 300
    tile_w, tile_h = 148, 136
    tile_pad = 6
    cols = max(1, (sheet_w - 16) // (tile_w + tile_pad))

    flow_rows = math.ceil(len(flow_results) / cols) if flow_results else 0
    pa_rows = math.ceil(len(pa_results) / cols) if pa_results else 0
    sec_hdr_h = 24

    total_h = hud_h + ov_h + 12
    if flow_rows:
        total_h += sec_hdr_h + flow_rows * (tile_h + tile_pad) + 8
    if pa_rows:
        total_h += sec_hdr_h + pa_rows * (tile_h + tile_pad) + 8

    canvas = Image.new("RGB", (sheet_w, total_h), (14, 17, 22))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, sheet_w, hud_h], fill=(24, 30, 40))
    draw.text((10, 9), hud_text[:145], fill=(235, 240, 246))

    fitted_ov = ImageOps.contain(overview, (sheet_w - 20, ov_h - 8))
    canvas.paste(fitted_ov, ((sheet_w - fitted_ov.width) // 2, hud_h + 4))
    cur_y = hud_h + ov_h + 10

    def _draw_gallery(title: str, items: list[dict[str, Any]], best_id: str | None, is_pa: bool) -> None:
        nonlocal cur_y
        draw.rectangle([0, cur_y, sheet_w, cur_y + sec_hdr_h], fill=(28, 34, 44))
        draw.text((10, cur_y + 5), title, fill=(220, 230, 242))
        cur_y += sec_hdr_h + 4
        for idx, item in enumerate(items):
            r = idx // cols
            c = idx % cols
            tx = 8 + c * (tile_w + tile_pad)
            ty = cur_y + r * (tile_h + tile_pad)
            box = _bbox_to_rect_box(item["bbox_mm"], pb, px_per_mm, rw, rh, pad_mm=PA_CROP_PAD_MM if is_pa else 0.0)
            crop = rectified.crop(box)
            crop_vis = ImageOps.autocontrast(crop, cutoff=1)
            fitted = ImageOps.contain(crop_vis, (tile_w - 6, tile_h - 32))
            tile = Image.new("RGB", (tile_w, tile_h), (20, 24, 30))
            tile.paste(fitted, ((tile_w - fitted.width) // 2, 28 + ((tile_h - 32) - fitted.height) // 2))
            td = ImageDraw.Draw(tile)
            is_best = item["id"] == best_id
            border_col = (50, 235, 120) if is_best else (70, 82, 98)
            td.rectangle([0, 0, tile_w - 1, tile_h - 1], outline=border_col, width=3 if is_best else 1)
            td.rectangle([1, 1, tile_w - 2, 26], fill=(16, 20, 26))
            top_txt = f"{'*' if is_best else ''} {item['label']} ({item['quality_score']:.2f})"
            sub_txt = (
                f"flow={item['effective_flow_ratio']:.3f}"
                if not is_pa
                else f"b={item['apex_bulge']:.2f} v={item['apex_void']:.2f}"
            )
            td.text((5, 3), top_txt[:22], fill=(80, 245, 140) if is_best else (235, 240, 245))
            td.text((5, 14), sub_txt[:22], fill=(175, 188, 204))
            canvas.paste(tile, (tx, ty))
        cur_y += math.ceil(len(items) / cols) * (tile_h + tile_pad) + 6

    if flow_results:
        _draw_gallery("FLOW RATIO CHIPS (higher score = smoother top surface, fewer gaps & perimeter lip)", flow_results, best_flow_id, False)
    if pa_results:
        _draw_gallery("PRESSURE ADVANCE (K) CHEVRONS (higher score = sharpest 90-deg corner, no bulge/pinch)", pa_results, best_pa_id, True)

    return _atomic_save_jpeg(canvas, out_path, quality=92)


def analyze_calibration_capture(
    settings: Settings,
    *,
    sliced_file: str | None = None,
    manifest_path: str | None = None,
    camera_source: str = "auto",
    image_path: str | None = None,
    camera_url: str | None = None,
    usb_index: int = 0,
    ensure_light: bool = True,
    plate_corners_norm: list[list[float]] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Capture or load a photo of a printed calibration plate, score all chips/chevrons, and build a contact sheet."""
    manifest = calibration.load_calibration_manifest(
        settings,
        sliced_file=sliced_file,
        manifest_path=manifest_path,
    )
    cal_id = str(manifest.get("calibration_id") or f"cal-{time.strftime('%Y%m%d-%H%M%S')}")
    out_dir = (settings.output_dir / "calibration" / cal_id / "analysis").resolve()

    capture = camera.capture_surface_image(
        settings,
        out_dir,
        source=camera_source,
        image_path=image_path,
        camera_url=camera_url,
        usb_index=usb_index,
        ensure_light=ensure_light,
        timeout=timeout,
        prefix="plate",
    )

    if not HAS_CV:
        return {
            "calibration_id": cal_id,
            "cv_available": False,
            "capture": capture.to_dict(),
            "contact_sheet_path": capture.path,
            "rectified_path": None,
            "rectification": {"method": "none", "confidence": 0.0},
            "flow_results": [],
            "pa_results": [],
            "cv_recommendation": {},
            "warnings": ["Pillow/NumPy not installed (pip install -e '.[monitor]'); skipping local CV scoring."],
            "vlm_prompt_hint": (
                "Inspect the captured calibration plate photo directly and pick the smoothest Flow Ratio chip "
                "and sharpest 90-degree Pressure Advance chevron."
            ),
        }

    pb = manifest["plate_bounds_mm"]
    plate_w_mm = max(10.0, float(pb["x_max"]) - float(pb["x_min"]))
    plate_h_mm = max(10.0, float(pb["y_max"]) - float(pb["y_min"]))
    px_per_mm = RECTIFIED_PX_PER_MM
    out_w = max(160, int(round(plate_w_mm * px_per_mm)))
    out_h = max(160, int(round(plate_h_mm * px_per_mm)))

    warnings: list[str] = list(capture.notes)
    with Image.open(capture.path) as raw_im:
        rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
        rw, rh = rgb.size
        if plate_corners_norm is not None:
            src_pts = _validate_corners_norm(plate_corners_norm, rw, rh)
            rect_method = "explicit_corners"
            rect_conf = 0.98
        else:
            src_pts, rect_method, rect_conf = _detect_plate_corners_auto(rgb, camera_source=capture.source)
            if rect_method == "fallback_roi":
                warnings.append(
                    "Automatic corner fiducial quad detection fell back to the full bed ROI. "
                    "Inspect the contact sheet alignment and pass plate_corners_norm if crops are offset."
                )

        dst_pts = [(0.0, 0.0), (float(out_w), 0.0), (float(out_w), float(out_h)), (0.0, float(out_h))]
        coeffs = _solve_perspective_coeffs(dst_pts, src_pts)
        rectified = rgb.transform((out_w, out_h), Image.Transform.PERSPECTIVE, coeffs, resample=Image.Resampling.BICUBIC)

    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"
    rect_path = _atomic_save_jpeg(rectified, (out_dir / f"rectified_{stamp}.jpg").resolve(), quality=92)

    flow_results: list[dict[str, Any]] = []
    for chip in manifest.get("flow_chips") or []:
        box = _bbox_to_rect_box(chip["bbox_mm"], pb, px_per_mm, out_w, out_h)
        metrics = _score_flow_chip(rectified.crop(box))
        flow_results.append({
            "id": chip["id"],
            "index": chip["index"],
            "label": chip["label"],
            "delta": chip["delta"],
            "effective_flow_ratio": chip["effective_flow_ratio"],
            "bbox_mm": chip["bbox_mm"],
            **metrics,
        })

    pa_results: list[dict[str, Any]] = []
    for chev in manifest.get("pa_chevrons") or []:
        box = _bbox_to_rect_box(chev["bbox_mm"], pb, px_per_mm, out_w, out_h, pad_mm=PA_CROP_PAD_MM)
        ap_px, ap_py = _bed_to_rect_px(chev["apex_mm"]["x"], chev["apex_mm"]["y"], pb, px_per_mm)
        metrics = _score_pa_chevron(
            rectified.crop(box),
            apex_rel_x=ap_px - box[0],
            apex_rel_y=ap_py - box[1],
            px_per_mm=px_per_mm,
        )
        pa_results.append({
            "id": chev["id"],
            "index": chev["index"],
            "label": chev["label"],
            "k_value": chev["k_value"],
            "apex_mm": chev["apex_mm"],
            "bbox_mm": chev["bbox_mm"],
            **metrics,
        })

    def _rank_candidates(items: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, float]:
        if not items:
            return None, 0.0
        ranked = sorted(items, key=lambda x: (-x["quality_score"], abs(float(x.get("delta", 0.0)))))
        best = ranked[0]
        second = ranked[1] if len(ranked) > 1 else None
        margin = (best["quality_score"] - second["quality_score"]) if second else 0.2
        conf = max(0.1, min(0.95, rect_conf * (0.45 + 0.55 * best["quality_score"]) + min(0.15, margin)))
        return best, round(conf, 3)

    best_flow, flow_conf = _rank_candidates(flow_results)
    best_pa, pa_conf = _rank_candidates(pa_results)

    glare_warning = any(r.get("glare_fraction", 0.0) > 0.20 for r in flow_results + pa_results)
    if glare_warning:
        warnings.append(
            "High specular glare detected on one or more calibration tiles (glossy/silk filament or direct LED). "
            "Verify the contact sheet visually or retake under low-angle grazing light."
        )
    dark_low_contrast = bool(flow_results) and all(r.get("core_luma_mean", 128.0) < 45.0 for r in flow_results)
    if dark_low_contrast:
        warnings.append(
            "Dark/matte filament low-contrast surface detected (mean luma < 45). "
            "Use bright grazing-angle lighting or visually inspect the physical chips before confirming."
        )
    if capture.source == "bambu_lan":
        warnings.append(
            "Captured via built-in P1S 720p corner camera: visually verify the contact sheet (or retake a close-up "
            "phone photo under angled lighting) before confirming preset changes."
        )

    hud_parts = [f"CAL {cal_id}", str(manifest.get("filament", "")), f"src={capture.source}"]
    if best_flow:
        hud_parts.append(f"CV Flow={best_flow['label']} ({best_flow['effective_flow_ratio']:.4f})")
    if best_pa:
        hud_parts.append(f"CV PA={best_pa['label']}")
    hud_text = " | ".join(hud_parts)

    sheet_path = _render_contact_sheet(
        (out_dir / f"contact_sheet_{stamp}.jpg").resolve(),
        rectified,
        manifest,
        flow_results,
        pa_results,
        best_flow_id=best_flow["id"] if best_flow else None,
        best_pa_id=best_pa["id"] if best_pa else None,
        hud_text=hud_text,
        px_per_mm=px_per_mm,
    )

    cv_rec: dict[str, Any] = {
        "filament": manifest.get("filament"),
        "nozzle_diameter_mm": manifest.get("nozzle_diameter_mm"),
        "baseline_flow_ratio": manifest.get("baseline_flow_ratio"),
        "recommended_flow_delta": best_flow["delta"] if best_flow else None,
        "recommended_flow_ratio": best_flow["effective_flow_ratio"] if best_flow else None,
        "flow_confidence": flow_conf if best_flow else None,
        "recommended_pressure_advance": best_pa["k_value"] if best_pa else None,
        "pa_confidence": pa_conf if best_pa else None,
        "glare_warning": glare_warning,
        "dark_low_contrast": dark_low_contrast,
        "top_flow_candidates": [
            {"id": r["id"], "label": r["label"], "effective_flow_ratio": r["effective_flow_ratio"], "score": r["quality_score"], "hint": r["hint"]}
            for r in sorted(flow_results, key=lambda x: -x["quality_score"])[:3]
        ],
        "top_pa_candidates": [
            {"id": r["id"], "label": r["label"], "k_value": r["k_value"], "score": r["quality_score"], "hint": r["hint"]}
            for r in sorted(pa_results, key=lambda x: -x["quality_score"])[:3]
        ],
    }

    return {
        "calibration_id": cal_id,
        "cv_available": True,
        "capture": capture.to_dict(),
        "contact_sheet_path": sheet_path,
        "rectified_path": rect_path,
        "rectification": {
            "method": rect_method,
            "confidence": rect_conf,
            "corners_norm": [[round(x / max(1, rw), 4), round(y / max(1, rh), 4)] for x, y in src_pts],
            "rectified_size": [out_w, out_h],
            "px_per_mm": px_per_mm,
        },
        "flow_results": flow_results,
        "pa_results": pa_results,
        "cv_recommendation": cv_rec,
        "warnings": warnings,
        "vlm_prompt_hint": (
            "Open contact_sheet_path to visually verify: (1) confirm the green ROI boxes align with the chips & chevrons, "
            "(2) pick the Flow Ratio chip with the smoothest monotonic top surface (no inter-line gaps and no raised edge ridge), "
            "(3) pick the Pressure Advance chevron with the crispest 90-degree corner (no outer blob and no pinched gap). "
            "Reject glare artifacts and confirm values with the user before calling apply_calibration_result(..., user_confirmed=True)."
        ),
        "next_step": "Inspect contact_sheet_path, confirm chosen flow_ratio / pressure_advance with the user, then call apply_calibration_result(..., user_confirmed=True).",
    }
