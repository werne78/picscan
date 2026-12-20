# PicScan — Portable, lokale KI-Bildsortierung & Schlagwortsuche für Windows

**PicScan** durchsucht rekursiv einen Quellordner (inkl. aller Unterordner), analysiert alle Bilder über ein lokales **OpenAI-kompatibles KI-API-Interface** (z. B. **LocalAI**, **llama.cpp**, **Ollama**, **LM Studio**), teilt sie nach dem Ausschlussprinzip in **Wichtig**, **Unwichtig** und **Review** ein, legt ausschließlich **Kopien** nach einem frei konfigurierbaren Ordner- und Namensschema im Zielordner ab, bettet **KI-Schlagworte & Beschreibungen (XMP / IPTC / Windows-Markierungen)** in die Kopien ein und bietet eine blitzschnelle lokale Volltextsuche.

## Highlights

- **100 % Open Source** (Python, FastAPI, Uvicorn, Pillow, pillow-heif, ExifTool, SQLite FTS5, httpx, Vanilla HTML/CSS/JS).
- **100 % Portabel**: `install.bat` lädt Python 3.12 Embeddable, alle Python-Pakete und ExifTool einmalig aus dem Netz und erstellt unter `dist\PicScan\` einen eigenständigen Ordner, der sich beliebig verschieben lässt (keine Registry-Einträge, keine Admin-Rechte).
- **100 % Offline im Betrieb**: Strikte Bindung an `127.0.0.1`, keine externen CDNs/Fonts, strikte `Content-Security-Policy` (`default-src 'self'`), KI-API-URL auf lokale Hosts beschränkt.
- **Non-Destruktiv**: Originaldateien im Quellordner werden ausschließlich lesend geöffnet — niemals verändert, verschoben oder gelöscht.
- **Universelles OpenAI-kompatibles Interface**: Funktioniert mit LocalAI, `llama-server` (`llama.cpp`), Ollama, LM Studio usw. inkl. dynamischer Modellauswahl (`/v1/models`) und optionalem API-Key.
- **Ausschlussprinzip + Metadaten-Heuristik**: Sortiert gezielt funktionale/temporäre Bilder (Typenschilder, Rezepte, Schäden/Baufortschritt, Zählerstände, Screenshots, Schilder/Karten, WLAN-Passwörter, Memes) als *Unwichtig* aus; alles Übrige gilt als *Wichtig*.
- **XMP / IPTC / Windows-Tagging + SQLite FTS5 Suche**: Bettet 5–10 KI-Schlagworte und Bildbeschreibungen direkt in die Bildkopien ein (sofort durchsuchbar im Windows Explorer via `markierungen:...`, in digiKam/Immich und im PicScan-Tab **„Suche“**).
- **Pausieren / Fortsetzen & Nachträgliches Katalogisieren**: Große Archive jederzeit pausierbar; Bilder im Output-Ordner lassen sich auch nachträglich per KI verschlagworten und in den Suchindex aufnehmen.
- **Offline-Kartensuche & Reverse Geocoding**: Lokale GPS-Zuordnung (GeoNames) und 100 % offline nutzbare Weltkarte (Natural Earth GeoJSON + optionales lokales OSM-PMTiles-Upgrade).
- **Lokale Personensuche & Gesichtszuordnung**: Separater Scan im Tab **„Personensuche“** (nur auf *Wichtig*-Bildern, rein lokal über `onnxruntime-directml` GPU/CPU, strikt in `data/picscan.db`) mit Altersstufen-Sets (*Baby, Kleinkind, Kind, Teenager, Erwachsener*), Cluster-Assistent und Häufigkeitsfilter für wiederkehrende Hauptpersonen.

## Hinweis zu den Gesichts-Modellen (`buffalo_l`)

Die ONNX-Gewichte (`det_10g.onnx` und `w600k_r50.onnx` aus InsightFace `buffalo_l`) sind **nicht** Bestandteil dieses GitHub-Repositories, sondern werden erst lokal beim Ausführen von `install.ps1` heruntergeladen. Der PicScan-Quellcode selbst steht unter der MIT-Lizenz; die vortrainierten InsightFace-Gewichte unterliegen den InsightFace-Nutzungsbedingungen (frei für private/nicht-kommerzielle Zwecke).

## Installation (erstellt portable Version)

1. Doppelklick auf **`install.bat`** (oder in PowerShell: `.\install.ps1 -TargetDir "D:\Tools\PicScan"`).
2. Der Installer lädt Python 3.12 Embeddable, alle Pakete und portables ExifTool herunter und baut den fertigen portablen Ordner (Standard: `dist\PicScan\`).
3. Danach kann der Ordner `dist\PicScan\` an jeden beliebigen Ort verschoben und komplett offline genutzt werden.

## Starten

1. Lokalen OpenAI-kompatiblen KI-Server mit Vision-Modell starten (z. B. LocalAI oder `llama-server` auf `http://127.0.0.1:8080/v1`).
2. Doppelklick auf **`Start_PicScan.bat`** im portablen Ordner.
3. Der Browser öffnet automatisch `http://127.0.0.1:8765`.
