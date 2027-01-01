@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "CDX_PYTHON=python"
if exist "venv\Scripts\python.exe" set "CDX_PYTHON=venv\Scripts\python.exe"
:loop
echo [%date% %time%] Starting Playerok CDX v1.1.3...
"%CDX_PYTHON%" start_cdx.py
echo [%date% %time%] Bot stopped. Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto loop
