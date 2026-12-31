"""Bambu Lab printer communication over local LAN (MQTT status/commands + implicit FTPS upload)."""

from __future__ import annotations

import ftplib
import itertools
import json
import socket
import ssl
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import paho.mqtt.client as mqtt

from .config import Settings

ACTIVE_STATES = {"PREPARE", "RUNNING", "PAUSE", "SLICING"}
TERMINAL_STATES = {"IDLE", "FINISH", "FAILED"}

# P1S ESP32 broker throttles frequent pushall requests; cap to once per 5 minutes.
PUSHALL_MIN_INTERVAL_S = 300.0
BRIDGE_IDLE_TTL_S = 900.0

# Verified Bambu Lab P1S stg_cur enum groupings.
STAGE_LABELS: dict[int, str] = {
    -1: "idle",
    0: "printing",
    1: "auto_bed_leveling",
    2: "heatbed_preheating",
    3: "vibration_compensation",
    4: "changing_filament",
    5: "m400_pause",
    6: "paused_filament_runout",
    7: "heating_hotend",
    8: "calibrating_extrusion",
    13: "homing_toolhead",
    14: "cleaning_nozzle_tip",
    15: "checking_extruder_temp",
    16: "paused_by_user",
    17: "paused_front_cover_falling",
    20: "paused_nozzle_temp_malfunction",
    21: "paused_heatbed_temp_malfunction",
    22: "unloading_filament",
    23: "paused_skipped_step",
    24: "loading_filament",
    25: "calibrating_motor_noise",
    26: "paused_ams_lost",
    27: "paused_heatbreak_fan_low_speed",
    28: "paused_chamber_temp_control_error",
    29: "cooling_chamber",
    30: "paused_by_gcode",
    255: "idle",
}

PRINTING_STAGE = 0
PREP_STAGES = {1, 2, 3, 7, 8, 13, 14, 15, 25, 29}
FILAMENT_SWAP_STAGES = {4, 22, 24}
PLANNED_PAUSE_STAGES = {5, 30}
USER_PAUSE_STAGES = {16}
ERROR_PAUSE_STAGES = {6, 17, 20, 21, 23, 26, 27, 28}
AUTH_CONTROL_HMS = "HMS_0500_0500_0001_0007"


class PrintCancelledError(RuntimeError):
    """Raised when an in-flight start_print / FTPS / MQTT operation is cooperatively cancelled."""


def _check_cancelled(cancel_event: threading.Event | None, stage: str) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise PrintCancelledError(f"start_print cancelled during {stage}")

_HMS_CACHE: dict[str, str] | None = None
_HMS_CACHE_LOCK = threading.Lock()
_SEQ_COUNTER = itertools.count(1)
_BRIDGE_LOCK = threading.Lock()
_BRIDGES: dict[tuple[str, str, str], "PrinterMonitorBridge"] = {}


def _next_sequence_id() -> str:
    return str(next(_SEQ_COUNTER))


def _require_printer_settings(settings: Settings) -> None:
    missing = settings.missing_printer_settings()
    if missing:
        raise RuntimeError(
            "Printer connection not configured. Set "
            + ", ".join(missing)
            + " in .env or environment variables. If using cloud mode, use send_to_bambu_connect instead."
        )


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _deep_merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = v


def _has_full_print_report(state: dict) -> bool:
    p = state.get("print")
    if not isinstance(p, dict) or "gcode_state" not in p:
        return False
    # Sparse deltas may include gcode_state alone; require core status fields too.
    return any(k in p for k in ("nozzle_temper", "bed_temper", "stg_cur", "mc_percent"))


