# Установка ED Flight Vector HUD 0.7.1 в существующий GitHub-репозиторий

1. Закрой старый ED Flight Vector HUD.
2. Распакуй `ED_FlightVector_HUD_0_7_1_Source.zip`.
3. Открой внутреннюю папку `ED_FlightVector_HUD_0_7_1` и скопируй **всё её содержимое** в корень своего локального репозитория `ED-Flight-Vector-HUD`, согласившись заменить файлы. Скрытую папку `.github` тоже скопируй.
4. В GitHub Desktop проверь изменения. Создай Commit: `Compact XYZ velocity around vector; remove global calibration`.
5. Нажми Push origin.
6. Открой GitHub → Actions. Workflow выполнит 20 автоматических тестов и затем соберёт Windows x64 EXE.
7. Скачай `ED_FlightVector_HUD_0_7_1_Windows_x64` из Artifacts, распакуй и запускай `ED_FlightVector_HUD.exe`.

## Что важно после обновления

- Старый общий `calibration.json` больше не читается и не импортируется.
- Профили, сохранённые в `Profiles`, используются только при точном совпадении FID + ShipID + отпечатка комплектации. Они не подменяют профиль другого корабля.
- Если для текущего корабля профиля нет, начни новую калибровку через `Ctrl+Shift+F12` после распознавания корабля и почти полной остановки.
- Синтетический тест и DEMO-режим не заменяют реальный полётный тест.

Для предпросмотра нового вида без игры запусти `run_demo.bat`. Для локальной сборки EXE на Windows с Python 3.11 запусти `build_windows.bat`.
