@echo off
rem One-click launcher for the iTunes Auto Music Tagger.
rem Extra arguments are passed to the script, e.g.: start_tagger.bat --dry-run-only
setlocal EnableExtensions
chcp 65001 >nul
title iTunes Auto Music Tagger
cd /d "%~dp0"

set "SCRIPT=itunes_auto_music_tagger_importer_phase3A_fixed.py"
set "VENV_PY=.venv\Scripts\python.exe"
set "VERSION_CHECK=import sys; sys.exit(sys.version_info < (3, 10))"
set "EXITCODE=1"

if not exist "%SCRIPT%" goto :no_script
if exist "%VENV_PY%" goto :check_deps

set "BOOTSTRAP="
py -3 -c "%VERSION_CHECK%" >nul 2>&1 && set "BOOTSTRAP=py -3"
if not defined BOOTSTRAP python -c "%VERSION_CHECK%" >nul 2>&1 && set "BOOTSTRAP=python"
if not defined BOOTSTRAP goto :no_python

echo First run: creating a private Python environment in .venv ...
%BOOTSTRAP% -m venv .venv
if errorlevel 1 goto :setup_failed

:check_deps
"%VENV_PY%" -c "import requests, mutagen, win32com.client" >nul 2>&1
if not errorlevel 1 goto :check_optional
echo Installing required packages. Internet is needed, first run only ...
"%VENV_PY%" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :setup_failed

:check_optional
"%VENV_PY%" -c "import opencc" >nul 2>&1
if not errorlevel 1 goto :run
echo Installing OpenCC for Traditional / Simplified Chinese matching ...
"%VENV_PY%" -m pip install --disable-pip-version-check opencc-python-reimplemented
if errorlevel 1 echo [Notice] OpenCC was not installed. The tool still runs with basic Chinese matching.

:run
echo.
"%VENV_PY%" "%SCRIPT%" %*
set "EXITCODE=%errorlevel%"
if not "%EXITCODE%"=="0" echo.
if not "%EXITCODE%"=="0" echo [Error] The tool stopped with exit code %EXITCODE%. See the messages above.
goto :end

:no_script
echo [Error] %SCRIPT% was not found next to this file.
goto :end

:no_python
echo [Error] Python 3.10 or newer was not found. Install it from https://www.python.org/downloads/
goto :end

:setup_failed
echo.
echo [Error] Setup failed. Check your internet connection, then run this file again.
echo If it keeps failing, delete the .venv folder and retry.

:end
echo.
pause
exit /b %EXITCODE%
