# Vibe-Eye: Universal Open-Source 3D Printer Sensor Pod (BOM & Wiring Guide)

> **Goal:** A low-cost, **printer-agnostic** clip-on camera + grazing-light + chamber-environment pod that brings **smartphone-grade Vision Auto-Flow & Pressure Advance calibration**, **high-FPS AI print monitoring**, and **live chamber temperature/humidity sensing** to any 3D printer (Bambu Lab P1S / X1 / A1, Prusa, Voron, Creality, Elegoo) with **zero printer firmware modifications**.

---

## 1. Reference Build BOM — Raspberry Pi Zero 2 WH (Recommended)

### Core Hardware (Required for Day-1 Monitoring & Calibration)

| Item | Recommended Spec / Part | Approx. Cost | Notes |
| :--- | :--- | :--- | :--- |
| **SBC** | **Raspberry Pi Zero 2 WH** (`SC0721`, quad-core 64-bit Cortex-A53, pre-soldered 40-pin header) | ~$18–$22 | *Avoid `SC0065` (old single-core Gen-1 Zero WH).* Pre-soldered header avoids soldering for sensors & LEDs. |
| **Camera** | **Raspberry Pi Camera Module 3 Wide** (`Sony IMX708`, 12 MP, **HDR**, **PDAF autofocus down to 5 cm**, 102°/120° FoV) | ~$35 | **Best choice for P1S:** HDR defeats glossy PETG/silk glare, 5 cm focus resolves `~0.08 mm` extrusion gaps, wide FoV covers the full `256 × 256 mm` bed. *(Standard 75° / Arducam 75° IMX708 also works; focuses down to 10 cm.)* |
| **CSI Cable** | **22-pin → 15-pin Pi Zero CSI FFC cable, 30 cm** | ~$3–$5 | Official Pi Cam 3 only ships with a 15-pin cable. **30 cm** lets the Pi stay **cool outside the P1S enclosure** while the flat ribbon slips cleanly under the top glass lid. *(Skip if your camera kit already includes a 22-pin cable of suitable length.)* |
| **Power Supply** | **5 V / 2.5 A Micro-USB** power adapter | ~$8 | Pi Zero 2 WH uses **Micro-USB** for power (not USB-C). |
| **Storage** | **16–32 GB microSD card** (Class 10 / A1, e.g. SanDisk Ultra or Samsung EVO) | ~$6–$8 | Runs Raspberry Pi OS Lite (64-bit Bookworm+) + `picamera2`. |

### Photometric Grazing-Light & Chamber Sensor Add-Ons (~$10–$15 Total)

These optional plug-in parts turn the camera pod into a **zero-touch, glare-proof Flow/PA auto-calibrator** and live chamber environment monitor:

| Item | Recommended Spec | Approx. Cost | Why It Matters |
| :--- | :--- | :--- | :--- |
| **Chamber Temp & RH** | **SHT45** (preferred, ±1% RH) or **BME280** 3.3 V I²C breakout | ~$3–$5 | Adds live chamber temperature & relative humidity (missing on stock P1S/A1) to feed `vibe-printing` warping & hygroscopic advisories. |
| **Dual Grazing LEDs** | **2× 5 V neutral-white (4000K–5000K) LED strip/COB bars** (~6–10 cm each) | ~$3–$5 | Placed on opposite sides (~12–16 cm apart) to cast raking shadows across the calibration plate. **2-Light Photometric Stereo** (Frame A = Left LED, Frame B = Right LED, locked exposure) cancels filament color & specular glare on glossy PETG, silk PLA, and matte black CF. |
| **LED Driver Switches** | **2× 3.3 V logic-level N-channel MOSFET PWM switch modules** (e.g. AOD4184 / mini 3.3 V-triggered MOSFET boards) | ~$3 | Safely switches 5 V LED strip current from the Pi's 3.3 V PWM pins (never power LED strips directly from GPIO pins). |
| **Wiring** | **Female-to-female Dupont jumper wires** (20–30 cm assortment) | ~$3 | Plugs straight onto the Pi Zero 2 WH's pre-soldered 40-pin header — zero soldering required. |
| *(Optional Phase B)* **Line Laser** | **5 mW 650 nm (red) or 520 nm (green) focusable line laser diode** + 1 MOSFET channel | ~$3–$5 | Enables **DIY Open Micro-Lidar (`height_profile`)** to measure direct extrusion bead flatness (`Z(x)`) even on pitch-black matte filaments. |

---

## 2. Wiring Pinout (Raspberry Pi Zero 2 WH 40-Pin Header)

All peripheral connections use standard, non-conflicting pins on the 40-pin header:

