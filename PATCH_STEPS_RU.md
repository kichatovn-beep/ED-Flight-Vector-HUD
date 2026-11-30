# Как применить патч 0.6 к GitHub-репозиторию

1. Закройте ED Flight Vector HUD.
2. Скачайте `ED_FlightVector_HUD_0_6_Universal_Patch.zip`.
3. Распакуйте архив **непосредственно в корень локального репозитория** `ED-Flight-Vector-HUD` и согласитесь заменить файлы. Архив уже содержит правильные относительные пути, включая скрытую папку `.github`.
4. В GitHub Desktop проверьте список изменений. Сделайте Commit с сообщением `Implement universal vector calibration 0.6`.
5. Нажмите Push origin.
6. Откройте вкладку Actions в GitHub. Workflow сначала выполнит 4 автоматических теста, затем соберёт EXE.
7. Скачайте артефакт `ED_FlightVector_HUD_Windows_x64` из завершённого запуска workflow.
8. Распакуйте архив и запустите EXE. `calibration.json` создаётся при первой калибровке рядом с EXE; не добавляйте его в Git.

В архиве заменяются `ed_flightvector_hud.py`, `.github/workflows/build-windows.yml`, `.gitignore`, `README_RU_EXE.md`; добавляются `README_0_6_RU.md`, `PATCH_STEPS_RU.md` и каталог `tests/`.

Патч содержит исходники и конфигурацию workflow, но не готовый EXE. EXE будет создан GitHub Actions на Windows.