def _fan_pct(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(str(raw).strip())
    except ValueError:
        return None
    if val < 0:
        return None
    if val <= 15:
        return round(val / 15 * 100)
    return min(val, 100)


def _parse_chamber_light(p: dict[str, Any]) -> str:
    for item in p.get("lights_report") or []:
        if isinstance(item, dict) and item.get("node") == "chamber_light":
            mode = str(item.get("mode", "")).lower()
            if mode in ("on", "off"):
                return mode
    return "unknown"


def _extract_command_acks(payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Extract (sequence_id, ack_block) tuples from MQTT report payloads."""
    acks: list[tuple[str, dict[str, Any]]] = []
    for section in ("print", "system", "pushing", "info"):
        block = payload.get(section)
        if not isinstance(block, dict):
            continue
        seq = block.get("sequence_id")
        if seq is not None and ("result" in block or "reason" in block):
            acks.append((str(seq), {
                "section": section,
                "command": block.get("command"),
                "result": str(block.get("result", "")).upper(),
                "reason": block.get("reason"),
            }))
    return acks


def _is_auth_rejection(ack: dict[str, Any] | None, hms_before: set[str], hms_after: set[str]) -> bool:
    if AUTH_CONTROL_HMS in (hms_after - hms_before):
        return True
    if ack:
        res = str(ack.get("result", "")).upper()
        reason = str(ack.get("reason", "")).lower()
        if res in ("FAIL", "FAILED") and any(w in reason for w in ("auth", "permission", "develop", "lan", "forbid", "deny", "reject")):
            return True
    return False


class PrinterSession:
    """Short-lived MQTT session to a Bambu printer on port 8883."""

    def __init__(self, settings: Settings, *, cancel_event: threading.Event | None = None) -> None:
        _require_printer_settings(settings)
        self.settings = settings
        self.serial = settings.printer_serial
        self.cancel_event = cancel_event
        self.state: dict = {}
        self._acks: dict[str, dict[str, Any]] = {}
        self._got_full = threading.Event()
        self._connected = threading.Event()
        self._connect_error: str | None = None
        self._lock = threading.Lock()
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"vibe-printing-{uuid.uuid4().hex[:8]}",
        )
        self.client.username_pw_set("bblp", settings.access_code)
        self.client.tls_set_context(_tls_context())
        self.client.tls_insecure_set(True)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            self._connect_error = str(reason_code)
        else:
            client.subscribe(f"device/{self.serial}/report")
        self._connected.set()

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload)
        except json.JSONDecodeError:
            return
        with self._lock:
            _deep_merge(self.state, payload)
            for seq, ack in _extract_command_acks(payload):
                self._acks[seq] = ack
            if _has_full_print_report(self.state):
                self._got_full.set()

    def __enter__(self) -> "PrinterSession":
        _check_cancelled(self.cancel_event, "mqtt_connect")
        self.client.connect(self.settings.printer_ip, 8883, keepalive=30)
        self.client.loop_start()
        deadline = time.monotonic() + 10.0
        while not self._connected.is_set():
            if self.cancel_event is not None and self.cancel_event.is_set():
                self.close()
                raise PrintCancelledError("start_print cancelled during mqtt_connect")
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.close()
                raise TimeoutError(
                    f"No MQTT response from {self.settings.printer_ip}:8883 (printer off, wrong IP, or LAN blocked?)"
                )
            self._connected.wait(min(0.2, rem))
        if self._connect_error:
            self.close()
            raise PermissionError(
                f"Printer refused connection ({self._connect_error}). Check access code and LAN/Developer Mode."
            )
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        try:
            self.client.disconnect()
        except Exception:
            pass
        try:
            self.client.loop_stop()
        except Exception:
            pass

    def publish(self, payload: dict) -> None:
        info = self.client.publish(f"device/{self.serial}/request", json.dumps(payload))
        info.wait_for_publish(5)

    def refresh(self, timeout: float = 10, *, cancel_event: threading.Event | None = None) -> dict:
        ev = cancel_event or self.cancel_event
        _check_cancelled(ev, "mqtt_refresh")
        self._got_full.clear()
        self.publish({"pushing": {"sequence_id": _next_sequence_id(), "command": "pushall", "version": 1, "push_target": 1}})
        deadline = time.monotonic() + timeout
        while not self._got_full.is_set():
            _check_cancelled(ev, "mqtt_refresh")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Printer connected but sent no status report")
            self._got_full.wait(min(0.2, rem))
        if ev is not None:
            if ev.wait(0.4):
                raise PrintCancelledError("start_print cancelled during mqtt_refresh")
        else:
            time.sleep(0.4)
        with self._lock:
            return json.loads(json.dumps(self.state))

    def wait_for(
        self,
        predicate: Callable[[dict], bool],
        timeout: float,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        ev = cancel_event or self.cancel_event
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _check_cancelled(ev, "mqtt_wait")
            with self._lock:
                snap = json.loads(json.dumps(self.state))
            if predicate(snap.get("print", {})):
                return snap
            rem = end - time.monotonic()
            if rem <= 0:
                break
            step = min(0.25, rem)
            if ev is not None:
                if ev.wait(step):
                    raise PrintCancelledError("start_print cancelled during mqtt_wait")
            else:
                time.sleep(step)
        with self._lock:
            return json.loads(json.dumps(self.state))


class PrinterMonitorBridge:
    """Lazy persistent MQTT shadow-state bridge that avoids ESP32 pushall flooding."""

    def __init__(self, settings: Settings, *, pushall_min_interval_s: float = PUSHALL_MIN_INTERVAL_S) -> None:
        _require_printer_settings(settings)
        self.settings = settings
        self.serial = settings.printer_serial
        self.pushall_min_interval_s = pushall_min_interval_s
        self.state: dict[str, Any] = {}
        self._acks: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._connect_lock = threading.Lock()
        self._connected = threading.Event()
        self._hydrated = threading.Event()
        self._connect_error: str | None = None
        self._last_pushall_ts: float = 0.0
        self._last_used_ts: float = time.monotonic()
        self._last_msg_ts: float = 0.0
        self._started = False
        self._closed = False
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"vibe-printing-mon-{uuid.uuid4().hex[:8]}",
        )
        self.client.username_pw_set("bblp", settings.access_code)
        self.client.tls_set_context(_tls_context())
        self.client.tls_insecure_set(True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=15)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            self._connect_error = str(reason_code)
            self._connected.set()
            return
        self._connect_error = None
        client.subscribe(f"device/{self.serial}/report")
        self._connected.set()
        # Request a full snapshot once on connect/reconnect (respecting throttle).
        self._maybe_pushall(force=not self._hydrated.is_set())

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties=None) -> None:
        if not self._closed:
            self._connected.clear()

    def _on_message(self, client, userdata, msg) -> None:
        try:
            payload = json.loads(msg.payload)
        except json.JSONDecodeError:
            return
        now = time.monotonic()
        with self._lock:
            _deep_merge(self.state, payload)
            self._last_msg_ts = now
            for seq, ack in _extract_command_acks(payload):
                self._acks[seq] = ack
                if len(self._acks) > 128:
                    oldest = next(iter(self._acks))
                    del self._acks[oldest]
            if _has_full_print_report(self.state):
                self._hydrated.set()

    def _maybe_pushall(self, *, force: bool = False) -> bool:
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_pushall_ts) < self.pushall_min_interval_s:
                return False
            self._last_pushall_ts = now
        payload = {
            "pushing": {
                "sequence_id": _next_sequence_id(),
                "command": "pushall",
                "version": 1,
                "push_target": 1,
            }
        }
        try:
            self.client.publish(f"device/{self.serial}/request", json.dumps(payload))
            return True
        except Exception:
            return False

    def ensure_connected(
        self,
        timeout: float = 10.0,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        _check_cancelled(cancel_event, "mqtt_bridge_connect")
        self._last_used_ts = time.monotonic()
        with self._connect_lock:
            if not self._started:
                self._closed = False
                try:
                    self.client.connect(self.settings.printer_ip, 8883, keepalive=30)
                    self.client.loop_start()
                except Exception:
                    try:
                        self.client.loop_stop()
                    except Exception:
                        pass
                    self._started = False
                    raise
                self._started = True
        deadline = time.monotonic() + timeout
        while not self._connected.is_set():
            _check_cancelled(cancel_event, "mqtt_bridge_connect")
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(
                    f"No MQTT response from {self.settings.printer_ip}:8883 (printer off, wrong IP, or LAN blocked?)"
                )
            self._connected.wait(min(0.2, rem))
        if self._connect_error:
            raise PermissionError(
                f"Printer refused connection ({self._connect_error}). Check access code and LAN/Developer Mode."
            )

    def get_snapshot(
        self,
        *,
        allow_pushall: bool = False,
        timeout: float = 10.0,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        self.ensure_connected(timeout=timeout, cancel_event=cancel_event)
        self._last_used_ts = time.monotonic()
        if not self._hydrated.is_set():
            self._maybe_pushall(force=True)
            deadline = time.monotonic() + timeout
            while not self._hydrated.is_set():
                _check_cancelled(cancel_event, "mqtt_bridge_hydrate")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Printer connected over MQTT but sent no full status report")
                self._hydrated.wait(min(0.2, rem))
            if cancel_event is not None:
                if cancel_event.wait(0.3):
                    raise PrintCancelledError("start_print cancelled during mqtt_bridge_hydrate")
            else:
                time.sleep(0.3)
        elif allow_pushall:
            if self._maybe_pushall(force=False):
                if cancel_event is not None:
                    if cancel_event.wait(0.4):
                        raise PrintCancelledError("start_print cancelled during mqtt_bridge_pushall")
                else:
                    time.sleep(0.4)
        with self._lock:
            return json.loads(json.dumps(self.state))

    def send_command(
        self,
        payload: dict[str, Any],
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Publish a write command with unique sequence_id, wait for ACK and/or state verification."""
        snap_before = self.get_snapshot(timeout=timeout)
        hms_before = {
            h["code"] for h in decode_hms(snap_before.get("print", {}).get("hms", []), self.settings)
        }
        seq = _next_sequence_id()
        patched = json.loads(json.dumps(payload))
        for section in ("print", "system", "pushing"):
            if isinstance(patched.get(section), dict):
                patched[section]["sequence_id"] = seq
                break

        with self._lock:
            self._acks.pop(seq, None)

        info = self.client.publish(f"device/{self.serial}/request", json.dumps(patched))
        info.wait_for_publish(5)

        deadline = time.monotonic() + timeout
        ack: dict[str, Any] | None = None
        confirmed = False
        while time.monotonic() < deadline:
            with self._lock:
                if seq in self._acks:
                    ack = dict(self._acks[seq])
                snap = json.loads(json.dumps(self.state))
            if ack and ack.get("result") in ("FAIL", "FAILED"):
                break
            if predicate is not None:
                if predicate(snap.get("print", {})):
                    confirmed = True
                    break
            elif ack and ack.get("result") == "SUCCESS":
                confirmed = True
                break
            time.sleep(0.25)

        with self._lock:
            final_snap = json.loads(json.dumps(self.state))
            if seq in self._acks and ack is None:
                ack = dict(self._acks[seq])

        hms_after = {
            h["code"] for h in decode_hms(final_snap.get("print", {}).get("hms", []), self.settings)
        }
        auth_rejected = _is_auth_rejection(ack, hms_before, hms_after)
        if not confirmed and predicate is not None:
            confirmed = bool(predicate(final_snap.get("print", {})))
        if auth_rejected or (ack and ack.get("result") in ("FAIL", "FAILED")):
            confirmed = False

        return {
            "sequence_id": seq,
            "confirmed": confirmed,
            "ack_result": ack.get("result") if ack else None,
            "ack_reason": ack.get("reason") if ack else None,
            "auth_rejected": auth_rejected,
            "snapshot": final_snap,
        }

    def is_idle(self, ttl_s: float = BRIDGE_IDLE_TTL_S) -> bool:
        return (time.monotonic() - self._last_used_ts) > ttl_s

    def close(self) -> None:
        self._closed = True
        try:
            self.client.disconnect()
        except Exception:
            pass
        try:
            self.client.loop_stop()
        except Exception:
            pass


def get_monitor_bridge(settings: Settings) -> PrinterMonitorBridge:
    """Return a lazily-initialized persistent MQTT bridge for *settings*."""
    _require_printer_settings(settings)
    key = (settings.printer_ip, settings.printer_serial, settings.access_code)
    with _BRIDGE_LOCK:
        # Prune any stale bridges for other printer targets.
        for k in list(_BRIDGES):
            if k != key and _BRIDGES[k].is_idle():
                _BRIDGES.pop(k).close()
        bridge = _BRIDGES.get(key)
        if bridge is None or bridge._closed:
            bridge = PrinterMonitorBridge(settings)
            _BRIDGES[key] = bridge
        return bridge


def close_monitor_bridges() -> None:
    """Close all persistent MQTT monitor bridges cleanly."""
    with _BRIDGE_LOCK:
        for bridge in _BRIDGES.values():
            bridge.close()
        _BRIDGES.clear()


def _hms_text(code: str, settings: Settings) -> str:
    global _HMS_CACHE
    cache = _HMS_CACHE
    if cache is None:
        with _HMS_CACHE_LOCK:
            cache = _HMS_CACHE
            if cache is None:
                built: dict[str, str] = {}
                for d in settings.hms_dirs():
                    for f in sorted(d.glob("hms_en_*.json")) if d.is_dir() else []:
                        try:
                            data = json.loads(f.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            continue
                        stack = [data]
                        while stack:
                            obj = stack.pop()
                            if isinstance(obj, dict):
                                if "ecode" in obj and "intro" in obj:
                                    built.setdefault(str(obj["ecode"]).upper(), obj["intro"])
                                stack.extend(obj.values())
                            elif isinstance(obj, list):
                                stack.extend(obj)
                _HMS_CACHE = built
                cache = built
    return cache.get(code.replace("_", "").upper(), "")


def decode_hms(hms: list[dict], settings: Settings) -> list[dict]:
    out = []
    for h in hms:
        attr, code = int(h.get("attr", 0)), int(h.get("code", 0))
        full = f"{attr >> 16:04X}_{attr & 0xFFFF:04X}_{code >> 16:04X}_{code & 0xFFFF:04X}"
        out.append(
            {
                "code": f"HMS_{full}",
                "message": _hms_text(full, settings) or "(not in local HMS list; see wiki.bambulab.com)",
                "time": time.strftime("%Y-%m-%d %H:%M", time.localtime(h["timestamp"])) if h.get("timestamp") else None,
            }
        )
    return out


def summarize_status(state: dict, settings: Settings) -> dict:
    p = state.get("print", {})
    return {
        "state": p.get("gcode_state", "UNKNOWN"),
        "job": p.get("subtask_name", ""),
        "progress_percent": p.get("mc_percent"),
        "remaining_minutes": p.get("mc_remaining_time"),
        "layer": f"{p.get('layer_num', '?')}/{p.get('total_layer_num', '?')}",
        "nozzle_temp": p.get("nozzle_temper"),
        "nozzle_target": p.get("nozzle_target_temper"),
        "bed_temp": p.get("bed_temper"),
        "bed_target": p.get("bed_target_temper"),
        "print_error": p.get("print_error", 0),
        "hms_errors": decode_hms(p.get("hms", []), settings),
    }


def _safe_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(str(val).strip())
    except (ValueError, TypeError):
        return None


def _safe_positive_float(val: Any) -> float | None:
    v = _safe_float(val)
    return v if (v is not None and v > 0.0) else None


def _normalize_tray_uuid(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or set(s) == {"0"}:
        return None
    return s.upper()


def summarize_ams(state: dict) -> list[dict]:
    p = (state or {}).get("print") or {}
    ams_block = p.get("ams")
    units = (ams_block.get("ams") or []) if isinstance(ams_block, dict) else []
    rows = []
    for unit in units:
        if not isinstance(unit, dict):
            continue
        unit_id = _safe_int(unit.get("id"))
        if unit_id is None:
            unit_id = 0
        raw_hum_idx = _safe_int(unit.get("humidity"))
        hum_idx = raw_hum_idx if (raw_hum_idx is not None and 1 <= raw_hum_idx <= 5) else None
        raw_hum_rh = _safe_float(unit.get("humidity_raw"))
        hum_rh = raw_hum_rh if (raw_hum_rh is not None and 1.0 <= raw_hum_rh <= 100.0) else None
        ams_temp = _safe_float(unit.get("temp"))
        raw_dry = _safe_int(unit.get("dry_time"))
        dry_time = raw_dry if (raw_dry is not None and raw_dry >= 0) else None

        is_ht = unit_id >= 128
        for tray in unit.get("tray") or []:
            if not isinstance(tray, dict):
                continue
            tid = _safe_int(tray.get("id"))
            if tid is None:
                tid = 0
            if is_ht:
                ams_unit = None
                tray_index = unit_id if tid == 0 else (unit_id * 4 + tid)
            else:
                ams_unit = unit_id + 1
                tray_index = unit_id * 4 + tid
            rows.append(
                {
                    "ams_unit": ams_unit,
                    "slot": tid + 1,
                    "tray_index": tray_index,
                    "type": tray.get("tray_type") or "(empty)",
                    "name": tray.get("tray_sub_brands") or "",
                    "color": tray.get("tray_color") or "",
                    "remain_percent": _safe_int(tray.get("remain")),
                    "tray_uuid": _normalize_tray_uuid(tray.get("tray_uuid")),
                    "tray_weight_g": _safe_positive_float(tray.get("tray_weight")),
                    "tray_diameter_mm": _safe_positive_float(tray.get("tray_diameter")),
                    "ams_humidity_index": hum_idx,
                    "ams_humidity_rh_pct": hum_rh,
                    "ams_temp_c": ams_temp,
                    "ams_dry_time_min": dry_time,
                }
            )
    vt = p.get("vt_tray")
    if isinstance(vt, dict) and vt:
        rows.append(
            {
                "ams_unit": None,
                "slot": "external",
                "tray_index": 254,
                "type": vt.get("tray_type") or "(empty)",
                "name": vt.get("tray_sub_brands") or "",
                "color": vt.get("tray_color") or "",
                "remain_percent": _safe_int(vt.get("remain")),
                "tray_uuid": _normalize_tray_uuid(vt.get("tray_uuid")),
                "tray_weight_g": _safe_positive_float(vt.get("tray_weight")),
                "tray_diameter_mm": _safe_positive_float(vt.get("tray_diameter")),
                "ams_humidity_index": None,
                "ams_humidity_rh_pct": None,
                "ams_temp_c": None,
                "ams_dry_time_min": None,
            }
        )
    return rows


def _resolve_active_tray(state: dict[str, Any]) -> dict[str, Any] | None:
    p = (state or {}).get("print") or {}
    ams = p.get("ams")
    raw_now = ams.get("tray_now") if isinstance(ams, dict) else None
    if raw_now is None or raw_now == "":
        return None
    try:
        idx = int(str(raw_now))
    except ValueError:
        return None
    if idx == 255:
        return None
    for row in summarize_ams(state):
        if row.get("tray_index") == idx:
            return row
    return None


def _classify_pause_kind(gcode_state: str, stg_cur: int | None) -> str | None:
    if gcode_state != "PAUSE":
        return None
    if stg_cur in PLANNED_PAUSE_STAGES:
        return "planned"
    if stg_cur in USER_PAUSE_STAGES:
        return "user"
    if stg_cur in ERROR_PAUSE_STAGES:
        return "error"
    return "unknown"


def summarize_monitor_telemetry(state: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Build a rich, compact telemetry snapshot for the adaptive print monitor."""
    p = state.get("print", {})
    gcode_state = str(p.get("gcode_state", "UNKNOWN"))
    raw_stg = p.get("stg_cur")
    try:
        stg_cur = int(raw_stg) if raw_stg is not None else None
    except (ValueError, TypeError):
        stg_cur = None

    try:
        layer_num = int(p.get("layer_num", 0) or 0)
    except (ValueError, TypeError):
        layer_num = 0
    try:
        total_layers = int(p.get("total_layer_num", 0) or 0)
    except (ValueError, TypeError):
        total_layers = 0

    hms_decoded = decode_hms(p.get("hms", []), settings)
    is_actively_printing = (
        gcode_state == "RUNNING"
        and stg_cur == PRINTING_STAGE
        and layer_num >= 1
    )
    is_filament_swap = gcode_state == "RUNNING" and stg_cur in FILAMENT_SWAP_STAGES
    is_prep = (
        gcode_state == "PREPARE"
        or (gcode_state == "RUNNING" and not is_actively_printing and not is_filament_swap)
    )

    return {
        "state": gcode_state,
        "mc_print_stage": str(p.get("mc_print_stage", "")) if p.get("mc_print_stage") is not None else "",
        "stg_cur": stg_cur,
        "stage_name": STAGE_LABELS.get(stg_cur, f"stage_{stg_cur}") if stg_cur is not None else "unknown",
        "is_actively_printing": is_actively_printing,
        "is_prep": is_prep,
        "is_filament_swap": is_filament_swap,
        "pause_kind": _classify_pause_kind(gcode_state, stg_cur),
        "job": p.get("subtask_name", "") or "",
        "gcode_file": p.get("gcode_file", "") or "",
        "task_id": str(p.get("task_id")).strip() if p.get("task_id") is not None else "",
        "subtask_id": str(p.get("subtask_id")).strip() if p.get("subtask_id") is not None else "",
        "progress_percent": p.get("mc_percent"),
        "remaining_minutes": p.get("mc_remaining_time"),
        "layer_num": layer_num,
        "total_layer_num": total_layers,
        "layer": f"{layer_num}/{total_layers or '?'}",
        "nozzle_temp": p.get("nozzle_temper"),
        "nozzle_target": p.get("nozzle_target_temper"),
        "bed_temp": p.get("bed_temper"),
        "bed_target": p.get("bed_target_temper"),
        # Note: on P1S these are commanded speeds (0..15 mapped to 0..100%), not tachometer RPM.
        "fans_commanded_pct": {
            "part": _fan_pct(p.get("cooling_fan_speed")),
            "aux": _fan_pct(p.get("big_fan1_speed")),
            "chamber": _fan_pct(p.get("big_fan2_speed")),
        },
        "chamber_light": _parse_chamber_light(p),
        "ams_status": p.get("ams_status"),
        "active_tray": _resolve_active_tray(state),
        "skipped_objects": list(p.get("s_obj") or []),
        "print_error": p.get("print_error", 0) or 0,
        "hms_errors": hms_decoded,
        "hms_codes": [h["code"] for h in hms_decoded],
        "ts": time.time(),
    }


def get_state(
    settings: Settings,
    *,
    use_bridge: bool = True,
    cancel_event: threading.Event | None = None,
) -> dict:
    if use_bridge:
        return get_monitor_bridge(settings).get_snapshot(cancel_event=cancel_event)
    with PrinterSession(settings, cancel_event=cancel_event) as session:
        return session.refresh(cancel_event=cancel_event)


def get_monitor_telemetry(settings: Settings) -> dict[str, Any]:
    """Fast telemetry read via the persistent MQTT shadow-state bridge."""
    snap = get_monitor_bridge(settings).get_snapshot()
    return summarize_monitor_telemetry(snap, settings)


class _ImplicitFTPS(ftplib.FTP_TLS):
    """Implicit-TLS FTP (port 990) with TLS session reuse on the data channel."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def storbinary_noshutdown(
        self,
        cmd,
        fp,
        blocksize=65536,
        *,
        cancel_event: threading.Event | None = None,
    ):
        _check_cancelled(cancel_event, "ftps_init")
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd) as conn:
            if cancel_event is not None and hasattr(conn, "settimeout"):
                try:
                    conn.settimeout(2.0)
                except OSError:
                    pass
            while buf := fp.read(blocksize):
                _check_cancelled(cancel_event, "ftps_upload")
                if cancel_event is not None and hasattr(conn, "send"):
                    view = memoryview(buf)
                    sent_total = 0
                    stall_deadline = time.monotonic() + 30.0
                    while sent_total < len(view):
                        _check_cancelled(cancel_event, "ftps_upload")
                        try:
                            n = conn.send(view[sent_total:])
                            if n == 0:
                                raise ConnectionResetError("FTPS data connection closed during upload")
                            sent_total += n
                            stall_deadline = time.monotonic() + 30.0
                        except (TimeoutError, socket.timeout):
                            _check_cancelled(cancel_event, "ftps_upload")
                            if time.monotonic() >= stall_deadline:
                                raise
                else:
                    conn.sendall(buf)
        _check_cancelled(cancel_event, "ftps_finalize")
        return self.voidresp()


def upload(
    settings: Settings,
    local_file: str,
    remote_name: str,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    _require_printer_settings(settings)
    _check_cancelled(cancel_event, "ftps_connect")
    ftp = _ImplicitFTPS(context=_tls_context(), timeout=30)
    ftp.connect(settings.printer_ip, 990)
    try:
        _check_cancelled(cancel_event, "ftps_login")
        ftp.login("bblp", settings.access_code)
        ftp.prot_p()
        with open(local_file, "rb") as fh:
            ftp.storbinary_noshutdown(f"STOR {remote_name}", fh, cancel_event=cancel_event)
    finally:
        if cancel_event is not None and cancel_event.is_set():
            try:
                ftp.close()
            except Exception:
                pass
        else:
            try:
                ftp.quit()
            except Exception:
                ftp.close()


def _abort_dispatched_print(session: PrinterSession, *, watch_s: float = 9.0) -> bool:
    """Best-effort emergency MQTT stop when start_print is cancelled right after project_file dispatch.

    Returns True if the printer was observed transitioning out of ACTIVE_STATES into TERMINAL_STATES.
    """
    def _send_stop() -> bool:
        try:
            session.publish({"print": {"sequence_id": _next_sequence_id(), "command": "stop", "param": ""}})
            return True
        except Exception:
            return False

    with session._lock:
        initial_state = str(session.state.get("print", {}).get("gcode_state", "")).upper()
    saw_active = initial_state in ACTIVE_STATES
    sent_stop_while_active = saw_active

    if not _send_stop():
        return False

    # P1S firmware can take several seconds to unpack .gcode.3mf before entering PREPARE.
    # Watch across the unzip window, send stop immediately upon first ACTIVE transition if
    # the initial stop went out while IDLE, and periodically re-send stop while in ACTIVE_STATES.
    deadline = time.monotonic() + watch_s
    last_stop_ts = time.monotonic()
    retries = 0
    while time.monotonic() < deadline:
        with session._lock:
            state_name = str(session.state.get("print", {}).get("gcode_state", "")).upper()
        if state_name in ACTIVE_STATES:
            saw_active = True
            now = time.monotonic()
            if (not sent_stop_while_active) or (retries < 4 and (now - last_stop_ts) >= 1.5):
                sent_stop_while_active = True
                retries += 1
                last_stop_ts = now
                if not _send_stop():
                    return False
                deadline = max(deadline, now + 2.5)
        elif saw_active and state_name in TERMINAL_STATES:
            return True
        time.sleep(0.2)
    with session._lock:
        final_state = str(session.state.get("print", {}).get("gcode_state", "")).upper()
    return saw_active and final_state in TERMINAL_STATES


def start_print(
    settings: Settings,
    sliced_file: str,
    tray_index: int,
    bed_leveling: bool = True,
    timelapse: bool = False,
    *,
    cancel_event: threading.Event | None = None,
    stop_on_cancel_after_dispatch: bool = True,
) -> dict:
    _check_cancelled(cancel_event, "pre_upload")
    name = Path(sliced_file).name
    upload(settings, sliced_file, name, cancel_event=cancel_event)
    _check_cancelled(cancel_event, "post_upload_pre_mqtt")

    url = f"file:///sdcard/{name}" if settings.print_url_style == "sdcard" else f"ftp://{name}"
    use_ams = tray_index != 254
    payload = {
        "print": {
            "sequence_id": _next_sequence_id(),
            "command": "project_file",
            "param": "Metadata/plate_1.gcode",
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": Path(name).stem.replace(".gcode", ""),
            "url": url,
            "md5": "",
            "bed_type": "auto",
            "timelapse": timelapse,
            "bed_leveling": bed_leveling,
            "bed_levelling": bed_leveling,
            "flow_cali": False,
            "vibration_cali": False,
            "layer_inspect": False,
            "use_ams": use_ams,
            "ams_mapping": [tray_index] if use_ams else [],
        }
    }
    with PrinterSession(settings, cancel_event=cancel_event) as session:
        pre_state = session.refresh(cancel_event=cancel_event)
        pre_gcode_state = str(pre_state.get("print", {}).get("gcode_state", "")).upper()
        if pre_gcode_state in ACTIVE_STATES:
            pre_job = pre_state.get("print", {}).get("subtask_name", "")
            raise RuntimeError(
                f"Printer became {pre_gcode_state} (job {pre_job!r}) during upload; refusing to dispatch or disturb active print."
            )
        _check_cancelled(cancel_event, "pre_dispatch")
        dispatched = True
        session.publish(payload)
        try:
            snap = session.wait_for(
                lambda p: p.get("gcode_state") in ACTIVE_STATES or p.get("print_error", 0) not in (0, None),
                timeout=45,
                cancel_event=cancel_event,
            )
        except PrintCancelledError:
            if dispatched and stop_on_cancel_after_dispatch:
                confirmed = _abort_dispatched_print(session)
                detail = (
                    "confirmed stopped"
                    if confirmed
                    else "unconfirmed — call printer_status immediately to verify"
                )
                raise PrintCancelledError(
                    f"start_print cancelled right after MQTT dispatch; sent emergency stop to printer ({detail})."
                ) from None
            raise
    return summarize_status(snap, settings)


def set_chamber_light(settings: Settings, on: bool, *, timeout: float = 6.0) -> dict[str, Any]:
    """Toggle P1S chamber LED via MQTT ledctrl and verify state in lights_report."""
    target = "on" if on else "off"
    bridge = get_monitor_bridge(settings)
    payload = {
        "system": {
            "sequence_id": "0",
            "command": "ledctrl",
            "led_node": "chamber_light",
            "led_mode": target,
            "led_on_time": 500,
            "led_off_time": 500,
            "loop_times": 0,
            "interval_time": 0,
        }
    }
    res = bridge.send_command(
        payload,
        predicate=lambda p: _parse_chamber_light(p) == target,
        timeout=timeout,
    )
    actual_mode = _parse_chamber_light(res["snapshot"].get("print", {}))
    warning: str | None = None
    if res["auth_rejected"]:
        warning = (
            "Chamber light command rejected by Bambu Authorization Control (Cloud mode / Developer Mode off). "
            "Toggle the light manually or enable LAN-Only + Developer Mode."
        )
    elif not res["confirmed"]:
        warning = (
            f"Chamber light did not confirm transition to {target!r} (reported mode: {actual_mode!r}). "
            "Printer may be in Cloud mode where local MQTT writes are ignored."
        )
    return {
        "requested": target,
        "confirmed": res["confirmed"],
        "mode": actual_mode,
        "auth_rejected": res["auth_rejected"],
        "ack_result": res["ack_result"],
        "ack_reason": res["ack_reason"],
        "warning": warning,
    }


def simple_command(settings: Settings, command: str, *, timeout: float = 10.0) -> dict[str, Any]:
    """Send pause/resume/stop over MQTT with ACK and post-state verification."""
    if command not in {"pause", "resume", "stop"}:
        raise ValueError(f"Unsupported command: {command}")

    predicates: dict[str, Callable[[dict[str, Any]], bool]] = {
        "pause": lambda p: p.get("gcode_state") == "PAUSE",
        "resume": lambda p: p.get("gcode_state") in {"RUNNING", "PREPARE"},
        "stop": lambda p: p.get("gcode_state") in TERMINAL_STATES,
    }
    bridge = get_monitor_bridge(settings)
    res = bridge.send_command(
        {"print": {"sequence_id": "0", "command": command, "param": ""}},
        predicate=predicates[command],
        timeout=timeout,
    )
    summary = summarize_status(res["snapshot"], settings)
    warning: str | None = None
    if res["auth_rejected"]:
        warning = (
            f"Command {command!r} was rejected by Bambu Authorization Control "
            "(enable LAN-Only + Developer Mode for local write control)."
        )
    elif not res["confirmed"]:
        warning = (
            f"Command {command!r} was NOT confirmed by printer state (current state: {summary['state']!r}). "
            "If the printer is in Cloud mode, local MQTT write commands are ignored."
        )
    summary.update({
        "command": command,
        "confirmed": res["confirmed"],
        "auth_rejected": res["auth_rejected"],
        "ack_result": res["ack_result"],
        "ack_reason": res["ack_reason"],
        "warning": warning,
    })
    return summary
