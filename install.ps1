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
    Write-Host "[6/6] Kopiere PicScan-Anwendungsdateien..." -ForegroundColor Yellow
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

    # Lokales data-Verzeichnis vorbereiten
    New-Item -ItemType Directory -Force -Path (Join-Path $TargetDir "data\thumbnails") | Out-Null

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
