# ED Flight Vector HUD 0.7.7 — исправление отрисовки окна Windows

## Исправлено

- В Win32-вызове `SetWindowPos` теперь явно объявлены `argtypes`/`restype`; HWND не обрезается до 32 бит на Windows x64.
- После изменения `GWL_STYLE` вызывается `SetWindowPos(..., SWP_FRAMECHANGED)`, чтобы Windows действительно применила borderless-рамку.
- Opacity для layered-окна устанавливается через `SetLayeredWindowAttributes` с байтовым alpha 0–255.
- Параметр opacity проверяется при загрузке: допустимый диапазон 0,70–1,00; ошибочные, NaN и слишком низкие старые значения не делают окно практически невидимым.
- Tk `-alpha` оставлен только для не-Windows платформ; на Windows используется один явный Win32-путь.
- Первый кадр рисуется сразу после инициализации.
- `ui_loop_debug.txt` теперь содержит `Taskbar style applied`, `Window style error` и `Window opacity`.
- Название ползунка изменено на «Непрозрачность окна (выше = чётче)».

## Не менялось

- Чтение телеметрии игры, алгоритм вектора и профили калибровки.
- Защита единственного экземпляра через Windows named mutex.
- Горячие клавиши и click-through.

## Проверка

Пакет проходит автоматические тесты и Linux GUI smoke-test. Реальную композицию DWM, Explorer taskbar и click-through на Windows 10/11 требуется подтвердить запуском собранного EXE на Windows.
