@echo off
cd /d "%~dp0"
title mp4/3
setlocal
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  python -m venv .venv || goto fail
)
"%PY%" -c "import yt_dlp, yt_dlp_ejs, imageio_ffmpeg" >nul 2>nul
if errorlevel 1 (
  "%PY%" -m pip install -r requirements.txt || goto fail
)
"%PY%" app.py %*
if not errorlevel 1 exit /b 0
:fail
pause
exit /b 1
