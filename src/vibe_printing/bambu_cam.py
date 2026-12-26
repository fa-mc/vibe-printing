"""Bambu Lab P1S / P1P / A1 LAN chamber camera client over implicit TLS port 6000."""

from __future__ import annotations

import socket
import ssl
import struct
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings

CAMERA_PORT = 6000
AUTH_HEADER_SIZE = 80
FRAME_HEADER_SIZE = 16
MAX_FRAME_BYTES = 2_000_000  # P1S 1280x720 JPEGs are typically 30–150 KB
JPEG_SOI = b"\xff\xd8"
JPEG_EOI = b"\xff\xd9"

# P1S only tolerates ~1 concurrent port-6000 camera client; serialize local grabs.
_CAMERA_LOCK = threading.Lock()


class CameraError(RuntimeError):
    """Structured error raised when grabbing frames from the Bambu LAN camera fails."""

    def __init__(self, message: str, reason: str = "camera_error") -> None:
        super().__init__(message)
        self.reason = reason


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def build_auth_packet(access_code: str, username: str = "bblp") -> bytes:
    """Build the 80-byte Bambu P1-series port-6000 authentication packet."""
    user_bytes = username.encode("ascii")
    code_bytes = access_code.encode("ascii")
    if len(user_bytes) > 32:
        raise ValueError("Camera username exceeds 32 ASCII bytes")
    if len(code_bytes) > 32:
        raise ValueError("Printer access_code exceeds 32 ASCII bytes")
    return struct.pack("<IIII32s32s", 0x40, 0x3000, 0, 0, user_bytes, code_bytes)


def _recv_exact(sock: ssl.SSLSocket | socket.socket, n: int, deadline: float) -> bytes:
    """Read exactly *n* bytes before *deadline*, tolerating TCP fragmentation."""
    buf = bytearray()
    while len(buf) < n:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CameraError("Timed out reading camera stream from printer", reason="timeout")
        sock.settimeout(min(remaining, 2.0))
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout as exc:
            if time.monotonic() >= deadline:
                raise CameraError("Timed out reading camera stream from printer", reason="timeout") from exc
            continue
        except OSError as exc:
            raise CameraError(f"Camera socket error: {exc}", reason="network_error") from exc
        if not chunk:
            raise CameraError(
                "Camera connection closed by printer (wrong access code, LAN-only camera busy, or Studio/Handy live view active)",
                reason="auth_or_closed",
            )
        buf.extend(chunk)
    return bytes(buf)


def validate_jpeg_payload(payload: bytes) -> bytes:
    """Validate JPEG SOI/EOI markers, trimming any trailing null padding from firmware."""
    trimmed = payload.rstrip(b"\x00")
    if not trimmed.startswith(JPEG_SOI):
        raise CameraError("Camera payload missing JPEG SOI marker", reason="corrupt_frame")
    eoi_idx = trimmed.rfind(JPEG_EOI)
    if eoi_idx == -1 or eoi_idx < len(trimmed) - 16:
        raise CameraError("Camera payload missing JPEG EOI marker", reason="corrupt_frame")
    return trimmed[: eoi_idx + 2]


