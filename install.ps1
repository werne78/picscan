<#
.SYNOPSIS
    Baut eine vollständig portable, eigenständige Windows-Version von PicScan.
.DESCRIPTION
    Lädt Python 3.12 Embeddable (x64) und alle Open-Source-Abhängigkeiten aus dem Internet
    und erstellt einen verschiebbaren Zielordner ohne System-Abhängigkeiten oder Registry-Einträge.
    Nach der Installation benötigt PicScan keinen Internetzugang mehr.
#>
[CmdletBinding()]
param(
    [string]$TargetDir = "",
    [string]$PythonVersion = "3.12.10"
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($TargetDir)) {
    $TargetDir = Join-Path $ScriptRoot "dist\PicScan"
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  PicScan Portable Installer (Windows x64)" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "Zielordner: $TargetDir"
Write-Host ""

$RuntimeDir = Join-Path $TargetDir "runtime\python"
$TempDir    = Join-Path $env:TEMP ("picscan_install_" + [Guid]::NewGuid().ToString("N"))

New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null

try {
    # 1. Python Embeddable herunterladen
    $PythonZipUrl  = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
    $PythonZipPath = Join-Path $TempDir "python-embed.zip"

    Write-Host "[1/5] Lade Python $PythonVersion Embeddable herunter..." -ForegroundColor Yellow
    Invoke-WebRequest -Uri $PythonZipUrl -OutFile $PythonZipPath -UseBasicParsing

    Write-Host "[2/5] Entpacke portable Python-Laufzeitumgebung..." -ForegroundColor Yellow
    Expand-Archive -Path $PythonZipPath -DestinationPath $RuntimeDir -Force

    # python312._pth für portables site-packages + App-Stammordner konfigurieren
    $PthFile = Get-ChildItem -Path $RuntimeDir -Filter "python*._pth" | Select-Object -First 1
    if ($null -eq $PthFile) {
        throw "Konnte python*._pth in $RuntimeDir nicht finden."
    }
    $ZipName = (Get-ChildItem -Path $RuntimeDir -Filter "python*.zip" | Select-Object -First 1).Name
    $PthContent = @(
        $ZipName
        "."
        "Lib\site-packages"
        "..\.."
        "import site"
    ) -join "`r`n"
    [System.IO.File]::WriteAllText($PthFile.FullName, $PthContent + "`r`n", [System.Text.Encoding]::ASCII)

    # 2. pip installieren
    $PythonExe = Join-Path $RuntimeDir "python.exe"
    $GetPipUrl = "https://bootstrap.pypa.io/get-pip.py"
    $GetPipPath = Join-Path $TempDir "get-pip.py"

    Write-Host "[3/5] Installiere pip in der portablen Laufzeitumgebung..." -ForegroundColor Yellow
    Invoke-WebRequest -Uri $GetPipUrl -OutFile $GetPipPath -UseBasicParsing
    & $PythonExe $GetPipPath --no-warn-script-location --no-cache-dir
    if ($LASTEXITCODE -ne 0) {
        throw "pip-Installation fehlgeschlagen (Exit-Code $LASTEXITCODE)."
    }

    # 3. Abhängigkeiten aus requirements.txt installieren
    $ReqFile = Join-Path $ScriptRoot "requirements.txt"
    Write-Host "[4/6] Installiere Open-Source-Pakete (FastAPI, Uvicorn, Pillow, HEIF, httpx)..." -ForegroundColor Yellow
    & $PythonExe -m pip install --no-cache-dir --no-warn-script-location -r $ReqFile
    if ($LASTEXITCODE -ne 0) {
        throw "Paket-Installation fehlgeschlagen (Exit-Code $LASTEXITCODE)."
    }

    # 4. Portables ExifTool (x64) für XMP/IPTC/Windows-Schlagworte laden
    Write-Host "[5/6] Lade portables ExifTool (XMP/IPTC/Windows-Tags) herunter..." -ForegroundColor Yellow
    $ExifToolTarget = Join-Path $TargetDir "runtime\exiftool"
    New-Item -ItemType Directory -Force -Path $ExifToolTarget | Out-Null
    try {
        $ExifVer = (Invoke-WebRequest -Uri "https://exiftool.org/ver.txt" -UseBasicParsing).Content.Trim()
        if ([string]::IsNullOrWhiteSpace($ExifVer)) { $ExifVer = "13.68" }
    } catch {
        $ExifVer = "13.68"
    }
    $ExifZipPath = Join-Path $TempDir "exiftool.zip"
    $ExifExtract = Join-Path $TempDir "exiftool_extracted"
    $ExifUrl = "https://sourceforge.net/projects/exiftool/files/exiftool-${ExifVer}_64.zip/download"
    $DownloadedExif = $false
    try {
        curl.exe -fsSL -A "curl/8.0" -o $ExifZipPath $ExifUrl
        if (($LASTEXITCODE -eq 0) -and (Test-Path $ExifZipPath) -and ((Get-Item $ExifZipPath).Length -gt 1000000)) {
            $DownloadedExif = $true
        }
    } catch {
        $DownloadedExif = $false
    }
    if ($DownloadedExif) {
        Expand-Archive -Path $ExifZipPath -DestinationPath $ExifExtract -Force
        $ExifExeFound = Get-ChildItem -Path $ExifExtract -Recurse -Filter "exiftool*.exe" | Select-Object -First 1
        if ($null -ne $ExifExeFound) {
            $ExifRoot = $ExifExeFound.Directory.FullName
            Copy-Item -Path (Join-Path $ExifRoot "*") -Destination $ExifToolTarget -Recurse -Force
            $KExe = Join-Path $ExifToolTarget "exiftool(-k).exe"
            $PlainExe = Join-Path $ExifToolTarget "exiftool.exe"
            if ((Test-Path $KExe) -and -not (Test-Path $PlainExe)) {
                Rename-Item -Path $KExe -NewName "exiftool.exe" -Force
            }
        }
    } else {
        Write-Warning "ExifTool konnte nicht automatisch geladen werden (XMP-Einbettung optional nachrüstbar)."
    }

    # 5. Anwendungsdateien kopieren (falls Ziel != Quellordner)
    Write-Host "[6/7] Kopiere PicScan-Anwendungsdateien..." -ForegroundColor Yellow
    $ResolvedSrc = (Resolve-Path $ScriptRoot).Path.TrimEnd('\')
    $ResolvedDst = (Resolve-Path $TargetDir).Path.TrimEnd('\')
    if ($ResolvedSrc -ine $ResolvedDst) {
        Copy-Item -Path (Join-Path $ScriptRoot "app") -Destination (Join-Path $TargetDir "app") -Recurse -Force
        Copy-Item -Path (Join-Path $ScriptRoot "static") -Destination (Join-Path $TargetDir "static") -Recurse -Force
        Copy-Item -Path (Join-Path $ScriptRoot "Start_PicScan.bat") -Destination $TargetDir -Force
        Copy-Item -Path (Join-Path $ScriptRoot "README.md") -Destination $TargetDir -Force
        Copy-Item -Path (Join-Path $ScriptRoot "LICENSE") -Destination $TargetDir -Force
        Copy-Item -Path (Join-Path $ScriptRoot "requirements.txt") -Destination $TargetDir -Force
    }

    # 6. Offline-Karten- & Geo-Assets laden (Leaflet, MarkerCluster, MapLibre, PMTiles, Natural Earth, GeoNames)
    Write-Host "[7/7] Lade Offline-Karten- & Geo-Assets..." -ForegroundColor Yellow
    $VendorDir = Join-Path $TargetDir "static\vendor"
    $GeoDataDir = Join-Path $TargetDir "app\geo_data"
    New-Item -ItemType Directory -Force -Path $VendorDir, $GeoDataDir | Out-Null

    $VendorAssets = @(
        @{ Url = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"; File = "leaflet.js" },
        @{ Url = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"; File = "leaflet.css" },
        @{ Url = "https://unpkg.com/leaflet.markercluster@1.5.3/dist/leaflet.markercluster.js"; File = "leaflet.markercluster.js" },
        @{ Url = "https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.css"; File = "MarkerCluster.css" },
        @{ Url = "https://unpkg.com/leaflet.markercluster@1.5.3/dist/MarkerCluster.Default.css"; File = "MarkerCluster.Default.css" },
        @{ Url = "https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"; File = "maplibre-gl.js" },
        @{ Url = "https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css"; File = "maplibre-gl.css" },
        @{ Url = "https://unpkg.com/pmtiles@3.2.0/dist/pmtiles.js"; File = "pmtiles.js" }
    )
    foreach ($asset in $VendorAssets) {
        $dstFile = Join-Path $VendorDir $asset.File
        if (-not (Test-Path $dstFile)) {
            try { curl.exe -fsSL $asset.Url -o $dstFile } catch {}
        }
    }

    $GeoJsonTarget = Join-Path $VendorDir "world-countries.geojson"
    if (-not (Test-Path $GeoJsonTarget)) {
        $RawGeo = Join-Path $TempDir "ne_50m_countries.geojson"
        try {
            curl.exe -fsSL "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_50m_admin_0_countries.geojson" -o $RawGeo
            if (Test-Path $RawGeo) {
                & $PythonExe -c "import json; from pathlib import Path; d=json.loads(Path(r'$RawGeo').read_text(encoding='utf-8')); rc=lambda o: [round(x,2) for x in o] if (isinstance(o,list) and o and isinstance(o[0],(int,float))) else ([rc(x) for x in o] if isinstance(o,list) else o); feats=[{'type':'Feature','properties':{'name':f.get('properties',{}).get('NAME_DE') or f.get('properties',{}).get('NAME') or '','iso':f.get('properties',{}).get('ISO_A2') or ''},'geometry':{'type':f['geometry']['type'],'coordinates':rc(f['geometry']['coordinates'])}} for f in d.get('features',[])]; Path(r'$GeoJsonTarget').write_text(json.dumps({'type':'FeatureCollection','features':feats},separators=(',',':'),ensure_ascii=False),encoding='utf-8')"
            }
        } catch {}
    }

    $CitiesTarget = Join-Path $GeoDataDir "cities.tsv.gz"
    if (-not (Test-Path $CitiesTarget)) {
        $CitiesZip = Join-Path $TempDir "cities15000.zip"
        try {
            curl.exe -fsSL "https://download.geonames.org/export/dump/cities15000.zip" -o $CitiesZip
            if (Test-Path $CitiesZip) {
                & $PythonExe -c "import gzip, zipfile; from pathlib import Path; zf=zipfile.ZipFile(r'$CitiesZip'); out=gzip.open(r'$CitiesTarget','wt',encoding='utf-8'); [out.write('\t'.join((p[1].strip(),p[8].strip(),p[4].strip(),p[5].strip(),p[14].strip() or '0'))+'\n') for p in (r.decode('utf-8','replace').split('\t') for r in zf.open('cities15000.txt')) if len(p)>=15 and p[1].strip()]; out.close(); zf.close()"
            }
        } catch {}
    }

    # 7. Lokale Gesichts-Modelle (InsightFace buffalo_l: SCRFD-10G + ArcFace R50) laden
    # Hinweis: Die ONNX-Gewichte werden nicht im Git-Repo gespeichert, sondern lokal geladen (privat/nicht-kommerziell frei).
    Write-Host "[8/8] Lade lokale Gesichts-Modelle (InsightFace buffalo_l: det_10g.onnx & w600k_r50.onnx)..." -ForegroundColor Yellow
    $FaceModelsDir = Join-Path $TargetDir "models\faces"
    New-Item -ItemType Directory -Force -Path $FaceModelsDir | Out-Null
    $DetTarget = Join-Path $FaceModelsDir "det_10g.onnx"
    $RecTarget = Join-Path $FaceModelsDir "w600k_r50.onnx"
    if (-not ((Test-Path $DetTarget) -and (Test-Path $RecTarget))) {
        $BuffaloZip = Join-Path $TempDir "buffalo_l.zip"
        $BuffaloExtract = Join-Path $TempDir "buffalo_l_extracted"
        $BuffaloUrl = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
        try {
            curl.exe -fsSL -o $BuffaloZip $BuffaloUrl
            if (($LASTEXITCODE -eq 0) -and (Test-Path $BuffaloZip) -and ((Get-Item $BuffaloZip).Length -gt 50000000)) {
                Expand-Archive -Path $BuffaloZip -DestinationPath $BuffaloExtract -Force
                $DetFound = Get-ChildItem -Path $BuffaloExtract -Recurse -Filter "det_10g.onnx" | Select-Object -First 1
                $RecFound = Get-ChildItem -Path $BuffaloExtract -Recurse -Filter "w600k_r50.onnx" | Select-Object -First 1
                if ($null -ne $DetFound) { Copy-Item -Path $DetFound.FullName -Destination $DetTarget -Force }
                if ($null -ne $RecFound) { Copy-Item -Path $RecFound.FullName -Destination $RecTarget -Force }
            } else {
                Write-Warning "Gesichts-Modelle (buffalo_l) konnten nicht geladen werden (Personensuche optional nachrüstbar)."
            }
        } catch {
            Write-Warning "Gesichts-Modelle (buffalo_l) konnten nicht geladen werden: $_"
        }
    }

    # Lokales data-Verzeichnis vorbereiten
    New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "data\thumbnails") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "data\maps") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "data\face_crops") | Out-Null

    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Green
    Write-Host "  Installation abgeschlossen!" -ForegroundColor Green
    Write-Host "  Portabler Ordner: $TargetDir" -ForegroundColor Green
    Write-Host "  Starten per Doppelklick auf: Start_PicScan.bat" -ForegroundColor Green
    Write-Host "  Der gesamte Ordner kann beliebig verschoben werden." -ForegroundColor Green
    Write-Host "============================================================" -ForegroundColor Green
}
finally {
    if (Test-Path $TempDir) {
        Remove-Item -Path $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
