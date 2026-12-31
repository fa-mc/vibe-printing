"""Lightweight local CV pre-filter and 4-panel diagnostic contact sheet builder.

Optional dependencies: `pillow` and `numpy` (`pip install -e ".[monitor]"`).
Degrades gracefully to raw JPEG pass-through when those optional packages are absent.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageOps

    HAS_CV = True
except ImportError:  # pragma: no cover - exercised via unit test monkeypatch
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    HAS_CV = False

# Default normalized bed ROI polygon calibrated for the Bambu Lab P1S 1280x720 corner camera.
# Excludes top ~34% gantry/X-rod/toolhead body while covering full 256x256 plate width down to front edge.
DEFAULT_P1S_ROI_NORM: list[list[float]] = [
    [0.05, 0.34],
    [0.95, 0.34],
    [0.96, 0.95],
    [0.04, 0.95],
]

DARK_FRAME_LUMA_THRESHOLD = 22.0


def load_roi_polygon_norm(roi_config_path: Path | None = None) -> list[list[float]]:
    """Load optional normalized ROI polygon from JSON, falling back to the P1S default."""
    if roi_config_path and roi_config_path.is_file():
        try:
            data = json.loads(roi_config_path.read_text(encoding="utf-8"))
            poly = data.get("polygon_norm")
            if isinstance(poly, list) and len(poly) >= 3:
                cleaned = [[float(pt[0]), float(pt[1])] for pt in poly if isinstance(pt, (list, tuple)) and len(pt) == 2]
                if len(cleaned) >= 3:
                    return cleaned
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    return [list(pt) for pt in DEFAULT_P1S_ROI_NORM]


def _roi_crop_box(width: int, height: int, poly_norm: list[list[float]]) -> tuple[int, int, int, int]:
    xs = [max(0.0, min(1.0, p[0])) * width for p in poly_norm]
    ys = [max(0.0, min(1.0, p[1])) * height for p in poly_norm]
    x0 = max(0, int(min(xs)))
    y0 = max(0, int(min(ys)))
    x1 = min(width, max(x0 + 16, int(max(xs))))
    y1 = min(height, max(y0 + 16, int(max(ys))))
    return (x0, y0, x1, y1)


def _edge_energy(gray: "np.ndarray") -> float:
    gx = np.abs(gray[:, 1:] - gray[:, :-1])
    gy = np.abs(gray[1:, :] - gray[:-1, :])
    return float(0.5 * (gx.mean() + gy.mean()))


def analyze_frame(
    current_path: Path | str,
    *,
    prev_clean_path: Path | str | None = None,
    roi_config_path: Path | None = None,
    dark_filament: bool = False,
    delta_layers: int | None = None,
) -> dict[str, Any]:
    """Run cheap deterministic frame sanity + prev_clean-relative structural/edge delta.

    CV signals are strictly early Tier-2 vision triggers — never direct pause triggers.
    """
    cur = Path(current_path)
    if not cur.is_file():
        return {
            "cv_available": HAS_CV,
            "usable": False,
            "dark_frame": False,
            "anomaly_score": 0.0,
            "trigger_triage": False,
            "reasons": ["frame_missing"],
        }
    if not HAS_CV:
        return {
            "cv_available": False,
            "usable": True,
            "dark_frame": False,
            "anomaly_score": 0.0,
            "trigger_triage": False,
            "reasons": ["cv_optional_deps_not_installed"],
        }

    poly = load_roi_polygon_norm(roi_config_path)
    try:
        with Image.open(cur) as im_raw:
            im = im_raw.convert("RGB")
            w, h = im.size
            box = _roi_crop_box(w, h, poly)
            roi = im.crop(box).convert("L").resize((320, 180))
            cur_arr = np.asarray(roi, dtype=np.float32)
    except Exception as exc:  # noqa: BLE001
        return {
            "cv_available": True,
            "usable": False,
            "dark_frame": False,
            "anomaly_score": 0.0,
            "trigger_triage": False,
            "reasons": [f"decode_error:{exc}"],
        }

    luma_mean = float(cur_arr.mean())
    luma_p90 = float(np.percentile(cur_arr, 90))
    dark_frame = luma_mean < DARK_FRAME_LUMA_THRESHOLD and luma_p90 < 45.0

    result: dict[str, Any] = {
        "cv_available": True,
        "usable": not dark_frame,
        "dark_frame": dark_frame,
        "luma_mean": round(luma_mean, 1),
        "luma_p90": round(luma_p90, 1),
        "norm_mad": None,
        "edge_surge": None,
        "anomaly_score": 0.0,
        "trigger_triage": False,
        "reasons": ["dark_frame"] if dark_frame else [],
    }
    if dark_frame or not prev_clean_path:
        return result

    prev = Path(prev_clean_path)
    if not prev.is_file():
        return result

    try:
        with Image.open(prev) as prev_raw:
            prev_im = prev_raw.convert("RGB")
            pw, ph = prev_im.size
            pbox = _roi_crop_box(pw, ph, poly)
            prev_roi = prev_im.crop(pbox).convert("L").resize((320, 180))
            prev_arr = np.asarray(prev_roi, dtype=np.float32)
    except Exception:  # noqa: BLE001
        return result

    # Normalize brightness/contrast so minor exposure/LED shifts don't fake anomalies.
    cur_norm = (cur_arr - cur_arr.mean()) / (float(cur_arr.std()) + 1.0)
    prev_norm = (prev_arr - prev_arr.mean()) / (float(prev_arr.std()) + 1.0)
    norm_mad = float(np.mean(np.abs(cur_norm - prev_norm)))

    # Positive surge in fine edge energy often signals spaghetti or sudden loose debris.
    cur_edge = _edge_energy(cur_norm)
    prev_edge = max(_edge_energy(prev_norm), 0.05)
    edge_surge = max(0.0, (cur_edge - prev_edge) / prev_edge)

    mad_thresh = 0.42 if dark_filament else 0.50
    if delta_layers is not None and delta_layers > 10:
        # Relax structural delta modestly for gradual Z growth across many layers;
        # edge_thresh stays strict so spaghetti / loose debris always triggers immediately.
        mad_thresh = min(0.70, mad_thresh + 0.008 * min(delta_layers - 10, 25))
    edge_thresh = 0.28 if dark_filament else 0.35

    mad_score = min(1.0, norm_mad / (mad_thresh * 1.6))
    edge_score = min(1.0, edge_surge / (edge_thresh * 1.6))
    anomaly_score = round(min(1.0, 0.55 * mad_score + 0.45 * edge_score), 3)

    reasons: list[str] = []
    if norm_mad >= mad_thresh:
        reasons.append(f"structural_delta:{norm_mad:.2f}")
    if edge_surge >= edge_thresh:
        reasons.append(f"edge_surge:{edge_surge:.2f}")

    result.update({
        "norm_mad": round(norm_mad, 3),
        "edge_surge": round(edge_surge, 3),
        "anomaly_score": anomaly_score,
        "trigger_triage": bool(reasons),
        "reasons": reasons,
    })
    return result


def _fit_panel(img: "Image.Image", width: int, height: int) -> "Image.Image":
    fitted = ImageOps.contain(img.convert("RGB"), (width, height))
    canvas = Image.new("RGB", (width, height), (18, 20, 24))
    ox = (width - fitted.width) // 2
    oy = (height - fitted.height) // 2
    canvas.paste(fitted, (ox, oy))
    return canvas


def _placeholder_panel(width: int, height: int, title: str) -> "Image.Image":
    canvas = Image.new("RGB", (width, height), (28, 32, 38))
    draw = ImageDraw.Draw(canvas)
    draw.text((16, height // 2 - 8), title, fill=(185, 192, 204))
    return canvas


def _stamp_label(panel: "Image.Image", text: str, bg: tuple[int, int, int] = (14, 18, 24)) -> "Image.Image":
    draw = ImageDraw.Draw(panel)
    bar_w = min(panel.width, max(120, len(text) * 7 + 16))
    draw.rectangle([0, 0, bar_w, 20], fill=bg)
    draw.text((6, 4), text, fill=(240, 244, 248))
    return panel


def build_contact_sheet(
    out_path: Path | str,
    current_path: Path | str,
    *,
    prev_clean_path: Path | str | None = None,
    ref_path: Path | str | None = None,
    hud_text: str = "",
    prev_label: str = "Prev Clean",
    ref_label: str = "Reference",
    roi_config_path: Path | None = None,
) -> str:
    """Stitch a single 1024x576 4-panel composite JPEG for low-token vision inspection.

    Panels:
      [TL: Reference/Baseline] [TR: Prev Clean]
      [BL: Current + ROI]      [BR: Active Bed ROI Zoom]
    Returns *current_path* unchanged if Pillow is not installed.
    """
    cur_p = Path(current_path)
    if not HAS_CV or not cur_p.is_file():
        return str(cur_p.resolve())

    sheet_w, sheet_h = 1024, 576
    hud_h = 28
    pw = sheet_w // 2
    ph = (sheet_h - hud_h) // 2
    poly = load_roi_polygon_norm(roi_config_path)

    with Image.open(cur_p) as cur_raw:
        cur_rgb = cur_raw.convert("RGB")
        cw, ch = cur_rgb.size
        roi_box = _roi_crop_box(cw, ch, poly)

        # Panel 3 (BL): Current frame with subtle green ROI guide
        cur_overlay = cur_rgb.copy()
        draw_ov = ImageDraw.Draw(cur_overlay)
        pts = [(int(p[0] * cw), int(p[1] * ch)) for p in poly]
        if len(pts) >= 3:
            draw_ov.polygon(pts, outline=(60, 220, 120), width=2)
        p_bl = _stamp_label(_fit_panel(cur_overlay, pw, ph), "Current (ROI outlined)")

        # Panel 4 (BR): Tight zoomed bed ROI crop
        roi_zoom = cur_rgb.crop(roi_box)
        p_br = _stamp_label(_fit_panel(roi_zoom, pw, ph), "Bed ROI Zoom")

    # Panel 1 (TL): Reference render or empty-bed baseline
    if ref_path and Path(ref_path).is_file():
        try:
            with Image.open(ref_path) as ref_im:
                p_tl = _stamp_label(_fit_panel(ref_im, pw, ph), ref_label)
        except Exception:  # noqa: BLE001
            p_tl = _placeholder_panel(pw, ph, f"{ref_label} (unreadable)")
    else:
        p_tl = _placeholder_panel(pw, ph, "No Reference / Baseline Yet")

    # Panel 2 (TR): Previous clean frame
    if prev_clean_path and Path(prev_clean_path).is_file():
        try:
            with Image.open(prev_clean_path) as prev_im:
                p_tr = _stamp_label(_fit_panel(prev_im, pw, ph), prev_label)
        except Exception:  # noqa: BLE001
            p_tr = _placeholder_panel(pw, ph, f"{prev_label} (unreadable)")
    else:
        p_tr = _placeholder_panel(pw, ph, "No Previous Clean Frame Yet")

    sheet = Image.new("RGB", (sheet_w, sheet_h), (12, 14, 18))
    draw_hud = ImageDraw.Draw(sheet)
    draw_hud.rectangle([0, 0, sheet_w, hud_h], fill=(20, 26, 36))
    draw_hud.text((10, 7), (hud_text or "P1S Print Monitor")[:140], fill=(242, 246, 252))

    sheet.paste(p_tl, (0, hud_h))
    sheet.paste(p_tr, (pw, hud_h))
    sheet.paste(p_bl, (0, hud_h + ph))
    sheet.paste(p_br, (pw, hud_h + ph))

    # Crisp 2px panel dividers
    draw_hud.line([(pw, hud_h), (pw, sheet_h)], fill=(65, 75, 90), width=2)
    draw_hud.line([(0, hud_h + ph), (sheet_w, hud_h + ph)], fill=(65, 75, 90), width=2)

    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    sheet.save(tmp, format="JPEG", quality=82, optimize=True)
    tmp.replace(dst)
    return str(dst.resolve())
