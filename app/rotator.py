"""Verlustfreie Bildrotation ausschließlich für Zielkopien (ExifTool EXIF-Orientation / verlustfreies PNG/BMP)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageOps

from app.tagger import find_exiftool

# Gruppentabelle: EXIF-Orientation-Wert nach einer Drehung um +90° im Uhrzeigersinn (CW)
_ROTATE_90_CW_MAP: Dict[int, int] = {
    1: 6,
    6: 3,
    3: 8,
    8: 1,
    2: 7,
    7: 4,
    4: 5,
    5: 2,
}

# Formate, bei denen Pillow verlustfrei die Pixel drehen kann (EXIF-Orientation wird dort oft ignoriert)
_PIXEL_LOSSLESS_EXTS = {".png", ".bmp"}


def compute_next_exif_orientation(current_orientation: int, degrees_cw: int) -> int:
    """Berechnet den neuen EXIF-Orientation-Wert (1..8) nach Drehung um degrees_cw (0/90/180/270)."""
    cur = current_orientation if current_orientation in _ROTATE_90_CW_MAP else 1
    steps = (int(degrees_cw) % 360) // 90
    val = cur
    for _ in range(steps):
        val = _ROTATE_90_CW_MAP[val]
    return val


def is_missing_camera_exif(image_record: Dict[str, Any]) -> bool:
    """
    Erkennt Bilder ohne Kamera-EXIF-Infos (z. B. eingescannte analoge Fotos oder EXIF-lose Exporte).
    """
    if (image_record.get("camera_model") or "").strip():
        return False
    # Falls bereits ein explizites EXIF-Orientation-Tag != 1 vorliegt, hat das Bild bereits Orientierungs-EXIF
    try:
        import json

        meta = json.loads(image_record.get("metadata_json") or "{}")
        orient = int(meta.get("orientation") or 1)
        if orient != 1:
            return False
    except Exception:
        pass
    return True


def _validate_target_safety(
    *,
    target_path: Path,
    source_path: Path,
    target_root: Path,
    allow_target_in_place: bool,
    source_root: Optional[Path],
) -> Tuple[bool, str]:
    tgt = target_path.resolve()
    src = source_path.resolve()
    root = target_root.resolve()

    if not allow_target_in_place and tgt == src:
        return False, "Sicherheitsabbruch: Zielpfad entspricht Originaldatei."
    try:
        tgt.relative_to(root)
    except ValueError:
        return False, "Sicherheitsabbruch: Zielpfad liegt außerhalb des Zielordners."
    if source_root is not None and str(source_root).strip():
        src_root_res = source_root.resolve()
        if src_root_res != root:
            try:
                tgt.relative_to(src_root_res)
                return False, "Sicherheitsabbruch: Datei liegt im Quellordner (Originale werden nie geändert)."
            except ValueError:
                pass
    if not tgt.is_file():
        return False, f"Zieldatei nicht gefunden: {tgt}"
    return True, ""


def _read_oriented_size_and_orientation(path: Path) -> Tuple[int, int, int]:
    import app.metadata  # noqa: F401 - stellt HEIF-Registrierung sicher

    with Image.open(path) as img:
        exif = img.getexif()
        orient = int(exif.get(274, 1)) if exif else 1
        transposed = ImageOps.exif_transpose(img)
        w, h = transposed.size
        return int(w), int(h), orient


def _rotate_pixel_lossless(tgt: Path, degrees_cw: int) -> Tuple[bool, str, int, int]:
    """Verlustfreie Pixel-Rotation für PNG/BMP unter Erhalt von Metadaten & Zeitstempel."""
    stat_before = tgt.stat()
    transpose_map = {
        90: Image.Transpose.ROTATE_270,
        180: Image.Transpose.ROTATE_180,
        270: Image.Transpose.ROTATE_90,
    }
    op = transpose_map.get(degrees_cw)
    if op is None:
        w, h, _ = _read_oriented_size_and_orientation(tgt)
        return True, "Keine Drehung erforderlich.", w, h

    tmp_path = tgt.with_name(f".{tgt.stem}_rot_{os.getpid()}{tgt.suffix}")
    try:
        with Image.open(tgt) as raw:
            fmt = raw.format or ("PNG" if tgt.suffix.lower() == ".png" else "BMP")
            icc = raw.info.get("icc_profile")
            img = ImageOps.exif_transpose(raw)
            rotated = img.transpose(op)
            save_kwargs: Dict[str, Any] = {}
            if icc:
                save_kwargs["icc_profile"] = icc
            if fmt.upper() == "PNG":
                from PIL.PngImagePlugin import PngInfo

                pnginfo = PngInfo()
                for k, v in raw.info.items():
                    if isinstance(k, str) and isinstance(v, str):
                        pnginfo.add_text(k, v)
                save_kwargs["pnginfo"] = pnginfo
                save_kwargs["optimize"] = False
            rotated.save(tmp_path, format=fmt, **save_kwargs)
            w, h = rotated.size
        os.replace(tmp_path, tgt)
        os.utime(tgt, (stat_before.st_atime, stat_before.st_mtime))
        return True, f"Verlustfrei um {degrees_cw}° gedreht ({fmt}).", int(w), int(h)
    except Exception as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        return False, f"Verlustfreie Rotation fehlgeschlagen: {exc}", 0, 0


def rotate_copy_lossless(
    *,
    target_path: Path,
    source_path: Path,
    target_root: Path,
    degrees_cw: int,
    allow_target_in_place: bool = False,
    source_root: Optional[Path] = None,
) -> Tuple[bool, str, int, int]:
    """
    Dreht ausschließlich eine Bild-Kopie im Zielordner verlustfrei um 90°, 180° oder 270° im Uhrzeigersinn.
    - JPEG / TIFF / WebP / HEIC: setzt das EXIF-Orientation-Tag per ExifTool (0 % Pixel-Rekodierung!).
    - PNG / BMP: verlustfreie Pixel-Transposition per Pillow.
    Gibt (ok, message, new_width, new_height) zurück.
    """
    deg = int(degrees_cw) % 360
    if deg not in {0, 90, 180, 270}:
        return False, "Nur Drehungen um 90°, 180° oder 270° sind zulässig.", 0, 0

    ok_safe, err_safe = _validate_target_safety(
        target_path=target_path,
        source_path=source_path,
        target_root=target_root,
        allow_target_in_place=allow_target_in_place,
        source_root=source_root,
    )
    if not ok_safe:
        return False, err_safe, 0, 0

    tgt = target_path.resolve()
    if deg == 0:
        w, h, _ = _read_oriented_size_and_orientation(tgt)
        return True, "Keine Drehung erforderlich.", w, h

    if tgt.suffix.lower() in _PIXEL_LOSSLESS_EXTS:
        return _rotate_pixel_lossless(tgt, deg)

    exe = find_exiftool()
    if not exe:
        return False, "ExifTool nicht gefunden — verlustfreie EXIF-Rotation nicht möglich.", 0, 0

    try:
        _, _, current_orient = _read_oriented_size_and_orientation(tgt)
    except Exception:
        current_orient = 1

    next_orient = compute_next_exif_orientation(current_orient, deg)

    arg_lines = [
        "-overwrite_original",
        "-P",
        "-n",
        "-charset",
        "filename=UTF8",
        f"-EXIF:Orientation#={next_orient}",
        str(tgt),
    ]

    argfile_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix="picscan_rot_",
            suffix=".args",
            delete=False,
        ) as tf:
            tf.write("\n".join(arg_lines) + "\n")
            argfile_path = Path(tf.name)

        kwargs: Dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 25,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.run([str(exe), "-@", str(argfile_path)], **kwargs)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return False, f"ExifTool-Rotation fehlgeschlagen: {err[:250]}", 0, 0
    except Exception as exc:
        return False, f"ExifTool-Aufruf fehlgeschlagen: {exc}", 0, 0
    finally:
        if argfile_path is not None:
            try:
                argfile_path.unlink(missing_ok=True)
            except Exception:
                pass

    try:
        new_w, new_h, _ = _read_oriented_size_and_orientation(tgt)
    except Exception:
        new_w, new_h = 0, 0
    return True, f"Verlustfrei um {deg}° gedreht (EXIF-Orientation={next_orient}).", new_w, new_h
