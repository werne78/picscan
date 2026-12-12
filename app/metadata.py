"""EXIF- & Metadaten-Extraktion inkl. HEIC-Support und Heuristiken für die KI-Analyse."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

from PIL import ExifTags, Image, ImageOps

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except Exception:
    HEIF_SUPPORTED = False

# EXIF Tag IDs
TAG_MAKE = 271
TAG_MODEL = 272
TAG_SOFTWARE = 305
TAG_DATETIME = 306
TAG_EXIF_IFD = 34665
TAG_GPS_IFD = 34853
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868

SCREENSHOT_NAME_RE = re.compile(
    r"(^|[_\-\s])(screenshot|bildschirmfoto|bildschirmaufnahme|snipping|snip|screen_?shot|greenshot|sharex|lightshot)([_\-\s\d\.]|$)",
    re.IGNORECASE,
)
SCREENSHOT_FOLDER_RE = re.compile(
    r"(^|[\\/])(screenshots?|bildschirmfotos?|screen\s*captures?)([\\/]|$)",
    re.IGNORECASE,
)
SCREENSHOT_SOFTWARE_RE = re.compile(
    r"(snipping|greenshot|sharex|snagit|flameshot|lightshot|screencapture|gnome-screenshot)",
    re.IGNORECASE,
)

# Typische Monitor- und Smartphone-Bildschirmauflösungen (Breite x Höhe, orientierungsunabhängig)
COMMON_SCREEN_RESOLUTIONS = {
    (1280, 720),
    (1366, 768),
    (1440, 900),
    (1536, 864),
    (1600, 900),
    (1680, 1050),
    (1920, 1080),
    (1920, 1200),
    (2560, 1080),
    (2560, 1440),
    (2560, 1600),
    (3440, 1440),
    (3840, 2160),
    (1080, 1920),
    (1080, 2340),
    (1080, 2400),
    (1170, 2532),
    (1179, 2556),
    (1284, 2778),
    (1290, 2796),
    (1440, 3200),
}


def _parse_exif_datetime(raw: Any) -> str:
    if not raw:
        return ""
    text = str(raw).strip().replace("\x00", "")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d"):
        try:
            dt = datetime.strptime(text[:19], fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return ""


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).replace("\x00", "").strip()


def extract_image_metadata(file_path: Path, rel_path: str = "") -> Dict[str, Any]:
    """Liest EXIF-Daten, Auflösung und Metadaten-Signale rein lesend aus."""
    stat = file_path.stat()
    mtime_dt = datetime.fromtimestamp(stat.st_mtime)
    mtime_iso = mtime_dt.strftime("%Y-%m-%d %H:%M:%S")

    width = 0
    height = 0
    exif_date = ""
    camera_make = ""
    camera_model = ""
    software = ""
    has_gps = False
    image_format = file_path.suffix.lstrip(".").upper()

    try:
        with Image.open(file_path) as img:
            image_format = (img.format or image_format).upper()
            exif = img.getexif()
            if exif:
                camera_make = _clean_str(exif.get(TAG_MAKE))
                camera_model = _clean_str(exif.get(TAG_MODEL))
                software = _clean_str(exif.get(TAG_SOFTWARE))
                exif_date = _parse_exif_datetime(exif.get(TAG_DATETIME))

                try:
                    exif_ifd = exif.get_ifd(TAG_EXIF_IFD)
                    if exif_ifd:
                        orig = _parse_exif_datetime(exif_ifd.get(TAG_DATETIME_ORIGINAL))
                        dig = _parse_exif_datetime(exif_ifd.get(TAG_DATETIME_DIGITIZED))
                        exif_date = orig or dig or exif_date
                except Exception:
                    pass

                try:
                    gps_ifd = exif.get_ifd(TAG_GPS_IFD)
                    if gps_ifd and len(gps_ifd) > 0:
                        has_gps = True
                except Exception:
                    pass

            # Größe inkl. EXIF-Orientierung ermitteln
            try:
                transposed = ImageOps.exif_transpose(img)
                width, height = transposed.size
                if transposed is not img:
                    transposed.close()
            except Exception:
                width, height = img.size
    except Exception as exc:
        return {
            "file_size": stat.st_size,
            "mtime_iso": mtime_iso,
            "exif_date": "",
            "width": 0,
            "height": 0,
            "camera_model": "",
            "has_gps": False,
            "metadata": {
                "format": image_format,
                "read_error": str(exc),
                "signals": [],
                "is_obvious_screenshot": False,
                "summary": f"Dateiname: {file_path.name}",
            },
        }

    # Kamera-String sauber kombinieren
    if camera_make and camera_model:
        if camera_make.lower() in camera_model.lower():
            full_camera = camera_model
        else:
            full_camera = f"{camera_make} {camera_model}"
    else:
        full_camera = camera_model or camera_make

    # Metadaten-Signale berechnen
    signals: List[str] = []
    screenshot_evidence = 0

    if SCREENSHOT_NAME_RE.search(file_path.name):
        signals.append("Dateiname deutet auf Screenshot hin")
        screenshot_evidence += 2

    parent_str = rel_path or str(file_path.parent)
    if SCREENSHOT_FOLDER_RE.search(parent_str):
        signals.append("Liegt in einem Screenshot-Ordner")
        screenshot_evidence += 2

    if software and SCREENSHOT_SOFTWARE_RE.search(software):
        signals.append(f"Screenshot-Software in EXIF: {software}")
        screenshot_evidence += 2

    is_screen_res = (width, height) in COMMON_SCREEN_RESOLUTIONS or (height, width) in COMMON_SCREEN_RESOLUTIONS
    if not full_camera and image_format in {"PNG", "BMP"} and is_screen_res:
        signals.append(f"PNG/BMP ohne Kamera-EXIF mit Bildschirm-Auflösung ({width}x{height})")
        screenshot_evidence += 2
    elif not full_camera and image_format == "PNG":
        signals.append("PNG ohne Kamera-EXIF (oft Screenshot, Grafik oder Dokument)")
        screenshot_evidence += 1

    if full_camera:
        signals.append(f"Mit Kamera aufgenommen: {full_camera}")
    else:
        signals.append("Keine Kamera-EXIF-Daten vorhanden")

    if has_gps:
        signals.append("GPS-Standortdaten vorhanden")

    if exif_date:
        signals.append(f"EXIF-Aufnahmedatum: {exif_date}")

    is_obvious_screenshot = (not full_camera) and screenshot_evidence >= 3

    summary_parts = [
        f"Dateiname: {file_path.name}",
        f"Ordner: {file_path.parent.name}",
        f"Format: {image_format}, Auflösung: {width}x{height} px",
    ]
    if full_camera:
        summary_parts.append(f"Kamera: {full_camera}")
    else:
        summary_parts.append("Kamera-EXIF: keine")
    if has_gps:
        summary_parts.append("GPS: vorhanden")
    if software:
        summary_parts.append(f"Software: {software}")
    if signals:
        summary_parts.append("Hinweise: " + "; ".join(signals))

    return {
        "file_size": stat.st_size,
        "mtime_iso": mtime_iso,
        "exif_date": exif_date,
        "width": width,
        "height": height,
        "camera_model": full_camera,
        "has_gps": has_gps,
        "metadata": {
            "format": image_format,
            "software": software,
            "signals": signals,
            "screenshot_evidence": screenshot_evidence,
            "is_obvious_screenshot": is_obvious_screenshot,
            "summary": " | ".join(summary_parts),
        },
    }
