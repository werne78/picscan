"""SQLite-Datenbank für Fortschritt, Analyse-Ergebnisse, Review und Duplikate."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from app.config import DB_FILE, ensure_data_dirs


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, db_path: Path = DB_FILE) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        ensure_data_dirs()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_path TEXT UNIQUE NOT NULL,
                    rel_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_ext TEXT NOT NULL,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    mtime_iso TEXT NOT NULL DEFAULT '',
                    exif_date TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    camera_model TEXT NOT NULL DEFAULT '',
                    has_gps INTEGER NOT NULL DEFAULT 0,
                    gps_lat REAL,
                    gps_lon REAL,
                    geo_city TEXT NOT NULL DEFAULT '',
                    geo_country TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    thumbnail_name TEXT NOT NULL DEFAULT '',

                    -- Verarbeitungsstatus:
                    -- pending | analyzed | needs_review | copied | duplicate | skipped | error
                    status TEXT NOT NULL DEFAULT 'pending',

                    -- KI-Analyse
                    ai_category TEXT NOT NULL DEFAULT '',
                    ai_subcategory TEXT NOT NULL DEFAULT '',
                    ai_confidence REAL NOT NULL DEFAULT 0.0,
                    ai_tag TEXT NOT NULL DEFAULT '',
                    ai_keywords TEXT NOT NULL DEFAULT '[]',
                    ai_description TEXT NOT NULL DEFAULT '',
                    ai_reason TEXT NOT NULL DEFAULT '',
                    ai_model TEXT NOT NULL DEFAULT '',

                    -- Finale Kategorie (KI oder manueller Review)
                    final_category TEXT NOT NULL DEFAULT '',
                    reviewed_manually INTEGER NOT NULL DEFAULT 0,

                    -- Zielkopie (Original bleibt unberührt)
                    target_path TEXT NOT NULL DEFAULT '',
                    tags_written INTEGER NOT NULL DEFAULT 0,
                    duplicate_of_id INTEGER,
                    error_message TEXT NOT NULL DEFAULT '',

                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_images_status ON images(status);
                CREATE INDEX IF NOT EXISTS idx_images_sha256 ON images(sha256);
                CREATE INDEX IF NOT EXISTS idx_images_final_cat ON images(final_category);

                CREATE VIRTUAL TABLE IF NOT EXISTS images_fts USING fts5(
                    file_name,
                    ai_keywords,
                    ai_description,
                    ai_reason,
                    ai_subcategory,
                    ai_tag,
                    camera_model,
                    exif_date,
                    tokenize='unicode61 remove_diacritics 2'
                );
                """
            )
            # Sichere Migration bestehender Datenbanken
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(images)").fetchall()
            }
            if "ai_keywords" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN ai_keywords TEXT NOT NULL DEFAULT '[]'")
            if "ai_description" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN ai_description TEXT NOT NULL DEFAULT ''")
            if "tags_written" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN tags_written INTEGER NOT NULL DEFAULT 0")
            if "gps_lat" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN gps_lat REAL")
            if "gps_lon" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN gps_lon REAL")
            if "geo_city" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN geo_city TEXT NOT NULL DEFAULT ''")
            if "geo_country" not in existing_cols:
                conn.execute("ALTER TABLE images ADD COLUMN geo_country TEXT NOT NULL DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_images_gps ON images(has_gps, gps_lat, gps_lon)")

            # FTS-Index initial befüllen, falls Bilder existieren aber FTS leer ist
            img_count = int(conn.execute("SELECT COUNT(*) FROM images").fetchone()[0])
            fts_count = int(conn.execute("SELECT COUNT(*) FROM images_fts").fetchone()[0])
            if img_count > 0 and fts_count == 0:
                self._rebuild_fts_in_conn(conn)

    @staticmethod
    def _keywords_to_search_text(raw_keywords: str) -> str:
        try:
            parsed = json.loads(raw_keywords or "[]")
            if isinstance(parsed, list):
                return " ".join(str(x) for x in parsed)
        except Exception:
            pass
        return str(raw_keywords or "")

    def _sync_fts_in_conn(self, conn: sqlite3.Connection, image_id: int) -> None:
        row = conn.execute(
            """
            SELECT id, file_name, ai_keywords, ai_description, ai_reason,
                   ai_subcategory, ai_tag, camera_model, exif_date,
                   geo_city, geo_country
            FROM images WHERE id = ?
            """,
            (image_id,),
        ).fetchone()
        conn.execute("DELETE FROM images_fts WHERE rowid = ?", (image_id,))
        if row is not None:
            kw_text = self._keywords_to_search_text(row["ai_keywords"])
            geo_text = " ".join(p for p in (row["geo_city"], row["geo_country"]) if p)
            combined_kw = f"{kw_text} {geo_text}".strip()
            conn.execute(
                """
                INSERT INTO images_fts (
                    rowid, file_name, ai_keywords, ai_description, ai_reason,
                    ai_subcategory, ai_tag, camera_model, exif_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["file_name"],
                    combined_kw,
                    row["ai_description"],
                    row["ai_reason"],
                    row["ai_subcategory"],
                    row["ai_tag"],
                    row["camera_model"],
                    row["exif_date"],
                ),
            )

    def _rebuild_fts_in_conn(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM images_fts")
        rows = conn.execute(
            """
            SELECT id, file_name, ai_keywords, ai_description, ai_reason,
                   ai_subcategory, ai_tag, camera_model, exif_date,
                   geo_city, geo_country
            FROM images
            """
        ).fetchall()
        for row in rows:
            kw_text = self._keywords_to_search_text(row["ai_keywords"])
            geo_text = " ".join(p for p in (row["geo_city"], row["geo_country"]) if p)
            combined_kw = f"{kw_text} {geo_text}".strip()
            conn.execute(
                """
                INSERT INTO images_fts (
                    rowid, file_name, ai_keywords, ai_description, ai_reason,
                    ai_subcategory, ai_tag, camera_model, exif_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["file_name"],
                    combined_kw,
                    row["ai_description"],
                    row["ai_reason"],
                    row["ai_subcategory"],
                    row["ai_tag"],
                    row["camera_model"],
                    row["exif_date"],
                ),
            )

    def upsert_scanned_image(self, data: Dict[str, Any]) -> tuple[int, bool]:
        """Legt ein gescanntes Bild an oder aktualisiert es. Gibt (id, is_new) zurück."""
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, sha256, status, target_path FROM images WHERE source_path = ? COLLATE NOCASE",
                (data["source_path"],),
            ).fetchone()
            if row is not None:
                stored_target = str(row["target_path"] or "").strip()
                target_missing = bool(stored_target) and not Path(stored_target).is_file()
                # Wenn Datei unverändert, bereits verarbeitet und Zielkopie (falls vorhanden) noch existiert:
                # nicht zurücksetzen (schnelles Überspringen).
                if (
                    row["sha256"] == data.get("sha256", "")
                    and row["status"] not in {"error", "pending"}
                    and not target_missing
                ):
                    return int(row["id"]), False
                next_target_path = "" if target_missing else stored_target
                conn.execute(
                    """
                    UPDATE images SET
                        rel_path = ?, file_name = ?, file_ext = ?, file_size = ?,
                        sha256 = ?, mtime_iso = ?, exif_date = ?, width = ?, height = ?,
                        camera_model = ?, has_gps = ?, gps_lat = ?, gps_lon = ?,
                        geo_city = ?, geo_country = ?, metadata_json = ?, thumbnail_name = ?,
                        target_path = ?, tags_written = CASE WHEN ? = '' THEN 0 ELSE tags_written END,
                        status = 'pending', error_message = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        data["rel_path"],
                        data["file_name"],
                        data["file_ext"],
                        data.get("file_size", 0),
                        data.get("sha256", ""),
                        data.get("mtime_iso", ""),
                        data.get("exif_date", ""),
                        data.get("width", 0),
                        data.get("height", 0),
                        data.get("camera_model", ""),
                        1 if data.get("has_gps") else 0,
                        data.get("gps_lat"),
                        data.get("gps_lon"),
                        data.get("geo_city", ""),
                        data.get("geo_country", ""),
                        json.dumps(data.get("metadata", {}), ensure_ascii=False),
                        data.get("thumbnail_name", ""),
                        next_target_path,
                        next_target_path,
                        now,
                        row["id"],
                    ),
                )
                self._sync_fts_in_conn(conn, int(row["id"]))
                return int(row["id"]), False

            cur = conn.execute(
                """
                INSERT INTO images (
                    source_path, rel_path, file_name, file_ext, file_size, sha256,
                    mtime_iso, exif_date, width, height, camera_model, has_gps,
                    gps_lat, gps_lon, geo_city, geo_country,
                    metadata_json, thumbnail_name, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    data["source_path"],
                    data["rel_path"],
                    data["file_name"],
                    data["file_ext"],
                    data.get("file_size", 0),
                    data.get("sha256", ""),
                    data.get("mtime_iso", ""),
                    data.get("exif_date", ""),
                    data.get("width", 0),
                    data.get("height", 0),
                    data.get("camera_model", ""),
                    1 if data.get("has_gps") else 0,
                    data.get("gps_lat"),
                    data.get("gps_lon"),
                    data.get("geo_city", ""),
                    data.get("geo_country", ""),
                    json.dumps(data.get("metadata", {}), ensure_ascii=False),
                    data.get("thumbnail_name", ""),
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
            self._sync_fts_in_conn(conn, new_id)
            return new_id, True

    def find_duplicate_by_sha256(self, sha256: str, exclude_id: int) -> Optional[Dict[str, Any]]:
        if not sha256:
            return None
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM images
                WHERE sha256 = ? AND id != ? AND status != 'duplicate'
                ORDER BY id ASC
                """,
                (sha256, exclude_id),
            ).fetchall()
            for r in rows:
                tpath = str(r["target_path"] or "").strip()
                if tpath and not Path(tpath).is_file():
                    # Verwaiste Zielkopie (z. B. Zielordner geleert) blockiert keine neue Kopie
                    continue
                return dict(r)
            return None

    def mark_duplicate(self, image_id: int, duplicate_of_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images
                SET status = 'duplicate', duplicate_of_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (duplicate_of_id, _utc_now(), image_id),
            )

    def save_analysis(
        self,
        image_id: int,
        *,
        ai_category: str,
        ai_subcategory: str,
        ai_confidence: float,
        ai_tag: str,
        ai_reason: str,
        ai_model: str,
        final_category: str,
        status: str,
        ai_keywords: Optional[List[str]] = None,
        ai_description: str = "",
    ) -> None:
        kw_json = json.dumps(ai_keywords or [], ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images SET
                    ai_category = ?, ai_subcategory = ?, ai_confidence = ?,
                    ai_tag = ?, ai_keywords = ?, ai_description = ?,
                    ai_reason = ?, ai_model = ?,
                    final_category = ?, status = ?, error_message = '', updated_at = ?
                WHERE id = ?
                """,
                (
                    ai_category,
                    ai_subcategory,
                    ai_confidence,
                    ai_tag,
                    kw_json,
                    ai_description or ai_reason,
                    ai_reason,
                    ai_model,
                    final_category,
                    status,
                    _utc_now(),
                    image_id,
                ),
            )
            self._sync_fts_in_conn(conn, image_id)

    def mark_copied(
        self,
        image_id: int,
        target_path: str,
        status: str = "copied",
        tags_written: bool = False,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images
                SET target_path = ?, status = ?, tags_written = ?, error_message = '', updated_at = ?
                WHERE id = ?
                """,
                (target_path, status, 1 if tags_written else 0, _utc_now(), image_id),
            )

    def update_tags(
        self,
        image_id: int,
        *,
        keywords: List[str],
        description: str,
        tags_written: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        kw_json = json.dumps(keywords, ensure_ascii=False)
        with self._connect() as conn:
            if tags_written is not None:
                conn.execute(
                    """
                    UPDATE images
                    SET ai_keywords = ?, ai_description = ?, tags_written = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (kw_json, description, 1 if tags_written else 0, _utc_now(), image_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE images
                    SET ai_keywords = ?, ai_description = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (kw_json, description, _utc_now(), image_id),
                )
            self._sync_fts_in_conn(conn, image_id)
            row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
            return dict(row) if row else None

    def mark_error(self, image_id: int, error_message: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images
                SET status = 'error', error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (error_message[:1000], _utc_now(), image_id),
            )

    def apply_manual_review(
        self,
        image_id: int,
        *,
        final_category: str,
        status: str,
        target_path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            if target_path is not None:
                conn.execute(
                    """
                    UPDATE images
                    SET final_category = ?, reviewed_manually = 1,
                        status = ?, target_path = ?, error_message = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (final_category, status, target_path, _utc_now(), image_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE images
                    SET final_category = ?, reviewed_manually = 1,
                        status = ?, error_message = '', updated_at = ?
                    WHERE id = ?
                    """,
                    (final_category, status, _utc_now(), image_id),
                )
            row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
            return dict(row) if row else None

    def get_image(self, image_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
            return dict(row) if row else None

    def find_by_target_or_source_path(self, file_path: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM images WHERE target_path = ? COLLATE NOCASE OR source_path = ? COLLATE NOCASE LIMIT 1",
                (file_path, file_path),
            ).fetchone()
            return dict(row) if row else None

    def find_catalog_match(self, path_str: str, rel_path: str = "") -> Optional[Dict[str, Any]]:
        """Schneller DB-Abgleich für Zielordner-Dateien (ohne Hashing/Pixel-Dekodierung)."""
        rel_norm = str(rel_path or "").replace("/", "\\").lstrip("\\")
        eval_order = (
            "ORDER BY CASE WHEN (ai_keywords != '' AND ai_keywords != '[]') OR ai_model != '' "
            "THEN 0 ELSE 1 END, id ASC"
        )
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT id, ai_keywords, ai_description, ai_model, final_category, status,
                       gps_lat, target_path, source_path
                FROM images
                WHERE target_path = ? COLLATE NOCASE OR source_path = ? COLLATE NOCASE
                {eval_order}
                LIMIT 1
                """,
                (path_str, path_str),
            ).fetchone()
            if row is None and rel_norm:
                row = conn.execute(
                    f"""
                    SELECT id, ai_keywords, ai_description, ai_model, final_category, status,
                           gps_lat, target_path, source_path
                    FROM images
                    WHERE target_path LIKE ? COLLATE NOCASE AND status != 'duplicate'
                    {eval_order}
                    LIMIT 1
                    """,
                    (f"%\\{rel_norm}",),
                ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def is_row_already_evaluated(row: Dict[str, Any]) -> bool:
        if row.get("status") == "error":
            return False
        kws = str(row.get("ai_keywords") or "").strip()
        has_kws = bool(kws and kws not in {"", "[]"})
        final_cat = str(row.get("final_category") or "").strip()
        return (
            has_kws
            or (bool(str(row.get("ai_model") or "").strip()) and final_cat in {"wichtig", "unwichtig", "review", "video"})
            or (row.get("status") == "copied" and final_cat in {"wichtig", "unwichtig", "video"})
        )

    def upsert_output_catalog_image(
        self,
        data: Dict[str, Any],
        *,
        inferred_category: str = "",
    ) -> tuple[int, bool, bool]:
        """
        Registriert ein Bild aus dem Zielordner oder ergänzt fehlende Geodaten bei bereits
        bekannten Bildern. Gibt (id, needs_ai_analysis, geo_updated) zurück.
        """
        now = _utc_now()
        path_str = data["source_path"]
        rel_norm = str(data.get("rel_path") or "").replace("/", "\\").lstrip("\\")
        sha256 = (data.get("sha256") or "").strip()
        has_new_geo = (
            bool(data.get("has_gps"))
            and data.get("gps_lat") is not None
            and data.get("gps_lon") is not None
        )
        eval_order = (
            "ORDER BY CASE WHEN (ai_keywords != '' AND ai_keywords != '[]') OR ai_model != '' "
            "THEN 0 ELSE 1 END, id ASC"
        )
        with self._connect() as conn:
            # 1. Case-insensitiver Pfad-Abgleich (Windows-kompatibel), bevorzugt bereits bewertete Einträge
            row = conn.execute(
                f"""
                SELECT id, ai_keywords, ai_model, final_category, status, gps_lat, target_path
                FROM images
                WHERE target_path = ? COLLATE NOCASE OR source_path = ? COLLATE NOCASE
                {eval_order}
                LIMIT 1
                """,
                (path_str, path_str),
            ).fetchone()

            # 2. Fallback über SHA-256 (falls Zielordner verschoben wurde und Datei unverändert ist)
            if row is None and sha256:
                row = conn.execute(
                    f"""
                    SELECT id, ai_keywords, ai_model, final_category, status, gps_lat, target_path
                    FROM images
                    WHERE sha256 = ? AND status != 'duplicate'
                    {eval_order}
                    LIMIT 1
                    """,
                    (sha256,),
                ).fetchone()

            # 3. Fallback über relativen Zielpfad (z. B. Zielordner verschoben NACH ExifTool-XMP-Schreiben)
            if row is None and rel_norm:
                row = conn.execute(
                    f"""
                    SELECT id, ai_keywords, ai_model, final_category, status, gps_lat, target_path
                    FROM images
                    WHERE target_path LIKE ? COLLATE NOCASE AND status != 'duplicate'
                    {eval_order}
                    LIMIT 1
                    """,
                    (f"%\\{rel_norm}",),
                ).fetchone()

            if row is not None:
                img_id = int(row["id"])
                geo_updated = False
                if row["gps_lat"] is None and has_new_geo:
                    conn.execute(
                        """
                        UPDATE images
                        SET has_gps = 1, gps_lat = ?, gps_lon = ?, geo_city = ?, geo_country = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            data.get("gps_lat"),
                            data.get("gps_lon"),
                            data.get("geo_city", ""),
                            data.get("geo_country", ""),
                            now,
                            img_id,
                        ),
                    )
                    self._sync_fts_in_conn(conn, img_id)
                    geo_updated = True

                # Zielpfad aktualisieren, falls per SHA-256/Relativpfad gefunden und Pfad leer/veraltet war
                if not row["target_path"] or row["target_path"].lower() != path_str.lower():
                    conn.execute(
                        "UPDATE images SET target_path = ?, updated_at = ? WHERE id = ?",
                        (path_str, now, img_id),
                    )

                # Bereits bewertete Bilder (Schlagworte ODER KI-Modell + Kategorie ODER kopiert+kategorisiert) überspringen
                has_kws = bool(row["ai_keywords"] and row["ai_keywords"].strip() not in {"", "[]"})
                final_cat = (row["final_category"] or "").strip()
                already_evaluated = (
                    has_kws
                    or (bool((row["ai_model"] or "").strip()) and final_cat in {"wichtig", "unwichtig", "review", "video"})
                    or (row["status"] == "copied" and final_cat in {"wichtig", "unwichtig", "video"})
                )
                if already_evaluated and row["status"] != "error":
                    if row["status"] == "catalog_pending":
                        restored_status = "needs_review" if final_cat == "review" else "copied"
                        conn.execute(
                            "UPDATE images SET status = ?, updated_at = ? WHERE id = ?",
                            (restored_status, now, img_id),
                        )
                    return img_id, False, geo_updated

                conn.execute(
                    "UPDATE images SET status = 'catalog_pending', error_message = '', updated_at = ? WHERE id = ?",
                    (now, img_id),
                )
                return img_id, True, geo_updated

            cur = conn.execute(
                """
                INSERT INTO images (
                    source_path, rel_path, file_name, file_ext, file_size, sha256,
                    mtime_iso, exif_date, width, height, camera_model, has_gps,
                    gps_lat, gps_lon, geo_city, geo_country,
                    metadata_json, thumbnail_name, status, final_category, target_path,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'catalog_pending', ?, ?, ?, ?)
                """,
                (
                    path_str,
                    data["rel_path"],
                    data["file_name"],
                    data["file_ext"],
                    data.get("file_size", 0),
                    data.get("sha256", ""),
                    data.get("mtime_iso", ""),
                    data.get("exif_date", ""),
                    data.get("width", 0),
                    data.get("height", 0),
                    data.get("camera_model", ""),
                    1 if data.get("has_gps") else 0,
                    data.get("gps_lat"),
                    data.get("gps_lon"),
                    data.get("geo_city", ""),
                    data.get("geo_country", ""),
                    json.dumps(data.get("metadata", {}), ensure_ascii=False),
                    data.get("thumbnail_name", ""),
                    inferred_category,
                    path_str,
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
            self._sync_fts_in_conn(conn, new_id)
            return new_id, True, has_new_geo

    def get_catalog_pending_images(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM images WHERE status = 'catalog_pending' ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_pending_images(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM images WHERE status = 'pending' ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_uncopied_classified_images(self, include_review: bool = True) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if include_review:
                rows = conn.execute(
                    """
                    SELECT * FROM images
                    WHERE (status IN ('analyzed', 'needs_review') AND target_path = '')
                      AND final_category IN ('wichtig', 'unwichtig', 'review', 'video')
                    ORDER BY id ASC
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM images
                    WHERE status = 'analyzed' AND target_path = ''
                      AND final_category IN ('wichtig', 'unwichtig', 'video')
                    ORDER BY id ASC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def list_images(
        self,
        *,
        filter_mode: str = "all",
        search: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[List[Dict[str, Any]], int]:
        where_clauses: List[str] = []
        params: List[Any] = []

        if filter_mode == "review":
            where_clauses.append("(status = 'needs_review' OR final_category = 'review')")
        elif filter_mode == "wichtig":
            where_clauses.append("final_category = 'wichtig'")
        elif filter_mode == "unwichtig":
            where_clauses.append("final_category = 'unwichtig'")
        elif filter_mode == "low_confidence":
            where_clauses.append("ai_confidence > 0 AND ai_confidence < 0.85")
        elif filter_mode == "duplicate":
            where_clauses.append("status = 'duplicate'")
        elif filter_mode == "error":
            where_clauses.append("status = 'error'")
        elif filter_mode == "pending":
            where_clauses.append("status = 'pending'")
        elif filter_mode == "skipped":
            where_clauses.append("status = 'skipped'")

        if search.strip():
            like = f"%{search.strip()}%"
            where_clauses.append(
                "(file_name LIKE ? OR rel_path LIKE ? OR ai_reason LIKE ? OR ai_tag LIKE ? OR ai_subcategory LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self._connect() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM images {where_sql}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT * FROM images
                {where_sql}
                ORDER BY
                    CASE WHEN status = 'needs_review' THEN 0 ELSE 1 END,
                    ai_confidence ASC,
                    id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return [dict(r) for r in rows], total

    def get_all_for_export(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM images ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> Dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status IN ('pending', 'catalog_pending') THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status IN ('analyzed', 'needs_review', 'copied', 'skipped') THEN 1 ELSE 0 END) AS processed,
                    SUM(CASE WHEN final_category = 'wichtig' THEN 1 ELSE 0 END) AS wichtig,
                    SUM(CASE WHEN final_category = 'unwichtig' THEN 1 ELSE 0 END) AS unwichtig,
                    SUM(CASE WHEN status = 'needs_review' OR final_category = 'review' THEN 1 ELSE 0 END) AS review,
                    SUM(CASE WHEN final_category = 'video' THEN 1 ELSE 0 END) AS videos,
                    SUM(CASE WHEN target_path != '' THEN 1 ELSE 0 END) AS copied,
                    SUM(CASE WHEN status = 'duplicate' THEN 1 ELSE 0 END) AS duplicates,
                    SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors
                FROM images
                """
            ).fetchone()
            return {k: int(row[k] or 0) for k in row.keys()}

    def reset_errors_to_pending(self) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE images SET status = 'pending', error_message = '', updated_at = ? WHERE status = 'error'",
                (_utc_now(),),
            )
            return int(cur.rowcount)

    def reset_review_to_pending(self) -> int:
        """Setzt nicht manuell geprüfte Review-Bilder zur erneuten KI-Analyse zurück."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE images
                SET status = 'pending', error_message = '', updated_at = ?
                WHERE (status = 'needs_review' OR final_category = 'review')
                  AND reviewed_manually = 0
                """,
                (_utc_now(),),
            )
            return int(cur.rowcount)

    def reset_all_to_pending(self, only_source_paths: Optional[set[str]] = None) -> int:
        """Setzt Bilder des aktuellen Input-Ordners auf 'pending' zurück (Archiv anderer Ordner bleibt erhalten)."""
        with self._connect() as conn:
            if only_source_paths is not None:
                rows = conn.execute(
                    "SELECT id, source_path FROM images WHERE status != 'duplicate'"
                ).fetchall()
                ids = [int(r["id"]) for r in rows if r["source_path"] in only_source_paths]
                now = _utc_now()
                for img_id in ids:
                    conn.execute(
                        """
                        UPDATE images
                        SET status = 'pending', reviewed_manually = 0, error_message = '', updated_at = ?
                        WHERE id = ?
                        """,
                        (now, img_id),
                    )
                return len(ids)

            cur = conn.execute(
                """
                UPDATE images
                SET status = 'pending', reviewed_manually = 0, error_message = '', updated_at = ?
                WHERE status != 'duplicate'
                """,
                (_utc_now(),),
            )
            return int(cur.rowcount)

    def prune_missing_sources(self, valid_source_paths: set[str]) -> int:
        """
        Entfernt nur NICHT kopierte Index-Einträge, deren Originaldatei nicht mehr im aktuellen
        Eingangsordner liegt. Bereits kopierte/katalogisierte Ziel-Einträge bleiben dauerhaft erhalten!
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, source_path FROM images WHERE target_path = ''"
            ).fetchall()
            to_delete = [int(r["id"]) for r in rows if r["source_path"] not in valid_source_paths]
            for img_id in to_delete:
                conn.execute("DELETE FROM images WHERE id = ?", (img_id,))
                conn.execute("DELETE FROM images_fts WHERE rowid = ?", (img_id,))
            return len(to_delete)

    def clear_all(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM images")
            conn.execute("DELETE FROM images_fts")

    def search_images(
        self,
        *,
        query: str = "",
        category: str = "all",
        year: str = "",
        tag: str = "",
        limit: int = 80,
        offset: int = 0,
    ) -> tuple[List[Dict[str, Any]], int]:
        """Schnelle Volltext- & Schlagwortsuche über den permanenten Zielordner-Gesamtindex (SQLite FTS5)."""
        where_clauses: List[str] = ["i.target_path != ''", "i.status != 'duplicate'"]
        params: List[Any] = []
        join_sql = ""

        clean_q = query.strip()
        if clean_q:
            # Sicheres Prefix-Matching pro Suchwort (FTS5)
            tokens = [t.replace('"', "").strip() for t in clean_q.split() if t.strip()]
            if tokens:
                fts_expr = " AND ".join(f'"{t}"*' for t in tokens)
                join_sql = "JOIN images_fts fts ON fts.rowid = i.id"
                where_clauses.append("images_fts MATCH ?")
                params.append(fts_expr)

        if category and category != "all":
            if category == "review":
                where_clauses.append("(i.status = 'needs_review' OR i.final_category = 'review')")
            else:
                where_clauses.append("i.final_category = ?")
                params.append(category)

        if year.strip():
            where_clauses.append(
                "(substr(i.exif_date, 1, 4) = ? OR (i.exif_date = '' AND substr(i.mtime_iso, 1, 4) = ?))"
            )
            params.extend([year.strip(), year.strip()])

        if tag.strip():
            where_clauses.append("(i.ai_keywords LIKE ? OR i.ai_subcategory LIKE ?)")
            like_tag = f"%{tag.strip()}%"
            params.extend([like_tag, like_tag])

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self._connect() as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM images i {join_sql} {where_sql}", params
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT i.* FROM images i
                {join_sql}
                {where_sql}
                ORDER BY
                    CASE WHEN i.exif_date != '' THEN i.exif_date ELSE i.mtime_iso END DESC,
                    i.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()
            return [dict(r) for r in rows], total

    def get_search_facets(self, top_n: int = 35) -> Dict[str, Any]:
        """Liefert die häufigsten Schlagworte, Jahre und Gesamtbestände des permanenten Zielordner-Index."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ai_keywords, exif_date, mtime_iso, final_category
                FROM images
                WHERE target_path != '' AND status != 'duplicate'
                """
            ).fetchall()

        tag_counts: Dict[str, int] = {}
        tag_display: Dict[str, str] = {}
        year_counts: Dict[str, int] = {}
        total_images = 0
        total_videos = 0

        for r in rows:
            if (r["final_category"] or "").lower() == "video":
                total_videos += 1
            else:
                total_images += 1
            dt_str = r["exif_date"] or r["mtime_iso"] or ""
            yr = dt_str[:4]
            if yr.isdigit():
                year_counts[yr] = year_counts.get(yr, 0) + 1
            try:
                kws = json.loads(r["ai_keywords"] or "[]")
                if isinstance(kws, list):
                    for kw in kws:
                        c = str(kw).strip()
                        if not c:
                            continue
                        key = c.lower()
                        tag_counts[key] = tag_counts.get(key, 0) + 1
                        tag_display.setdefault(key, c)
            except Exception:
                pass

        top_tags = [
            {"tag": tag_display[k], "count": cnt}
            for k, cnt in sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))[:top_n]
        ]
        years = [
            {"year": yr, "count": cnt}
            for yr, cnt in sorted(year_counts.items(), key=lambda x: x[0], reverse=True)
        ]
        return {
            "tags": top_tags,
            "years": years,
            "total_images": total_images,
            "total_videos": total_videos,
        }

    def update_geo(
        self,
        image_id: int,
        *,
        has_gps: bool,
        gps_lat: Optional[float],
        gps_lon: Optional[float],
        geo_city: str,
        geo_country: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE images
                SET has_gps = ?, gps_lat = ?, gps_lon = ?, geo_city = ?, geo_country = ?, updated_at = ?
                WHERE id = ?
                """,
                (1 if has_gps else 0, gps_lat, gps_lon, geo_city, geo_country, _utc_now(), image_id),
            )
            self._sync_fts_in_conn(conn, image_id)

    def get_archive_items_missing_geo(self) -> List[Dict[str, Any]]:
        """Liefert alle kopierten Archiv-Bilder, deren GPS-Koordinaten noch nicht eingelesen wurden."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, target_path, source_path, rel_path, final_category
                FROM images
                WHERE target_path != '' AND status != 'duplicate'
                  AND final_category != 'video'
                  AND gps_lat IS NULL
                ORDER BY id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_map_items(
        self,
        *,
        category: str = "all",
        year: str = "",
        country: str = "",
    ) -> Dict[str, Any]:
        """Liefert alle georeferenzierten Bilder des permanenten Zielordner-Archivs für die Kartensuche."""
        with self._connect() as conn:
            total_archive = int(
                conn.execute(
                    "SELECT COUNT(*) FROM images WHERE target_path != '' AND status != 'duplicate'"
                ).fetchone()[0]
            )
            all_geo_rows = conn.execute(
                """
                SELECT id, file_name, thumbnail_name, final_category, ai_category,
                       exif_date, mtime_iso, gps_lat, gps_lon, geo_city, geo_country,
                       ai_keywords, ai_description, ai_reason, target_path, source_path,
                       tags_written, width, height, camera_model
                FROM images
                WHERE target_path != '' AND status != 'duplicate'
                  AND gps_lat IS NOT NULL AND gps_lon IS NOT NULL
                ORDER BY
                    CASE WHEN exif_date != '' THEN exif_date ELSE mtime_iso END DESC,
                    id DESC
                """
            ).fetchall()

        country_counts: Dict[str, int] = {}
        year_counts: Dict[str, int] = {}
        filtered: List[Dict[str, Any]] = []

        for r in all_geo_rows:
            item = dict(r)
            c_name = (item.get("geo_country") or "").strip()
            if c_name:
                country_counts[c_name] = country_counts.get(c_name, 0) + 1
            dt_str = item.get("exif_date") or item.get("mtime_iso") or ""
            yr = dt_str[:4]
            if yr.isdigit():
                year_counts[yr] = year_counts.get(yr, 0) + 1

            if category and category != "all":
                if category == "review":
                    if (item.get("final_category") or "") != "review":
                        continue
                elif (item.get("final_category") or "") != category:
                    continue
            if year.strip() and yr != year.strip():
                continue
            if country.strip() and c_name.lower() != country.strip().lower():
                continue
            filtered.append(item)

        return {
            "items": filtered,
            "total_filtered": len(filtered),
            "total_with_gps": len(all_geo_rows),
            "total_archive": total_archive,
            "countries": [
                {"country": k, "count": v}
                for k, v in sorted(country_counts.items(), key=lambda x: (-x[1], x[0]))
            ],
            "years": [
                {"year": k, "count": v}
                for k, v in sorted(year_counts.items(), key=lambda x: x[0], reverse=True)
            ],
        }
