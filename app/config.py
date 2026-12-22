"""Konfigurationsverwaltung mit relativen Pfaden für 100% Portabilität."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

# Alle Pfade werden relativ zum App-Stammverzeichnis aufgelöst (vollständig portabel)
BASE_DIR: Path = Path(__file__).resolve().parent.parent
DATA_DIR: Path = BASE_DIR / "data"
THUMBNAILS_DIR: Path = DATA_DIR / "thumbnails"
FACE_CROPS_DIR: Path = DATA_DIR / "face_crops"
MAPS_DIR: Path = DATA_DIR / "maps"
FACE_MODELS_DIR: Path = BASE_DIR / "models" / "faces"
CONFIG_FILE: Path = DATA_DIR / "config.json"
DB_FILE: Path = DATA_DIR / "picscan.db"
STATIC_DIR: Path = BASE_DIR / "static"
EXIFTOOL_DIR: Path = BASE_DIR / "runtime" / "exiftool"

ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

SUPPORTED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".gif",
    ".heic",
    ".heif",
}

SUPPORTED_VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".m4v",
    ".avi",
    ".mkv",
    ".wmv",
    ".webm",
    ".3gp",
    ".mts",
    ".m2ts",
    ".mpg",
    ".mpeg",
}

SUPPORTED_EXTENSIONS = SUPPORTED_IMAGE_EXTENSIONS


class AppConfig(BaseModel):
    source_dir: str = ""
    target_dir: str = ""
    video_target_dir: str = ""

    # Konfigurierbare Ablage- und Namens-Pattern
    folder_pattern: str = "{category}/{year}"
    filename_pattern: str = "{date}_{category}_{tag}_{orig}.{ext}"
    video_folder_pattern: str = "{year}"
    video_filename_pattern: str = "{date}_{orig}.{ext}"
    category_names: Dict[str, str] = Field(
        default_factory=lambda: {
            "wichtig": "Wichtig",
            "unwichtig": "Unwichtig",
            "review": "Review",
        }
    )

    # Lokaler Strata-Server (OpenAI-kompatible API)
    strata_base_url: str = "http://127.0.0.1:8080/v1"
    strata_api_key: str = "local"
    model_name: str = ""
    max_context_tokens: int = Field(default=4096, ge=1024, le=32768)
    request_timeout_seconds: int = Field(default=120, ge=15, le=600)

    # Analyse- und Klassifizierungsparameter
    confidence_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    analysis_max_dimension: int = Field(default=1024, ge=384, le=2048)
    analysis_jpeg_quality: int = Field(default=85, ge=50, le=95)
    copy_mode: Literal["direct", "dry_run"] = "direct"
    copy_review_to_folder: bool = True
    skip_duplicates: bool = True
    use_metadata_hints: bool = True
    auto_classify_obvious_screenshots: bool = False
    embed_metadata_in_copies: bool = True
    include_category_as_keyword: bool = True
    include_videos: bool = True
    auto_rotate_missing_exif: bool = True

    # Lokale Gesichtserkennung (separater Lauf im Tab „Personensuche“, rein in picscan.db)
    face_use_gpu: bool = True
    face_min_cluster_size: int = Field(default=8, ge=2, le=100)
    face_match_threshold: float = Field(default=0.58, ge=0.35, le=0.85)
    face_suggest_threshold: float = Field(default=0.45, ge=0.25, le=0.75)
    face_min_size_px: int = Field(default=48, ge=24, le=200)
    face_det_threshold: float = Field(default=0.65, ge=0.35, le=0.95)

    # Editierbare Kategorie-Beispiele für den Prompt (Ausschlussprinzip: Standard = Wichtig)
    important_examples: str = (
        "Alles, was nicht eindeutig zu „Unwichtig“ gehört — z. B. Personen, Familie, Freunde, "
        "Urlaubsfotos, Tiere/Haustiere, Landschaften, Natur, Partys, Geburtstage, Weihnachten, "
        "Feiern, Ausflüge, Alltagsmomente und persönliche Erinnerungen"
    )
    unimportant_examples: str = (
        "Typenschilder, Seriennummern, Rezepte, Bilder zur Dokumentation von Schäden und "
        "Baufortschritt/Baustellen, Screenshots, Zählerstände, abfotografierte Karten oder "
        "Schilder/Hinweistafeln, WLAN-/WiFi-Passwörter, Memes/Spruchbilder, Kassenbons/Belege, "
        "Dokumente, abfotografierte Bildschirme, Notizen und generell temporäre/funktionale "
        "Bilder, die man nicht langfristig aufheben möchte"
    )

    server_port: int = Field(default=8765, ge=1024, le=65535)

    @field_validator("strata_base_url")
    @classmethod
    def validate_local_only_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("API-URL muss mit http:// oder https:// beginnen.")
        hostname = (parsed.hostname or "").lower()
        if hostname not in ALLOWED_LOCAL_HOSTS:
            raise ValueError(
                "Aus Datenschutzgründen sind nur lokale Adressen erlaubt "
                "(127.0.0.1, localhost, ::1)."
            )
        return cleaned

    @field_validator("category_names")
    @classmethod
    def validate_category_names(cls, value: Dict[str, str]) -> Dict[str, str]:
        defaults = {"wichtig": "Wichtig", "unwichtig": "Unwichtig", "review": "Review"}
        merged = {**defaults, **{k: (v.strip() or defaults.get(k, k)) for k, v in value.items()}}
        return merged


def ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
    FACE_CROPS_DIR.mkdir(parents=True, exist_ok=True)
    MAPS_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> AppConfig:
    ensure_data_dirs()
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return AppConfig.model_validate(raw)
        except Exception:
            # Bei beschädigter Config sicher auf Defaults zurückfallen
            return AppConfig()
    cfg = AppConfig()
    save_config(cfg)
    return cfg


def save_config(cfg: AppConfig) -> AppConfig:
    ensure_data_dirs()
    CONFIG_FILE.write_text(
        json.dumps(cfg.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return cfg
