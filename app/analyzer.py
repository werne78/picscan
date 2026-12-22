"""Lokaler Strata OpenAI-API Client für Vision-Bildanalyse und Modell-Auswahl."""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from PIL import Image, ImageOps

from app.config import AppConfig

TAG_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
UNCLOSED_THINK_RE = re.compile(r"<think>[\s\S]*$", re.IGNORECASE)


def prepare_image_base64(file_path: Path, max_dimension: int = 1024, quality: int = 85) -> str:
    """Skaliert & dreht das Bild nur im Arbeitsspeicher für schnelle, VRAM-schonende Analyse."""
    with Image.open(file_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        if max(img.size) > max_dimension:
            img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{encoded}"


def build_system_prompt(cfg: AppConfig, *, check_rotation: bool = False) -> str:
    rotation_field = (
        '  "rotation_needed": 0 | 90 | 180 | 270 (Grad IM UHRZEIGERSINN, um ein seitlich oder auf dem Kopf stehendes Bild/Scan aufrecht zu drehen; 0 wenn bereits aufrecht),\n'
        if check_rotation
        else ""
    )
    rotation_hint = (
        "- Ausrichtungsprüfung (fehlende EXIF-Daten, z. B. analoger Scan): Prüfe, ob das Motiv eindeutig "
        "auf der Seite oder auf dem Kopf steht. Gib \"rotation_needed\": 90 an, wenn das Bild 90° im Uhrzeigersinn "
        "(nach rechts) gedreht werden muss; 270 für 90° gegen den Uhrzeigersinn (nach links); 180 wenn es auf dem "
        "Kopf steht; sonst IMMER 0 (im Zweifel 0).\n"
        if check_rotation
        else ""
    )
    return (
        "Du bist ein präziser lokaler Bild-Klassifizierer für ein privates Fotoarchiv.\n"
        "Arbeite strikt nach dem AUSSCHLUSSPRINZIP (Standard ist \"wichtig\"):\n\n"
        "1. Prüfe zuerst, ob das Bild eindeutig in die Kategorie \"unwichtig\" fällt:\n"
        f"   - \"unwichtig\": Funktionale, dokumentarische oder temporäre Bilder, die man nicht "
        f"langfristig aufheben möchte, insbesondere: {cfg.unimportant_examples}.\n"
        "2. Alles, was NICHT eindeutig zu \"unwichtig\" gehört, ist automatisch \"wichtig\":\n"
        f"   - \"wichtig\": {cfg.important_examples}.\n"
        "3. Nutze \"unklar\" NUR in seltenen echten Ausnahmefällen (z. B. komplett verwackelt/schwarz/"
        "unkenntlich oder ein direkter Widerspruch wie ein Screenshot eines wichtigen Familienfotos).\n\n"
        "Wichtige Hinweise:\n"
        "- Beurteile primär den sichtbaren Bildinhalt. Metadaten (z. B. fehlendes Kamera-EXIF oder "
        "Screenshot-Dateiname) sind hilfreiche Zusatzindizien, aber ein Handyfoto eines Typenschilds, "
        "Zählerstands, Schildes, Baufortschritts oder Rezepts hat Kamera-EXIF und ist trotzdem \"unwichtig\"!\n"
        "- Wenn ein Foto ein normales Motiv ohne klaren \"unwichtig\"-Charakter zeigt, vergib direkt "
        "\"wichtig\" mit hoher Konfidenz (>= 0.85) statt \"unklar\".\n"
        f"{rotation_hint}"
        "- Antworte AUSSCHLIESSLICH mit einem validen JSON-Objekt ohne zusätzlichen Text davor oder danach.\n\n"
        "JSON-Format:\n"
        "{\n"
        '  "category": "wichtig" | "unwichtig" | "unklar",\n'
        '  "subcategory": "kurze Unterkategorie auf Deutsch (z.B. Familie, Urlaub, Tiere, Landschaft, Feier, Alltag, Screenshot, Typenschild, Rezept, Schadensdoku, Baufortschritt, Zaehlerstand, Schild_Karte, WLAN_Passwort, Meme, Dokument, Sonstiges)",\n'
        '  "confidence": 0.0 bis 1.0,\n'
        '  "tag": "kurzer_tag_in_kleinbuchstaben_mit_unterstrich_max_25_zeichen",\n'
        '  "keywords": ["5 bis 10 präzise deutsche Such-Schlagworte (z.B. Urlaub, Strand, Meer, Familie, Sonnenuntergang, Hund, Sommer)"],\n'
        '  "description": "1 bis 2 kurze deutsche Sätze, was genau auf dem Bild zu sehen ist (für die Volltextsuche).",\n'
        f"{rotation_field}"
        '  "reason": "Ein kurzer, klarer deutscher Satz zur Begründung der Kategorie."\n'
        "}"
    )


def _sanitize_tag(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    replacements = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", " ": "_", "-": "_"}
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    text = TAG_CLEAN_RE.sub("", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text[:28] or "bild"


def _extract_last_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Extrahiert das letzte gültige JSON-Objekt aus einem beliebigen Antworttext."""
    decoder = json.JSONDecoder()
    candidates: List[Dict[str, Any]] = []
    idx = 0
    length = len(text)
    while idx < length:
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                candidates.append(obj)
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1

    if not candidates:
        return None
    # Bevorzuge Objekte, die den erwarteten Schlüssel 'category' enthalten
    for cand in reversed(candidates):
        if "category" in cand:
            return cand
    return candidates[-1]


def _sanitize_keywords(raw: Any, fallback_subcat: str = "") -> List[str]:
    items: List[str] = []
    if isinstance(raw, list):
        candidates = [str(x) for x in raw]
    elif isinstance(raw, str):
        candidates = re.split(r"[,;\n]+", raw)
    else:
        candidates = []

    seen: set[str] = set()
    for c in candidates:
        cleaned = re.sub(r"\s+", " ", c).strip(" \t\r\n,;.#")
        if not cleaned or len(cleaned) > 40:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            items.append(cleaned)
        if len(items) >= 15:
            break

    if not items and fallback_subcat and fallback_subcat.lower() not in {"sonstiges", "unbekannt"}:
        items.append(fallback_subcat)
    return items


def parse_llm_json(raw_text: str) -> Dict[str, Any]:
    """Parst die JSON-Antwort des Vision-Modells robust inkl. Bereinigung von <think>-Blöcken."""
    text = (raw_text or "").strip()
    # Thinking-/Reasoning-Blöcke (z.B. Qwen3/3.6, DeepSeek) vor dem Parsen entfernen
    text = THINK_BLOCK_RE.sub("", text).strip()
    if "<think>" in text.lower():
        text = UNCLOSED_THINK_RE.sub("", text).strip()

    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

    parsed: Optional[Dict[str, Any]] = None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            parsed = obj
    except Exception:
        parsed = _extract_last_json_object(text)

    if not parsed:
        return {
            "category": "unklar",
            "subcategory": "Unbekannt",
            "confidence": 0.0,
            "tag": "review",
            "keywords": [],
            "description": "",
            "reason": "KI-Antwort konnte nicht als JSON interpretiert werden — bitte manuell prüfen.",
            "_parsed_ok": False,
        }

    cat = str(parsed.get("category", "unklar")).strip().lower()
    if cat in {"important", "wichtig"}:
        cat = "wichtig"
    elif cat in {"unimportant", "unwichtig"}:
        cat = "unwichtig"
    else:
        cat = "unklar"

    try:
        conf = float(parsed.get("confidence", 0.5))
    except (TypeError, ValueError):
        conf = 0.5
    conf = max(0.0, min(1.0, conf))

    subcat = str(parsed.get("subcategory", "Sonstiges")).strip()[:40] or "Sonstiges"
    reason = str(parsed.get("reason", "")).strip()[:300] or "Keine Begründung angegeben."
    description = str(parsed.get("description", "")).strip()[:500] or reason
    tag = _sanitize_tag(parsed.get("tag", subcat))
    keywords = _sanitize_keywords(parsed.get("keywords"), fallback_subcat=subcat)

    raw_rot = parsed.get("rotation_needed", 0)
    try:
        rot_int = int(round(float(raw_rot))) % 360
    except (TypeError, ValueError):
        rot_int = 0
    rotation_needed = rot_int if rot_int in {0, 90, 180, 270} else 0

    return {
        "category": cat,
        "subcategory": subcat,
        "confidence": round(conf, 3),
        "tag": tag,
        "keywords": keywords,
        "description": description,
        "reason": reason,
        "rotation_needed": rotation_needed,
        "_parsed_ok": True,
    }


async def fetch_strata_models(cfg: AppConfig) -> List[Dict[str, Any]]:
    """Fragt die verfügbaren Modelle beim lokalen Strata-Server über /v1/models ab."""
    url = f"{cfg.strata_base_url}/models"
    headers = {"Authorization": f"Bearer {cfg.strata_api_key}"} if cfg.strata_api_key else {}
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        payload = resp.json()

    models: List[Dict[str, Any]] = []
    raw_list = payload.get("data", []) if isinstance(payload, dict) else []
    for item in raw_list:
        if isinstance(item, dict) and item.get("id"):
            models.append(
                {
                    "id": str(item["id"]),
                    "owned_by": str(item.get("owned_by", "strata")),
                }
            )
    return models


async def analyze_image_with_strata(
    file_path: Path,
    cfg: AppConfig,
    metadata_summary: str = "",
    model_override: str = "",
    check_rotation: bool = False,
) -> Dict[str, Any]:
    """Sendet ein vorbereitetes Bild an den lokalen Strata-Server und liefert strukturierte Ergebnisse."""
    model = (model_override or cfg.model_name).strip()
    if not model:
        models = await fetch_strata_models(cfg)
        if not models:
            raise RuntimeError(
                "Kein Modell auf dem lokalen API-Server gefunden. Bitte ein Vision-Modell laden "
                "und in den Einstellungen auswählen."
            )
        model = models[0]["id"]

    data_url = prepare_image_base64(
        file_path,
        max_dimension=cfg.analysis_max_dimension,
        quality=cfg.analysis_jpeg_quality,
    )

    user_text = "Klassifiziere dieses Bild als wichtig, unwichtig oder unklar im vorgegebenen JSON-Format."
    if cfg.use_metadata_hints and metadata_summary:
        user_text += f"\n\nMetadaten-Hinweise zur Datei:\n{metadata_summary}"

    url = f"{cfg.strata_base_url}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.strata_api_key}",
    }

    async def _call_strata(
        client: httpx.AsyncClient,
        prompt_text: str,
        max_tokens: int,
        use_extras: bool,
    ) -> str:
        payload: Dict[str, Any] = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": build_system_prompt(cfg, check_rotation=check_rotation)},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_text},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        }
        if use_extras:
            # Thinking für schnelle, saubere JSON-Klassifizierung deaktivieren + JSON-Modus anfordern
            payload["response_format"] = {"type": "json_object"}
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        resp = await client.post(url, headers=headers, json=payload)
        if use_extras and resp.status_code in {400, 422}:
            # Fallback auf reinen OpenAI-Standard, falls Server/Modell Extra-Felder ablehnt
            payload.pop("response_format", None)
            payload.pop("chat_template_kwargs", None)
            resp = await client.post(url, headers=headers, json=payload)

        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        raw_content = msg.get("content", "")
        if isinstance(raw_content, list):
            return "\n".join(
                part.get("text", "") for part in raw_content if isinstance(part, dict)
            )
        return str(raw_content or "")

    async with httpx.AsyncClient(timeout=float(cfg.request_timeout_seconds), trust_env=False) as client:
        # 1. Versuch: Thinking aus + JSON-Modus + großzügiger Token-Puffer
        content = await _call_strata(client, user_text, max_tokens=1500, use_extras=True)
        result = parse_llm_json(content)

        # 2. Versuch (Auto-Retry) falls JSON abgeschnitten oder ungültig war
        if not result.get("_parsed_ok"):
            retry_text = (
                user_text
                + "\n\nWICHTIG: Gib OHNE Nachdenken und OHNE Erklärtext direkt ein einziges gültiges JSON-Objekt aus. /no_think"
            )
            content_retry = await _call_strata(client, retry_text, max_tokens=2048, use_extras=False)
            retry_result = parse_llm_json(content_retry)
            if retry_result.get("_parsed_ok"):
                result = retry_result

    result.pop("_parsed_ok", None)
    result["model"] = model
    return result
