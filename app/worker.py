"""Asynchroner Verarbeitungs-Worker mit Pause/Fortsetzen/Abbrechen und SSE-Events."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from app.analyzer import analyze_image_with_strata, fetch_strata_models
from app.config import AppConfig, load_config
from app.copier import (
    cleanup_previous_target_copy,
    copy_image_safely,
    copy_video_safely,
    resolve_video_target_root,
)
from app.database import Database
from app.face_matcher import rebuild_centroids_and_match
from app.faces import face_engine, get_face_engine_status
from app.metadata import extract_embedded_tags, extract_gps_only
from app.rotator import is_missing_camera_exif, rotate_copy_lossless
from app.scanner import discover_image_files, ensure_thumbnail, is_video_file, scan_single_file
from app.tagger import write_metadata_to_copy
from app.text_cleanup import repair_keywords, repair_text


class ProcessingWorker:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._task: Optional[asyncio.Task[None]] = None
        self._pause_event = asyncio.Event()
        self._pause_event.set()
        self._cancel_requested = False

        self.state: str = "idle"  # idle | scanning | analyzing | copying | paused | completed | cancelled | error
        self.phase_message: str = "Bereit"
        self.last_error: str = ""
        self.current_item: Optional[Dict[str, Any]] = None

        self._started_at: float = 0.0
        self._processed_this_run: int = 0
        self._total_this_run: int = 0
        self._discovered_total: int = 0
        self._scanned_count: int = 0
        self._last_indexed_source_dir: str = ""

        self._subscribers: Set[asyncio.Queue[str]] = set()

    def invalidate_source_index(self) -> None:
        self._last_indexed_source_dir = ""

    def subscribe(self) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, event_type: str, extra: Optional[Dict[str, Any]] = None) -> None:
        payload = self.get_status_snapshot()
        if extra:
            payload.update(extra)
        message = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        stale: List[asyncio.Queue[str]] = []
        for q in list(self._subscribers):
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(message)
            except Exception:
                stale.append(q)
        for q in stale:
            self._subscribers.discard(q)

    def get_status_snapshot(self) -> Dict[str, Any]:
        stats = self.db.get_stats()
        elapsed = max(0.001, time.monotonic() - self._started_at) if self._started_at else 0.0
        images_per_min = (
            round((self._processed_this_run / elapsed) * 60.0, 1)
            if self._processed_this_run > 0 and elapsed > 0.5
            else 0.0
        )
        remaining = max(0, stats.get("pending", 0))
        eta_seconds = (
            int((remaining / images_per_min) * 60)
            if images_per_min > 0 and remaining > 0
            else 0
        )
        return {
            "state": self.state,
            "phase_message": self.phase_message,
            "last_error": self.last_error,
            "current_item": self.current_item,
            "discovered_total": self._discovered_total,
            "scanned_count": self._scanned_count,
            "processed_this_run": self._processed_this_run,
            "total_this_run": self._total_this_run,
            "images_per_min": images_per_min,
            "eta_seconds": eta_seconds,
            "stats": stats,
        }

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, *, retry_errors: bool = False, retry_review: bool = False) -> None:
        if self.is_running():
            raise RuntimeError("Es läuft bereits ein Verarbeitungsvorgang.")

        cfg = load_config()
        if not cfg.source_dir.strip() or not Path(cfg.source_dir).is_dir():
            raise ValueError("Bitte einen gültigen Quellordner in den Einstellungen angeben.")
        if cfg.copy_mode == "direct" and not cfg.target_dir.strip():
            raise ValueError("Bitte einen Zielordner in den Einstellungen angeben.")

        if retry_errors:
            self.db.reset_errors_to_pending()
        if retry_review:
            self.db.reset_review_to_pending()

        self._cancel_requested = False
        self._pause_event.set()
        self.last_error = ""
        self._started_at = time.monotonic()
        self._processed_this_run = 0
        self._discovered_total = 0
        self._scanned_count = 0
        self.current_item = None

        self._task = asyncio.create_task(self._run_pipeline(cfg))

    def pause(self) -> None:
        if self.is_running() and self.state not in {"paused", "idle"}:
            self._pause_event.clear()
            self.state = "paused"
            self.phase_message = "Pausiert (aktuelles Medium wird ggf. noch abgeschlossen — Klick auf „Fortsetzen“ macht weiter)."
            self._broadcast("status")

    def resume(self) -> None:
        if self.is_running() and self.state == "paused":
            self._pause_event.set()
            self.state = "analyzing"
            self.phase_message = "Wird fortgesetzt..."
            self._broadcast("status")

    def cancel(self) -> None:
        if self.is_running():
            self._cancel_requested = True
            self._pause_event.set()
            self.phase_message = "Wird abgebrochen..."
            self._broadcast("status")

    async def _wait_if_paused(self) -> bool:
        await self._pause_event.wait()
        return not self._cancel_requested

    async def _run_pipeline(self, cfg: AppConfig) -> None:
        try:
            # 1. Modell prüfen / automatisch auswählen
            active_model = cfg.model_name.strip()
            if not active_model:
                self.state = "scanning"
                self.phase_message = "Verbinde mit lokalem KI-API-Server..."
                self._broadcast("status")
                models = await fetch_strata_models(cfg)
                if not models:
                    raise RuntimeError(
                        "Der lokale API-Server ist erreichbar, liefert aber kein geladenes Modell. "
                        "Bitte zuerst ein Vision-Modell starten."
                    )
                active_model = models[0]["id"]

            # 2. Rekursiver Read-Only-Scan (überspringen, wenn Ordner bereits eingelesen wurde oder offene Medien vorliegen)
            source_path = Path(cfg.source_dir)
            source_key = str(source_path.resolve()).lower()
            pending_existing = self.db.get_pending_images()
            skip_scan = (self._last_indexed_source_dir == source_key) or len(pending_existing) > 0

            if not skip_scan:
                self.state = "scanning"
                self.phase_message = "Durchsuche Quellordner und Unterordner..."
                self._broadcast("status")

                target_path = Path(cfg.target_dir) if cfg.target_dir.strip() else None
                video_target_path = Path(cfg.video_target_dir) if cfg.video_target_dir.strip() else None
                files = await asyncio.to_thread(
                    discover_image_files,
                    source_path,
                    target_path,
                    include_videos=cfg.include_videos,
                    video_target_dir=video_target_path,
                )
                self._discovered_total = len(files)
                self._broadcast("status")

                for idx, fpath in enumerate(files, start=1):
                    if not await self._wait_if_paused():
                        self.state = "cancelled"
                        self.phase_message = "Vom Benutzer abgebrochen."
                        self._broadcast("status")
                        return

                    self._scanned_count = idx
                    self.phase_message = f"Indiziere Medien ({idx}/{len(files)}): {fpath.name}"
                    try:
                        info = await asyncio.to_thread(scan_single_file, fpath, source_path)
                        img_id, _ = self.db.upsert_scanned_image(info)
                        if cfg.skip_duplicates:
                            dup = self.db.find_duplicate_by_sha256(info["sha256"], exclude_id=img_id)
                            if dup is not None:
                                self.db.mark_duplicate(img_id, int(dup["id"]))
                    except Exception as exc:
                        # Ein einzelnes defektes Bild bricht nicht den ganzen Scan ab
                        self.last_error = f"Fehler beim Lesen von {fpath.name}: {exc}"

                    if idx % 5 == 0 or idx == len(files):
                        self._broadcast("status")

                self._last_indexed_source_dir = source_key

            # 3. KI-Analyse aller ausstehenden Bilder
            pending = pending_existing if skip_scan else self.db.get_pending_images()
            self._total_this_run = len(pending)
            self._started_at = time.monotonic()
            self.state = "analyzing"
            self._broadcast("status")

            for seq, rec in enumerate(pending, start=1):
                if not await self._wait_if_paused():
                    self.state = "cancelled"
                    self.phase_message = "Vom Benutzer abgebrochen."
                    self._broadcast("status")
                    return

                img_id = int(rec["id"])
                file_path = Path(rec["source_path"])
                self.phase_message = f"Analysiere ({seq}/{len(pending)}): {rec['file_name']}"
                self.current_item = {
                    "id": img_id,
                    "file_name": rec["file_name"],
                    "rel_path": rec["rel_path"],
                    "thumbnail_name": rec["thumbnail_name"],
                    "ai_category": "",
                    "ai_reason": "Wird von lokalem KI-Modell analysiert...",
                    "ai_confidence": 0.0,
                }
                self._broadcast("progress")

                try:
                    # Videos: keine KI-Klassifizierung, keine Schlagworte, direkt Kategorie "video" & eigener Zielordner
                    if is_video_file(file_path):
                        self.phase_message = f"Übertrage Video ({seq}/{len(pending)}): {rec['file_name']}"
                        self.db.save_analysis(
                            img_id,
                            ai_category="video",
                            ai_subcategory="Video",
                            ai_confidence=1.0,
                            ai_tag="video",
                            ai_keywords=[],
                            ai_description="",
                            ai_reason="Video automatisch ohne KI-Klassifizierung übernommen.",
                            ai_model="video-transfer",
                            final_category="video",
                            status="analyzed",
                        )
                        updated_rec = self.db.get_image(img_id) or rec
                        if cfg.copy_mode == "direct":
                            dest = await asyncio.to_thread(copy_video_safely, updated_rec, cfg, seq)
                            self.db.mark_copied(img_id, str(dest), status="copied", tags_written=False)

                        self.current_item = {
                            "id": img_id,
                            "file_name": rec["file_name"],
                            "rel_path": rec["rel_path"],
                            "thumbnail_name": "",
                            "ai_category": "video",
                            "ai_subcategory": "Video",
                            "ai_reason": "Video in separaten Video-Zielordner übertragen.",
                            "ai_confidence": 1.0,
                        }
                        self._processed_this_run += 1
                        self._broadcast("progress")
                        continue

                    meta_dict = json.loads(rec.get("metadata_json") or "{}")
                    metadata_summary = str(meta_dict.get("summary") or "")
                    is_obvious_screenshot = bool(meta_dict.get("is_obvious_screenshot", False))
                    needs_rot_check = cfg.auto_rotate_missing_exif and is_missing_camera_exif(rec)

                    if cfg.auto_classify_obvious_screenshots and is_obvious_screenshot:
                        result = {
                            "category": "unwichtig",
                            "subcategory": "Screenshot",
                            "confidence": 0.96,
                            "tag": "screenshot",
                            "keywords": ["Screenshot", "Bildschirmfoto"],
                            "description": "Bildschirmfoto (anhand von Metadaten erkannt).",
                            "reason": "Anhand eindeutiger Metadaten (Screenshot-Name/Ordner ohne Kamera-EXIF) erkannt.",
                            "rotation_needed": 0,
                            "model": "metadata-heuristik",
                        }
                    else:
                        result = await analyze_image_with_strata(
                            file_path=file_path,
                            cfg=cfg,
                            metadata_summary=metadata_summary,
                            model_override=active_model,
                            check_rotation=needs_rot_check,
                        )

                    ai_cat = result["category"]
                    ai_conf = float(result["confidence"])

                    if ai_cat in {"wichtig", "unwichtig"} and ai_conf >= cfg.confidence_threshold:
                        final_cat = ai_cat
                        next_status = "analyzed"
                    else:
                        final_cat = "review"
                        next_status = "needs_review"

                    self.db.save_analysis(
                        img_id,
                        ai_category=ai_cat,
                        ai_subcategory=result["subcategory"],
                        ai_confidence=ai_conf,
                        ai_tag=result["tag"],
                        ai_keywords=result.get("keywords", []),
                        ai_description=result.get("description", ""),
                        ai_reason=result["reason"],
                        ai_model=result["model"],
                        final_category=final_cat,
                        status=next_status,
                    )

                    # Im Direkt-Modus sofort sicher kopieren (auch Review-Ordner, falls aktiviert)
                    updated_rec = self.db.get_image(img_id) or rec
                    if cfg.copy_mode == "direct":
                        should_copy = final_cat in {"wichtig", "unwichtig"} or (
                            final_cat == "review" and cfg.copy_review_to_folder
                        )
                        if should_copy:
                            # Eventuelle frühere Review-Kopie im Zielordner bereinigen (Original bleibt unberührt)
                            if updated_rec.get("target_path"):
                                cleanup_previous_target_copy(
                                    updated_rec["target_path"],
                                    updated_rec["source_path"],
                                    cfg.target_dir,
                                )
                            dest = await asyncio.to_thread(
                                copy_image_safely, updated_rec, cfg, final_cat, seq
                            )
                            rot_deg = int(result.get("rotation_needed") or 0)
                            if needs_rot_check and rot_deg in {90, 180, 270}:
                                rot_ok, _, new_w, new_h = await asyncio.to_thread(
                                    rotate_copy_lossless,
                                    target_path=dest,
                                    source_path=Path(updated_rec["source_path"]),
                                    target_root=Path(cfg.target_dir),
                                    degrees_cw=rot_deg,
                                    source_root=source_path,
                                )
                                if rot_ok:
                                    new_thumb = await asyncio.to_thread(
                                        ensure_thumbnail,
                                        dest,
                                        str(updated_rec.get("sha256") or ""),
                                        force=True,
                                        thumb_name_override=str(updated_rec.get("thumbnail_name") or ""),
                                    )
                                    if new_w > 0 and new_h > 0:
                                        self.db.update_dimensions(
                                            img_id,
                                            width=new_w,
                                            height=new_h,
                                            thumbnail_name=new_thumb or None,
                                        )
                            tags_ok = False
                            if cfg.embed_metadata_in_copies:
                                kws = list(result.get("keywords") or [])
                                if cfg.include_category_as_keyword:
                                    cat_label = cfg.category_names.get(final_cat, final_cat.capitalize())
                                    if cat_label and cat_label.lower() not in {k.lower() for k in kws}:
                                        kws.insert(0, cat_label)
                                tags_ok, _ = await asyncio.to_thread(
                                    write_metadata_to_copy,
                                    target_path=dest,
                                    source_path=Path(updated_rec["source_path"]),
                                    target_root=Path(cfg.target_dir),
                                    keywords=kws,
                                    description=result.get("description") or result.get("reason") or "",
                                )
                            # Review-Bilder behalten Status needs_review, erhalten aber target_path im Review-Ordner
                            copy_status = "needs_review" if final_cat == "review" else "copied"
                            self.db.mark_copied(img_id, str(dest), status=copy_status, tags_written=tags_ok)

                    self.current_item = {
                        "id": img_id,
                        "file_name": rec["file_name"],
                        "rel_path": rec["rel_path"],
                        "thumbnail_name": rec["thumbnail_name"],
                        "ai_category": final_cat,
                        "ai_subcategory": result["subcategory"],
                        "ai_reason": result["reason"],
                        "ai_confidence": ai_conf,
                    }
                    self._processed_this_run += 1
                    self._broadcast("progress")

                except Exception as exc:
                    self.db.mark_error(img_id, str(exc))
                    self.last_error = f"{rec['file_name']}: {exc}"
                    self._processed_this_run += 1
                    self._broadcast("progress")

            self.state = "completed"
            self.phase_message = "Verarbeitung abgeschlossen."
            self._broadcast("completed")

        except Exception as exc:
            self.state = "error"
            self.last_error = str(exc)
            self.phase_message = f"Fehler: {exc}"
            self._broadcast("error")

    async def execute_pending_copies(self) -> Dict[str, int]:
        """Kopiert alle analysierten (noch nicht kopierten) Bilder — ideal nach Dry-Run."""
        if self.is_running():
            raise RuntimeError("Während eines laufenden Scans kann kein Bulk-Kopieren gestartet werden.")

        cfg = load_config()
        if not cfg.target_dir.strip():
            raise ValueError("Bitte zuerst einen Zielordner in den Einstellungen angeben.")

        items = self.db.get_uncopied_classified_images(include_review=cfg.copy_review_to_folder)
        copied = 0
        errors = 0

        self.state = "copying"
        self._started_at = time.monotonic()
        self._processed_this_run = 0
        self._total_this_run = len(items)
        self.phase_message = f"Kopiere {len(items)} Medien..."
        self._broadcast("status")

        for seq, rec in enumerate(items, start=1):
            img_id = int(rec["id"])
            final_cat = rec["final_category"]
            try:
                if final_cat == "video":
                    dest = await asyncio.to_thread(copy_video_safely, rec, cfg, seq)
                    self.db.mark_copied(img_id, str(dest), status="copied", tags_written=False)
                    copied += 1
                    continue
                dest = await asyncio.to_thread(copy_image_safely, rec, cfg, final_cat, seq)
                tags_ok = False
                if cfg.embed_metadata_in_copies:
                    try:
                        kws = json.loads(rec.get("ai_keywords") or "[]")
                        if not isinstance(kws, list):
                            kws = []
                    except Exception:
                        kws = []
                    if cfg.include_category_as_keyword:
                        cat_label = cfg.category_names.get(final_cat, final_cat.capitalize())
                        if cat_label and cat_label.lower() not in {str(k).lower() for k in kws}:
                            kws.insert(0, cat_label)
                    tags_ok, _ = await asyncio.to_thread(
                        write_metadata_to_copy,
                        target_path=dest,
                        source_path=Path(rec["source_path"]),
                        target_root=Path(cfg.target_dir),
                        keywords=kws,
                        description=rec.get("ai_description") or rec.get("ai_reason") or "",
                    )
                status = "needs_review" if final_cat == "review" else "copied"
                self.db.mark_copied(img_id, str(dest), status=status, tags_written=tags_ok)
                copied += 1
            except Exception as exc:
                self.db.mark_error(img_id, str(exc))
                errors += 1
            self._processed_this_run = seq
            if seq % 5 == 0 or seq == len(items):
                self._broadcast("progress")

        self.state = "completed"
        self.phase_message = f"Kopieren abgeschlossen ({copied} kopiert, {errors} Fehler)."
        self._broadcast("completed")
        return {"copied": copied, "errors": errors}

    async def rescan_input_directory(self, *, force_reanalyze: bool = False) -> Dict[str, int]:
        """Liest das konfigurierte Input-Verzeichnis (inkl. Unterordner) sofort neu ein."""
        if self.is_running():
            raise RuntimeError("Während eines laufenden Vorgangs kann nicht neu eingelesen werden.")

        cfg = load_config()
        if not cfg.source_dir.strip() or not Path(cfg.source_dir).is_dir():
            raise ValueError("Bitte einen gültigen Quellordner in den Einstellungen angeben.")

        self.state = "scanning"
        self.last_error = ""
        self._started_at = 0.0
        self._processed_this_run = 0
        self._total_this_run = 0
        self._discovered_total = 0
        self._scanned_count = 0
        self.current_item = None
        self.phase_message = "Lese Input-Verzeichnis neu ein..."
        self._broadcast("status")

        source_path = Path(cfg.source_dir)
        target_path = Path(cfg.target_dir) if cfg.target_dir.strip() else None
        video_target_path = Path(cfg.video_target_dir) if cfg.video_target_dir.strip() else None
        files = await asyncio.to_thread(
            discover_image_files,
            source_path,
            target_path,
            include_videos=cfg.include_videos,
            video_target_dir=video_target_path,
        )
        self._discovered_total = len(files)
        self._scanned_count = 0

        valid_paths: set[str] = set()
        new_count = 0
        errors = 0

        for idx, fpath in enumerate(files, start=1):
            self._scanned_count = idx
            valid_paths.add(str(fpath.resolve()))
            self.phase_message = f"Lese Input-Ordner ({idx}/{len(files)}): {fpath.name}"
            try:
                info = await asyncio.to_thread(scan_single_file, fpath, source_path)
                img_id, is_new = self.db.upsert_scanned_image(info)
                if is_new:
                    new_count += 1
                if cfg.skip_duplicates:
                    dup = self.db.find_duplicate_by_sha256(info["sha256"], exclude_id=img_id)
                    if dup is not None:
                        self.db.mark_duplicate(img_id, int(dup["id"]))
            except Exception as exc:
                errors += 1
                self.last_error = f"Fehler beim Lesen von {fpath.name}: {exc}"

            if idx % 10 == 0 or idx == len(files):
                self._broadcast("status")

        removed_count = self.db.prune_missing_sources(valid_paths)
        reset_count = self.db.reset_all_to_pending(only_source_paths=valid_paths) if force_reanalyze else 0

        self.state = "idle"
        self._last_indexed_source_dir = str(source_path.resolve()).lower()
        self._processed_this_run = 0
        self._total_this_run = 0
        self._started_at = 0.0
        self.phase_message = (
            f"Input-Verzeichnis eingelesen: {len(files)} Medien "
            f"({new_count} neu, {removed_count} entfernt"
            + (f", {reset_count} zur Neuanalyse markiert" if force_reanalyze else "")
            + ")."
        )
        self._broadcast("status")
        return {
            "found": len(files),
            "new": new_count,
            "removed": removed_count,
            "reset": reset_count,
            "errors": errors,
        }

    async def start_catalog_output(self) -> None:
        """Startet die nachträgliche KI-Katalogisierung von Bildern im Output-Ordner (ohne Kopieren)."""
        if self.is_running():
            raise RuntimeError("Es läuft bereits ein Verarbeitungsvorgang.")

        cfg = load_config()
        if not cfg.target_dir.strip() or not Path(cfg.target_dir).is_dir():
            raise ValueError("Bitte einen gültigen Zielordner (Output) in den Einstellungen angeben.")

        self._cancel_requested = False
        self._pause_event.set()
        self.last_error = ""
        self._started_at = time.monotonic()
        self._processed_this_run = 0
        self._discovered_total = 0
        self._scanned_count = 0
        self.current_item = None

        self._task = asyncio.create_task(self._run_catalog_output(cfg))

    @staticmethod
    def _infer_category_from_output_path(rel_path: str, cfg: AppConfig) -> str:
        parts = [p.lower() for p in Path(rel_path).parts]
        for key, label in cfg.category_names.items():
            if label.lower() in parts or key.lower() in parts:
                return key
        return ""

    async def _run_face_recognition_placeholder(self, cfg: AppConfig) -> int:
        """
        Phase 3 (Platzhalter): Künftige lokale KI-Gesichtserkennung & Personennamen-Verschlagwortung
        für den Zielordner (ohne Dateien umzusortieren).
        """
        _ = cfg
        return 0

    async def _run_catalog_output(self, cfg: AppConfig) -> None:
        """
        Vereinheitlichte Zielordner-Ergänzung (ohne Umsortieren/Verschieben von Dateien):
        1. Fehlende Geoinformationen (EXIF-GPS + Offline-Ortsnamen) für alle Bilder im Zielordner ergänzen
           + Videos im Video-Zielordner im Index registrieren.
        2. Noch nicht von der KI bewertete Bilder analysieren und Schlagworte/Beschreibungen ergänzen.
        3. Platzhalter für künftige KI-Gesichtserkennung & Personennamen-Verschlagwortung.
        """
        try:
            # --- Phase 1: Zielordner scannen & fehlende Geoinformationen ergänzen ---
            self.state = "scanning"
            self.phase_message = "Prüfe Zielordner auf fehlende Geodaten und unkatalogisierte Bilder..."
            self._broadcast("status")

            target_root = Path(cfg.target_dir).resolve()
            source_root = Path(cfg.source_dir).resolve() if cfg.source_dir.strip() else None
            files = await asyncio.to_thread(discover_image_files, target_root, None)
            self._discovered_total = len(files)
            self._broadcast("status")

            geo_updated_count = 0
            already_done_count = 0
            imported_xmp_count = 0
            repaired_tags_count = 0
            pending_ids: List[int] = []
            for idx, fpath in enumerate(files, start=1):
                if not await self._wait_if_paused():
                    self.state = "cancelled"
                    self.phase_message = "Vom Benutzer abgebrochen."
                    self._broadcast("status")
                    return

                self._scanned_count = idx
                self.phase_message = f"Prüfe Zielordner & Geodaten ({idx}/{len(files)}): {fpath.name}"
                try:
                    resolved = fpath.resolve()
                    try:
                        rel_str = str(resolved.relative_to(target_root))
                    except ValueError:
                        rel_str = resolved.name

                    # Schnellpfad: bereits bewertete Bilder ohne SHA-256/Thumbnail/Pixel-Dekodierung prüfen
                    existing = self.db.find_catalog_match(str(resolved), rel_str)
                    if existing is not None and self.db.is_row_already_evaluated(existing):
                        already_done_count += 1
                        if existing.get("gps_lat") is None:
                            geo = await asyncio.to_thread(extract_gps_only, resolved)
                            if geo.get("has_gps") and geo.get("gps_lat") is not None:
                                self.db.update_geo(
                                    int(existing["id"]),
                                    has_gps=True,
                                    gps_lat=geo["gps_lat"],
                                    gps_lon=geo["gps_lon"],
                                    geo_city=geo.get("geo_city", ""),
                                    geo_country=geo.get("geo_country", ""),
                                )
                                geo_updated_count += 1

                        # Automatische Sonderzeichen-/Umlaut-Bereinigung (DB + FTS5 + optional Bildkopie)
                        try:
                            raw_kws = json.loads(existing.get("ai_keywords") or "[]")
                            orig_kws = [str(k) for k in raw_kws] if isinstance(raw_kws, list) else []
                        except Exception:
                            orig_kws = []
                        orig_desc = str(existing.get("ai_description") or "")
                        fixed_kws = repair_keywords(orig_kws)
                        fixed_desc = repair_text(orig_desc)
                        if fixed_kws != orig_kws or fixed_desc != orig_desc:
                            tags_written_opt: Optional[bool] = None
                            if cfg.embed_metadata_in_copies:
                                tags_ok, _ = await asyncio.to_thread(
                                    write_metadata_to_copy,
                                    target_path=resolved,
                                    source_path=Path(existing.get("source_path") or str(resolved)),
                                    target_root=target_root,
                                    keywords=fixed_kws,
                                    description=fixed_desc,
                                    allow_target_in_place=True,
                                    source_root=source_root,
                                )
                                if tags_ok:
                                    tags_written_opt = True
                            self.db.update_tags(
                                int(existing["id"]),
                                keywords=fixed_kws,
                                description=fixed_desc,
                                tags_written=tags_written_opt,
                            )
                            repaired_tags_count += 1
                    else:
                        info = await asyncio.to_thread(scan_single_file, fpath, target_root)
                        inferred_cat = self._infer_category_from_output_path(info["rel_path"], cfg)
                        img_id, needs_ai, geo_updated = self.db.upsert_output_catalog_image(
                            info, inferred_category=inferred_cat
                        )
                        if geo_updated:
                            geo_updated_count += 1
                        if needs_ai:
                            # Prüfen, ob bereits eingebettete XMP/EXIF-Schlagworte in der Datei liegen (z. B. aus früherem Lauf)
                            embedded = await asyncio.to_thread(extract_embedded_tags, resolved)
                            if embedded.get("keywords"):
                                final_cat = inferred_cat or "wichtig"
                                self.db.save_analysis(
                                    img_id,
                                    ai_category=final_cat,
                                    ai_subcategory="",
                                    ai_confidence=1.0,
                                    ai_tag=embedded["keywords"][0].lower()[:40],
                                    ai_keywords=embedded["keywords"],
                                    ai_description=embedded.get("description", ""),
                                    ai_reason="Eingebettete XMP/EXIF-Schlagworte aus Bilddatei übernommen.",
                                    ai_model="embedded-xmp",
                                    final_category=final_cat,
                                    status="copied",
                                )
                                self.db.mark_copied(img_id, str(resolved), status="copied", tags_written=True)
                                imported_xmp_count += 1
                            else:
                                pending_ids.append(img_id)
                        else:
                            already_done_count += 1
                except Exception as exc:
                    self.last_error = f"Fehler beim Lesen von {fpath.name}: {exc}"

                if idx % 20 == 0 or idx == len(files):
                    self._broadcast("status")

            # Bereits vorhandene Videos im Video-Zielordner direkt in den permanenten Suchindex aufnehmen
            videos_indexed = 0
            prune_roots: List[Path] = [target_root]
            if cfg.include_videos:
                try:
                    video_root = resolve_video_target_root(cfg)
                    if video_root.is_dir():
                        prune_roots.append(video_root.resolve())
                        vid_files = await asyncio.to_thread(
                            discover_image_files, video_root, None, include_videos=True
                        )
                        for vpath in vid_files:
                            if not is_video_file(vpath):
                                continue
                            if self.db.find_by_target_or_source_path(str(vpath.resolve())) is not None:
                                continue
                            vinfo = await asyncio.to_thread(scan_single_file, vpath, video_root)
                            vid_id, _, _ = self.db.upsert_output_catalog_image(
                                vinfo, inferred_category="video"
                            )
                            self.db.save_analysis(
                                vid_id,
                                ai_category="video",
                                ai_subcategory="Video",
                                ai_confidence=1.0,
                                ai_tag="video",
                                ai_keywords=[],
                                ai_description="",
                                ai_reason="Video direkt im Video-Zielordner katalogisiert.",
                                ai_model="video-transfer",
                                final_category="video",
                                status="copied",
                            )
                            self.db.mark_copied(vid_id, str(vpath.resolve()), status="copied", tags_written=False)
                            videos_indexed += 1
                except Exception:
                    pass

            # Verwaiste Einträge bereinigen, deren Datei manuell im Zielordner gelöscht wurde
            self.phase_message = "Bereinige gelöschte Dateien aus Index, Karte und Personensuche..."
            self._broadcast("status")
            pruned_missing_count = await asyncio.to_thread(
                self.db.prune_missing_targets,
                allowed_roots=prune_roots,
            )

            # --- Phase 2: KI-Bewertung & Schlagworte nur für wirklich noch nicht bewertete Bilder (ohne Umsortieren) ---
            pending = [rec for pid in pending_ids if (rec := self.db.get_image(pid)) is not None]
            self._total_this_run = len(pending)
            self._started_at = time.monotonic()

            if pending:
                active_model = cfg.model_name.strip()
                if not active_model:
                    self.state = "scanning"
                    self.phase_message = "Verbinde mit lokalem KI-API-Server..."
                    self._broadcast("status")
                    models = await fetch_strata_models(cfg)
                    if not models:
                        raise RuntimeError(
                            "Der lokale API-Server ist erreichbar, liefert aber kein geladenes Modell. "
                            "Bitte zuerst ein Vision-Modell starten."
                        )
                    active_model = models[0]["id"]

                self.state = "analyzing"
                self._broadcast("status")

                for seq, rec in enumerate(pending, start=1):
                    if not await self._wait_if_paused():
                        self.state = "cancelled"
                        self.phase_message = "Vom Benutzer abgebrochen."
                        self._broadcast("status")
                        return

                    img_id = int(rec["id"])
                    target_file = Path(rec["target_path"] or rec["source_path"])
                    self.phase_message = f"Katalogisiere Zielordner ({seq}/{len(pending)}): {rec['file_name']}"
                    self.current_item = {
                        "id": img_id,
                        "file_name": rec["file_name"],
                        "rel_path": rec["rel_path"],
                        "thumbnail_name": rec["thumbnail_name"],
                        "ai_category": rec.get("final_category") or "",
                        "ai_reason": "Erzeuge Bewertung, Schlagworte & Beschreibung...",
                        "ai_confidence": 0.0,
                    }
                    self._broadcast("progress")

                    try:
                        meta_dict = json.loads(rec.get("metadata_json") or "{}")
                        metadata_summary = str(meta_dict.get("summary") or "")
                        needs_rot_check = cfg.auto_rotate_missing_exif and is_missing_camera_exif(rec)
                        result = await analyze_image_with_strata(
                            file_path=target_file,
                            cfg=cfg,
                            metadata_summary=metadata_summary,
                            model_override=active_model,
                            check_rotation=needs_rot_check,
                        )

                        rot_deg = int(result.get("rotation_needed") or 0)
                        if needs_rot_check and rot_deg in {90, 180, 270}:
                            rot_ok, _, new_w, new_h = await asyncio.to_thread(
                                rotate_copy_lossless,
                                target_path=target_file,
                                source_path=Path(rec["source_path"]),
                                target_root=target_root,
                                degrees_cw=rot_deg,
                                allow_target_in_place=True,
                                source_root=source_root,
                            )
                            if rot_ok:
                                new_thumb = await asyncio.to_thread(
                                    ensure_thumbnail,
                                    target_file,
                                    str(rec.get("sha256") or ""),
                                    force=True,
                                    thumb_name_override=str(rec.get("thumbnail_name") or ""),
                                )
                                if new_w > 0 and new_h > 0:
                                    self.db.update_dimensions(
                                        img_id,
                                        width=new_w,
                                        height=new_h,
                                        thumbnail_name=new_thumb or None,
                                    )

                        # Bereits bekannte Kategorie aus Ordnerstruktur beibehalten, sonst KI-Ergebnis nutzen (kein Umsortieren)
                        existing_cat = rec.get("final_category") or ""
                        if existing_cat in {"wichtig", "unwichtig", "review"}:
                            final_cat = existing_cat
                        else:
                            ai_cat = result["category"]
                            final_cat = (
                                ai_cat
                                if ai_cat in {"wichtig", "unwichtig"}
                                and float(result["confidence"]) >= cfg.confidence_threshold
                                else "review"
                            )

                        self.db.save_analysis(
                            img_id,
                            ai_category=result["category"],
                            ai_subcategory=result["subcategory"],
                            ai_confidence=float(result["confidence"]),
                            ai_tag=result["tag"],
                            ai_keywords=result.get("keywords", []),
                            ai_description=result.get("description", ""),
                            ai_reason=result["reason"],
                            ai_model=result["model"],
                            final_category=final_cat,
                            status="copied",
                        )

                        tags_ok = False
                        if cfg.embed_metadata_in_copies:
                            kws = list(result.get("keywords") or [])
                            if cfg.include_category_as_keyword and final_cat:
                                cat_label = cfg.category_names.get(final_cat, final_cat.capitalize())
                                if cat_label and cat_label.lower() not in {k.lower() for k in kws}:
                                    kws.insert(0, cat_label)
                            tags_ok, _ = await asyncio.to_thread(
                                write_metadata_to_copy,
                                target_path=target_file,
                                source_path=Path(rec["source_path"]),
                                target_root=target_root,
                                keywords=kws,
                                description=result.get("description") or result.get("reason") or "",
                                allow_target_in_place=True,
                                source_root=source_root,
                            )

                        self.db.mark_copied(
                            img_id,
                            str(target_file),
                            status="needs_review" if final_cat == "review" else "copied",
                            tags_written=tags_ok,
                        )

                        self.current_item = {
                            "id": img_id,
                            "file_name": rec["file_name"],
                            "rel_path": rec["rel_path"],
                            "thumbnail_name": rec["thumbnail_name"],
                            "ai_category": final_cat,
                            "ai_subcategory": result["subcategory"],
                            "ai_reason": result.get("description") or result["reason"],
                            "ai_confidence": float(result["confidence"]),
                        }
                        self._processed_this_run += 1
                        self._broadcast("progress")
                    except Exception as exc:
                        self.db.mark_error(img_id, str(exc))
                        self.last_error = f"{rec['file_name']}: {exc}"
                        self._processed_this_run += 1
                        self._broadcast("progress")

            # --- Phase 3 (Platzhalter): KI-Gesichtserkennung & Personennamen ---
            await self._run_face_recognition_placeholder(cfg)

            self.state = "completed"
            summary_parts = [
                f"{already_done_count} bereits bewertet übersprungen",
                f"{geo_updated_count} Geodaten ergänzt",
                f"{len(pending)} Bilder per KI katalogisiert",
            ]
            if pruned_missing_count > 0:
                summary_parts.insert(0, f"{pruned_missing_count} gelöschte Dateien aus dem Index entfernt")
            if imported_xmp_count > 0:
                summary_parts.insert(1, f"{imported_xmp_count} aus XMP-Tags übernommen")
            if repaired_tags_count > 0:
                summary_parts.insert(1, f"{repaired_tags_count} Sonderzeichen bereinigt")
            if videos_indexed > 0:
                summary_parts.append(f"{videos_indexed} Videos indiziert")
            self.phase_message = f"Zielordner aktualisiert ({', '.join(summary_parts)})."
            self._broadcast("completed")

        except Exception as exc:
            self.state = "error"
            self.last_error = str(exc)
            self.phase_message = f"Fehler: {exc}"
            self._broadcast("error")

    async def start_face_scan(
        self,
        *,
        category_filter: str = "wichtig",
        rescan_all: bool = False,
    ) -> None:
        """Startet den separaten Gesichter-Scan im Tab 'Personensuche' (Standard: nur 'Wichtig'-Bilder)."""
        if self.is_running():
            raise RuntimeError("Es läuft bereits ein Verarbeitungsvorgang.")

        cfg = load_config()
        status = get_face_engine_status(use_gpu=cfg.face_use_gpu)
        if not status["available"]:
            missing = ", ".join(status.get("missing") or [])
            raise ValueError(
                f"Gesichtserkennung noch nicht eingerichtet (fehlt: {missing}). "
                f"Bitte install.ps1 ausführen oder die Modelle in models/faces/ ablegen."
            )

        self._cancel_requested = False
        self._pause_event.set()
        self.last_error = ""
        self._started_at = time.monotonic()
        self._processed_this_run = 0
        self._total_this_run = 0
        self._discovered_total = 0
        self._scanned_count = 0
        self.current_item = None

        self._task = asyncio.create_task(
            self._run_face_scan(cfg, category_filter=category_filter, rescan_all=rescan_all)
        )

    async def _run_face_scan(
        self,
        cfg: AppConfig,
        *,
        category_filter: str = "wichtig",
        rescan_all: bool = False,
    ) -> None:
        try:
            self.state = "scanning_faces"
            self.phase_message = "Suche archivierte Bilder für den Gesichter-Scan..."
            self._broadcast("status")

            candidates = self.db.get_images_for_face_scan(
                category_filter=category_filter,
                rescan_all=rescan_all,
            )
            self._total_this_run = len(candidates)
            self._discovered_total = len(candidates)
            self._started_at = time.monotonic()
            self._broadcast("status")

            total_faces_found = 0
            for seq, rec in enumerate(candidates, start=1):
                if not await self._wait_if_paused():
                    self.state = "cancelled"
                    self.phase_message = "Gesichter-Scan abgebrochen (bisherige Ergebnisse bleiben gespeichert)."
                    self._broadcast("status")
                    return

                img_id = int(rec["id"])
                target_p = Path(rec["target_path"]) if rec.get("target_path") else None
                source_p = Path(rec["source_path"]) if rec.get("source_path") else None
                fpath = target_p if (target_p and target_p.is_file()) else source_p
                self._scanned_count = seq
                self.phase_message = f"Erkenne Gesichter ({seq}/{len(candidates)}): {rec['file_name']}"

                if fpath and fpath.is_file():
                    try:
                        detected = await asyncio.to_thread(
                            face_engine.extract_faces_from_image,
                            fpath,
                            image_id=img_id,
                            use_gpu=cfg.face_use_gpu,
                            det_thresh=cfg.face_det_threshold,
                            min_face_px=cfg.face_min_size_px,
                        )
                        self.db.replace_faces_for_image(img_id, detected)
                        total_faces_found += len(detected)
                    except Exception as exc:
                        self.last_error = f"Gesichter-Scan Fehler bei {rec['file_name']}: {exc}"

                self._processed_this_run = seq
                if seq % 5 == 0 or seq == len(candidates):
                    self._broadcast("progress")

            self.phase_message = "Gruppiere Gesichter & aktualisiere Personenzuordnungen..."
            self._broadcast("status")
            match_res = await asyncio.to_thread(rebuild_centroids_and_match, self.db, cfg)

            self.state = "completed"
            self.phase_message = (
                f"Gesichter-Scan abgeschlossen ({len(candidates)} Bilder geprüft, "
                f"{total_faces_found} Gesichter erkannt, "
                f"{match_res['auto_assigned']} automatisch zugeordnet, "
                f"{match_res['clusters']} neue Cluster, "
                f"{match_res['suggested']} Vorschläge)."
            )
            self._broadcast("completed")
        except Exception as exc:
            self.state = "error"
            self.last_error = str(exc)
            self.phase_message = f"Fehler beim Gesichter-Scan: {exc}"
            self._broadcast("error")

    async def run_face_clustering(self) -> Dict[str, int]:
        """Berechnet Prototypen, Auto-Zuordnung und Cluster in Sekunden neu (ohne Bildlesen)."""
        if self.is_running():
            raise RuntimeError("Während eines laufenden Vorgangs kann nicht neu geclustert werden.")
        cfg = load_config()
        return await asyncio.to_thread(rebuild_centroids_and_match, self.db, cfg)
