@echo off
cd /d "%~dp0"
py -3.11 -m pip install --upgrade pip pyinstaller
py -3.11 -m unittest discover -s tests -v
if errorlevel 1 exit /b 1
py -3.11 -m PyInstaller --noconfirm --clean --onefile --windowed --name ED_FlightVector_HUD --add-data "offsets_odyssey.json;." --hidden-import ship_state ed_flightvector_hud.py
if errorlevel 1 exit /b 1
echo Build complete: dist\ED_FlightVector_HUD.exe
pause
