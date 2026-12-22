"""Automatisierte Tests für PicScan (Non-Destruktivität, Metadaten, Pattern, Review, API)."""

from __future__ import annotations

import hashlib
import shutil
import struct
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from app.analyzer import parse_llm_json
from app.config import AppConfig
from app.copier import (
    cleanup_previous_target_copy,
    compute_destination_path,
    copy_image_safely,
    copy_video_safely,
    preview_target_path,
    preview_video_target_path,
)
from app.database import Database
from app.face_matcher import rebuild_centroids_and_match
from app.geocoder import reverse_geocode
from app.metadata import _extract_gps_coords, extract_image_metadata, extract_video_metadata
from app.rotator import compute_next_exif_orientation, is_missing_camera_exif, rotate_copy_lossless
from app.scanner import discover_image_files, ensure_thumbnail, scan_single_file
from app.tagger import find_exiftool, write_metadata_to_copy
from app.text_cleanup import repair_keywords, repair_text


def _create_test_image(path: Path, size=(800, 600), color=(120, 180, 220), fmt="JPEG") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=color)
    img.save(path, format=fmt)


class TestPicScan(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="picscan_test_"))
        self.src = self.tmp / "source"
        self.dst = self.tmp / "target"
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_rejects_external_urls(self) -> None:
        cfg = AppConfig(strata_base_url="http://127.0.0.1:8080/v1")
        self.assertEqual(cfg.strata_base_url, "http://127.0.0.1:8080/v1")

        cfg_local = AppConfig(strata_base_url="http://localhost:8080/v1/")
        self.assertEqual(cfg_local.strata_base_url, "http://localhost:8080/v1")

        with self.assertRaises(ValueError):
            AppConfig(strata_base_url="https://api.openai.com/v1")

    def test_metadata_detects_obvious_screenshot(self) -> None:
        shot = self.src / "Screenshots" / "Screenshot_2025-08-01.png"
        _create_test_image(shot, size=(1920, 1080), fmt="PNG")
        meta = extract_image_metadata(shot, rel_path="Screenshots/Screenshot_2025-08-01.png")
        self.assertTrue(meta["metadata"]["is_obvious_screenshot"])
        self.assertEqual(meta["width"], 1920)
        self.assertEqual(meta["height"], 1080)

    def test_scanner_skips_nested_target_dir(self) -> None:
        nested_target = self.src / "Sorted"
        img1 = self.src / "Urlaub" / "strand.jpg"
        img2 = nested_target / "Wichtig" / "2025" / "already_copied.jpg"
        _create_test_image(img1)
        _create_test_image(img2)

        found = discover_image_files(self.src, target_dir=nested_target)
        names = [p.name for p in found]
        self.assertEqual(names, ["strand.jpg"])

    def test_llm_json_parser_handles_fences_thinking_and_fallback(self) -> None:
        raw = '```json\n{"category": "wichtig", "subcategory": "Familie", "confidence": 0.91, "tag": "Familie Strand!", "reason": "Schönes Familienfoto."}\n```'
        parsed = parse_llm_json(raw)
        self.assertEqual(parsed["category"], "wichtig")
        self.assertEqual(parsed["tag"], "familie_strand")
        self.assertAlmostEqual(parsed["confidence"], 0.91)
        self.assertTrue(parsed["_parsed_ok"])

        thinking_raw = (
            '<think>Ich sehe Personen {keine JSON-Daten hier} am Strand.</think>\n'
            'Hier ist das Ergebnis:\n'
            '{"category": "wichtig", "subcategory": "Urlaub", "confidence": 0.95, "tag": "strand", "reason": "Urlaubsfoto am Meer."}'
        )
        parsed_think = parse_llm_json(thinking_raw)
        self.assertEqual(parsed_think["category"], "wichtig")
        self.assertEqual(parsed_think["subcategory"], "Urlaub")
        self.assertTrue(parsed_think["_parsed_ok"])

        truncated_think = '<think>Ich überlege noch was auf dem Bild ist...'
        parsed_trunc = parse_llm_json(truncated_think)
        self.assertEqual(parsed_trunc["category"], "unklar")
        self.assertFalse(parsed_trunc["_parsed_ok"])

        broken = parse_llm_json("Keine Ahnung was das ist")
        self.assertEqual(broken["category"], "unklar")
        self.assertEqual(broken["confidence"], 0.0)
        self.assertFalse(broken["_parsed_ok"])

    def test_copier_folder_pattern_review_and_nondestructive(self) -> None:
        orig = self.src / "sub" / "IMG_1001.jpg"
        _create_test_image(orig, color=(200, 100, 50))
        orig_bytes = orig.read_bytes()
        orig_hash = hashlib.sha256(orig_bytes).hexdigest()

        info = scan_single_file(orig, self.src)
        info["exif_date"] = "2024-12-24 19:30:00"
        info["ai_subcategory"] = "Weihnachten"
        info["ai_tag"] = "weihnachtsbaum"

        cfg = AppConfig(
            source_dir=str(self.src),
            target_dir=str(self.dst),
            folder_pattern="{category}/{year}",
            filename_pattern="{date}_{category}_{tag}_{orig}.{ext}",
        )

        # 1. Zuerst in Review-Ordner kopieren
        review_copy = copy_image_safely(info, cfg, "review", seq=1)
        self.assertTrue(review_copy.is_file())
        self.assertIn("Review", review_copy.parts)
        self.assertIn("2024", review_copy.parts)

        # 2. Manuelle Umklassifizierung -> Review-Kopie entfernen, neue Wichtig-Kopie anlegen
        cleanup_previous_target_copy(str(review_copy), str(orig), str(self.dst))
        self.assertFalse(review_copy.exists())

        wichtig_copy = copy_image_safely(info, cfg, "wichtig", seq=1)
        self.assertTrue(wichtig_copy.is_file())
        self.assertIn("Wichtig", wichtig_copy.parts)
        self.assertIn("2024", wichtig_copy.parts)

        # 3. Kollisionsschutz testen
        wichtig_copy_2 = copy_image_safely(info, cfg, "wichtig", seq=1)
        self.assertNotEqual(wichtig_copy, wichtig_copy_2)
        self.assertTrue(wichtig_copy_2.name.endswith("_1.jpg"))

        # 4. Originaldatei absolut unverändert
        self.assertTrue(orig.is_file())
        self.assertEqual(hashlib.sha256(orig.read_bytes()).hexdigest(), orig_hash)

    def test_custom_folder_pattern_preview(self) -> None:
        cfg = AppConfig(
            folder_pattern="{year}/{category}/{subcategory}",
            filename_pattern="{date}_{orig}.{ext}",
        )
        prev = preview_target_path(cfg, "wichtig")
        self.assertEqual(prev, "2025/Wichtig/Urlaub/2025-08-14_IMG_4821.jpg")

    def test_database_upsert_duplicate_and_review(self) -> None:
        db = Database(self.tmp / "test.db")
        img1 = self.src / "a.jpg"
        img2 = self.src / "b_copy.jpg"
        _create_test_image(img1)
        shutil.copy2(img1, img2)

        info1 = scan_single_file(img1, self.src)
        info2 = scan_single_file(img2, self.src)

        id1, is_new1 = db.upsert_scanned_image(info1)
        id2, is_new2 = db.upsert_scanned_image(info2)
        self.assertTrue(is_new1)
        self.assertTrue(is_new2)

        dup = db.find_duplicate_by_sha256(info2["sha256"], exclude_id=id2)
        self.assertIsNotNone(dup)
        self.assertEqual(dup["id"], id1)
        db.mark_duplicate(id2, id1)

        db.save_analysis(
            id1,
            ai_category="unklar",
            ai_subcategory="Sonstiges",
            ai_confidence=0.45,
            ai_tag="unklar",
            ai_reason="Unscharf",
            ai_model="gemma4:12b",
            final_category="review",
            status="needs_review",
        )
        stats = db.get_stats()
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["duplicates"], 1)
        self.assertEqual(stats["review"], 1)

        reset_count = db.reset_review_to_pending()
        self.assertEqual(reset_count, 1)
        self.assertEqual(db.get_stats()["pending"], 1)

    def test_fts5_search_facets_and_tag_update(self) -> None:
        db = Database(self.tmp / "search.db")
        img1 = self.src / "strand_urlaub.jpg"
        _create_test_image(img1)
        info1 = scan_single_file(img1, self.src)
        info1["exif_date"] = "2024-07-15 14:00:00"
        img_id, _ = db.upsert_scanned_image(info1)

        db.save_analysis(
            img_id,
            ai_category="wichtig",
            ai_subcategory="Urlaub",
            ai_confidence=0.96,
            ai_tag="strand_hund",
            ai_keywords=["Urlaub", "Strand", "Hund", "Sonnenuntergang"],
            ai_description="Ein Hund rennt bei Sonnenuntergang über den Sandstrand.",
            ai_reason="Urlaubsfoto mit Hund.",
            ai_model="qwen-test",
            final_category="wichtig",
            status="copied",
        )
        db.mark_copied(img_id, str(self.dst / "Wichtig" / "2024" / "strand_urlaub.jpg"), status="copied")

        # Volltextsuche per Prefix-Match (nur kopierte Ziel-Einträge)
        hits, total = db.search_images(query="sonnenunterg hund", category="wichtig", year="2024")
        self.assertEqual(total, 1)
        self.assertEqual(hits[0]["id"], img_id)

        # Wechsel des Eingangsordners darf kopierte Archiv-Einträge niemals löschen
        img_uncopied = self.src / "offen.jpg"
        _create_test_image(img_uncopied)
        id_uncopied, _ = db.upsert_scanned_image(scan_single_file(img_uncopied, self.src))
        # Unkopiertes Bild taucht noch nicht im Ziel-Suchindex auf
        _, total_before_prune = db.search_images(category="all")
        self.assertEqual(total_before_prune, 1)
        pruned = db.prune_missing_sources(set())
        self.assertEqual(pruned, 1)
        self.assertIsNone(db.get_image(id_uncopied))
        self.assertIsNotNone(db.get_image(img_id))

        facets = db.get_search_facets()
        tag_names = [t["tag"] for t in facets["tags"]]
        self.assertIn("Strand", tag_names)
        self.assertEqual(facets["years"][0]["year"], "2024")

        # Manuelle Tag-Bearbeitung aktualisiert FTS5 sofort
        db.update_tags(img_id, keywords=["Urlaub", "Nordsee", "Golden Retriever"], description="Hund an der Nordsee.")
        hits2, total2 = db.search_images(query="nordsee")
        self.assertEqual(total2, 1)
        self.assertEqual(hits2[0]["id"], img_id)

    def test_exiftool_writes_only_to_copy_never_source(self) -> None:
        orig = self.src / "family.jpg"
        _create_test_image(orig)
        orig_hash = hashlib.sha256(orig.read_bytes()).hexdigest()

        # Sicherheitsprüfung: Schreiben auf Originaldatei muss blockiert werden
        ok_src, _ = write_metadata_to_copy(
            target_path=orig,
            source_path=orig,
            target_root=self.dst,
            keywords=["Familie"],
            description="Test",
        )
        self.assertFalse(ok_src)

        # Wenn portables ExifTool vorhanden ist, echtes Schreiben in Kopie prüfen
        if find_exiftool() is not None:
            copy_p = self.dst / "Wichtig" / "2025" / "family_copy.jpg"
            copy_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(orig, copy_p)
            ok, msg = write_metadata_to_copy(
                target_path=copy_p,
                source_path=orig,
                target_root=self.dst,
                keywords=["Familie", "Urlaub", "Österreich"],
                description="Familienfoto in den Bergen.",
            )
            self.assertTrue(ok, msg)
            # Original bleibt Bit-für-Bit unverändert
            self.assertEqual(hashlib.sha256(orig.read_bytes()).hexdigest(), orig_hash)

    def test_video_discovery_copy_and_search_category(self) -> None:
        vid = self.src / "Urlaub" / "clip_01.mp4"
        vid.parent.mkdir(parents=True, exist_ok=True)
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42dummyvideodata")
        vid_hash = hashlib.sha256(vid.read_bytes()).hexdigest()

        vid_out = self.tmp / "videos_out"
        found = discover_image_files(self.src, target_dir=self.dst, include_videos=True, video_target_dir=vid_out)
        self.assertEqual([p.name for p in found], ["clip_01.mp4"])

        info = scan_single_file(vid, self.src)
        info["mtime_iso"] = "2024-08-20 12:00:00"
        self.assertEqual(info["metadata"]["media_type"], "video")

        cfg = AppConfig(
            source_dir=str(self.src),
            target_dir=str(self.dst),
            video_target_dir=str(vid_out),
            video_folder_pattern="{year}",
            video_filename_pattern="{date}_{orig}.{ext}",
        )
        copied_vid = copy_video_safely(info, cfg, seq=1)
        self.assertTrue(copied_vid.is_file())
        self.assertEqual(copied_vid.parent, (vid_out / "2024").resolve())
        self.assertNotIn("Wichtig", copied_vid.parts)
        self.assertEqual(hashlib.sha256(vid.read_bytes()).hexdigest(), vid_hash)

        db = Database(self.tmp / "vid.db")
        vid_id, _ = db.upsert_scanned_image(info)
        db.save_analysis(
            vid_id,
            ai_category="video",
            ai_subcategory="Video",
            ai_confidence=1.0,
            ai_tag="video",
            ai_keywords=[],
            ai_description="",
            ai_reason="Video automatisch übernommen.",
            ai_model="video-transfer",
            final_category="video",
            status="copied",
        )
        db.mark_copied(vid_id, str(copied_vid), status="copied", tags_written=False)
        hits, total = db.search_images(category="video", year="2024")
        self.assertEqual(total, 1)
        self.assertEqual(hits[0]["final_category"], "video")
        self.assertEqual(hits[0]["ai_keywords"], "[]")
        self.assertEqual(db.get_stats()["videos"], 1)
        self.assertEqual(preview_video_target_path(cfg), "2025/2025-08-14_VID_20250814_173210.mp4")

    def test_offline_geocoder_gps_extraction_and_map_items(self) -> None:
        # 1. EXIF DMS -> Dezimalgrad (München: 48° 8' 6.36" N, 11° 34' 55.2" E)
        lat, lon = _extract_gps_coords(
            {1: "N", 2: ((48, 1), (8, 1), (636, 100)), 3: "E", 4: ((11, 1), (34, 1), (552, 10))}
        )
        self.assertAlmostEqual(lat, 48.1351, places=3)
        self.assertAlmostEqual(lon, 11.5820, places=3)

        # 2. 100 % Offline Reverse Geocoding
        geo = reverse_geocode(lat, lon)
        self.assertEqual(geo["country"], "Deutschland")
        self.assertTrue(bool(geo["city"]))

        # 3. Map-Query & FTS5-Suche nach Ortsname/Land
        db = Database(self.tmp / "geo.db")
        img = self.src / "munich.jpg"
        _create_test_image(img)
        info = scan_single_file(img, self.src)
        info["exif_date"] = "2025-06-10 15:00:00"
        img_id, _ = db.upsert_scanned_image(info)
        db.save_analysis(
            img_id,
            ai_category="wichtig",
            ai_subcategory="Urlaub",
            ai_confidence=0.95,
            ai_tag="urlaub",
            ai_keywords=["Urlaub"],
            ai_description="Blick über die Stadt.",
            ai_reason="Urlaubsfoto.",
            ai_model="test",
            final_category="wichtig",
            status="copied",
        )
        db.mark_copied(img_id, str(self.dst / "Wichtig" / "2025" / "munich.jpg"), status="copied")
        db.update_geo(
            img_id,
            has_gps=True,
            gps_lat=lat,
            gps_lon=lon,
            geo_city=geo["city"],
            geo_country=geo["country"],
        )

        map_data = db.get_map_items(category="wichtig", year="2025", country="Deutschland")
        self.assertEqual(map_data["total_filtered"], 1)
        self.assertEqual(map_data["total_with_gps"], 1)
        self.assertEqual(map_data["items"][0]["geo_country"], "Deutschland")

        # Ortsname & Land sind direkt per FTS5-Schlagwortsuche auffindbar
        hits, total = db.search_images(query="deutschland")
        self.assertEqual(total, 1)
        self.assertEqual(hits[0]["id"], img_id)

        # Vereinheitlichte Zielordner-Katalogisierung ergänzt fehlende Geodaten bei bereits bekannten Bildern ohne erneute KI-Analyse
        img2 = self.dst / "Wichtig" / "2025" / "already_tagged.jpg"
        _create_test_image(img2, color=(40, 90, 140))
        info2 = scan_single_file(img2, self.dst)
        id2, needs_ai_first, _ = db.upsert_output_catalog_image(info2, inferred_category="wichtig")
        self.assertTrue(needs_ai_first)
        db.save_analysis(
            id2,
            ai_category="wichtig",
            ai_subcategory="Urlaub",
            ai_confidence=0.95,
            ai_tag="urlaub",
            ai_keywords=["Urlaub"],
            ai_description="Bereits verschlagwortet.",
            ai_reason="Test",
            ai_model="test",
            final_category="wichtig",
            status="copied",
        )
        info2_with_geo = {**info2, "has_gps": True, "gps_lat": lat, "gps_lon": lon, "geo_city": geo["city"], "geo_country": geo["country"]}
        id2_again, needs_ai_second, geo_updated = db.upsert_output_catalog_image(info2_with_geo, inferred_category="wichtig")
        self.assertEqual(id2_again, id2)
        self.assertFalse(needs_ai_second)
        self.assertTrue(geo_updated)
        self.assertEqual(db.get_image(id2)["geo_country"], "Deutschland")

        # Case-insensitiver Pfad-Abgleich (Windows) darf Bild ebenfalls nicht erneut per KI analysieren
        info2_diff_case = {**info2_with_geo, "source_path": info2_with_geo["source_path"].lower()}
        id2_case, needs_ai_case, _ = db.upsert_output_catalog_image(info2_diff_case, inferred_category="wichtig")
        self.assertEqual(id2_case, id2)
        self.assertFalse(needs_ai_case)

    def test_video_recording_date_from_mp4_header_and_filename(self) -> None:
        # 1. Echtes binäres MP4 mit moov -> mvhd (2021-07-15) + udta (©xyz München GPS)
        qt_ts = int(datetime(2021, 7, 15, 14, 30, 0, tzinfo=timezone.utc).timestamp()) + 2082844800
        mvhd_payload = struct.pack(">BBHII", 0, 0, 0, qt_ts, qt_ts) + b"\x00" * 16
        mvhd_atom = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload
        xyz_payload = b"\xa9xyz\x00\x12\x15\xc7+48.1351+011.5820/"
        udta_atom = struct.pack(">I4s", 8 + len(xyz_payload), b"udta") + xyz_payload
        moov_atom = struct.pack(">I4s", 8 + len(mvhd_atom) + len(udta_atom), b"moov") + mvhd_atom + udta_atom
        ftyp_atom = struct.pack(">I4s", 16, b"ftyp") + b"mp42\x00\x00\x00\x00"

        mp4_path = self.src / "camera_clip.mp4"
        mp4_path.write_bytes(ftyp_atom + moov_atom)

        meta = extract_video_metadata(mp4_path)
        self.assertTrue(meta["exif_date"].startswith("2021-07-15"))
        self.assertEqual(meta["metadata"]["date_source"], "mp4-header")
        self.assertTrue(meta["has_gps"])
        self.assertEqual(meta["geo_country"], "Deutschland")

        # 2. WhatsApp-Video ohne Container-Header -> Dateiname-Fallback (2019)
        wa_path = self.src / "VID-20190822-WA0005.mp4"
        wa_path.write_bytes(b"\x00\x00\x00\x18ftypmp42dummy")
        wa_info = scan_single_file(wa_path, self.src)
        self.assertEqual(wa_info["exif_date"], "2019-08-22 12:00:00")
        self.assertEqual(wa_info["metadata"]["date_source"], "filename")

        vid_out = self.tmp / "videos_sorted"
        cfg = AppConfig(
            source_dir=str(self.src),
            target_dir=str(self.dst),
            video_target_dir=str(vid_out),
            video_folder_pattern="{year}",
            video_filename_pattern="{date}_{orig}.{ext}",
        )
        copied = copy_video_safely(wa_info, cfg, seq=1)
        self.assertEqual(copied.parent, (vid_out / "2019").resolve())

    def test_missing_target_copy_resets_to_pending_on_rescan(self) -> None:
        vid_path = self.src / "VID-20200610-WA0001.mp4"
        vid_path.write_bytes(b"\x00\x00\x00\x18ftypmp42missingtargettest")

        db = Database(self.tmp / "missing_target.db")
        info_old = scan_single_file(vid_path, self.src)
        info_old["exif_date"] = ""  # Simuliert alten Lauf ohne Video-Datum
        vid_id, _ = db.upsert_scanned_image(info_old)

        vid_out = self.tmp / "vid_out"
        cfg = AppConfig(
            source_dir=str(self.src),
            target_dir=str(self.dst),
            video_target_dir=str(vid_out),
            video_folder_pattern="{year}",
            video_filename_pattern="{date}_{orig}.{ext}",
        )
        old_copy = copy_video_safely(info_old, cfg, seq=1)
        db.mark_copied(vid_id, str(old_copy), status="copied", tags_written=False)

        # Solange die Zielkopie existiert, wird der Eintrag beim erneuten Scan übersprungen
        info_fresh = scan_single_file(vid_path, self.src)
        vid_id_again, _ = db.upsert_scanned_image(info_fresh)
        self.assertEqual(vid_id_again, vid_id)
        self.assertEqual(db.get_image(vid_id)["status"], "copied")

        # Zielordner wird geleert -> beim erneuten Scan automatisch zurück auf pending + neues Datum
        old_copy.unlink()
        # Auch Duplikatprüfung darf verwaiste Kopie nicht als gültiges Duplikat werten
        self.assertIsNone(db.find_duplicate_by_sha256(info_fresh["sha256"], exclude_id=99999))

        vid_id_rescan, _ = db.upsert_scanned_image(info_fresh)
        self.assertEqual(vid_id_rescan, vid_id)
        rec = db.get_image(vid_id)
        self.assertEqual(rec["status"], "pending")
        self.assertEqual(rec["target_path"], "")
        self.assertEqual(rec["exif_date"], "2020-06-10 12:00:00")

    def test_text_cleanup_repairs_mojibake_and_umlauts(self) -> None:
        # 1. Doppelt kodiertes UTF-8 (Mojibake)
        self.assertEqual(repair_text("LÃ¤cheln"), "Lächeln")
        self.assertEqual(repair_text("FrÃ¼hstÃ¼ck in MÃ¼nchen & Ã–sterreich"), "Frühstück in München & Österreich")
        # 2. ExifTool-Ersatzzeichen (\ufffd / ?)
        self.assertEqual(repair_text("L\ufffdcheln"), "Lächeln")
        self.assertEqual(repair_text("Fr\ufffdhst\ufffdck"), "Frühstück")
        self.assertEqual(repair_text("Spa\ufffd"), "Spaß")
        # 3. Weggefallene Umlaute bei eindeutigen Wörtern
        self.assertEqual(repair_text("Lcheln"), "Lächeln")
        self.assertEqual(repair_text("Gebude in Mnchen"), "Gebäude in München")
        # 4. Normale und mehrdeutige Wörter bleiben unberührt
        self.assertEqual(repair_text("Familie am Strand im Spa"), "Familie am Strand im Spa")
        # 5. Keyword-Liste wird dedupliziert und bereinigt
        self.assertEqual(
            repair_keywords(["LÃ¤cheln", "L\ufffdcheln", "Urlaub", "Frhstck"]),
            ["Lächeln", "Urlaub", "Frühstück"],
        )

    def test_face_clustering_age_sets_and_person_search(self) -> None:
        import numpy as np

        db = Database(self.tmp / "faces.db")
        # 4 wichtige Fotos + 1 unwichtiges Foto
        img_ids = []
        for idx, (cat, yr) in enumerate([
            ("wichtig", "2016"),
            ("wichtig", "2016"),
            ("wichtig", "2023"),
            ("wichtig", "2023"),
            ("unwichtig", "2023"),
        ]):
            p = self.src / f"f_{idx}.jpg"
            _create_test_image(p, color=(100 + idx * 10, 120, 140))
            info = scan_single_file(p, self.src)
            info["exif_date"] = f"{yr}-06-15 12:00:00"
            iid, _ = db.upsert_scanned_image(info)
            db.save_analysis(
                iid,
                ai_category=cat,
                ai_subcategory="Familie",
                ai_confidence=0.95,
                ai_tag="familie",
                ai_keywords=["Familie"],
                ai_description="Test",
                ai_reason="Test",
                ai_model="test",
                final_category=cat,
                status="copied",
            )
            db.mark_copied(iid, str(self.dst / cat / yr / p.name), status="copied")
            img_ids.append(iid)

        # Nur "wichtig"-Bilder dürfen im Gesichter-Scan landen
        scan_list = db.get_images_for_face_scan(category_filter="wichtig")
        self.assertEqual(len(scan_list), 4)

        # Orthogonale 512-D Basisvektoren: Max-Baby, Max-Kind, Lisa, seltener Passant
        v_baby = np.zeros(512, dtype=np.float32); v_baby[0] = 1.0
        v_kind = np.zeros(512, dtype=np.float32); v_kind[1] = 1.0
        v_lisa = np.zeros(512, dtype=np.float32); v_lisa[2] = 1.0
        v_rare = np.zeros(512, dtype=np.float32); v_rare[3] = 1.0

        def _mk_face(vec: np.ndarray, noise: float = 0.02) -> dict:
            v = vec.copy()
            v[10] += noise
            v /= np.linalg.norm(v)
            return {
                "bbox_x": 0.1, "bbox_y": 0.1, "bbox_w": 0.2, "bbox_h": 0.2,
                "det_score": 0.95, "blur_score": 120.0,
                "embedding_blob": v.astype(np.float32).tobytes(),
                "crop_name": "test.jpg",
            }

        f0 = db.replace_faces_for_image(img_ids[0], [_mk_face(v_baby, 0.01)])
        f1 = db.replace_faces_for_image(img_ids[1], [_mk_face(v_baby, 0.02), _mk_face(v_rare, 0.01)])
        f2 = db.replace_faces_for_image(img_ids[2], [_mk_face(v_kind, 0.01), _mk_face(v_lisa, 0.01)])
        f3 = db.replace_faces_for_image(img_ids[3], [_mk_face(v_kind, 0.02), _mk_face(v_lisa, 0.02)])

        # Max mit zwei getrennten Alters-Sets (Baby + Kind), Lisa mit 1 Set
        p_max = db.create_person("Max")
        s_baby = db.create_or_get_age_set(int(p_max["id"]), age_group="baby")
        s_kind = db.create_or_get_age_set(int(p_max["id"]), age_group="kind")
        db.decide_face(f0[0], action="assign", person_id=int(p_max["id"]), age_set_id=int(s_baby["id"]))
        db.decide_face(f2[0], action="assign", person_id=int(p_max["id"]), age_set_id=int(s_kind["id"]))

        cfg = AppConfig(face_min_cluster_size=2, face_match_threshold=0.58, face_suggest_threshold=0.45)
        res = rebuild_centroids_and_match(db, cfg)
        # f1[0] (Baby) + f3[0] (Kind) automatisch Max zugeordnet; Lisa (f2[1], f3[1]) -> 1 Cluster; v_rare -> Noise!
        self.assertEqual(res["auto_assigned"], 2)
        self.assertEqual(res["clusters"], 1)
        self.assertEqual(res["unassigned_noise"], 1)

        # Cluster (Lisa) zuordnen
        clusters = db.get_face_clusters(min_size=2)
        self.assertEqual(len(clusters), 1)
        p_lisa = db.create_person("Lisa")
        s_lisa = db.create_or_get_age_set(int(p_lisa["id"]), age_group="erwachsener")
        db.assign_cluster_to_person(clusters[0]["cluster_id"], int(p_lisa["id"]), int(s_lisa["id"]))

        # Altersstufen-Suche für Max (nur Baby -> 2 Fotos aus 2016)
        baby_photos, baby_total = db.search_photos_by_persons(person_ids=[int(p_max["id"])], age_group="baby")
        self.assertEqual(baby_total, 2)
        # Multi-Person-AND-Suche (Max + Lisa -> 2 gemeinsame Fotos aus 2023)
        both_photos, both_total = db.search_photos_by_persons(person_ids=[int(p_max["id"]), int(p_lisa["id"])])
        self.assertEqual(both_total, 2)

        # Gesichter-Reset löscht nur Gesichter/Personen, Bilder & Schlagworte bleiben intakt
        db.reset_face_scan_flags()
        self.assertEqual(db.get_face_stats()["total_faces"], 0)
        self.assertEqual(len(db.get_all_persons_with_sets()), 0)
        self.assertIsNotNone(db.get_image(img_ids[0]))

    def test_prune_missing_targets_cleans_db_map_faces_and_caches(self) -> None:
        import numpy as np

        db = Database(self.tmp / "prune.db")
        thumbs_dir = self.tmp / "thumbs"
        crops_dir = self.tmp / "crops"
        thumbs_dir.mkdir()
        crops_dir.mkdir()

        keep_copy = self.dst / "Wichtig" / "2024" / "keep.jpg"
        del_copy = self.dst / "Wichtig" / "2024" / "deleted.jpg"
        _create_test_image(keep_copy, color=(80, 120, 200))
        _create_test_image(del_copy, color=(200, 120, 80))

        (thumbs_dir / "keep_t.jpg").write_bytes(b"thumb_keep")
        (thumbs_dir / "del_t.jpg").write_bytes(b"thumb_del")
        (crops_dir / "del_c.jpg").write_bytes(b"crop_del")

        info_keep = scan_single_file(keep_copy, self.dst)
        info_keep["thumbnail_name"] = "keep_t.jpg"
        id_keep, _, _ = db.upsert_output_catalog_image(info_keep, inferred_category="wichtig")
        db.save_analysis(
            id_keep, ai_category="wichtig", ai_subcategory="Urlaub", ai_confidence=0.95,
            ai_tag="urlaub", ai_keywords=["Urlaub", "Berge"], ai_description="Bleibt da",
            ai_reason="Test", ai_model="test", final_category="wichtig", status="copied",
        )
        db.mark_copied(id_keep, str(keep_copy), status="copied")
        db.update_geo(id_keep, has_gps=True, gps_lat=48.13, gps_lon=11.58, geo_city="München", geo_country="Deutschland")

        info_del = scan_single_file(del_copy, self.dst)
        info_del["thumbnail_name"] = "del_t.jpg"
        id_del, _, _ = db.upsert_output_catalog_image(info_del, inferred_category="wichtig")
        db.save_analysis(
            id_del, ai_category="wichtig", ai_subcategory="Urlaub", ai_confidence=0.95,
            ai_tag="strand", ai_keywords=["Strand"], ai_description="Wird gelöscht",
            ai_reason="Test", ai_model="test", final_category="wichtig", status="copied",
        )
        db.mark_copied(id_del, str(del_copy), status="copied")
        db.update_geo(id_del, has_gps=True, gps_lat=48.14, gps_lon=11.59, geo_city="München", geo_country="Deutschland")

        vec = np.ones(512, dtype=np.float32)
        vec /= np.linalg.norm(vec)
        db.replace_faces_for_image(id_del, [{
            "bbox_x": 0.1, "bbox_y": 0.1, "bbox_w": 0.2, "bbox_h": 0.2,
            "det_score": 0.9, "blur_score": 100.0,
            "embedding_blob": vec.tobytes(), "crop_name": "del_c.jpg",
        }])

        # Datei manuell im Zielordner löschen
        del_copy.unlink()

        # Sicherheits-Check: nicht erreichbarer Ordner darf nichts löschen
        self.assertEqual(
            db.prune_missing_targets(
                allowed_roots=[self.tmp / "nicht_verbundenes_laufwerk"],
                thumbnails_dir=thumbs_dir,
                face_crops_dir=crops_dir,
            ),
            0,
        )
        self.assertIsNotNone(db.get_image(id_del))

        # Bereinigung mit aktivem Zielordner entfernt verwaiste Datei überall
        removed = db.prune_missing_targets(
            allowed_roots=[self.dst],
            thumbnails_dir=thumbs_dir,
            face_crops_dir=crops_dir,
        )
        self.assertEqual(removed, 1)
        self.assertIsNone(db.get_image(id_del))
        self.assertIsNotNone(db.get_image(id_keep))
        self.assertEqual(db.get_map_items()["total_with_gps"], 1)
        self.assertEqual(db.search_images(query="strand")[1], 0)
        self.assertEqual(db.get_face_stats()["total_faces"], 0)
        self.assertFalse((thumbs_dir / "del_t.jpg").exists())
        self.assertFalse((crops_dir / "del_c.jpg").exists())
        self.assertTrue((thumbs_dir / "keep_t.jpg").exists())

    def test_sorting_in_keyword_and_person_search(self) -> None:
        import numpy as np

        db = Database(self.tmp / "sort.db")
        p_anna = db.create_person("Anna")
        s_anna = db.create_or_get_age_set(int(p_anna["id"]), age_group="erwachsener")
        vec = np.ones(512, dtype=np.float32)
        vec /= np.linalg.norm(vec)

        specs = [
            ("a_2022.jpg", "2022-05-10 12:00:00"),
            ("m_2024.jpg", "2024-08-01 12:00:00"),
            ("z_2020.jpg", "2020-01-15 12:00:00"),
        ]
        for fname, dt in specs:
            p = self.src / fname
            _create_test_image(p)
            info = scan_single_file(p, self.src)
            info["exif_date"] = dt
            iid, _ = db.upsert_scanned_image(info)
            db.save_analysis(
                iid, ai_category="wichtig", ai_subcategory="Urlaub", ai_confidence=0.95,
                ai_tag="urlaub", ai_keywords=["Urlaub"], ai_description="Test",
                ai_reason="Test", ai_model="test", final_category="wichtig", status="copied",
            )
            db.mark_copied(iid, str(self.dst / "Wichtig" / fname), status="copied")
            fids = db.replace_faces_for_image(iid, [{
                "bbox_x": 0.1, "bbox_y": 0.1, "bbox_w": 0.2, "bbox_h": 0.2,
                "det_score": 0.9, "blur_score": 100.0,
                "embedding_blob": vec.tobytes(), "crop_name": "c.jpg",
            }])
            db.decide_face(fids[0], action="assign", person_id=int(p_anna["id"]), age_set_id=int(s_anna["id"]))

        # Schlagwortsuche
        self.assertEqual([r["file_name"] for r in db.search_images(category="wichtig", sort="date_desc")[0]], ["m_2024.jpg", "a_2022.jpg", "z_2020.jpg"])
        self.assertEqual([r["file_name"] for r in db.search_images(category="wichtig", sort="date_asc")[0]], ["z_2020.jpg", "a_2022.jpg", "m_2024.jpg"])
        self.assertEqual([r["file_name"] for r in db.search_images(category="wichtig", sort="name_asc")[0]], ["a_2022.jpg", "m_2024.jpg", "z_2020.jpg"])
        self.assertEqual([r["file_name"] for r in db.search_images(category="wichtig", sort="name_desc")[0]], ["z_2020.jpg", "m_2024.jpg", "a_2022.jpg"])

        # Personensuche
        pid = int(p_anna["id"])
        self.assertEqual([r["file_name"] for r in db.search_photos_by_persons(person_ids=[pid], sort="date_desc")[0]], ["m_2024.jpg", "a_2022.jpg", "z_2020.jpg"])
        self.assertEqual([r["file_name"] for r in db.search_photos_by_persons(person_ids=[pid], sort="date_asc")[0]], ["z_2020.jpg", "a_2022.jpg", "m_2024.jpg"])
        self.assertEqual([r["file_name"] for r in db.search_photos_by_persons(person_ids=[pid], sort="name_asc")[0]], ["a_2022.jpg", "m_2024.jpg", "z_2020.jpg"])
        self.assertEqual([r["file_name"] for r in db.search_photos_by_persons(person_ids=[pid], sort="name_desc")[0]], ["z_2020.jpg", "m_2024.jpg", "a_2022.jpg"])

    def test_lossless_rotation_exif_mapping_and_prompt_parsing(self) -> None:
        # 1. EXIF-Orientation Zyklus (im Uhrzeigersinn: 1 -> 6 -> 3 -> 8 -> 1)
        self.assertEqual(compute_next_exif_orientation(1, 90), 6)
        self.assertEqual(compute_next_exif_orientation(6, 90), 3)
        self.assertEqual(compute_next_exif_orientation(3, 90), 8)
        self.assertEqual(compute_next_exif_orientation(8, 90), 1)
        self.assertEqual(compute_next_exif_orientation(1, 270), 8)
        self.assertEqual(compute_next_exif_orientation(1, 180), 3)

        # 2. Fehlende Kamera-EXIF-Erkennung (analoge Scans vs. Kamera-Fotos)
        self.assertTrue(is_missing_camera_exif({"camera_model": "", "metadata_json": "{}"}))
        self.assertFalse(is_missing_camera_exif({"camera_model": "Apple iPhone 15", "metadata_json": "{}"}))
        self.assertFalse(is_missing_camera_exif({"camera_model": "", "metadata_json": '{"orientation": 6}'}))

        # 3. KI-JSON-Parser für rotation_needed
        parsed = parse_llm_json('{"category":"wichtig","subcategory":"Scan","confidence":0.9,"tag":"scan","rotation_needed":90,"reason":"Liegt quer."}')
        self.assertEqual(parsed["rotation_needed"], 90)
        parsed_bad = parse_llm_json('{"category":"wichtig","subcategory":"Scan","confidence":0.9,"tag":"scan","rotation_needed":45,"reason":"Ungültiger Winkel."}')
        self.assertEqual(parsed_bad["rotation_needed"], 0)

        # 4. Verlustfreie PNG-Rotation + Sicherheitsprüfung (Original bleibt unberührt)
        orig = self.src / "scan_01.png"
        _create_test_image(orig, size=(400, 200), color=(30, 120, 210), fmt="PNG")
        orig_hash = hashlib.sha256(orig.read_bytes()).hexdigest()

        # Originaldatei darf niemals rotiert werden
        ok_orig, _, _, _ = rotate_copy_lossless(
            target_path=orig, source_path=orig, target_root=self.dst, degrees_cw=90
        )
        self.assertFalse(ok_orig)

        # Zielkopie wird verlustfrei um 90° gedreht (400x200 -> 200x400)
        copy_p = self.dst / "Wichtig" / "2024" / "scan_01.png"
        copy_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(orig, copy_p)

        ok, msg, new_w, new_h = rotate_copy_lossless(
            target_path=copy_p,
            source_path=orig,
            target_root=self.dst,
            degrees_cw=90,
            allow_target_in_place=True,
            source_root=self.src,
        )
        self.assertTrue(ok, msg)
        self.assertEqual((new_w, new_h), (200, 400))
        with Image.open(copy_p) as im:
            self.assertEqual(im.size, (200, 400))
        # Original Bit-für-Bit unverändert
        self.assertEqual(hashlib.sha256(orig.read_bytes()).hexdigest(), orig_hash)


if __name__ == "__main__":
    unittest.main()
