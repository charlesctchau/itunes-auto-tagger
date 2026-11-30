@echo off
rem One-click launcher for the batch cover re-sync (iTunes Match / Cloud Library).
setlocal EnableExtensions
chcp 65001 >nul
title iTunes Cover Re-sync
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"
set "EXITCODE=1"

if not exist "%VENV_PY%" goto :no_venv
"%VENV_PY%" cloud_art_sync.py
set "EXITCODE=%errorlevel%"
goto :end

:no_venv
echo [Error] Run start_tagger.bat once first to set up the Python environment.

:end
echo.
pause
exit /b %EXITCODE%
