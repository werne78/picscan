"""Automatische Bereinigung fehlerhafter Sonderzeichen/Umlaute (Mojibake & ExifTool-Ersatzzeichen)."""

from __future__ import annotations

import html
import re
from typing import Dict, List

# Typische Indikatoren für UTF-8, das fälschlich als Latin-1/Windows-1252 interpretiert wurde
_MOJIBAKE_RE = re.compile(r"(?:Ã[\x80-\xbf]|Â[\x80-\xbf]|â€[\x80-\xbf]|Ã„|Ã–|Ãœ|Ã¤|Ã¶|Ã¼|ÃŸ)")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

# Häufige deutsche Foto-Schlagworte & Begriffe mit Umlauten/ß (für Reparatur nach \ufffd oder Byte-Verlust)
_GERMAN_UMLAUT_WORDS: List[str] = [
    "Lächeln", "lächelnd", "Lächelnd",
    "Frühstück", "Frühling", "Frühjahr", "Fröhlich", "fröhlich",
    "Glücklich", "glücklich", "Glück",
    "Gemütlich", "gemütlich",
    "München", "Österreich", "Köln", "Düsseldorf", "Nürnberg", "Würzburg", "Lübeck", "Tübingen", "Göttingen", "Münster",
    "Straße", "Straßen", "Fußgänger", "Fußweg", "Fußball", "Draußen", "Außen", "Groß", "Größe", "Großeltern", "Großmutter", "Großvater",
    "Spaß", "Weiß", "Süß", "Süßigkeiten", "Grüße", "Geburtstagsgrüße", "Schließlich",
    "Mädchen", "Männer", "Mütter", "Väter", "Brüder", "Töchter", "Söhne", "Schüler", "Künstler", "Sänger", "Sängerin", "Tänzer", "Tänzerin",
    "Bäume", "Weihnachtsbäume", "Blätter", "Blüten", "Sträucher", "Büsche", "Wälder", "Gärten", "Kräuter", "Äste", "Stämme", "Äpfel", "Früchte", "Gemüse", "Kürbis",
    "Häuser", "Gebäude", "Dächer", "Wände", "Türen", "Räume", "Küche", "Büro", "Möbel", "Bücher", "Bücherei", "Schlösser", "Brücke", "Brücken", "Hütte", "Berghütte", "Türme", "Säulen", "Zäune", "Bänke",
    "Städte", "Städtetrip", "Städtisch", "Ländlich", "Plätze", "Märkte", "Läden", "Geschäft", "Geschäfte", "Bäckerei", "Sehenswürdigkeit", "Sehenswürdigkeiten", "Denkmäler",
    "Küste", "Strände", "Dünen", "Flüsse", "Gewässer", "Hügel", "Täler", "Bäche", "Höhle", "Fähre", "Züge", "Flüge", "Anhänger", "Gepäck",
    "Vögel", "Schwäne", "Gänse", "Füchse", "Kühe", "Hühner", "Käfer", "Möwe", "Möwen", "Löwe", "Löwen", "Bär", "Bären", "Eichhörnchen", "Schildkröte", "Kätzchen", "Mäuse", "Schäferhund", "Hündin", "Känguru", "Wölfe",
    "Porträt", "Porträts", "Gemälde", "Bühne", "Kostüm", "Jubiläum", "Überraschung", "Prüfung", "Übung", "Universität",
    "Käse", "Brötchen", "Gebäck", "Plätzchen", "Getränk", "Getränke", "Würstchen", "Müsli", "Glühwein", "Menü",
    "Grün", "Bewölkt", "Dämmerung", "Abenddämmerung", "Morgendämmerung", "Kälte", "Wärme", "Stürme", "Böen", "Regenbögen",
    "Mütze", "Schlüssel", "Geldbörse", "Tüte", "Müll", "Gerät", "Geräte", "Zubehör", "Säge", "Röhre", "Kühlung", "Lüftung", "Gerüst", "Fläche", "Oberfläche",
    "Zähler", "Zählerstand", "Stromzähler", "Wasserzähler", "Gaszähler", "Schäden", "Verträge", "Anträge", "Beiträge", "Öffentlich",
    "Natürlich", "natürlich", "Künstlich", "künstlich", "Gäste", "Händchenhalten", "Länge", "Höhe", "Nähe", "Stück", "Rücken",
]

