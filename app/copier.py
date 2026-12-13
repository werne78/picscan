"""Sichere Kopier-Engine mit konfigurierbarem Ordner- & Namensschema (Non-Destruktiv)."""

from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from app.config import AppConfig

INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MULTI_SPACE_RE = re.compile(r"\s+")
PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def _sanitize_segment(value: str, fallback: str = "Unbekannt") -> str:
    cleaned = INVALID_WIN_CHARS_RE.sub("_", str(value or ""))
    cleaned = MULTI_SPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned[:80]


def _extract_datetime(image_record: Dict[str, Any]) -> datetime:
    for field in ("exif_date", "mtime_iso"):
        raw = str(image_record.get(field) or "").strip()
        if raw:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return datetime.strptime(raw[:19], fmt)
                except ValueError:
                    continue
    return datetime.now()


def build_template_context(
    image_record: Dict[str, Any],
    cfg: AppConfig,
    category_key: str,
    seq: int = 1,
) -> Dict[str, str]:
    dt = _extract_datetime(image_record)
    cat_label = cfg.category_names.get(category_key, category_key.capitalize())
    orig_stem = Path(str(image_record.get("file_name") or "bild.jpg")).stem
    ext = str(image_record.get("file_ext") or "jpg").lstrip(".").lower()
    subcat = _sanitize_segment(image_record.get("ai_subcategory") or "Sonstiges", "Sonstiges")
    tag = _sanitize_segment(image_record.get("ai_tag") or "bild", "bild")
    camera = _sanitize_segment(image_record.get("camera_model") or "Unbekannt", "Unbekannt")

    return {
        "category": _sanitize_segment(cat_label, "Review"),
        "category_key": _sanitize_segment(category_key, "review"),
        "subcategory": subcat,
        "year": dt.strftime("%Y"),
        "month": dt.strftime("%m"),
        "day": dt.strftime("%d"),
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H-%M-%S"),
        "tag": tag,
        "orig": _sanitize_segment(orig_stem, "bild"),
        "ext": _sanitize_segment(ext, "jpg"),
        "seq": f"{seq:04d}",
        "camera": camera,
    }


def render_pattern(pattern: str, context: Dict[str, str]) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return context.get(key, match.group(0))

    return PLACEHOLDER_RE.sub(_replace, pattern)


def compute_destination_path(
    image_record: Dict[str, Any],
    cfg: AppConfig,
    category_key: str,
    target_root: Path,
    seq: int = 1,
) -> Path:
    """Berechnet den sicheren, kollisionsfreien Zielpfad innerhalb von target_root."""
    ctx = build_template_context(image_record, cfg, category_key, seq=seq)

    # Ordner-Pattern segmentweise sicher auflösen
    raw_folder = render_pattern(cfg.folder_pattern or "{category}/{year}", ctx)
    segments = [
        _sanitize_segment(seg, "Sonstiges")
        for seg in re.split(r"[\\/]+", raw_folder)
        if seg.strip()
    ]
    dest_dir = target_root.resolve()
    for seg in segments:
        dest_dir = dest_dir / seg

    # Dateinamen-Pattern auflösen
    raw_filename = render_pattern(cfg.filename_pattern or "{date}_{category}_{tag}_{orig}.{ext}", ctx)
    safe_filename = _sanitize_segment(raw_filename, f"{ctx['date']}_{ctx['orig']}.{ctx['ext']}")
    if not safe_filename.lower().endswith(f".{ctx['ext'].lower()}"):
        safe_filename = f"{safe_filename}.{ctx['ext']}"

    candidate = (dest_dir / safe_filename).resolve()

    # Path-Traversal-Schutz: Ziel muss strikt innerhalb von target_root liegen
    root_resolved = target_root.resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("Zielpfad liegt außerhalb des konfigurierten Zielordners.") from exc

    # Kollisionsschutz: niemals bestehende Zieldatei überschreiben
    if candidate.exists():
        stem = candidate.stem
        suffix = candidate.suffix
        counter = 1
        while True:
            alt = candidate.with_name(f"{stem}_{counter}{suffix}")
            if not alt.exists():
                candidate = alt
                break
            counter += 1

    return candidate


def preview_target_path(cfg: AppConfig, sample_category: str = "wichtig") -> str:
    """Erzeugt einen realistischen Beispielpfad für die Live-Vorschau in den Einstellungen."""
    sample_record = {
        "file_name": "IMG_4821.jpg",
        "file_ext": "jpg",
        "exif_date": "2025-08-14 17:32:10",
        "mtime_iso": "2025-08-14 17:32:10",
        "ai_subcategory": "Urlaub" if sample_category == "wichtig" else ("Screenshot" if sample_category == "unwichtig" else "Unklar"),
        "ai_tag": "familie_strand" if sample_category == "wichtig" else ("typenschild" if sample_category == "unwichtig" else "pruefen"),
        "camera_model": "iPhone 15 Pro",
    }
    ctx = build_template_context(sample_record, cfg, sample_category, seq=42)
    raw_folder = render_pattern(cfg.folder_pattern or "{category}/{year}", ctx)
    segments = [
        _sanitize_segment(seg, "Sonstiges")
        for seg in re.split(r"[\\/]+", raw_folder)
        if seg.strip()
    ]
    raw_filename = render_pattern(cfg.filename_pattern or "{date}_{category}_{tag}_{orig}.{ext}", ctx)
    safe_filename = _sanitize_segment(raw_filename, "beispiel.jpg")
    if not safe_filename.lower().endswith(".jpg"):
        safe_filename = f"{safe_filename}.jpg"
    return "/".join([*segments, safe_filename])