def read_frames_from_stream(
    sock: ssl.SSLSocket | socket.socket,
    *,
    count: int = 1,
    deadline: float,
    spacing_s: float = 0.0,
) -> list[bytes]:
    """Read *count* validated JPEG frames from an already-authenticated port-6000 stream."""
    if count < 1:
        raise ValueError("count must be >= 1")
    frames: list[bytes] = []
    last_kept_ts = 0.0
    while len(frames) < count:
        if time.monotonic() >= deadline:
            raise CameraError("Timed out waiting for JPEG frame from printer camera", reason="timeout")
        hdr = _recv_exact(sock, FRAME_HEADER_SIZE, deadline)
        payload_size, _itype, _flags, _reserved = struct.unpack("<IIII", hdr)
        if payload_size == 0:
            continue
        if payload_size > MAX_FRAME_BYTES:
            raise CameraError(
                f"Camera stream desynced (frame header reported {payload_size} bytes > {MAX_FRAME_BYTES} cap)",
                reason="corrupt_frame",
            )
        raw_payload = _recv_exact(sock, payload_size, deadline)
        # Non-JPEG metadata/audio packets (if any) are skipped cleanly unless header is clearly corrupted.
        if not raw_payload.startswith(JPEG_SOI):
            continue
        jpeg = validate_jpeg_payload(raw_payload)
        now = time.monotonic()
        if frames and spacing_s > 0.0 and (now - last_kept_ts) < spacing_s:
            continue
        frames.append(jpeg)
        last_kept_ts = now
    return frames


def capture_frames(
    settings: Settings,
    *,
    count: int = 1,
    timeout: float = 10.0,
    spacing_s: float = 0.0,
    port: int = CAMERA_PORT,
) -> list[bytes]:
    """Connect to the P1S camera on LAN port 6000, grab *count* JPEG frames, and close immediately."""
    missing = settings.missing_printer_settings()
    if missing:
        raise CameraError(
            f"Printer camera not configured; missing {', '.join(missing)}.",
            reason="not_configured",
        )
    if count < 1 or count > 5:
        raise ValueError("count must be between 1 and 5")

    auth = build_auth_packet(settings.access_code)
    # Allocate enough time for ~0.5 FPS P1S camera when multiple frames are requested.
    effective_timeout = max(float(timeout), 4.0 + count * max(2.5, spacing_s + 1.0))

    with _CAMERA_LOCK:
        deadline = time.monotonic() + effective_timeout
        raw_sock: socket.socket | None = None
        tls_sock: ssl.SSLSocket | None = None
        try:
            connect_timeout = min(max(deadline - time.monotonic(), 1.0), 5.0)
            raw_sock = socket.create_connection((settings.printer_ip, port), timeout=connect_timeout)
            raw_sock.settimeout(min(max(deadline - time.monotonic(), 1.0), 5.0))
            ctx = _tls_context()
            tls_sock = ctx.wrap_socket(raw_sock, server_hostname=settings.printer_ip)
            tls_sock.settimeout(min(max(deadline - time.monotonic(), 1.0), 5.0))
            tls_sock.sendall(auth)
            return read_frames_from_stream(
                tls_sock,
                count=count,
                deadline=deadline,
                spacing_s=spacing_s,
            )
        except CameraError:
            raise
        except socket.timeout as exc:
            raise CameraError(
                f"Timed out connecting to printer camera at {settings.printer_ip}:{port}",
                reason="timeout",
            ) from exc
        except OSError as exc:
            raise CameraError(
                f"Failed to connect to printer camera at {settings.printer_ip}:{port}: {exc}",
                reason="network_error",
            ) from exc
        finally:
            # Never call ssl_sock.unwrap() — P1S TLS camera daemon hangs on bidirectional close_notify.
            for s in (tls_sock, raw_sock):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


def capture_to_files(
    settings: Settings,
    out_dir: Path,
    *,
    prefix: str = "snapshot",
    count: int = 1,
    timeout: float = 10.0,
    spacing_s: float = 0.0,
    save_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Capture JPEG frame(s) and save them atomically to disk, returning metadata dicts."""
    frames = capture_frames(settings, count=count, timeout=timeout, spacing_s=spacing_s)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    saved: list[dict[str, Any]] = []
    for idx, data in enumerate(frames):
        if save_path is not None and count == 1:
            target = save_path
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            suffix = f"_{idx + 1}" if count > 1 else ""
            target = out_dir / f"{prefix}_{stamp}{suffix}.jpg"
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
        saved.append({
            "path": str(target.resolve()),
            "bytes": len(data),
            "captured_at": time.time(),
        })
    return saved
