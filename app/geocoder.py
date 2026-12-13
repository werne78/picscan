"""100 % lokales Offline-Reverse-Geocoding auf Basis von GeoNames (cities15000, CC-BY 4.0)."""

from __future__ import annotations

import gzip
import math
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

GEO_DATA_FILE = Path(__file__).resolve().parent / "geo_data" / "cities.tsv.gz"

# Häufige ISO-3166-1-Alpha-2 Ländercodes -> deutsche Ländernamen
COUNTRY_NAMES_DE: Dict[str, str] = {
    "DE": "Deutschland",
    "AT": "Österreich",
    "CH": "Schweiz",
    "IT": "Italien",
    "FR": "Frankreich",
    "ES": "Spanien",
    "PT": "Portugal",
    "NL": "Niederlande",
    "BE": "Belgien",
    "LU": "Luxemburg",
    "DK": "Dänemark",
    "SE": "Schweden",
    "NO": "Norwegen",
    "FI": "Finnland",
    "IS": "Island",
    "IE": "Irland",
    "GB": "Vereinigtes Königreich",
    "PL": "Polen",
    "CZ": "Tschechien",
    "SK": "Slowakei",
    "HU": "Ungarn",
    "SI": "Slowenien",
    "HR": "Kroatien",
    "BA": "Bosnien und Herzegowina",
    "RS": "Serbien",
    "ME": "Montenegro",
    "AL": "Albanien",
    "GR": "Griechenland",
    "BG": "Bulgarien",
    "RO": "Rumänien",
    "TR": "Türkei",
    "CY": "Zypern",
    "MT": "Malta",
    "EE": "Estland",
    "LV": "Lettland",
    "LT": "Litauen",
    "UA": "Ukraine",
    "US": "USA",
    "CA": "Kanada",
    "MX": "Mexiko",
    "BR": "Brasilien",
    "AR": "Argentinien",
    "CL": "Chile",
    "PE": "Peru",
    "CO": "Kolumbien",
    "CR": "Costa Rica",
    "CU": "Kuba",
    "DO": "Dominikanische Republik",
    "AU": "Australien",
    "NZ": "Neuseeland",
    "JP": "Japan",
    "KR": "Südkorea",
    "CN": "China",
    "TW": "Taiwan",
    "TH": "Thailand",
    "VN": "Vietnam",
    "ID": "Indonesien",
    "MY": "Malaysia",
    "SG": "Singapur",
    "PH": "Philippinen",
    "IN": "Indien",
    "LK": "Sri Lanka",
    "MV": "Malediven",
    "AE": "Vereinigte Arabische Emirate",
    "OM": "Oman",
    "IL": "Israel",
    "JO": "Jordanien",
    "EG": "Ägypten",
    "MA": "Marokko",
    "TN": "Tunesien",
    "ZA": "Südafrika",
    "NA": "Namibia",
    "KE": "Kenia",
    "TZ": "Tansania",
    "MU": "Mauritius",
    "SC": "Seychellen",
}

_lock = threading.Lock()
_grid: Optional[Dict[Tuple[int, int], List[Tuple[float, float, str, str]]]] = None


def _ensure_loaded() -> Dict[Tuple[int, int], List[Tuple[float, float, str, str]]]:
    global _grid
    if _grid is not None:
        return _grid
    with _lock:
        if _grid is not None:
            return _grid
        buckets: Dict[Tuple[int, int], List[Tuple[float, float, str, str]]] = {}
        if GEO_DATA_FILE.is_file():
            try:
                with gzip.open(GEO_DATA_FILE, "rt", encoding="utf-8") as f:
                    for line in f:
                        parts = line.rstrip("\n").split("\t")
                        if len(parts) < 4:
                            continue
                        name = parts[0]
                        cc = parts[1]
                        try:
                            lat = float(parts[2])
                            lon = float(parts[3])
                        except ValueError:
                            continue
                        key = (int(math.floor(lat)), int(math.floor(lon)))
                        buckets.setdefault(key, []).append((lat, lon, name, cc))
            except Exception:
                buckets = {}
        _grid = buckets
        return _grid


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def reverse_geocode(lat: Optional[float], lon: Optional[float], max_distance_km: float = 150.0) -> Dict[str, str]:
    """Löst GPS-Koordinaten komplett offline in (Stadt, Land) auf."""
    if lat is None or lon is None:
        return {"city": "", "country": "", "country_code": ""}
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return {"city": "", "country": "", "country_code": ""}

    grid = _ensure_loaded()
    if not grid:
        return {"city": "", "country": "", "country_code": ""}

    base_lat = int(math.floor(lat))
    base_lon = int(math.floor(lon))

    best: Optional[Tuple[float, str, str]] = None
    for radius in (1, 2, 4):
        for dlat in range(-radius, radius + 1):
            for dlon in range(-radius, radius + 1):
                cell = grid.get((base_lat + dlat, base_lon + dlon))
                if not cell:
                    continue
                for c_lat, c_lon, name, cc in cell:
                    dist = _haversine_km(lat, lon, c_lat, c_lon)
                    if best is None or dist < best[0]:
                        best = (dist, name, cc)
        if best is not None and best[0] <= max_distance_km:
            break

    if best is None or best[0] > max_distance_km:
        return {"city": "", "country": "", "country_code": ""}

    _, city, cc = best
    country = COUNTRY_NAMES_DE.get(cc, cc)
    return {"city": city, "country": country, "country_code": cc}
