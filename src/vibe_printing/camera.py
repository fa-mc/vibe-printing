"""Pluggable surface-image camera source abstraction shared by monitoring and calibration.

Supports:
  - 'bambu_lan': Bambu Lab P1S/P1P/A1 LAN port-6000 JPEG camera (with optional chamber-light control)
  - 'file':      Local image / phone photo path (with EXIF auto-orientation)
  - 'http':      HTTP(S) snapshot or MJPEG stream URL (ESP32-CAM, OctoPrint/Moonraker webcam, etc.)
  - 'usb':       Optional local USB/UVC macro camera (requires opencv-python when used)
  - 'auto':      image_path -> 'file', else camera_url/VIBE_PRINTING_CAMERA_URL -> 'http', else 'bambu_lan'
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import bambu_cam, bambu_lan
from .config import Settings

try:
    from PIL import Image, ImageOps

    HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    HAS_PIL = False

VALID_CAMERA_SOURCES = ("auto", "bambu_lan", "file", "http", "usb")
MAX_HTTP_IMAGE_BYTES = 20_000_000  # 20 MB cap for high-res phone / macro snapshots
_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"


class CameraSourceError(RuntimeError):
    """Structured error raised when capturing from a CameraSource fails."""

    def __init__(self, message: str, *, source: str = "unknown", reason: str = "capture_error") -> None:
        super().__init__(message)
        self.source = source
        self.reason = reason


@dataclass
class CaptureResult:
    source: str
    sensor_id: str
    path: str
    width: int | None
    height: int | None
    bytes: int
    captured_at: float
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def redact_url(url: str) -> str:
    """Strip credentials (userinfo) and query parameters from a camera URL before logging/display."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
        if not parsed.scheme or not parsed.netloc:
            return "<invalid-url>"
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_part = f":{parsed.port}" if parsed.port else ""
        query_part = "?<redacted>" if parsed.query else ""
        return f"{parsed.scheme}://{host}{port_part}{parsed.path}{query_part}"
    except Exception:  # noqa: BLE001
        return "<redacted-url>"


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    unwrapped = getattr(ip, "ipv4_mapped", None) or ip
    return bool(unwrapped.is_link_local or unwrapped.is_unspecified)


