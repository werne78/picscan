"""Multi-Set-Altersstufen-Matching und DBSCAN-Clustering für PicScan (100 % lokal im RAM)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.config import AppConfig
from app.database import Database

try:
    from sklearn.cluster import AgglomerativeClustering, DBSCAN
except Exception:  # pragma: no cover
    AgglomerativeClustering = None  # type: ignore[assignment]
    DBSCAN = None  # type: ignore[assignment]


def _blob_to_vec(blob: bytes) -> Optional[np.ndarray]:
    if not blob:
        return None
    vec = np.frombuffer(blob, dtype=np.float32)
    if vec.size == 0:
        return None
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-8:
        return None
    return (vec / norm).astype(np.float32)


def _extract_year(exif_date: str, mtime_iso: str) -> Optional[int]:
    raw = (exif_date or mtime_iso or "").strip()
    if len(raw) >= 4 and raw[:4].isdigit():
        return int(raw[:4])
    return None


def rebuild_centroids_and_match(db: Database, cfg: AppConfig) -> Dict[str, int]:
    """
    1. Berechnet 512-D-Zentroiden pro Person & Altersstufe (Baby/Kleinkind/Kind/Teenager/Erwachsener)
       aus allen bestätigten Gesichtern neu.
    2. Ordnet offene Gesichter per Kosinus-Ähnlichkeit (+ sanfter Jahres-Plausibilität) automatisch zu
       oder markiert Grenzfälle als 'suggested' für Nutzerfeedback.
    3. Clustert verbleibende unbenannte Gesichter per DBSCAN (Kosinus-Distanz) mit min_cluster_size,
       sodass seltene Personen/Passanten automatisch ignoriert werden.
    """
    all_faces = db.get_all_faces_with_embeddings()
    age_sets = db.get_all_age_sets_raw()

    if not all_faces:
        return {"auto_assigned": 0, "suggested": 0, "clusters": 0, "unassigned_noise": 0}

    # Embeddings einmalig dekodieren
    face_vecs: Dict[int, np.ndarray] = {}
    face_years: Dict[int, Optional[int]] = {}
    for f in all_faces:
        fid = int(f["id"])
        vec = _blob_to_vec(f["embedding_blob"])
        if vec is not None:
            face_vecs[fid] = vec
            face_years[fid] = _extract_year(f.get("exif_date") or "", f.get("mtime_iso") or "")

    # 1. Zentroiden pro Alters-Set aus bestätigten Gesichtern neu berechnen
    confirmed_by_set: Dict[int, List[int]] = {}
    for f in all_faces:
        if f["status"] == "confirmed" and f.get("age_set_id") is not None:
            sid = int(f["age_set_id"])
            fid = int(f["id"])
            if fid in face_vecs:
                confirmed_by_set.setdefault(sid, []).append(fid)

    active_sets: List[Dict[str, Any]] = []
    centroid_rows: List[np.ndarray] = []

    for s in age_sets:
        sid = int(s["id"])
        c_fids = confirmed_by_set.get(sid, [])
        centroid: Optional[np.ndarray] = None
        yr_from = s.get("year_from")
        yr_to = s.get("year_to")

        if c_fids:
            mat = np.stack([face_vecs[fid] for fid in c_fids], axis=0)
            mean_v = mat.mean(axis=0)
            norm = float(np.linalg.norm(mean_v))
            if norm > 1e-8:
                centroid = (mean_v / norm).astype(np.float32)
            yrs = [face_years[fid] for fid in c_fids if face_years.get(fid) is not None]
            inferred_min = min(yrs) if yrs else None
            inferred_max = max(yrs) if yrs else None
            db.update_age_set_centroid(
                sid,
                centroid.tobytes() if centroid is not None else None,
                len(c_fids),
                year_from=inferred_min,
                year_to=inferred_max,
            )
            if yr_from is None:
                yr_from = inferred_min
            if yr_to is None:
                yr_to = inferred_max
        elif s.get("centroid_blob"):
            centroid = _blob_to_vec(s["centroid_blob"])

        if centroid is not None:
            active_sets.append(
                {
                    "id": sid,
                    "person_id": int(s["person_id"]),
                    "age_group": (s.get("age_group") or "allgemein").lower(),
                    "year_from": yr_from,
                    "year_to": yr_to,
                }
            )
            centroid_rows.append(centroid)

    # 2. Alle nicht-bestätigten Gesichter gegen bekannte Alters-Sets matchen
    candidates = [
        f for f in all_faces
        if f["status"] not in {"confirmed", "ignored"} and int(f["id"]) in face_vecs
    ]

    assignments: List[Tuple[int, Optional[int], Optional[int], float, str, Optional[int]]] = []
    still_unassigned: List[Dict[str, Any]] = []
    auto_count = 0
    suggested_count = 0

    if candidates and centroid_rows:
        cand_mat = np.stack([face_vecs[int(f["id"])] for f in candidates], axis=0)
        cent_mat = np.stack(centroid_rows, axis=0)
        # Kosinus-Ähnlichkeit (beide Matrizen sind L2-normalisiert)
        sim_matrix = cand_mat @ cent_mat.T

        age_sensitive = {"baby", "kleinkind", "kind", "teenager"}
        for row_idx, f in enumerate(candidates):
            fid = int(f["id"])
            f_year = face_years.get(fid)
            sims = sim_matrix[row_idx].copy()

            # Sanfte Jahres-Plausibilität für Altersstufen-Sets
            if f_year is not None:
                for col_idx, s_info in enumerate(active_sets):
                    yf = s_info["year_from"]
                    yt = s_info["year_to"]
                    if yf is not None and yt is not None:
                        if (yf - 1) <= f_year <= (yt + 1):
                            sims[col_idx] = min(1.0, sims[col_idx] + 0.02)
                        elif s_info["age_group"] in age_sensitive and (f_year < yf - 4 or f_year > yt + 4):
                            sims[col_idx] -= 0.08

            best_idx = int(np.argmax(sims))
            best_score = float(sims[best_idx])
            best_set = active_sets[best_idx]

            if best_score >= cfg.face_match_threshold:
                assignments.append(
                    (fid, best_set["person_id"], best_set["id"], round(best_score, 4), "auto", None)
                )
                auto_count += 1
            elif best_score >= cfg.face_suggest_threshold:
                assignments.append(
                    (fid, best_set["person_id"], best_set["id"], round(best_score, 4), "suggested", None)
                )
                suggested_count += 1
            else:
                still_unassigned.append(f)
    else:
        still_unassigned = candidates

    # 3. DBSCAN-Clustering der verbleibenden unbenannten Gesichter (ignoriert seltene Personen)
    cluster_ids_found: set[int] = set()
    noise_count = 0

    if still_unassigned:
        min_samples = max(2, int(cfg.face_min_cluster_size))
        if DBSCAN is not None and len(still_unassigned) >= min_samples:
            u_mat = np.stack([face_vecs[int(f["id"])] for f in still_unassigned], axis=0)
            # Kosinus-Distanz 0.42 <=> Ähnlichkeit >= 0.58 (streng genug gegen Personen-Vermischung)
            eps = max(0.25, min(0.55, 1.0 - float(cfg.face_match_threshold)))
            labels = DBSCAN(eps=eps, min_samples=min_samples, metric="cosine", n_jobs=1).fit_predict(u_mat)
            for f, lbl in zip(still_unassigned, labels):
                fid = int(f["id"])
                lbl_int = int(lbl)
                if lbl_int >= 0:
                    cid = lbl_int + 1
                    cluster_ids_found.add(cid)
                    assignments.append((fid, None, None, 0.0, "unassigned", cid))
                else:
                    noise_count += 1
                    assignments.append((fid, None, None, 0.0, "unassigned", None))
        else:
            for f in still_unassigned:
                noise_count += 1
                assignments.append((int(f["id"]), None, None, 0.0, "unassigned", None))

    if assignments:
        db.bulk_apply_face_matching(assignments)

    return {
        "auto_assigned": auto_count,
        "suggested": suggested_count,
        "clusters": len(cluster_ids_found),
        "unassigned_noise": noise_count,
    }


def split_face_cluster(db: Database, cluster_id: int, *, parts: int = 2) -> Dict[str, Any]:
    """
    Teilt einen gemischten Cluster (z. B. ähnliche Geschwister) per hierarchischem
    Kosinus-Clustering (AgglomerativeClustering, ohne DBSCAN-Kettenbildung) gezielt in `parts`
    neue Teil-Cluster auf.
    """
    k = max(2, min(5, int(parts)))
    rows = db.get_cluster_faces_with_embeddings(cluster_id)
    valid_ids: List[int] = []
    vecs: List[np.ndarray] = []
    for r in rows:
        v = _blob_to_vec(r["embedding_blob"])
        if v is not None:
            valid_ids.append(int(r["id"]))
            vecs.append(v)

    if len(valid_ids) < k * 2:
        raise ValueError(f"Cluster enthält zu wenige Gesichter zum Aufteilen in {k} Gruppen.")
    if AgglomerativeClustering is None:
        raise RuntimeError("scikit-learn ist nicht verfügbar.")

    mat = np.stack(vecs, axis=0)
    model = AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")
    labels = model.fit_predict(mat)

    base_cid = db.get_next_cluster_id()
    label_to_cid: Dict[int, int] = {}
    counts: Dict[int, int] = {}
    updates: List[Tuple[int, Optional[int]]] = []

    for fid, lbl in zip(valid_ids, labels):
        lbl_int = int(lbl)
        if lbl_int not in label_to_cid:
            label_to_cid[lbl_int] = base_cid + len(label_to_cid)
        new_cid = label_to_cid[lbl_int]
        counts[new_cid] = counts.get(new_cid, 0) + 1
        updates.append((fid, new_cid))

    db.apply_cluster_split(updates)
    return {
        "old_cluster_id": cluster_id,
        "new_clusters": [{"cluster_id": cid, "face_count": cnt} for cid, cnt in sorted(counts.items(), key=lambda x: -x[1])],
    }
