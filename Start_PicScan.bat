@echo off
setlocal
cd /d "%~dp0"

set "PORT=8765"
set "URL=http://127.0.0.1:%PORT%"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"

if exist "%~dp0runtime\python\python.exe" (
    set "PY_EXE=%~dp0runtime\python\python.exe"
) else (
    set "PY_EXE=python"
)

echo ============================================================
echo   PicScan - Lokale KI-Bildsortierung (100%% Offline)
echo   Weboberflaeche: %URL%
echo   Zum Beenden dieses Fenster schliessen oder Strg+C druecken.
echo ============================================================
echo.

start "" cmd /c "timeout /t 2 /nobreak >nul && start "" "%URL%""

"%PY_EXE%" -m uvicorn app.main:app --host 127.0.0.1 --port %PORT%
if errorlevel 1 (
    echo.
    echo [FEHLER] PicScan konnte nicht gestartet werden.
    echo Bitte pruefe, ob install.bat ausgefuehrt wurde oder Python-Pakete installiert sind.
    pause
)
