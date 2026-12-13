"""EXIF- & Metadaten-Extraktion inkl. HEIC-Support und Heuristiken für die KI-Analyse."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import ExifTags, Image, ImageOps

from app.geocoder import reverse_geocode

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except Exception:
    HEIF_SUPPORTED = False

# EXIF Tag IDs
TAG_MAKE = 271
TAG_MODEL = 272
TAG_ORIENTATION = 274
TAG_SOFTWARE = 305
TAG_DATETIME = 306
TAG_EXIF_IFD = 34665
TAG_GPS_IFD = 34853
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868
TAG_XP_COMMENT = 40092
TAG_XP_KEYWORDS = 40094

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


def _rational_to_float(val: Any) -> Optional[float]:
    try:
        if isinstance(val, tuple) and len(val) == 2:
            num, den = float(val[0]), float(val[1])
            return num / den if den != 0 else None
        return float(val)
    except Exception:
        return None


def _extract_gps_coords(gps_ifd: Any) -> Tuple[Optional[float], Optional[float]]:
    """Konvertiert EXIF GPSLatitude/GPSLongitude (DMS) sicher in Dezimalgrad."""
    if not gps_ifd:
        return None, None

    def _dms_to_deg(dms: Any, ref: Any) -> Optional[float]:
        if not dms or len(dms) < 3:
            return None
        d = _rational_to_float(dms[0])
        m = _rational_to_float(dms[1])
        s = _rational_to_float(dms[2])
        if d is None or m is None or s is None:
            return None
        deg = d + (m / 60.0) + (s / 3600.0)
        ref_str = _clean_str(ref).upper()
        if ref_str in {"S", "W"}:
            deg = -abs(deg)
        return round(deg, 6)

    # EXIF GPS-Tag-IDs: 1=LatRef, 2=Lat, 3=LonRef, 4=Lon
    lat = _dms_to_deg(gps_ifd.get(2), gps_ifd.get(1))
    lon = _dms_to_deg(gps_ifd.get(4), gps_ifd.get(3))
    if lat is None or lon is None:
        return None, None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None, None
    if lat == 0.0 and lon == 0.0:
        return None, None
    return lat, lon


def extract_gps_only(file_path: Path) -> Dict[str, Any]:
    """Liest ausschließlich EXIF-GPS-Koordinaten + Offline-Ortsnamen aus dem Datei-Header (ohne Pixel-Dekodierung)."""
    try:
        with Image.open(file_path) as img:
            exif = img.getexif()
            if not exif:
                return {"has_gps": False, "gps_lat": None, "gps_lon": None, "geo_city": "", "geo_country": ""}
            gps_ifd = exif.get_ifd(TAG_GPS_IFD)
            if not gps_ifd:
                return {"has_gps": False, "gps_lat": None, "gps_lon": None, "geo_city": "", "geo_country": ""}
            gps_lat, gps_lon = _extract_gps_coords(gps_ifd)
            if gps_lat is None or gps_lon is None:
                return {"has_gps": False, "gps_lat": None, "gps_lon": None, "geo_city": "", "geo_country": ""}
            geo = reverse_geocode(gps_lat, gps_lon)
            return {
                "has_gps": True,
                "gps_lat": gps_lat,
                "gps_lon": gps_lon,
                "geo_city": geo.get("city", ""),
                "geo_country": geo.get("country", ""),
            }
    except Exception:
        return {"has_gps": False, "gps_lat": None, "gps_lon": None, "geo_city": "", "geo_country": ""}


def _decode_xp_string(raw: Any) -> str:
    """Dekodiert Windows EXIF XPKeywords / XPComment (UTF-16LE Bytes oder String)."""
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        try:
            return raw.decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
        except Exception:
            return ""
    if isinstance(raw, (tuple, list)):
        try:
            return bytes(raw).decode("utf-16-le", errors="ignore").replace("\x00", "").strip()
        except Exception:
            return ""
    return str(raw).replace("\x00", "").strip()


def extract_embedded_tags(file_path: Path) -> Dict[str, Any]:
    """
    Liest bereits eingebettete Schlagworte & Beschreibungen (XMP-dc:Subject/Description,
    EXIF:XPKeywords/XPComment) rein lesend aus dem Datei-Header (ohne Pixel-Dekodierung).
    """
    keywords: List[str] = []
    seen: set[str] = set()
    description = ""

    def _add_kw(val: str) -> None:
        c = val.strip()
        if c and c.lower() not in seen:
            seen.add(c.lower())
            keywords.append(c)

    try:
        with Image.open(file_path) as img:
            # 1. EXIF XPKeywords (40094) & XPComment (40092)
            exif = img.getexif()
            if exif:
                xp_kw = _decode_xp_string(exif.get(TAG_XP_KEYWORDS))
                if xp_kw:
                    for part in re.split(r"[;,]+", xp_kw):
                        _add_kw(part)
                xp_desc = _decode_xp_string(exif.get(TAG_XP_COMMENT))
                if xp_desc:
                    description = xp_desc

            # 2. XMP-Packet (dc:subject & dc:description)
            xmp_raw = img.info.get("xmp")
            if isinstance(xmp_raw, (bytes, bytearray)):
                xmp_text = xmp_raw.decode("utf-8", errors="ignore")
            elif isinstance(xmp_raw, str):
                xmp_text = xmp_raw
            else:
                xmp_text = ""

            if xmp_text:
                subj_m = re.search(r"<dc:subject\b[^>]*>(.*?)</dc:subject>", xmp_text, re.DOTALL | re.IGNORECASE)
                if subj_m:
                    for li in re.findall(r"<rdf:li\b[^>]*>(.*?)</rdf:li>", subj_m.group(1), re.DOTALL | re.IGNORECASE):
                        _add_kw(re.sub(r"<[^>]+>", "", li))
                if not description:
                    desc_m = re.search(r"<dc:description\b[^>]*>(.*?)</dc:description>", xmp_text, re.DOTALL | re.IGNORECASE)
                    if desc_m:
                        li_m = re.search(r"<rdf:li\b[^>]*>(.*?)</rdf:li>", desc_m.group(1), re.DOTALL | re.IGNORECASE)
                        if li_m:
                            description = re.sub(r"<[^>]+>", "", li_m.group(1)).strip()
    except Exception:
        pass

    return {"keywords": keywords, "description": description}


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
    gps_lat: Optional[float] = None
    gps_lon: Optional[float] = None
    geo_city = ""
    geo_country = ""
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
                        gps_lat, gps_lon = _extract_gps_coords(gps_ifd)
                        has_gps = gps_lat is not None and gps_lon is not None
                        if has_gps:
                            geo = reverse_geocode(gps_lat, gps_lon)
                            geo_city = geo.get("city", "")
                            geo_country = geo.get("country", "")
                except Exception:
                    pass

            # Größe inkl. EXIF-Orientierung ohne vollständige Pixel-Dekodierung ermitteln
            width, height = img.size
            try:
                if exif and exif.get(TAG_ORIENTATION) in {5, 6, 7, 8}:
                    width, height = height, width
            except Exception:
                pass
    except Exception as exc:
        return {
            "file_size": stat.st_size,
            "mtime_iso": mtime_iso,
            "exif_date": "",
            "width": 0,
            "height": 0,
            "camera_model": "",
            "has_gps": False,
            "gps_lat": None,
            "gps_lon": None,
            "geo_city": "",
            "geo_country": "",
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
        loc_text = ", ".join(p for p in (geo_city, geo_country) if p)
        if loc_text:
            signals.append(f"GPS-Standort: {loc_text}")
        else:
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
        loc_text = ", ".join(p for p in (geo_city, geo_country) if p)
        summary_parts.append(f"GPS: {loc_text}" if loc_text else "GPS: vorhanden")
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
        "gps_lat": gps_lat,
        "gps_lon": gps_lon,
        "geo_city": geo_city,
        "geo_country": geo_country,
        "metadata": {
            "format": image_format,
            "software": software,
            "signals": signals,
            "screenshot_evidence": screenshot_evidence,
            "is_obvious_screenshot": is_obvious_screenshot,
            "summary": " | ".join(summary_parts),
        },
    }
