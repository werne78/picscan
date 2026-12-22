"""FastAPI-Backend für PicScan — strikt lokal (127.0.0.1) und ohne externe Abhängigkeiten."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import __version__
from app.analyzer import fetch_strata_models
from app.config import AppConfig, FACE_CROPS_DIR, MAPS_DIR, STATIC_DIR, THUMBNAILS_DIR, load_config, save_config
from app.copier import (
    cleanup_previous_target_copy,
    copy_image_safely,
    preview_target_path,
    preview_video_target_path,
)
from app.database import Database
from app.face_matcher import split_face_cluster
from app.faces import get_face_engine_status
from app.rotator import rotate_copy_lossless
from app.scanner import ensure_thumbnail
from app.tagger import get_exiftool_status, write_metadata_to_copy
from app.worker import ProcessingWorker

db = Database()
worker = ProcessingWorker(db)

app = FastAPI(title="PicScan", version=__version__, docs_url=None, redoc_url=None)


@app.middleware("http")
async def add_offline_security_headers(request: Request, call_next):
    """Erzwingt strikte Offline-CSP: Browser darf keinerlei externe Ressourcen laden."""
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; "
        "connect-src 'self'; "
        "worker-src 'self' blob:; "
        "child-src 'self' blob:; "
        "font-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self';"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- Request Models ---


class StartRunRequest(BaseModel):
    retry_errors: bool = False
    retry_review: bool = False


class RescanRequest(BaseModel):
    force_reanalyze: bool = False


class ReviewDecisionRequest(BaseModel):
    category: Literal["wichtig", "unwichtig", "review", "skip"]
    copy_now: bool = True


class PreviewPatternRequest(BaseModel):
    folder_pattern: str = "{category}/{year}"
    filename_pattern: str = "{date}_{category}_{tag}_{orig}.{ext}"
    video_folder_pattern: str = "{year}"
    video_filename_pattern: str = "{date}_{orig}.{ext}"
    category_names: Dict[str, str] = {"wichtig": "Wichtig", "unwichtig": "Unwichtig", "review": "Review"}


class PickFolderRequest(BaseModel):
    title: str = "Ordner auswählen"
    initial_dir: str = ""


class UpdateTagsRequest(BaseModel):
    keywords: list[str]
    description: str = ""
    write_to_copy: bool = True


class RotateImageRequest(BaseModel):
    degrees_cw: Literal[90, 180, 270]


class FaceScanRequest(BaseModel):
    category_filter: Literal["wichtig", "not_unwichtig", "all"] = "wichtig"
    rescan_all: bool = False


class AssignClusterRequest(BaseModel):
    person_id: Optional[int] = None
    person_name: str = ""
    age_group: Literal["baby", "kleinkind", "kind", "teenager", "erwachsener", "allgemein"] = "allgemein"
    label: str = ""
    year_from: Optional[int] = None
    year_to: Optional[int] = None
    recluster: bool = True


class FaceDecisionRequest(BaseModel):
    action: Literal["confirm", "reject", "assign", "ignore", "remove_from_cluster"]
    person_id: Optional[int] = None
    person_name: str = ""
    age_group: Literal["baby", "kleinkind", "kind", "teenager", "erwachsener", "allgemein"] = "allgemein"
    recluster: bool = False


class RenamePersonRequest(BaseModel):
    name: str


class SplitClusterRequest(BaseModel):
    parts: int = 2


class UpdateAgeSetRequest(BaseModel):
    age_group: Literal["baby", "kleinkind", "kind", "teenager", "erwachsener", "allgemein"]
    recluster: bool = True


# --- Hauptseite ---


@app.get("/")
async def index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Web-UI nicht gefunden.")
    return FileResponse(str(index_path))


# --- Konfiguration & Strata-Modelle ---


@app.get("/api/config")
async def get_config() -> Dict[str, Any]:
    cfg = load_config()
    return {
        "config": cfg.model_dump(),
        "previews": {
            "wichtig": preview_target_path(cfg, "wichtig"),
            "unwichtig": preview_target_path(cfg, "unwichtig"),
            "review": preview_target_path(cfg, "review"),
            "video": preview_video_target_path(cfg),
        },
        "exiftool": get_exiftool_status(),
        "version": __version__,
    }


@app.put("/api/config")
async def update_config(payload: AppConfig) -> Dict[str, Any]:
    saved = save_config(payload)
    return {
        "config": saved.model_dump(),
        "previews": {
            "wichtig": preview_target_path(saved, "wichtig"),
            "unwichtig": preview_target_path(saved, "unwichtig"),
            "review": preview_target_path(saved, "review"),
            "video": preview_video_target_path(saved),
        },
    }


@app.post("/api/preview-pattern")
async def api_preview_pattern(req: PreviewPatternRequest) -> Dict[str, str]:
    cfg = load_config()
    temp_cfg = cfg.model_copy(
        update={
            "folder_pattern": req.folder_pattern,
            "filename_pattern": req.filename_pattern,
            "video_folder_pattern": req.video_folder_pattern,
            "video_filename_pattern": req.video_filename_pattern,
            "category_names": req.category_names,
        }
    )
    return {
        "wichtig": preview_target_path(temp_cfg, "wichtig"),
        "unwichtig": preview_target_path(temp_cfg, "unwichtig"),
        "review": preview_target_path(temp_cfg, "review"),
        "video": preview_video_target_path(temp_cfg),
    }


@app.get("/api/strata/models")
async def get_strata_models(
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = load_config()
    updates: Dict[str, Any] = {}
    if base_url:
        updates["strata_base_url"] = base_url
    if api_key is not None:
        updates["strata_api_key"] = api_key
    if updates:
        try:
            cfg = cfg.model_copy(update=updates)
            AppConfig.model_validate(cfg.model_dump())
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        models = await fetch_strata_models(cfg)
        return {
            "connected": True,
            "base_url": cfg.strata_base_url,
            "models": models,
        }
    except Exception as exc:
        return {
            "connected": False,
            "base_url": cfg.strata_base_url,
            "models": [],
            "error": str(exc),
        }


@app.post("/api/pick-folder")
async def pick_folder(req: PickFolderRequest) -> Dict[str, str]:
    """Öffnet den nativen Windows-Ordnerauswahldialog lokal über PowerShell."""
    def _open_dialog() -> str:
        safe_title = req.title.replace("'", "''")
        init_dir = req.initial_dir.replace("'", "''") if req.initial_dir else ""
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$dlg.Description = '{safe_title}'; "
            "$dlg.UseDescriptionForTitle = $true; "
            + (f"if (Test-Path '{init_dir}') {{ $dlg.SelectedPath = '{init_dir}'; }}; " if init_dir else "")
            + "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=180,
        )
        return proc.stdout.strip()

    try:
        selected = await asyncio.to_thread(_open_dialog)
        return {"path": selected}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Ordnerdialog konnte nicht geöffnet werden: {exc}") from exc


# --- Verarbeitung & Live-Fortschritt (SSE) ---


@app.get("/api/status")
async def get_status() -> Dict[str, Any]:
    return worker.get_status_snapshot()


@app.get("/api/events")
async def sse_events(request: Request) -> StreamingResponse:
    queue = worker.subscribe()

    async def event_generator():
        try:
            initial = worker.get_status_snapshot()
            yield f"event: status\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            worker.unsubscribe(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/api/run/start")
async def start_run(req: StartRunRequest = StartRunRequest()) -> Dict[str, Any]:
    try:
        await worker.start(retry_errors=req.retry_errors, retry_review=req.retry_review)
        return {"started": True, "status": worker.get_status_snapshot()}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/run/pause")
async def pause_run() -> Dict[str, Any]:
    worker.pause()
    return {"status": worker.get_status_snapshot()}


@app.post("/api/run/resume")
async def resume_run() -> Dict[str, Any]:
    worker.resume()
    return {"status": worker.get_status_snapshot()}


@app.post("/api/run/cancel")
async def cancel_run() -> Dict[str, Any]:
    worker.cancel()
    return {"status": worker.get_status_snapshot()}


@app.post("/api/run/copy-pending")
async def copy_pending() -> Dict[str, Any]:
    try:
        result = await worker.execute_pending_copies()
        return {"result": result, "status": worker.get_status_snapshot()}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/run/rescan")
async def rescan_input(req: RescanRequest = RescanRequest()) -> Dict[str, Any]:
    try:
        result = await worker.rescan_input_directory(force_reanalyze=req.force_reanalyze)
        return {"result": result, "status": worker.get_status_snapshot()}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/run/catalog-output")
async def catalog_output() -> Dict[str, Any]:
    """Katalogisiert Bilder direkt im Output-Ordner (ohne Kopieren) für Suche & XMP-Tags."""
    try:
        await worker.start_catalog_output()
        return {"started": True, "status": worker.get_status_snapshot()}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/run/reset")
async def reset_database() -> Dict[str, Any]:
    if worker.is_running():
        raise HTTPException(status_code=400, detail="Bitte zuerst den laufenden Vorgang abbrechen.")
    db.clear_all()
    worker.invalidate_source_index()
    return {"cleared": True, "status": worker.get_status_snapshot()}


# --- Bilder, Review & Vorschaubilder ---


@app.get("/api/images")
async def list_images(
    filter_mode: str = Query(default="all"),
    search: str = Query(default=""),
    limit: int = Query(default=60, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, Any]:
    items, total = db.list_images(
        filter_mode=filter_mode, search=search, limit=limit, offset=offset
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.post("/api/images/{image_id}/review")
async def review_image(image_id: int, req: ReviewDecisionRequest) -> Dict[str, Any]:
    rec = db.get_image(image_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")

    cfg = load_config()
    if req.category == "skip":
        # Falls zuvor eine Review-Kopie im Zielordner lag, nur diese Zielkopie entfernen
        if rec.get("target_path") and cfg.target_dir:
            cleanup_previous_target_copy(rec["target_path"], rec["source_path"], cfg.target_dir)
        updated = db.apply_manual_review(
            image_id, final_category="", status="skipped", target_path=""
        )
        return {"image": updated, "stats": db.get_stats()}

    new_target_path: Optional[str] = None
    new_status = "needs_review" if req.category == "review" else "analyzed"

    if req.copy_now and cfg.target_dir.strip():
        # Eventuelle vorherige Kopie im Zielordner (z.B. aus Review/) bereinigen — Original bleibt unberührt!
        if rec.get("target_path"):
            cleanup_previous_target_copy(rec["target_path"], rec["source_path"], cfg.target_dir)
        try:
            dest = await asyncio.to_thread(copy_image_safely, rec, cfg, req.category, image_id)
            new_target_path = str(dest)
            new_status = "needs_review" if req.category == "review" else "copied"
            if cfg.embed_metadata_in_copies:
                try:
                    kws = json.loads(rec.get("ai_keywords") or "[]")
                    if not isinstance(kws, list):
                        kws = []
                except Exception:
                    kws = []
                if cfg.include_category_as_keyword:
                    cat_label = cfg.category_names.get(req.category, req.category.capitalize())
                    if cat_label and cat_label.lower() not in {str(k).lower() for k in kws}:
                        kws.insert(0, cat_label)
                await asyncio.to_thread(
                    write_metadata_to_copy,
                    target_path=dest,
                    source_path=Path(rec["source_path"]),
                    target_root=Path(cfg.target_dir),
                    keywords=kws,
                    description=rec.get("ai_description") or rec.get("ai_reason") or "",
                )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Kopieren fehlgeschlagen: {exc}") from exc

    updated = db.apply_manual_review(
        image_id,
        final_category=req.category,
        status=new_status,
        target_path=new_target_path,
    )
    return {"image": updated, "stats": db.get_stats()}


@app.get("/api/thumbnails/{thumb_name}")
async def get_thumbnail(thumb_name: str) -> FileResponse:
    safe_name = Path(thumb_name).name
    path = (THUMBNAILS_DIR / safe_name).resolve()
    try:
        path.relative_to(THUMBNAILS_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ungültiger Thumbnail-Name.") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Thumbnail nicht gefunden.")
    return FileResponse(str(path), media_type="image/jpeg")


@app.get("/api/images/{image_id}/preview")
async def get_full_preview(image_id: int) -> Response:
    """Liefert eine gedrehte, bildschirmgroße JPEG-Vorschau (bevorzugt Zielkopie, sonst Original — rein lesend)."""
    rec = db.get_image(image_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")
    target_candidate = Path(rec["target_path"]) if rec.get("target_path") else None
    source_candidate = Path(rec["source_path"]) if rec.get("source_path") else None
    src = (
        target_candidate
        if target_candidate and target_candidate.is_file()
        else source_candidate
    )
    if not src or not src.is_file():
        raise HTTPException(status_code=404, detail="Bilddatei nicht mehr vorhanden.")

    def _render_preview() -> bytes:
        from PIL import Image, ImageOps
        import app.metadata  # stellt sicher, dass HEIF registriert ist

        with Image.open(src) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88, optimize=True)
            return buf.getvalue()

    try:
        data = await asyncio.to_thread(_render_preview)
        return Response(content=data, media_type="image/jpeg")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Vorschau fehlgeschlagen: {exc}") from exc


# --- Volltext- & Schlagwortsuche (SQLite FTS5) + Tag-Editor ---


@app.get("/api/search")
async def search_images(
    q: str = Query(default=""),
    category: str = Query(default="all"),
    year: str = Query(default=""),
    tag: str = Query(default=""),
    sort: str = Query(default="date_desc"),
    limit: int = Query(default=80, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, Any]:
    items, total = db.search_images(
        query=q, category=category, year=year, tag=tag, sort=sort, limit=limit, offset=offset
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.get("/api/search/facets")
async def search_facets() -> Dict[str, Any]:
    return db.get_search_facets()


# --- Kartensuche (100 % Offline: GeoJSON-Standard + automatisches PMTiles-Upgrade) ---


@app.get("/api/map/config")
async def get_map_config() -> Dict[str, Any]:
    """Prüft, ob eine lokale .pmtiles-OSM-Datei in data/maps/ liegt; sonst Offline-GeoJSON-Weltkarte."""
    MAPS_DIR.mkdir(parents=True, exist_ok=True)
    pmtiles_files = sorted(MAPS_DIR.glob("*.pmtiles"))
    if pmtiles_files:
        chosen = pmtiles_files[0]
        return {
            "mode": "pmtiles",
            "pmtiles_name": chosen.name,
            "pmtiles_url": f"/api/map/pmtiles/{chosen.name}",
            "geojson_url": "/static/vendor/world-countries.geojson",
            "maps_dir": str(MAPS_DIR),
        }
    return {
        "mode": "geojson",
        "pmtiles_name": "",
        "pmtiles_url": "",
        "geojson_url": "/static/vendor/world-countries.geojson",
        "maps_dir": str(MAPS_DIR),
    }


@app.get("/api/map/pmtiles/{filename}")
async def serve_pmtiles(filename: str) -> FileResponse:
    """Liefert eine lokale .pmtiles-Datei mit Range-Request-Support rein lokal aus."""
    safe_name = Path(filename).name
    if not safe_name.lower().endswith(".pmtiles"):
        raise HTTPException(status_code=400, detail="Nur .pmtiles-Dateien erlaubt.")
    path = (MAPS_DIR / safe_name).resolve()
    try:
        path.relative_to(MAPS_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ungültiger Dateiname.") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="PMTiles-Datei nicht gefunden.")
    return FileResponse(str(path), media_type="application/octet-stream")


@app.get("/api/map/items")
async def get_map_items(
    category: str = Query(default="all"),
    year: str = Query(default=""),
    country: str = Query(default=""),
) -> Dict[str, Any]:
    return db.get_map_items(category=category, year=year, country=country)


@app.post("/api/map/rescan-gps")
async def rescan_archive_gps() -> Dict[str, Any]:
    """Liest fehlende EXIF-GPS-Daten & Offline-Ortsnamen für bereits archivierte Bilder nach (rein lesend)."""
    from app.metadata import extract_image_metadata

    candidates = db.get_archive_items_missing_geo()

    def _process() -> Dict[str, int]:
        checked = 0
        found = 0
        for rec in candidates:
            target_p = Path(rec["target_path"]) if rec.get("target_path") else None
            source_p = Path(rec["source_path"]) if rec.get("source_path") else None
            path = target_p if (target_p and target_p.is_file()) else source_p
            if not path or not path.is_file():
                continue
            checked += 1
            meta = extract_image_metadata(path, rel_path=rec.get("rel_path") or "")
            if meta.get("has_gps") and meta.get("gps_lat") is not None and meta.get("gps_lon") is not None:
                db.update_geo(
                    int(rec["id"]),
                    has_gps=True,
                    gps_lat=meta["gps_lat"],
                    gps_lon=meta["gps_lon"],
                    geo_city=meta.get("geo_city", ""),
                    geo_country=meta.get("geo_country", ""),
                )
                found += 1
        return {"checked": checked, "found": found}

    result = await asyncio.to_thread(_process)
    return result


@app.post("/api/images/{image_id}/tags")
async def update_image_tags(image_id: int, req: UpdateTagsRequest) -> Dict[str, Any]:
    rec = db.get_image(image_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")

    clean_kws = [k.strip() for k in req.keywords if k.strip()]
    clean_desc = req.description.strip()

    tags_written: Optional[bool] = None
    tag_message = ""
    cfg = load_config()
    if req.write_to_copy and rec.get("target_path") and cfg.target_dir:
        ok, msg = await asyncio.to_thread(
            write_metadata_to_copy,
            target_path=Path(rec["target_path"]),
            source_path=Path(rec["source_path"]),
            target_root=Path(cfg.target_dir),
            keywords=clean_kws,
            description=clean_desc,
            allow_target_in_place=True,
            source_root=Path(cfg.source_dir) if cfg.source_dir.strip() else None,
        )
        tags_written = ok
        tag_message = msg

    updated = db.update_tags(
        image_id,
        keywords=clean_kws,
        description=clean_desc,
        tags_written=tags_written,
    )
    return {"image": updated, "tags_written": tags_written, "message": tag_message}


@app.post("/api/images/{image_id}/rotate")
async def rotate_image_copy(image_id: int, req: RotateImageRequest) -> Dict[str, Any]:
    """Dreht ausschließlich die Zielkopie verlustfrei um 90°/180°/270° im Uhrzeigersinn und erneuert das Thumbnail."""
    rec = db.get_image(image_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")
    if (rec.get("final_category") or rec.get("ai_category") or "").lower() == "video":
        raise HTTPException(status_code=400, detail="Videos können nicht gedreht werden.")
    target_str = str(rec.get("target_path") or "").strip()
    if not target_str:
        raise HTTPException(status_code=400, detail="Keine Zielkopie vorhanden — Originale werden nie verändert.")

    cfg = load_config()
    if not cfg.target_dir.strip():
        raise HTTPException(status_code=400, detail="Kein Zielordner konfiguriert.")

    target_p = Path(target_str)
    ok, msg, new_w, new_h = await asyncio.to_thread(
        rotate_copy_lossless,
        target_path=target_p,
        source_path=Path(rec["source_path"]),
        target_root=Path(cfg.target_dir),
        degrees_cw=int(req.degrees_cw),
        allow_target_in_place=True,
        source_root=Path(cfg.source_dir) if cfg.source_dir.strip() else None,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    new_thumb = await asyncio.to_thread(
        ensure_thumbnail,
        target_p,
        str(rec.get("sha256") or ""),
        force=True,
        thumb_name_override=str(rec.get("thumbnail_name") or ""),
    )
    updated = db.update_dimensions(
        image_id,
        width=new_w or int(rec.get("width") or 0),
        height=new_h or int(rec.get("height") or 0),
        thumbnail_name=new_thumb or rec.get("thumbnail_name") or "",
    )
    return {"image": updated, "rotated_cw": int(req.degrees_cw), "message": msg}


@app.post("/api/images/{image_id}/reveal")
async def reveal_in_explorer(image_id: int, which: Literal["target", "source"] = "target") -> Dict[str, Any]:
    """Markiert die Zielkopie (oder Originaldatei) im Windows Explorer."""
    rec = db.get_image(image_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bild nicht gefunden.")
    path_str = rec.get("target_path") if which == "target" and rec.get("target_path") else rec.get("source_path")
    p = Path(str(path_str or ""))
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Datei nicht gefunden.")
    subprocess.Popen(["explorer.exe", f"/select,{str(p)}"])
    return {"opened": str(p)}


@app.get("/api/images/{image_id}/faces")
async def get_image_faces(image_id: int) -> Dict[str, Any]:
    return {"faces": db.get_faces_for_image(image_id)}


# --- Gesichts- & Personenerkennung (separater Lauf im Tab „Personensuche“, rein in picscan.db) ---


@app.get("/api/faces/status")
async def get_faces_status() -> Dict[str, Any]:
    cfg = load_config()
    return {
        "engine": get_face_engine_status(use_gpu=cfg.face_use_gpu),
        "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
        "worker": worker.get_status_snapshot(),
    }


@app.post("/api/faces/scan")
async def start_faces_scan(req: FaceScanRequest = FaceScanRequest()) -> Dict[str, Any]:
    try:
        await worker.start_face_scan(
            category_filter=req.category_filter,
            rescan_all=req.rescan_all,
        )
        return {"started": True, "status": worker.get_status_snapshot()}
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/faces/cluster")
async def recluster_faces() -> Dict[str, Any]:
    try:
        res = await worker.run_face_clustering()
        cfg = load_config()
        return {
            "result": res,
            "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
        }
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/faces/reset")
async def reset_faces_data() -> Dict[str, Any]:
    if worker.is_running():
        raise HTTPException(status_code=400, detail="Bitte zuerst den laufenden Vorgang abbrechen.")
    db.reset_face_scan_flags()
    cfg = load_config()
    return {
        "cleared": True,
        "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
    }


@app.get("/api/faces/crops/{crop_name}")
async def get_face_crop(crop_name: str) -> FileResponse:
    safe_name = Path(crop_name).name
    path = (FACE_CROPS_DIR / safe_name).resolve()
    try:
        path.relative_to(FACE_CROPS_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ungültiger Dateiname.") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Gesichtsausschnitt nicht gefunden.")
    return FileResponse(str(path), media_type="image/jpeg")


@app.get("/api/faces/clusters")
async def list_face_clusters(include_rare: bool = Query(default=False)) -> Dict[str, Any]:
    cfg = load_config()
    clusters = db.get_face_clusters(min_size=cfg.face_min_cluster_size, include_rare=include_rare)
    return {"clusters": clusters, "min_cluster_size": cfg.face_min_cluster_size}


@app.get("/api/faces/clusters/{cluster_id}/samples")
async def list_cluster_samples(
    cluster_id: int,
    limit: int = Query(default=12, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, Any]:
    items, total = db.get_cluster_samples(cluster_id, limit=limit, offset=offset)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@app.post("/api/faces/clusters/{cluster_id}/assign")
async def assign_face_cluster(cluster_id: int, req: AssignClusterRequest) -> Dict[str, Any]:
    if req.person_id is not None:
        pid = int(req.person_id)
    elif req.person_name.strip():
        person = db.create_person(req.person_name)
        pid = int(person["id"])
    else:
        raise HTTPException(status_code=400, detail="Bitte eine bestehende Person wählen oder einen neuen Namen eingeben.")

    age_set = db.create_or_get_age_set(
        pid,
        age_group=req.age_group,
        label=req.label,
        year_from=req.year_from,
        year_to=req.year_to,
    )
    updated_count = db.assign_cluster_to_person(cluster_id, pid, int(age_set["id"]))
    match_res: Optional[Dict[str, int]] = None
    if req.recluster and not worker.is_running():
        match_res = await worker.run_face_clustering()
    cfg = load_config()
    return {
        "assigned": updated_count,
        "person_id": pid,
        "age_set": age_set,
        "recluster": match_res,
        "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
    }


@app.post("/api/faces/clusters/{cluster_id}/ignore")
async def ignore_face_cluster(cluster_id: int) -> Dict[str, Any]:
    ignored = db.ignore_cluster(cluster_id)
    cfg = load_config()
    return {
        "ignored": ignored,
        "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
    }


@app.post("/api/faces/clusters/{cluster_id}/split")
async def split_cluster_endpoint(cluster_id: int, req: SplitClusterRequest = SplitClusterRequest()) -> Dict[str, Any]:
    """Teilt einen gemischten Cluster (z. B. Geschwister) gezielt in 2-5 neue Teil-Cluster auf."""
    if worker.is_running():
        raise HTTPException(status_code=400, detail="Während eines laufenden Vorgangs nicht möglich.")
    try:
        res = await asyncio.to_thread(split_face_cluster, db, cluster_id, parts=req.parts)
        cfg = load_config()
        return {
            "split": res,
            "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
        }
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/faces/suggestions")
async def list_face_suggestions(limit: int = Query(default=60, ge=1, le=200)) -> Dict[str, Any]:
    return {"items": db.get_suggested_faces(limit=limit)}


@app.post("/api/faces/{face_id}/decide")
async def decide_single_face(face_id: int, req: FaceDecisionRequest) -> Dict[str, Any]:
    pid = req.person_id
    sid: Optional[int] = None
    if req.action == "assign":
        if pid is None:
            if not req.person_name.strip():
                raise HTTPException(status_code=400, detail="Bitte eine Person angeben.")
            pid = int(db.create_person(req.person_name)["id"])
        age_set = db.create_or_get_age_set(pid, age_group=req.age_group)
        sid = int(age_set["id"])

    updated = db.decide_face(face_id, action=req.action, person_id=pid, age_set_id=sid)
    if not updated:
        raise HTTPException(status_code=404, detail="Gesicht nicht gefunden.")

    match_res: Optional[Dict[str, int]] = None
    if req.recluster and not worker.is_running():
        match_res = await worker.run_face_clustering()
    cfg = load_config()
    return {
        "face": updated,
        "recluster": match_res,
        "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size),
    }


@app.get("/api/persons")
async def list_persons() -> Dict[str, Any]:
    return {"persons": db.get_all_persons_with_sets()}


@app.patch("/api/persons/{person_id}")
async def rename_person(person_id: int, req: RenamePersonRequest) -> Dict[str, Any]:
    try:
        updated = db.rename_person(person_id, req.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Person nicht gefunden.")
    return {"person": updated}


@app.delete("/api/persons/{person_id}")
async def delete_person(person_id: int) -> Dict[str, Any]:
    db.delete_person(person_id)
    cfg = load_config()
    return {"deleted": True, "stats": db.get_face_stats(min_cluster_size=cfg.face_min_cluster_size)}


@app.patch("/api/persons/age-sets/{age_set_id}")
async def update_person_age_set(age_set_id: int, req: UpdateAgeSetRequest) -> Dict[str, Any]:
    """Ändert die Altersstufe eines bestehenden Sets (z. B. versehentlich als 'Baby' gelabelt -> 'Erwachsener')."""
    try:
        updated = db.update_age_set_group(age_set_id, req.age_group)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Alters-Set nicht gefunden.")
    match_res: Optional[Dict[str, int]] = None
    if req.recluster and not worker.is_running():
        match_res = await worker.run_face_clustering()
    return {"age_set": updated, "recluster": match_res}


@app.get("/api/persons/photos")
async def get_person_photos(
    person_ids: str = Query(default=""),
    age_group: str = Query(default=""),
    year: str = Query(default=""),
    sort: str = Query(default="date_desc"),
    limit: int = Query(default=60, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, Any]:
    ids = [int(x) for x in person_ids.split(",") if x.strip().isdigit()]
    items, total = db.search_photos_by_persons(
        person_ids=ids, age_group=age_group, year=year, sort=sort, limit=limit, offset=offset
    )
    return {"items": items, "total": total, "limit": limit, "offset": offset}


# --- Export-Report (CSV & JSON) ---


@app.get("/api/export/{fmt}")
async def export_report(fmt: Literal["csv", "json"]) -> Response:
    rows = db.get_all_for_export()
    if fmt == "json":
        content = json.dumps(rows, indent=2, ensure_ascii=False)
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="picscan_report.json"'},
        )

    output = io.StringIO()
    fields = [
        "id",
        "source_path",
        "target_path",
        "status",
        "final_category",
        "ai_category",
        "ai_subcategory",
        "ai_confidence",
        "ai_tag",
        "ai_keywords",
        "ai_description",
        "ai_reason",
        "ai_model",
        "tags_written",
        "exif_date",
        "camera_model",
        "width",
        "height",
        "reviewed_manually",
        "error_message",
    ]
    writer = csv.DictWriter(output, fieldnames=fields, delimiter=";", extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)

    return Response(
        content="\ufeff" + output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="picscan_report.csv"'},
    )
