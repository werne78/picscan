"""100 % lokale ONNX-Gesichtserkennung (SCRFD-10G + ArcFace R50) mit DirectML-GPU & CPU-Fallback."""

from __future__ import annotations

import hashlib
import math
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageOps

from app.config import FACE_CROPS_DIR, FACE_MODELS_DIR, ensure_data_dirs

try:
    import onnxruntime as ort
except Exception:  # pragma: no cover - optional falls noch nicht installiert
    ort = None  # type: ignore[assignment]

DET_MODEL_NAME = "det_10g.onnx"
REC_MODEL_NAME = "w600k_r50.onnx"

# Standard ArcFace 112x112 Referenz-Landmarks (linkes Auge, rechtes Auge, Nase, linker/rechter Mundwinkel)
_ARCFACE_DST = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float64,
)


def find_face_model_paths() -> Tuple[Optional[Path], Optional[Path]]:
    """Sucht det_10g.onnx und w600k_r50.onnx im portablen models/faces/-Ordner."""
    det = FACE_MODELS_DIR / DET_MODEL_NAME
    rec = FACE_MODELS_DIR / REC_MODEL_NAME
    return (det if det.is_file() else None), (rec if rec.is_file() else None)


def get_face_engine_status(use_gpu: bool = True) -> Dict[str, Any]:
    """Meldet Verfügbarkeit von ONNX Runtime, DirectML-GPU und lokalen Gesichtsmodellen."""
    det, rec = find_face_model_paths()
    ort_ok = ort is not None
    providers: List[str] = list(ort.get_available_providers()) if ort_ok else []
    has_dml = "DmlExecutionProvider" in providers
    active_provider = "DirectML (GPU)" if (use_gpu and has_dml) else ("CPU" if ort_ok else "")

    missing: List[str] = []
    if not ort_ok:
        missing.append("onnxruntime-directml")
    if det is None:
        missing.append(DET_MODEL_NAME)
    if rec is None:
        missing.append(REC_MODEL_NAME)

    return {
        "available": ort_ok and det is not None and rec is not None,
        "ort_installed": ort_ok,
        "models_present": det is not None and rec is not None,
        "has_directml": has_dml,
        "provider": active_provider,
        "models_dir": str(FACE_MODELS_DIR),
        "missing": missing,
    }


def _estimate_similarity_matrix(src_pts: np.ndarray, dst_pts: np.ndarray) -> np.ndarray:
    """
    Umeyama-Ähnlichkeitstransformation (2x3 Matrix) von src_pts -> dst_pts.
    Funktioniert rein mit NumPy ohne OpenCV-Abhängigkeit.
    """
    src = np.asarray(src_pts, dtype=np.float64)
    dst = np.asarray(dst_pts, dtype=np.float64)
    n = src.shape[0]
    src_mean = src.mean(axis=0)
    dst_mean = dst.mean(axis=0)
    src_demean = src - src_mean
    dst_demean = dst - dst_mean

    cov = (dst_demean.T @ src_demean) / n
    d = np.ones((2,), dtype=np.float64)
    if np.linalg.det(cov) < 0:
        d[1] = -1.0

    u, s, vt = np.linalg.svd(cov)
    rank = np.linalg.matrix_rank(cov)
    if rank == 0:
        return np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float64)
    if rank == 1:
        if np.linalg.det(u) * np.linalg.det(vt) > 0:
            r = u @ vt
        else:
            d_tmp = d.copy()
            d_tmp[1] = -1.0
            r = u @ np.diag(d_tmp) @ vt
    else:
        r = u @ np.diag(d) @ vt

    src_var = np.sum(src_demean ** 2) / n
    scale = float(np.sum(s * d) / src_var) if src_var > 1e-12 else 1.0
    t = dst_mean - scale * (r @ src_mean)

    mat = np.zeros((2, 3), dtype=np.float64)
    mat[:, :2] = scale * r
    mat[:, 2] = t
    return mat


def _align_face_112(img: Image.Image, landmarks_5: np.ndarray) -> Image.Image:
    """Richtet ein Gesicht anhand von 5 Landmarks auf 112x112 px aus (ArcFace-Standard)."""
    # PIL.Image.transform(AFFINE) erwartet die inverse Abbildung (dst -> src)
    inv_mat = _estimate_similarity_matrix(_ARCFACE_DST, landmarks_5)
    coeffs = (
        float(inv_mat[0, 0]),
        float(inv_mat[0, 1]),
        float(inv_mat[0, 2]),
        float(inv_mat[1, 0]),
        float(inv_mat[1, 1]),
        float(inv_mat[1, 2]),
    )
    return img.transform((112, 112), Image.Transform.AFFINE, coeffs, resample=Image.Resampling.BILINEAR)


