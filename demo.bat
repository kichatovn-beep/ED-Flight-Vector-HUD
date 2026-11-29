@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 ed_flightvector_hud.py --demo
) else (
  python ed_flightvector_hud.py --demo
)
if errorlevel 1 pause