| Function | Pi Physical Pin | BCM GPIO | Connect To |
| :--- | :--- | :--- | :--- |
| **I²C Power (3.3 V)** | Pin 1 | `3V3` | SHT45 / BME280 `VIN` / `3V3` |
| **I²C Data** | Pin 3 | `GPIO 2` (`SDA1`) | SHT45 / BME280 `SDA` |
| **I²C Clock** | Pin 5 | `GPIO 3` (`SCL1`) | SHT45 / BME280 `SCL` |
| **I²C Ground** | Pin 6 | `GND` | SHT45 / BME280 `GND` |
| **LED 5 V Rail** | Pin 2 / Pin 4 | `5V` | MOSFET #1 & #2 `DC+` / LED `+5V` *(keep total LED draw ≤ 400 mA from Pi 5 V rail, or feed an external 5 V supply)* |
| **LED Ground** | Pin 9 / Pin 14 | `GND` | MOSFET #1 & #2 `GND` |
| **Left Grazing LED (PWM)** | Pin 32 | `GPIO 12` (`PWM0`) | MOSFET #1 `PWM` / `SIG` |
| **Right Grazing LED (PWM)** | Pin 33 | `GPIO 13` (`PWM1`) | MOSFET #2 `PWM` / `SIG` |
| **Optional Line Laser** | Pin 12 | `GPIO 18` | MOSFET #3 `SIG` *(5 mW laser, active only during calibration sweep)* |

> **Thermal & Electrical Safety:**
> - Mount the **Pi Zero 2 WH outside** the heated enclosure (e.g., clipped to the top-rear/side frame) so the CPU and microSD card stay cool during 80–100 °C PETG/ABS/ASA prints.
> - Only the tiny `25 × 24 mm` **Camera Module 3**, the two **5 V LED bars**, and the **SHT45** breakout sit inside the enclosure.
> - Print any internal enclosure mounts in **PETG, ABS, or ASA** (avoid PLA inside an enclosed P1S chamber).

---

## 3. Mounting Geometry (P1S Reference & Universal Adaptation)

1. **Camera placement:** Top-front frame rail (or glass-lid riser), angled **~55–65° downward** toward bed center `(128, 128)`. Keep clear of the toolhead's full `X/Y` travel envelope at `Z = 0`.
2. **Grazing LED placement:** Mount the **Left** and **Right** LED bars **12–16 cm apart** along the front/side top rails, angled low across the build plate so each side casts directional micro-shadows across top infill lines and PA chevron corners.
3. **SHT45 / BME280 placement:** Clip to the mid-height side wall, away from direct hotbed radiation and chamber exhaust airflow.
4. **Other printers:**
   - **Enclosed CoreXY (X1C, K1, Voron, QIDI):** Same top-front rail or glass-lid riser clip.
   - **Bed-slingers (A1, A1 mini, Prusa MK4, Ender):** Simple overhead gantry-bar clip pointing straight down at the center of the bed.

---

## 4. Alternative Universal Hardware Builds

If Pi Zero 2 W stock is unavailable or you prefer a different budget/form factor, the exact same `vibe-printing` pod protocol supports:

| Build | Approx. Cost | Pros / Cons |
| :--- | :--- | :--- |
| **Raspberry Pi 3 Model A+** (`SC0130`) + **Pi Camera Module 3 Wide** | ~$60 | Same quad-core CPU & 12 MP HDR IMX708; uses standard 15-pin CSI cable natively (no Zero adapter needed). Slightly wider PCB. |
| **Orange Pi Zero 2W (1 GB)** *(or Radxa Zero 3W)* + **USB UVC Autofocus Camera** (`Arducam 12 MP IMX708 USB AF` or `Sony IMX258 13 MP USB AF`) + **USB-C OTG adapter** | ~$45–$75 | **100% CSI-free & universal** — the USB camera also plugs directly into any Windows/Mac/Linux PC. *(Note: Orange Pi Zero 2W has **no** CSI port; must use a USB UVC camera.)* |
| **GOOUUU ESP32-S3-CAM V1.5 (`N16R8`)** + **24-pin OV5640 72° Autofocus ribbon** | ~$25–$30 | Ultra-compact, boots in <2 s, no SD-card OS maintenance, taps P1S internal 5 V USB port. Lower dynamic range & resolution (5 MP) than IMX708 12 MP HDR. |

---

## 5. Planned Open Sensor Pod v1 HTTP API (`vibe-printing` Phase 3)

Even before Phase 3 lands, any endpoint returning a JPEG works **today** via `VIBE_PRINTING_CAMERA_URL` (`source="http"` in [`camera.py`](../src/vibe_printing/camera.py)). Once the Pi Zero 2 WH arrives, the planned lightweight Python `vibe-printing-pod` daemon will expose:

- `GET /v1/capabilities` — returns `{ "sensor_id", "capabilities": ["surface_image", "autofocus", "hdr", "grazing_lights", "chamber_env"], "max_resolution": [4608, 2592] }`
- `GET /v1/snapshot?af=1&hdr=1&lock_exposure=1` — captures a full-res JPEG via `picamera2` (with optional focus distance in diopters and locked AE/AWB for photometric stereo)
- `POST /v1/light` — sets `{ "left": 0..255, "right": 0..255, "laser": 0|1 }`
- `GET /v1/env` — returns `{ "chamber_temp_c": 36.2, "chamber_rh_pct": 22.4, "sensor": "sht45" }`