def _compute_blur_score(aligned_rgb: np.ndarray) -> float:
    """Schnelle Laplacian-Varianz auf dem 112x112-Gesicht als Schärfemaß (höher = schärfer)."""
    gray = (
        0.299 * aligned_rgb[:, :, 0]
        + 0.587 * aligned_rgb[:, :, 1]
        + 0.114 * aligned_rgb[:, :, 2]
    )
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    return float(np.var(lap))


def _is_usable_face_pose(box: np.ndarray, landmarks_5: np.ndarray) -> bool:
    """
    Filtert anhand der 5 SCRFD-Landmarks (Augen, Nase, Mundwinkel) unbrauchbare Posen heraus:
    - Gesichter auf dem Kopf oder mit extremer Neigung (Roll > 55°)
    - Extreme Seitenprofile / von schräg hinten fotografierte Köpfe
    """
    bw = max(1.0, float(box[2] - box[0]))
    bh = max(1.0, float(box[3] - box[1]))
    le, re_pt, nose, lm, rm = landmarks_5

    eye_cx = 0.5 * (float(le[0]) + float(re_pt[0]))
    eye_cy = 0.5 * (float(le[1]) + float(re_pt[1]))
    mouth_cy = 0.5 * (float(lm[1]) + float(rm[1]))

    # 1. Gesicht auf dem Kopf (Augen unterhalb des Mundes)
    if eye_cy >= mouth_cy:
        return False

    # 2. Extreme Kopfneigung (Roll > 55°)
    dx = float(re_pt[0]) - float(le[0])
    dy = float(re_pt[1]) - float(le[1])
    eye_dist = math.hypot(dx, dy)
    if eye_dist < 0.18 * max(bw, bh):
        # Sehr geringer Augenabstand -> extremes Seitenprofil / von hinten
        return False
    roll_deg = abs(math.degrees(math.atan2(dy, max(1e-6, abs(dx)))))
    if dx <= 0 or roll_deg > 55.0:
        return False

    # 3. Starkes Seitenprofil: Nase liegt weit außerhalb des Augen-Spans
    nose_offset = abs(float(nose[0]) - eye_cx)
    if nose_offset > 0.65 * eye_dist:
        return False

    return True


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.4) -> List[int]:
    if len(boxes) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1 + 1.0) * np.maximum(0.0, y2 - y1 + 1.0)
    order = scores.argsort()[::-1]
    keep: List[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1.0)
        h = np.maximum(0.0, yy2 - yy1 + 1.0)
        inter = w * h
        iou = inter / np.maximum(1e-6, areas[i] + areas[order[1:]] - inter)
        inds = np.where(iou <= iou_thresh)[0]
        order = order[inds + 1]
    return keep


