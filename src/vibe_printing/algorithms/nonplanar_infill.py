"""Bounded non-planar sinusoidal Z modulation for internal solid/sparse infill paths."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

_Z_HEIGHT_RE = re.compile(r"^; Z_HEIGHT:\s*([\d.]+)\s*$")
_FEATURE_RE = re.compile(r"^; FEATURE:\s*(.+?)\s*$")
_MOVE_RE = re.compile(r"^(G1\b)(.*)$")
_NUM_RE = {axis: re.compile(rf"\b{axis}(-?[\d.]+)") for axis in ("X", "Y", "Z", "E", "F")}

TARGET_FEATURES = {"Internal solid infill", "Sparse infill"}


@dataclass
class NonPlanarStats:
    modified_layers: int
    modulated_moves: int
    amplitude_mm: float
    wavelength_mm: float


def apply_nonplanar_infill(
    gcode: str,
    *,
    amplitude_mm: float = 0.12,
    wavelength_mm: float = 8.0,
    extrusion_multiplier: float = 1.03,
    start_layer: int = 3,
    max_segment_mm: float = 1.5,
) -> tuple[str, NonPlanarStats]:
    """Subdivide long infill G1 moves and apply bounded sinusoidal Z waves.

    Kept strictly <= 0.25mm amplitude by default to remain well within enclosed
    CoreXY (e.g. Bambu P1S) nozzle/duct clearance tolerances.
    """
    if not 0.02 <= amplitude_mm <= 0.25:
        raise ValueError("amplitude_mm must be between 0.02 and 0.25 for safe enclosed-toolhead clearance")
    if wavelength_mm <= 0.5 or max_segment_mm <= 0.2:
        raise ValueError("wavelength_mm must be > 0.5 and max_segment_mm > 0.2")
    if "M82" in gcode and "M83" not in gcode:
        raise ValueError("nonplanar_infill requires relative extrusion (M83).")

    lines = gcode.splitlines()
    layer_starts = [i for i, ln in enumerate(lines) if ln.strip() == "; CHANGE_LAYER"]
    if not layer_starts:
        raise ValueError("No '; CHANGE_LAYER' markers found in G-code.")

    out: list[str] = list(lines[: layer_starts[0]])
    cur_x = 0.0
    cur_y = 0.0
    modified_layers = 0
    modulated_moves = 0

    for idx, start_idx in enumerate(layer_starts):
        layer_num = idx + 1
        end_idx = layer_starts[idx + 1] if idx + 1 < len(layer_starts) else len(lines)
        layer_lines = lines[start_idx:end_idx]

        layer_z: float | None = None
        for ln in layer_lines[:10]:
            if m := _Z_HEIGHT_RE.match(ln):
                layer_z = float(m.group(1))
                break

        can_modulate = layer_z is not None and start_layer <= layer_num < len(layer_starts)
        cur_feat = ""
        in_mod = False
        layer_touched = False

        for ln in layer_lines:
            if fm := _FEATURE_RE.match(ln):
                if in_mod and layer_z is not None:
                    out.append(f"G1 Z{layer_z:.4f} F3000")
                    in_mod = False
                cur_feat = fm.group(1)
                out.append(ln)
                continue

            m = _MOVE_RE.match(ln)
            if not m:
                out.append(ln)
                continue

            body = m.group(2)
            nx = float(mx.group(1)) if (mx := _NUM_RE["X"].search(body)) else cur_x
            ny = float(my.group(1)) if (my := _NUM_RE["Y"].search(body)) else cur_y
            e_match = _NUM_RE["E"].search(body)
            z_match = _NUM_RE["Z"].search(body)
            f_match = _NUM_RE["F"].search(body)

            if can_modulate and cur_feat in TARGET_FEATURES and e_match and float(e_match.group(1)) > 0 and not z_match:
                assert layer_z is not None
                dx = nx - cur_x
                dy = ny - cur_y
                dist = math.hypot(dx, dy)
                e_total = float(e_match.group(1)) * extrusion_multiplier
                steps = max(1, math.ceil(dist / max_segment_mm)) if dist > 0 else 1
                phase_shift = (layer_num % 2) * math.pi
                f_str = f" F{f_match.group(1)}" if f_match else ""
                for s in range(1, steps + 1):
                    t = s / steps
                    sx = cur_x + dx * t
                    sy = cur_y + dy * t
                    wave = math.sin(2.0 * math.pi * ((sx + sy) / wavelength_mm) + phase_shift)
                    sz = max(0.05, layer_z + amplitude_mm * wave)
                    se = e_total / steps
                    out.append(f"G1 X{sx:.3f} Y{sy:.3f} Z{sz:.4f} E{se:.5f}{f_str if s == 1 else ''}")
                    modulated_moves += 1
                in_mod = True
                layer_touched = True
            else:
                if in_mod and layer_z is not None and not z_match:
                    out.append(f"G1 Z{layer_z:.4f} F3000")
                    in_mod = False
                out.append(ln)

            cur_x, cur_y = nx, ny

        if in_mod and layer_z is not None:
            out.append(f"G1 Z{layer_z:.4f} F3000")
        if layer_touched:
            modified_layers += 1

    trailing_nl = "\n" if gcode.endswith("\n") else ""
    return "\n".join(out) + trailing_nl, NonPlanarStats(
        modified_layers=modified_layers,
        modulated_moves=modulated_moves,
        amplitude_mm=amplitude_mm,
        wavelength_mm=wavelength_mm,
    )
