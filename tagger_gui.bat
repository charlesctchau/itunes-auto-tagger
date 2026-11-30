@echo off
rem Opens the cover re-sync window.
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

set "VENV_PY=.venv\Scripts\python.exe"
set "VENV_PYW=.venv\Scripts\pythonw.exe"

if not exist "%VENV_PY%" goto :no_venv
rem Check imports first, because errors in a windowless start are invisible
"%VENV_PY%" -c "import tagger_gui"
if errorlevel 1 goto :failed
start "" "%VENV_PYW%" tagger_gui.py
exit /b 0

:no_venv
echo [Error] Run start_tagger.bat once first to set up the Python environment.
goto :end

:failed
echo [Error] The window could not start. See the message above.

:end
echo.
pause
exit /b 1