class LocalFaceEngine:
    """Thread-sichere ONNX-Engine für SCRFD-10G (Detection) + ArcFace R50 (512-D Embedding)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._det_sess: Any = None
        self._rec_sess: Any = None
        self._det_input_name: str = ""
        self._rec_input_name: str = ""
        self._loaded_gpu: Optional[bool] = None
        self._active_provider: str = ""
        self._center_cache: Dict[Tuple[int, int, int], np.ndarray] = {}

    def _ensure_loaded(self, use_gpu: bool = True) -> None:
        with self._lock:
            if self._det_sess is not None and self._rec_sess is not None and self._loaded_gpu == use_gpu:
                return
            if ort is None:
                raise RuntimeError(
                    "onnxruntime ist nicht installiert. Bitte install.ps1 ausführen oder "
                    "onnxruntime-directml nachinstallieren."
                )
            det_path, rec_path = find_face_model_paths()
            if det_path is None or rec_path is None:
                raise RuntimeError(
                    f"Gesichts-Modelle ({DET_MODEL_NAME}, {REC_MODEL_NAME}) nicht gefunden in {FACE_MODELS_DIR}."
                )

            avail = ort.get_available_providers()
            providers = (
                ["DmlExecutionProvider", "CPUExecutionProvider"]
                if (use_gpu and "DmlExecutionProvider" in avail)
                else ["CPUExecutionProvider"]
            )
            opts = ort.SessionOptions()
            opts.log_severity_level = 3

            try:
                self._det_sess = ort.InferenceSession(str(det_path), sess_options=opts, providers=providers)
                self._rec_sess = ort.InferenceSession(str(rec_path), sess_options=opts, providers=providers)
            except Exception:
                # Sicherer CPU-Fallback falls DirectML auf einer GPU/Treiber-Kombination zickt
                self._det_sess = ort.InferenceSession(
                    str(det_path), sess_options=opts, providers=["CPUExecutionProvider"]
                )
                self._rec_sess = ort.InferenceSession(
                    str(rec_path), sess_options=opts, providers=["CPUExecutionProvider"]
                )

            self._det_input_name = self._det_sess.get_inputs()[0].name
            self._rec_input_name = self._rec_sess.get_inputs()[0].name
            self._loaded_gpu = use_gpu
            used = self._det_sess.get_providers()
            self._active_provider = "DirectML (GPU)" if "DmlExecutionProvider" in used else "CPU"

    @property
    def active_provider(self) -> str:
        return self._active_provider

    def _get_anchor_centers(self, height: int, width: int, stride: int, num_anchors: int = 2) -> np.ndarray:
        key = (height, width, stride)
        cached = self._center_cache.get(key)
        if cached is not None:
            return cached
        y, x = np.mgrid[:height, :width]
        centers = np.stack((x, y), axis=-1).astype(np.float32) * float(stride)
        centers = centers.reshape(-1, 2)
        if num_anchors > 1:
            centers = np.stack([centers] * num_anchors, axis=1).reshape(-1, 2)
        self._center_cache[key] = centers
        return centers

    def _detect_faces_raw(
        self,
        img: Image.Image,
        det_thresh: float = 0.65,
        input_size: int = 640,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Führt SCRFD-10G aus und liefert (boxes[N,4], scores[N], kps[N,5,2]) in Bildkoordinaten."""
        orig_w, orig_h = img.size
        im_ratio = float(orig_h) / max(1.0, float(orig_w))
        if im_ratio > 1.0:
            new_h = input_size
            new_w = max(1, int(round(new_h / im_ratio)))
        else:
            new_w = input_size
            new_h = max(1, int(round(new_w * im_ratio)))
        det_scale = float(new_h) / max(1.0, float(orig_h))

        resized = img.resize((new_w, new_h), Image.Resampling.BILINEAR)
        canvas = np.zeros((input_size, input_size, 3), dtype=np.float32)
        canvas[:new_h, :new_w, :] = np.asarray(resized, dtype=np.float32)

        # SCRFD Normalisierung: (RGB - 127.5) / 128.0, NCHW
        blob = ((canvas - 127.5) / 128.0).transpose(2, 0, 1)[None, :, :, :]

        with self._lock:
            outputs = self._det_sess.run(None, {self._det_input_name: blob})

        fmc = 3
        strides = (8, 16, 32)
        scores_list: List[np.ndarray] = []
        bboxes_list: List[np.ndarray] = []
        kps_list: List[np.ndarray] = []

        for idx, stride in enumerate(strides):
            scores = outputs[idx].reshape(-1)
            bbox_preds = outputs[idx + fmc].reshape(-1, 4) * float(stride)
            kps_preds = outputs[idx + fmc * 2].reshape(-1, 10) * float(stride)

            fh = input_size // stride
            fw = input_size // stride
            centers = self._get_anchor_centers(fh, fw, stride, num_anchors=2)

            pos_inds = np.where(scores >= det_thresh)[0]
            if pos_inds.size == 0:
                continue

            pos_scores = scores[pos_inds]
            pos_centers = centers[pos_inds]
            pos_bbox = bbox_preds[pos_inds]
            pos_kps = kps_preds[pos_inds]

            x1 = pos_centers[:, 0] - pos_bbox[:, 0]
            y1 = pos_centers[:, 1] - pos_bbox[:, 1]
            x2 = pos_centers[:, 0] + pos_bbox[:, 2]
            y2 = pos_centers[:, 1] + pos_bbox[:, 3]
            boxes = np.stack([x1, y1, x2, y2], axis=-1)

            kps = np.empty((pos_inds.size, 5, 2), dtype=np.float32)
            for k in range(5):
                kps[:, k, 0] = pos_centers[:, 0] + pos_kps[:, k * 2]
                kps[:, k, 1] = pos_centers[:, 1] + pos_kps[:, k * 2 + 1]

            scores_list.append(pos_scores)
            bboxes_list.append(boxes)
            kps_list.append(kps)

        if not scores_list:
            return (
                np.zeros((0, 4), dtype=np.float32),
                np.zeros((0,), dtype=np.float32),
                np.zeros((0, 5, 2), dtype=np.float32),
            )

        all_scores = np.concatenate(scores_list, axis=0)
        all_boxes = np.concatenate(bboxes_list, axis=0) / det_scale
        all_kps = np.concatenate(kps_list, axis=0) / det_scale

        # Auf Bildgrenzen clippen
        all_boxes[:, 0::2] = np.clip(all_boxes[:, 0::2], 0, orig_w)
        all_boxes[:, 1::2] = np.clip(all_boxes[:, 1::2], 0, orig_h)

        keep = _nms(all_boxes, all_scores, iou_thresh=0.4)
        return all_boxes[keep], all_scores[keep], all_kps[keep]

    def _compute_embedding(self, aligned_img: Image.Image) -> np.ndarray:
        """Berechnet den L2-normalisierten 512-D ArcFace-Vektor (float32)."""
        arr = np.asarray(aligned_img, dtype=np.float32)
        blob = ((arr - 127.5) / 127.5).transpose(2, 0, 1)[None, :, :, :]
        with self._lock:
            out = self._rec_sess.run(None, {self._rec_input_name: blob})[0]
        vec = out.reshape(-1).astype(np.float32)
        norm = float(np.linalg.norm(vec))
        if norm > 1e-8:
            vec = vec / norm
        return vec

    @staticmethod
    def _save_face_crop(
        img: Image.Image,
        box: np.ndarray,
        image_id: int,
        face_index: int,
    ) -> str:
        """Speichert einen sauberen 128x128-JPEG-Gesichtsausschnitt mit Rand in data/face_crops/."""
        ensure_data_dirs()
        w_img, h_img = img.size
        x1, y1, x2, y2 = [float(v) for v in box]
        bw = max(1.0, x2 - x1)
        bh = max(1.0, y2 - y1)
        side = max(bw, bh) * 1.45
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5

        left = max(0, int(round(cx - side * 0.5)))
        top = max(0, int(round(cy - side * 0.5)))
        right = min(w_img, int(round(cx + side * 0.5)))
        bottom = min(h_img, int(round(cy + side * 0.5)))
        if right <= left or bottom <= top:
            return ""

        crop = img.crop((left, top, right, bottom))
        crop.thumbnail((128, 128), Image.Resampling.LANCZOS)
        digest = hashlib.sha1(f"{image_id}:{face_index}:{left}:{top}:{right}:{bottom}".encode("utf-8")).hexdigest()[:12]
        crop_name = f"face_{image_id}_{face_index}_{digest}.jpg"
        crop_path = FACE_CROPS_DIR / crop_name
        crop.save(crop_path, format="JPEG", quality=84, optimize=True)
        return crop_name

    def extract_faces_from_image(
        self,
        file_path: Path,
        *,
        image_id: int,
        use_gpu: bool = True,
        det_thresh: float = 0.65,
        min_face_px: int = 48,
        min_blur_score: float = 18.0,
    ) -> List[Dict[str, Any]]:
        """
        Erkennt Gesichter in einer Bilddatei (rein lesend!), filtert zu kleine/unscharfe
        Hintergrundgesichter aus und liefert normalisierte Koordinaten, 512-D-Embeddings und Crops.
        """
        self._ensure_loaded(use_gpu=use_gpu)

        # HEIF-Registrierung sicherstellen
        import app.metadata  # noqa: F401

        with Image.open(file_path) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            orig_w, orig_h = img.size

            boxes, scores, kps = self._detect_faces_raw(img, det_thresh=det_thresh)
            results: List[Dict[str, Any]] = []

            for idx in range(len(boxes)):
                box = boxes[idx]
                score = float(scores[idx])
                lm = kps[idx]
                bw = float(box[2] - box[0])
                bh = float(box[3] - box[1])

                # Zu kleine Hintergrundgesichter oder extreme Posen (auf dem Kopf / Seitenprofil) direkt ignorieren
                if min(bw, bh) < float(min_face_px):
                    continue
                if not _is_usable_face_pose(box, lm):
                    continue

                aligned = _align_face_112(img, lm)
                blur_score = _compute_blur_score(np.asarray(aligned, dtype=np.float32))
                if blur_score < min_blur_score:
                    continue

                emb = self._compute_embedding(aligned)
                crop_name = self._save_face_crop(img, box, image_id=image_id, face_index=idx)

                results.append(
                    {
                        "image_id": image_id,
                        "bbox_x": round(float(box[0]) / max(1.0, float(orig_w)), 5),
                        "bbox_y": round(float(box[1]) / max(1.0, float(orig_h)), 5),
                        "bbox_w": round(bw / max(1.0, float(orig_w)), 5),
                        "bbox_h": round(bh / max(1.0, float(orig_h)), 5),
                        "det_score": round(score, 4),
                        "blur_score": round(blur_score, 2),
                        "embedding_blob": emb.astype(np.float32).tobytes(),
                        "crop_name": crop_name,
                    }
                )
            return results


# Globale wiederverwendbare Engine-Instanz (lädt ONNX-Sessions lazy beim ersten Scan)
face_engine = LocalFaceEngine()