# Mehrdeutige kurze Stämme ohne Umlaut, die gültige andere Wörter sein könnten ->
# diese werden NUR repariert, wenn tatsächlich ein Ersatzzeichen (\ufffd / ?) enthalten ist.
_AMBIGUOUS_STRIPPED = {
    "bro", "wei", "spa", "gert", "auen", "muse", "tren", "gemse", "br", "khe",
    "mwe", "lwe", "sge", "tte", "rcken", "stck", "ste", "gro", "s", "l",
}


def _strip_umlauts(word: str) -> str:
    return re.sub(r"[äöüßÄÖÜ]", "", word)


def _replace_umlauts_with_marker(word: str, marker: str = "\ufffd") -> str:
    return re.sub(r"[äöüßÄÖÜ]", marker, word)


# Lookup-Tabellen einmalig beim Modul-Import aufbauen
_REPLACEMENT_MAP: Dict[str, str] = {}
_STRIPPED_MAP: Dict[str, str] = {}

for _w in _GERMAN_UMLAUT_WORDS:
    _rkey = _replace_umlauts_with_marker(_w, "\ufffd").lower()
    _REPLACEMENT_MAP.setdefault(_rkey, _w)
    _qkey = _replace_umlauts_with_marker(_w, "?").lower()
    _REPLACEMENT_MAP.setdefault(_qkey, _w)

    _skey = _strip_umlauts(_w).lower()
    if len(_skey) >= 4 and _skey not in _AMBIGUOUS_STRIPPED:
        _STRIPPED_MAP.setdefault(_skey, _w)


def _match_case(original: str, replacement: str) -> str:
    if not original:
        return replacement
    if original.isupper():
        return replacement.upper()
    if original[0].isupper() or (original[0] in {"\ufffd", "?"} and replacement[0].isupper()):
        return replacement[0].upper() + replacement[1:]
    return replacement[0].lower() + replacement[1:]


def _fix_mojibake(text: str) -> str:
    """Repariert doppelt kodiertes UTF-8 (z. B. 'LÃ¤cheln' -> 'Lächeln')."""
    if not _MOJIBAKE_RE.search(text):
        return text
    for enc in ("cp1252", "latin-1"):
        try:
            candidate = text.encode(enc).decode("utf-8")
            if candidate and candidate != text:
                return candidate
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return text


_WORD_TOKEN_RE = re.compile(r"[A-Za-zÄÖÜäöüß\ufffd?]+")


def repair_text(text: str) -> str:
    """
    Bereinigt fehlerhafte Sonderzeichen & zerstörte Umlaute in Tags/Beschreibungen:
    1. HTML/XML-Entities & Steuerzeichen bereinigen
    2. UTF-8/Latin-1 Mojibake reparieren (z. B. 'LÃ¤cheln' -> 'Lächeln')
    3. Durch ExifTool-Encoding beschädigte Umlaute ('Lcheln' oder 'Lcheln' -> 'Lächeln') wiederherstellen
    """
    if not text:
        return ""

    cleaned = html.unescape(str(text))
    cleaned = _CONTROL_RE.sub("", cleaned)
    cleaned = _fix_mojibake(cleaned)

    def _fix_token(match: re.Match[str]) -> str:
        tok = match.group(0)
        low = tok.lower()
        if "\ufffd" in tok or "?" in tok:
            if low in _REPLACEMENT_MAP:
                return _match_case(tok, _REPLACEMENT_MAP[low])
            # Fallback: doppelte Ersatzzeichen auf einzelnes reduzieren und prüfen
            collapsed = re.sub(r"\ufffd+", "\ufffd", low)
            if collapsed in _REPLACEMENT_MAP:
                return _match_case(tok, _REPLACEMENT_MAP[collapsed])
            return tok
        if low in _STRIPPED_MAP:
            return _match_case(tok, _STRIPPED_MAP[low])
        return tok

    cleaned = _WORD_TOKEN_RE.sub(_fix_token, cleaned)
    # Übrig gebliebene isolierte Replacement-Zeichen entfernen, falls ein unbekanntes Wort nicht im Wörterbuch stand
    cleaned = cleaned.replace("\ufffd", "")
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def repair_keywords(keywords: List[str]) -> List[str]:
    """Bereinigt eine Liste von Schlagworten und entfernt Duplikate (case-insensitiv)."""
    result: List[str] = []
    seen: set[str] = set()
    for kw in keywords:
        fixed = repair_text(str(kw or ""))
        if fixed and fixed.lower() not in seen:
            seen.add(fixed.lower())
            result.append(fixed)
    return result
