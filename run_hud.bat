@echo off
cd /d "%~dp0"
py -3.11 ed_flightvector_hud.py
if errorlevel 1 pause
