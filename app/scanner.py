"""Rekursiver Read-Only-Bildscanner mit SHA-256-Hashing und Thumbnail-Cache."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Callable, Dict, List, Optional

from PIL import Image, ImageOps

from app.config import (
    SUPPORTED_IMAGE_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
    THUMBNAILS_DIR,
    ensure_data_dirs,
)
from app.metadata import extract_image_metadata

THUMBNAIL_MAX_SIZE = (360, 360)


def is_video_file(file_path: Path) -> bool:
    return file_path.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ensure_thumbnail(file_path: Path, sha256: str) -> str:
    """Erstellt ein kleines JPEG-Vorschaubild im lokalen Cache (Original unberührt)."""
    ensure_data_dirs()
    thumb_name = f"{sha256[:20]}.jpg"
    thumb_path = THUMBNAILS_DIR / thumb_name
    if thumb_path.exists():
        return thumb_name

    try:
        with Image.open(file_path) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail(THUMBNAIL_MAX_SIZE, Image.Resampling.LANCZOS)
            img.save(thumb_path, format="JPEG", quality=80, optimize=True)
        return thumb_name
    except Exception:
        return ""


def _is_subpath(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def discover_image_files(
    source_dir: Path,
    target_dir: Optional[Path] = None,
    *,
    include_videos: bool = False,
    video_target_dir: Optional[Path] = None,
) -> List[Path]:
    """Findet rekursiv alle unterstützten Bild- (und optional Video-)Dateien."""
    source_resolved = source_dir.resolve()
    excluded_roots: List[Path] = []
    for cand in (target_dir, video_target_dir):
        if cand and str(cand).strip():
            excluded_roots.append(cand.resolve())

    allowed_exts = (
        SUPPORTED_IMAGE_EXTENSIONS | SUPPORTED_VIDEO_EXTENSIONS
        if include_videos
        else SUPPORTED_IMAGE_EXTENSIONS
    )

    found: List[Path] = []
    for root, dirs, files in os.walk(source_resolved):
        root_path = Path(root)

        # Zielordner niemals rekursiv mitscannen, falls sie im Quellordner liegen
        if excluded_roots:
            dirs[:] = [
                d
                for d in dirs
                if not any(
                    _is_subpath(root_path / d, ex) or (root_path / d).resolve() == ex
                    for ex in excluded_roots
                )
            ]
            if any(root_path == ex or _is_subpath(root_path, ex) for ex in excluded_roots):
                continue

        # Versteckte Systemordner überspringen
        dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in {"$recycle.bin", "system volume information"}]

        for fname in sorted(files):
            fpath = root_path / fname
            if fpath.suffix.lower() in allowed_exts:
                found.append(fpath)

    return found


def scan_single_file(file_path: Path, source_root: Path) -> Dict:
    """Liest Metadaten, SHA-256 und Thumbnail einer einzelnen Bild- oder Videodatei (Read-Only)."""
    from datetime import datetime

    resolved = file_path.resolve()
    try:
        rel_path = str(resolved.relative_to(source_root.resolve()))
    except ValueError:
        rel_path = resolved.name

    sha256 = compute_sha256(resolved)

    if is_video_file(resolved):
        stat = resolved.stat()
        mtime_iso = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "source_path": str(resolved),
            "rel_path": rel_path,
            "file_name": resolved.name,
            "file_ext": resolved.suffix.lstrip(".").lower(),
            "sha256": sha256,
            "thumbnail_name": "",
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
                "media_type": "video",
                "format": resolved.suffix.lstrip(".").upper(),
                "signals": ["Videodatei"],
                "is_obvious_screenshot": False,
                "summary": f"Video: {resolved.name}",
            },
        }

    meta_info = extract_image_metadata(resolved, rel_path=rel_path)
    meta_info["metadata"]["media_type"] = "image"
    thumb_name = ensure_thumbnail(resolved, sha256)

    return {
        "source_path": str(resolved),
        "rel_path": rel_path,
        "file_name": resolved.name,
        "file_ext": resolved.suffix.lstrip(".").lower(),
        "sha256": sha256,
        "thumbnail_name": thumb_name,
        **meta_info,
    }
