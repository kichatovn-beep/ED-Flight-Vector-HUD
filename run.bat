@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 ed_flightvector_hud.py
) else (
  python ed_flightvector_hud.py
)
if errorlevel 1 (
  echo.
  echo Не удалось запустить HUD. Установите Python 3.11+ x64 с python.org и повторите.
  pause
)
