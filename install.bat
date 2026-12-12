@echo off
setlocal
cd /d "%~dp0"
echo Starte PicScan Portable Installer...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
if errorlevel 1 (
    echo.
    echo [FEHLER] Installation wurde mit Fehlern beendet.
    pause
    exit /b 1
)
echo.
pause
