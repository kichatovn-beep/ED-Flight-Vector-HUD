# Изменения ED Flight Vector HUD 0.7.6

## Кнопка в панели задач Windows

- Убрана схема `overrideredirect(True)` для главного окна: она выводила окно из обычного управления Windows и мешала отображению в панели задач.
- Главное окно остаётся без заголовка и рамки: Win32-стили убирают `WS_CAPTION`, `WS_THICKFRAME`, `WS_SYSMENU`, `WS_MINIMIZEBOX` и `WS_MAXIMIZEBOX`.
- Устанавливается `WS_EX_APPWINDOW`; `WS_EX_TOOLWINDOW` снимается. Это должно дать обычную кнопку приложения в панели задач.
- Установлен постоянный AppUserModelID для группировки окна в Explorer.
- Добавлена отдельная иконка .ico для Tk-окна и ресурса EXE.
- `Ctrl+Shift+F8` теперь использует `iconify()`/`deiconify()` вместо `withdraw()`/`deiconify()`, чтобы сворачивание происходило в панель задач и кнопку можно было использовать для восстановления.
- В `--click-through` сохраняются APPWINDOW/LAYERED стили, а TOOLWINDOW больше не добавляется.

## Проверки и ограничения

Проверены Python syntax, unit-тесты управления стилями через fake Win32 API, переключение minimize/restore и Tk smoke test под Xvfb. Реальное появление кнопки на панели задач необходимо подтвердить на Windows 10/11 после сборки EXE: в Linux/Xvfb интерфейс Windows Explorer недоступен.
