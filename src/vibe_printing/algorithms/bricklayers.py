"""Bricklayers G-code post-processor: vertically staggered interlocking wall loops.

Operates on OrcaSlicer / BambuStudio relative-extrusion (M83) G-code text.
Layer 1 sits flat on the build plate and the top layer finishes flush so top
surfaces stay clean while interior layers stagger alternating wall loops down by
`offset_ratio * layer_height` (printed first on each layer to avoid nozzle
collisions with full-height walls).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_Z_HEIGHT_RE = re.compile(r"^; Z_HEIGHT:\s*([\d.]+)\s*$")
_LAYER_HEIGHT_RE = re.compile(r"^; LAYER_HEIGHT:\s*([\d.]+)\s*$")
_TOTAL_LAYERS_RE = re.compile(r"^; total layer number:\s*(\d+)\s*$")
_FEATURE_RE = re.compile(r"^; FEATURE:\s*(.+?)\s*$")
_E_MOVE_RE = re.compile(r"^(G1\b.*?\sE)(-?[\d.]+)(.*)$")
_XY_MOVE_RE = re.compile(r"^(G[01]\b.*?\s[XY]-?[\d.]+)")
_PURE_Z_RE = re.compile(r"^(G[01]\b(?![^\n]*[XYE]).*\sZ)(-?[\d.]+)(.*)$")


@dataclass
class BricklayersStats:
    total_layers: int
    modified_layers: int
    shifted_blocks: int
    offset_ratio: float
    extrusion_multiplier: float


def _scale_e(line: str, factor: float) -> str:
    m = _E_MOVE_RE.match(line)
    if not m:
        return line
    val = float(m.group(2))
    if val <= 0:
        return line
    return f"{m.group(1)}{val * factor:.5f}{m.group(3)}"


def _split_layer_blocks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Group lines inside a layer into (feature_name, lines) blocks."""
    blocks: list[tuple[str, list[str]]] = []
    cur_feature = ""
    cur_lines: list[str] = []
    for ln in lines:
        m = _FEATURE_RE.match(ln)
        if m:
            if cur_lines:
                blocks.append((cur_feature, cur_lines))
            cur_feature = m.group(1)
            cur_lines = [ln]
        else:
            cur_lines.append(ln)
    if cur_lines:
        blocks.append((cur_feature, cur_lines))
    return blocks


def _split_loops_in_feature(feat: str, block_lines: list[str]) -> list[list[str]]:
    """Split a wall feature block into self-contained loops, each carrying its ; FEATURE tag."""
    if not block_lines:
        return []
    header = block_lines[0] if _FEATURE_RE.match(block_lines[0]) else f"; FEATURE: {feat}"
    body = block_lines[1:] if _FEATURE_RE.match(block_lines[0]) else block_lines
    line_width_hdr: list[str] = []
    if body and body[0].startswith("; LINE_WIDTH:"):
        line_width_hdr = [body[0]]
        body = body[1:]

    loops: list[list[str]] = []
    cur: list[str] = []
    seen_extrusion = False
    for ln in body:
        m_e = _E_MOVE_RE.match(ln)
        is_extrude = bool(m_e and float(m_e.group(2)) > 0)
        is_travel = bool(_XY_MOVE_RE.match(ln)) and " E" not in ln and " Z" not in ln
        if is_travel and seen_extrusion:
            loops.append([header, *line_width_hdr, *cur])
            cur = [ln]
            seen_extrusion = False
        else:
            if is_extrude:
                seen_extrusion = True
            cur.append(ln)
    if cur:
        loops.append([header, *line_width_hdr, *cur])
    return loops


def _adjust_landing_z(lines: list[str], layer_z: float, target_z: float) -> list[str]:
    """Shift pure-Z moves matching layer_z (preserving z-hops above layer_z), or ensure Z at start."""
    out: list[str] = []
    adjusted = False
    for ln in lines:
        m = _PURE_Z_RE.match(ln)
        if m and abs(float(m.group(2)) - layer_z) < 0.02:
            out.append(f"{m.group(1)}{target_z:.4f}{m.group(3)}")
            adjusted = True
        else:
            out.append(ln)
    if not adjusted:
        # Insert target Z immediately after feature header comments (before XY extrusion)
        insert_at = 0
        while insert_at < len(out) and out[insert_at].startswith(";"):
            insert_at += 1
        out.insert(insert_at, f"G1 Z{target_z:.4f} F3000")
    return out