def _check_host_not_metadata(host: str) -> None:
    """Block cloud/link-local metadata addresses (169.254.0.0/16, fe80::/10, 0.0.0.0) while allowing LAN IPs."""
    if not host:
        raise CameraSourceError("Camera URL missing hostname.", source="http", reason="invalid_url")
    lower = host.lower().strip("[]")
    if lower in ("metadata.google.internal", "metadata", "0.0.0.0"):
        raise CameraSourceError(
            f"Blocked camera URL host {lower!r} (link-local/metadata endpoint).",
            source="http",
            reason="blocked_host",
        )
    try:
        ip = ipaddress.ip_address(lower)
    except ValueError:
        try:
            infos = socket.getaddrinfo(lower, None)
        except OSError:
            return
        for info in infos:
            addr_str = str(info[4][0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(addr_str)
            except ValueError:
                continue
            if _is_blocked_ip(resolved_ip):
                raise CameraSourceError(
                    f"Blocked camera URL resolving to link-local/unspecified address ({addr_str}).",
                    source="http",
                    reason="blocked_host",
                )
        return
    if _is_blocked_ip(ip):
        raise CameraSourceError(
            f"Blocked camera URL targeting link-local/unspecified IP ({ip}).",
            source="http",
            reason="blocked_host",
        )


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise CameraSourceError(
            f"Invalid camera URL {redact_url(cleaned)!r}: only http:// and https:// URLs with a host are allowed.",
            source="http",
            reason="invalid_url",
        )
    _check_host_not_metadata(parsed.hostname)
    return cleaned


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate redirect targets against scheme and link-local/metadata SSRF guards."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_http_image_payload(resp: Any, *, max_bytes: int = MAX_HTTP_IMAGE_BYTES) -> bytes:
    """Read a still image or extract the first JPEG frame from an MJPEG multipart stream."""
    ctype = ""
    if hasattr(resp, "headers") and resp.headers is not None:
        try:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
        except Exception:  # noqa: BLE001
            ctype = ""

    if "multipart" in ctype or "x-mixed-replace" in ctype:
        buf = bytearray()
        while len(buf) < max_bytes:
            chunk = resp.read(min(16384, max_bytes - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
            soi = buf.find(_JPEG_SOI)
            if soi != -1:
                eoi = buf.find(_JPEG_EOI, soi + 2)
                if eoi != -1:
                    return bytes(buf[soi : eoi + 2])
        raise CameraSourceError(
            "MJPEG stream did not yield a complete JPEG frame within the safety byte limit.",
            source="http",
            reason="mjpeg_no_frame",
        )

    data = resp.read(max_bytes + 1)
    if not data:
        raise CameraSourceError("Camera URL returned an empty response.", source="http", reason="empty_response")
    if len(data) > max_bytes:
        raise CameraSourceError(
            f"Camera snapshot exceeded {max_bytes} byte safety cap.",
            source="http",
            reason="too_large",
        )
    return bytes(data)


def _inspect_image_size(path: Path) -> tuple[int | None, int | None]:
    if not HAS_PIL:
        return None, None
    try:
        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:  # noqa: BLE001
        return None, None


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.stem}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_save_pil_jpeg(img: "Image.Image", target: Path, *, quality: int = 94) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.stem}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            img.save(fh, format="JPEG", quality=quality)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _normalize_image_file(src: Path, dst: Path) -> tuple[int | None, int | None, list[str]]:
    """Copy or EXIF-transpose *src* into *dst* so rotated phone photos align cleanly."""
    notes: list[str] = []
    dst.parent.mkdir(parents=True, exist_ok=True)
    if HAS_PIL:
        try:
            with Image.open(src) as raw:
                oriented = ImageOps.exif_transpose(raw).convert("RGB")
                w, h = int(oriented.width), int(oriented.height)
                _atomic_save_pil_jpeg(oriented, dst, quality=94)
                if raw.size != oriented.size:
                    notes.append("Applied EXIF orientation transpose to input photo.")
                return w, h, notes
        except Exception as exc:  # noqa: BLE001
            raise CameraSourceError(
                f"Could not decode image file {src}: {exc}",
                source="file",
                reason="decode_error",
            ) from exc
    shutil.copy2(src, dst)
    return None, None, notes


def resolve_camera_source(
    settings: Settings,
    *,
    source: str = "auto",
    image_path: str | None = None,
    camera_url: str | None = None,
) -> str:
    """Resolve 'auto' to a concrete camera source based on provided args and settings."""
    if source not in VALID_CAMERA_SOURCES:
        raise ValueError(f"camera source must be one of {VALID_CAMERA_SOURCES}, got {source!r}")
    if source != "auto":
        return source
    if image_path:
        return "file"
    if (camera_url or settings.camera_url or "").strip():
        return "http"
    if not settings.missing_printer_settings():
        return "bambu_lan"
    raise CameraSourceError(
        "No camera source available: pass image_path (phone/macro photo), set VIBE_PRINTING_CAMERA_URL, "
        "or configure BAMBU_PRINTER_IP / BAMBU_PRINTER_SERIAL / BAMBU_ACCESS_CODE for the P1S LAN camera.",
        source="auto",
        reason="not_configured",
    )


def list_camera_sources(settings: Settings) -> list[dict[str, Any]]:
    """Describe available surface_image camera sources in this environment."""
    bambu_ok = not settings.missing_printer_settings()
    http_url = (settings.camera_url or "").strip()
    try:
        import cv2  # noqa: F401

        usb_ok = True
    except ImportError:
        usb_ok = False
    return [
        {
            "source": "bambu_lan",
            "sensor_id": "bambu_p1s_camera",
            "available": bambu_ok,
            "detail": f"LAN port-6000 camera ({settings.printer_ip})" if bambu_ok else "Configure BAMBU_PRINTER_* env vars",
        },
        {
            "source": "http",
            "sensor_id": "http_snapshot_camera",
            "available": bool(http_url),
            "detail": redact_url(http_url) if http_url else "Set VIBE_PRINTING_CAMERA_URL or pass camera_url",
        },
        {
            "source": "usb",
            "sensor_id": "usb_macro_camera",
            "available": usb_ok,
            "detail": "OpenCV UVC capture ready" if usb_ok else "Install opencv-python for direct USB capture",
        },
        {
            "source": "file",
            "sensor_id": "phone_photo",
            "available": True,
            "detail": "Local JPEG/PNG photo (e.g. phone photo under angled light)",
        },
    ]


def _urlopen_validated(req: urllib.request.Request, *, timeout: float) -> Any:
    opener = urllib.request.build_opener(_ValidatedRedirectHandler)
    return opener.open(req, timeout=timeout)


def capture_surface_image(
    settings: Settings,
    out_dir: Path,
    *,
    source: str = "auto",
    image_path: str | None = None,
    camera_url: str | None = None,
    usb_index: int = 0,
    ensure_light: bool = True,
    timeout: float = 12.0,
    prefix: str = "capture",
) -> CaptureResult:
    """Capture or ingest one RGB surface image into *out_dir* from the selected camera source."""
    resolved = resolve_camera_source(
        settings,
        source=source,
        image_path=image_path,
        camera_url=camera_url,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"
    target = (out_dir / f"{prefix}_{resolved}_{stamp}.jpg").resolve()
    notes: list[str] = []

    if resolved == "file":
        if not image_path:
            raise CameraSourceError("image_path is required when source='file'.", source="file", reason="missing_arg")
        raw_p = Path(image_path)
        src_p = raw_p.resolve() if raw_p.is_absolute() else (settings.workspace_root / raw_p).resolve()
        if not src_p.is_file():
            raise CameraSourceError(f"Image file not found: {src_p}", source="file", reason="not_found")
        w, h, norm_notes = _normalize_image_file(src_p, target)
        notes.extend(norm_notes)
        return CaptureResult(
            source="file",
            sensor_id="phone_photo",
            path=str(target),
            width=w,
            height=h,
            bytes=target.stat().st_size,
            captured_at=time.time(),
            notes=notes,
        )

    if resolved == "http":
        raw_url = (camera_url or settings.camera_url or "").strip()
        if not raw_url:
            raise CameraSourceError(
                "camera_url or VIBE_PRINTING_CAMERA_URL is required when source='http'.",
                source="http",
                reason="missing_arg",
            )
        url = _validate_http_url(raw_url)
        safe_url = redact_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": "vibe-printing/0.1"})
        try:
            with _urlopen_validated(req, timeout=max(2.0, float(timeout))) as resp:
                data = _read_http_image_payload(resp, max_bytes=MAX_HTTP_IMAGE_BYTES)
        except CameraSourceError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CameraSourceError(
                f"Failed to fetch camera snapshot from {safe_url}: {exc}",
                source="http",
                reason="network_error",
            ) from exc
        _atomic_write_bytes(target, data)
        if HAS_PIL:
            try:
                with Image.open(target) as raw:
                    oriented = ImageOps.exif_transpose(raw).convert("RGB")
                    w, h = int(oriented.width), int(oriented.height)
                    _atomic_save_pil_jpeg(oriented, target, quality=94)
            except Exception as exc:  # noqa: BLE001
                target.unlink(missing_ok=True)
                raise CameraSourceError(
                    f"HTTP snapshot from {safe_url} is not a valid image: {exc}",
                    source="http",
                    reason="decode_error",
                ) from exc
        else:
            w, h = None, None
        return CaptureResult(
            source="http",
            sensor_id="http_snapshot_camera",
            path=str(target),
            width=w,
            height=h,
            bytes=target.stat().st_size,
            captured_at=time.time(),
            notes=notes,
        )

    if resolved == "usb":
        try:
            import cv2  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CameraSourceError(
                "USB macro camera capture requires opencv-python (pip install opencv-python-headless), "
                "or pass a saved photo via image_path.",
                source="usb",
                reason="missing_dependency",
            ) from exc
        cap = cv2.VideoCapture(int(usb_index))
        if not cap.isOpened():
            raise CameraSourceError(
                f"Could not open USB camera device index {usb_index}.",
                source="usb",
                reason="device_unavailable",
            )
        try:
            ok, frame = False, None
            for _ in range(5):
                ok, frame = cap.read()
            if not ok or frame is None:
                raise CameraSourceError(
                    f"USB camera {usb_index} returned no frame.",
                    source="usb",
                    reason="empty_frame",
                )
            ok_enc, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 94])
            if not ok_enc:
                raise CameraSourceError("Failed to encode USB camera frame as JPEG.", source="usb", reason="encode_error")
            _atomic_write_bytes(target, bytes(buf))
        finally:
            cap.release()
        w, h = _inspect_image_size(target)
        return CaptureResult(
            source="usb",
            sensor_id=f"usb_macro_cam_{usb_index}",
            path=str(target),
            width=w,
            height=h,
            bytes=target.stat().st_size,
            captured_at=time.time(),
            notes=notes,
        )

    # resolved == "bambu_lan"
    prev_light: str | None = None
    toggled_light = False
    if ensure_light:
        try:
            tel = bambu_lan.get_monitor_telemetry(settings)
            prev_light = str(tel.get("chamber_light") or "unknown")
            if prev_light != "on":
                res = bambu_lan.set_chamber_light(settings, on=True)
                if res.get("confirmed"):
                    toggled_light = True
                    time.sleep(0.35)
                elif res.get("warning"):
                    notes.append(str(res["warning"]))
        except Exception as exc:  # noqa: BLE001
            notes.append(f"Chamber light pre-check skipped: {exc}")

    try:
        saved = bambu_cam.capture_to_files(
            settings,
            out_dir,
            prefix=f"{prefix}_bambu",
            count=1,
            timeout=timeout,
            save_path=target,
        )
    except bambu_cam.CameraError as exc:
        raise CameraSourceError(str(exc), source="bambu_lan", reason=exc.reason) from exc
    finally:
        if toggled_light and prev_light == "off":
            try:
                bambu_lan.set_chamber_light(settings, on=False)
            except Exception:  # noqa: BLE001
                notes.append("Could not restore chamber light to off after capture.")

    entry = saved[0]
    out_p = Path(entry["path"])
    w, h = _inspect_image_size(out_p)
    return CaptureResult(
        source="bambu_lan",
        sensor_id="bambu_p1s_camera",
        path=str(out_p),
        width=w,
        height=h,
        bytes=int(entry["bytes"]),
        captured_at=float(entry["captured_at"]),
        notes=notes,
    )
