# ED Flight Vector HUD 0.6.3 — установка патча

1. Закрой все окна ED Flight Vector HUD.
2. Распакуй содержимое архива в корень локального репозитория `ED-Flight-Vector-HUD`, соглашаясь заменить файлы.
3. Не удаляй `%LOCALAPPDATA%\ED Flight Vector HUD\calibration.json` и настройки.
4. В GitHub Desktop создай commit: `Add tasklist fallback and process scan diagnostics 0.6.3`.
5. Нажми Push origin и дождись завершения GitHub Actions.
6. Скачай артефакт `ED_FlightVector_HUD_0_6_3_Windows_x64`.
7. Запусти игру и HUD. Если HUD снова не найдёт процесс, пришли `telemetry_debug.txt` рядом с EXE.

## Что проверяет 0.6.3

- перечисляет все PID `EliteDangerous64.exe` через Windows Toolhelp;
- независимо проверяет наличие процесса через системный `tasklist.exe`;
- пробует все найденные PID, а не только первый;
- отдельно записывает ошибки снимка процессов, поиска модуля и OpenProcess;
- сохраняет диагностический отчёт в `telemetry_debug.txt`.

Патч не меняет указатели телеметрии, калибровку, расчёт вектора или дизайн HUD.
