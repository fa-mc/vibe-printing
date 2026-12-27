"""Package standalone / FullControl G-code into a valid Bambu-compatible .gcode.3mf."""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
 <Default Extension="gcode" ContentType="text/x.gcode"/>
 <Default Extension="config" ContentType="text/plain"/>
 <Default Extension="json" ContentType="application/json"/>
 <Default Extension="md5" ContentType="text/plain"/>
</Types>
"""

_RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
"""

_EMPTY_MODEL = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
 <resources>
  <object id="1" type="model">
   <mesh>
    <vertices>
     <vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/><vertex x="0" y="0" z="1"/>
    </vertices>
    <triangles>
     <triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/>
    </triangles>
   </mesh>
  </object>
 </resources>
 <build><item objectid="1"/></build>
</model>
"""


def _estimate_gcode_metrics(gcode: str) -> tuple[float, int]:
    """Estimate extruded filament length (mm) and layer count from raw G-code."""
    total_e = 0.0
    for m in re.finditer(r"^G1\b[^\n]*\sE(-?[\d.]+)", gcode, re.M):
        val = float(m.group(1))
        if val > 0:
            total_e += val
    layers = max(1, gcode.count("; CHANGE_LAYER") or len(set(re.findall(r"\bZ([\d.]+)", gcode))))
    return total_e, layers


def package_gcode_to_3mf(
    gcode_text: str,
    out_path: Path,
    *,
    filament_type: str = "PLA",
    filament_name: str = "Generic PLA @BBL X1C",
    nozzle_temp: int = 220,
    bed_temp: int = 55,
    plate_type: str = "Textured PEI Plate",
    printer_model: str = "Bambu Lab P1S",
    filament_density: float = 1.24,
    estimated_seconds: int = 600,
    color_hex: str = "#00AE42",
    nozzle_diameter: float = 0.4,
) -> Path:
    """Wrap raw or FullControl G-code into a minimal Bambu/Orca-compatible .gcode.3mf."""
    total_e_mm, layers = _estimate_gcode_metrics(gcode_text)
    # 1.75mm filament cross-section = pi * (0.875)^2 = 2.40528 mm^2
    used_g = round((total_e_mm * 2.40528 / 1000.0) * filament_density, 2)

    header = (
        f"; vibe-printing packaged G-code\n"
        f"; total layer number: {layers}\n"
        f"; total estimated time: {estimated_seconds // 60}m {estimated_seconds % 60}s\n"
        f"; filament_type = {filament_type}\n"
        f"; filament_settings_id = \"{filament_name}\"\n"
        f"; nozzle_temperature = {nozzle_temp}\n"
        f"; textured_plate_temp = {bed_temp}\n"
        f"; curr_bed_type = {plate_type}\n"
    )
    if "; total layer number:" not in gcode_text:
        gcode_text = header + gcode_text

    gcode_bytes = gcode_text.replace("\r\n", "\n").encode("utf-8")
    md5_hex = hashlib.md5(gcode_bytes).hexdigest().upper()

    slice_info = f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <header>
    <header_item key="X-BBL-Client-Type" value="slicer"/>
    <header_item key="X-BBL-Client-Version" value="02.08.01.55"/>
    <header_item key="OrcaSlicer-Version" value="2.5.4"/>
  </header>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="{printer_model}"/>
    <metadata key="nozzle_diameters" value="{nozzle_diameter:g}"/>
    <metadata key="prediction" value="{estimated_seconds}"/>
    <metadata key="weight" value="{used_g}"/>
    <metadata key="filament_maps" value="1"/>
    <filament id="1" tray_info_idx="GFL99" type="{filament_type}" color="{color_hex}" used_m="{total_e_mm / 1000.0:.2f}" used_g="{used_g}"/>
  </plate>
</config>
"""
    plate_json = json.dumps({
        "bed_type": "textured_plate" if "Textured" in plate_type else "hot_plate",
        "filament_colors": [color_hex],
        "filament_ids": [0],
        "first_extruder": 0,
        "is_seq_print": False,
        "nozzle_diameter": float(nozzle_diameter),
        "version": 2,
    })
    project_settings = json.dumps({
        "curr_bed_type": plate_type,
        "filament_settings_id": [filament_name],
        "filament_type": [filament_type],
        "nozzle_temperature": [str(nozzle_temp)],
        "printer_model": printer_model,
        "different_settings_to_system": ["", "", ""],
    }, indent=2)
    model_settings = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="1">
    <metadata key="name" value="custom_toolpath"/>
    <metadata key="extruder" value="1"/>
  </object>
</config>
"""

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("3D/3dmodel.model", _EMPTY_MODEL)
        z.writestr("Metadata/plate_1.gcode", gcode_bytes)
        z.writestr("Metadata/plate_1.gcode.md5", md5_hex)
        z.writestr("Metadata/slice_info.config", slice_info)
        z.writestr("Metadata/plate_1.json", plate_json)
        z.writestr("Metadata/project_settings.config", project_settings)
        z.writestr("Metadata/model_settings.config", model_settings)
    return out_path