def resolve_video_target_root(cfg: AppConfig) -> Path:
    """Ermittelt den separaten Zielordner für Videos (Fallback: <Zielordner>/Videos)."""
    if cfg.video_target_dir.strip():
        return Path(cfg.video_target_dir).resolve()
    if cfg.target_dir.strip():
        return (Path(cfg.target_dir).resolve() / "Videos")
    raise ValueError("Kein Zielordner für Videos konfiguriert.")


def preview_video_target_path(cfg: AppConfig) -> str:
    """Erzeugt einen Beispielpfad für Videos (ohne Wichtig/Unwichtig/Review-Ebene)."""
    sample_record = {
        "file_name": "VID_20250814_173210.mp4",
        "file_ext": "mp4",
        "exif_date": "2025-08-14 17:32:10",
        "mtime_iso": "2025-08-14 17:32:10",
        "ai_subcategory": "Video",
        "ai_tag": "video",
        "camera_model": "Unbekannt",
    }
    ctx = build_template_context(sample_record, cfg, "video", seq=42)
    ctx["category"] = "Video"
    raw_folder = render_pattern(cfg.video_folder_pattern or "", ctx)
    segments = [
        _sanitize_segment(seg, "Sonstiges")
        for seg in re.split(r"[\\/]+", raw_folder)
        if seg.strip()
    ]
    raw_filename = render_pattern(cfg.video_filename_pattern or "{date}_{orig}.{ext}", ctx)
    safe_filename = _sanitize_segment(raw_filename, "beispiel.mp4")
    if not safe_filename.lower().endswith(".mp4"):
        safe_filename = f"{safe_filename}.mp4"
    return "/".join([*segments, safe_filename])


def copy_video_safely(
    video_record: Dict[str, Any],
    cfg: AppConfig,
    seq: int = 1,
) -> Path:
    """Legt eine Kopie einer Videodatei im separaten Video-Zielordner an (Original bleibt unberührt)."""
    source_path = Path(video_record["source_path"]).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"Originalvideo nicht gefunden: {source_path}")

    target_root = resolve_video_target_root(cfg)
    target_root.mkdir(parents=True, exist_ok=True)

    ctx = build_template_context(video_record, cfg, "video", seq=seq)
    ctx["category"] = "Video"

    raw_folder = render_pattern(cfg.video_folder_pattern or "", ctx)
    segments = [
        _sanitize_segment(seg, "Sonstiges")
        for seg in re.split(r"[\\/]+", raw_folder)
        if seg.strip()
    ]
    dest_dir = target_root
    for seg in segments:
        dest_dir = dest_dir / seg

    raw_filename = render_pattern(cfg.video_filename_pattern or "{date}_{orig}.{ext}", ctx)
    safe_filename = _sanitize_segment(raw_filename, f"{ctx['date']}_{ctx['orig']}.{ctx['ext']}")
    if not safe_filename.lower().endswith(f".{ctx['ext'].lower()}"):
        safe_filename = f"{safe_filename}.{ctx['ext']}"

    candidate = (dest_dir / safe_filename).resolve()
    try:
        candidate.relative_to(target_root)
    except ValueError as exc:
        raise ValueError("Video-Zielpfad liegt außerhalb des konfigurierten Video-Zielordners.") from exc

    if candidate.exists():
        stem = candidate.stem
        suffix = candidate.suffix
        counter = 1
        while True:
            alt = candidate.with_name(f"{stem}_{counter}{suffix}")
            if not alt.exists():
                candidate = alt
                break
            counter += 1

    candidate.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, candidate)
    return candidate


def copy_image_safely(
    image_record: Dict[str, Any],
    cfg: AppConfig,
    category_key: str,
    seq: int = 1,
) -> Path:
    """Legt eine Kopie im Zielordner an. Originaldateien werden NIEMALS verändert oder gelöscht."""
    if not cfg.target_dir.strip():
        raise ValueError("Kein Zielordner konfiguriert.")

    source_path = Path(image_record["source_path"]).resolve()
    if not source_path.is_file():
        raise FileNotFoundError(f"Originaldatei nicht gefunden: {source_path}")

    target_root = Path(cfg.target_dir).resolve()
    target_root.mkdir(parents=True, exist_ok=True)

    dest_path = compute_destination_path(
        image_record=image_record,
        cfg=cfg,
        category_key=category_key,
        target_root=target_root,
        seq=seq,
    )
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_path, dest_path)
    return dest_path


def cleanup_previous_target_copy(old_target_path: str, source_path: str, target_dir: str) -> None:
    """Entfernt nach manueller Umklassifizierung ausschließlich eine frühere KOPIE im Zielordner."""
    if not old_target_path or not target_dir:
        return
    try:
        old_p = Path(old_target_path).resolve()
        src_p = Path(source_path).resolve()
        root_p = Path(target_dir).resolve()
        # Doppelte Sicherheitsprüfung: niemals die Originaldatei und nur innerhalb target_dir!
        if old_p == src_p:
            return
        old_p.relative_to(root_p)
        if old_p.is_file():
            old_p.unlink()
    except Exception:
        pass
