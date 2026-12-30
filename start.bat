@echo off
chcp 65001 >nul
cd /d "%~dp0"
:loop
echo [%date% %time%] Starting Playerock CDX...
python start_cdx.py
echo [%date% %time%] Bot stopped. Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto loop