def apply_bricklayers(
    gcode: str,
    *,
    offset_ratio: float = 0.5,
    extrusion_multiplier: float = 1.05,
    start_layer: int = 2,
    shift_parity: int = 0,
) -> tuple[str, BricklayersStats]:
    """Apply vertically staggered brick-layer shifts to inner/outer wall loops."""
    if not 0.05 <= offset_ratio <= 0.75:
        raise ValueError("offset_ratio must be between 0.05 and 0.75")
    if not 0.8 <= extrusion_multiplier <= 1.5:
        raise ValueError("extrusion_multiplier must be between 0.8 and 1.5")
    if "M82" in gcode and "M83" not in gcode:
        raise ValueError("Bricklayers requires relative extrusion (M83); absolute extrusion (M82) is not supported.")

    lines = gcode.splitlines()
    total_layers = 0
    for ln in lines[:250]:
        if m := _TOTAL_LAYERS_RE.match(ln):
            total_layers = int(m.group(1))
            break

    layer_starts = [i for i, ln in enumerate(lines) if ln.strip() == "; CHANGE_LAYER"]
    if not layer_starts:
        raise ValueError("No '; CHANGE_LAYER' markers found in G-code.")
    if total_layers == 0:
        total_layers = len(layer_starts)

    out_lines: list[str] = list(lines[: layer_starts[0]])
    modified_layers = 0
    shifted_blocks = 0

    for idx, start_idx in enumerate(layer_starts):
        layer_num = idx + 1
        end_idx = layer_starts[idx + 1] if idx + 1 < len(layer_starts) else len(lines)
        layer_lines = lines[start_idx:end_idx]

        layer_z: float | None = None
        layer_h: float | None = None
        for ln in layer_lines[:10]:
            if m := _Z_HEIGHT_RE.match(ln):
                layer_z = float(m.group(1))
            elif m := _LAYER_HEIGHT_RE.match(ln):
                layer_h = float(m.group(1))

        if layer_z is None or layer_h is None or layer_num < start_layer or layer_num >= len(layer_starts):
            if (
                layer_num == len(layer_starts)
                and modified_layers > 0
                and layer_z is not None
                and layer_h is not None
            ):
                blocks = _split_layer_blocks(layer_lines)
                top_out: list[str] = []
                wall_idx = 0
                top_factor = (1.0 + offset_ratio) * extrusion_multiplier
                for feat, blk in blocks:
                    if feat in ("Inner wall", "Outer wall"):
                        for loop in _split_loops_in_feature(feat, blk):
                            if wall_idx % 2 == shift_parity:
                                top_out.extend(_scale_e(ln, top_factor) for ln in loop)
                            else:
                                top_out.extend(loop)
                            wall_idx += 1
                    else:
                        top_out.extend(blk)
                out_lines.extend(top_out)
            else:
                out_lines.extend(layer_lines)
            continue

        shifted_z = round(layer_z - offset_ratio * layer_h, 4)
        if shifted_z <= 0:
            out_lines.extend(layer_lines)
            continue

        step_scale = (1.0 - offset_ratio) if layer_num == start_layer else 1.0
        flow_scale = step_scale * extrusion_multiplier

        blocks = _split_layer_blocks(layer_lines)
        preamble_blk = blocks[0][1] if blocks and not blocks[0][0] else []
        feat_blocks = blocks[1:] if preamble_blk else blocks

        lower_loops: list[list[str]] = []
        upper_loops: list[list[str]] = []
        rebuilt_tail: list[str] = []
        wall_idx = 0
        in_walls = False

        def flush_walls() -> None:
            nonlocal lower_loops, upper_loops, shifted_blocks
            if not lower_loops and not upper_loops:
                return
            if lower_loops:
                rebuilt_tail.append(f"; bricklayers: lowered Z={shifted_z:.4f} (flow x{flow_scale:.3f})")
                for lp in lower_loops:
                    adj = _adjust_landing_z(lp, layer_z, shifted_z)
                    rebuilt_tail.extend(_scale_e(ln, flow_scale) for ln in adj)
                shifted_blocks += len(lower_loops)
            if upper_loops:
                rebuilt_tail.append(f"; bricklayers: restore Z={layer_z:.4f}")
                for lp in upper_loops:
                    rebuilt_tail.extend(_adjust_landing_z(lp, layer_z, layer_z))
            elif lower_loops:
                rebuilt_tail.append(f"G1 Z{layer_z:.4f} F3000")
            lower_loops = []
            upper_loops = []

        for feat, blk in feat_blocks:
            if feat in ("Inner wall", "Outer wall"):
                in_walls = True
                for lp in _split_loops_in_feature(feat, blk):
                    if wall_idx % 2 == shift_parity:
                        lower_loops.append(lp)
                    else:
                        upper_loops.append(lp)
                    wall_idx += 1
            else:
                if in_walls:
                    flush_walls()
                    in_walls = False
                rebuilt_tail.extend(blk)
        if in_walls:
            flush_walls()

        if wall_idx > 0:
            modified_layers += 1
        out_lines.extend(preamble_blk)
        out_lines.extend(rebuilt_tail)

    trailing_nl = "\n" if gcode.endswith("\n") else ""
    return "\n".join(out_lines) + trailing_nl, BricklayersStats(
        total_layers=total_layers,
        modified_layers=modified_layers,
        shifted_blocks=shifted_blocks,
        offset_ratio=offset_ratio,
        extrusion_multiplier=extrusion_multiplier,
    )
