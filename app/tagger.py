"""Portables XMP/IPTC/Windows-XPKeywords Tagging über ExifTool (ausschließlich für Kopien!)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import EXIFTOOL_DIR


def find_exiftool() -> Optional[Path]:
    """Sucht zuerst das gebündelte portable ExifTool, danach optional im System-PATH."""
    candidates = [
        EXIFTOOL_DIR / "exiftool.exe",
        EXIFTOOL_DIR / "exiftool(-k).exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    which = shutil.which("exiftool")
    if which:
        return Path(which)
    return None


def get_exiftool_status() -> Dict[str, Any]:
    exe = find_exiftool()
    if not exe:
        return {"available": False, "path": "", "version": ""}
    try:
        kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run([str(exe), "-ver"], **kwargs)
        version = proc.stdout.strip() if proc.returncode == 0 else ""
        return {"available": True, "path": str(exe), "version": version}
    except Exception:
        return {"available": False, "path": str(exe), "version": ""}


def write_metadata_to_copy(
    *,
    target_path: Path,
    source_path: Path,
    target_root: Path,
    keywords: List[str],
    description: str = "",
    allow_target_in_place: bool = False,
    source_root: Optional[Path] = None,
) -> tuple[bool, str]:
    """
    Schreibt XMP:Subject, IPTC:Keywords, EXIF:XPKeywords (Windows Explorer) und Beschreibungen
    ausschließlich in Dateien innerhalb des Zielordners. Originaldateien im Quellordner werden NIEMALS angefasst.
    """
    exe = find_exiftool()
    if not exe:
        return False, "ExifTool nicht gefunden."

    tgt = target_path.resolve()
    src = source_path.resolve()
    root = target_root.resolve()

    # Sicherheitsprüfungen: immer strikt innerhalb target_root, niemals im Quellordner
    if not allow_target_in_place and tgt == src:
        return False, "Sicherheitsabbruch: Zielpfad entspricht Originaldatei."
    try:
        tgt.relative_to(root)
    except ValueError:
        return False, "Sicherheitsabbruch: Zielpfad liegt außerhalb des Zielordners."
    if source_root is not None and str(source_root).strip():
        try:
            tgt.relative_to(source_root.resolve())
            return False, "Sicherheitsabbruch: Datei liegt im Quellordner (Originale werden nie geändert)."
        except ValueError:
            pass
    if not tgt.is_file():
        return False, f"Zieldatei nicht gefunden: {tgt}"

    # Bereinigte Keywords
    clean_kws: List[str] = []
    seen: set[str] = set()
    for kw in keywords:
        c = str(kw or "").strip()
        if c and c.lower() not in seen:
            seen.add(c.lower())
            clean_kws.append(c)

    clean_desc = (description or "").strip()
    if not clean_kws and not clean_desc:
        return True, "Keine Schlagworte/Beschreibung vorhanden."

    # ExifTool-Argumente (UTF-8 für Umlaute, -P erhält Zeitstempel, -overwrite_original nur auf der Kopie)
    args: List[str] = [
        str(exe),
        "-overwrite_original",
        "-P",
        "-charset",
        "filename=UTF8",
        "-charset",
        "utf8",
        "-charset",
        "iptc=UTF8",
        "-XMP-dc:Subject=",
        "-IPTC:Keywords=",
        "-EXIF:XPKeywords=",
    ]

    for kw in clean_kws:
        args.append(f"-XMP-dc:Subject+={kw}")
        args.append(f"-IPTC:Keywords+={kw}")

    if clean_kws:
        # Windows Explorer liest EXIF:XPKeywords (Semikolon-separiert) nativ als „Markierungen“
        args.append(f"-EXIF:XPKeywords={'; '.join(clean_kws)}")

    if clean_desc:
        args.append(f"-XMP-dc:Description={clean_desc}")
        args.append(f"-IPTC:Caption-Abstract={clean_desc}")
        args.append(f"-EXIF:ImageDescription={clean_desc}")
        args.append(f"-EXIF:XPComment={clean_desc}")

    args.append(str(tgt))

    try:
        kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 30}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run(args, **kwargs)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return False, f"ExifTool-Fehler: {err[:250]}"
        return True, "OK"
    except Exception as exc:
        return False, f"ExifTool-Ausnahme: {exc}"
