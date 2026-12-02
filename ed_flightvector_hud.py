#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ED Flight Vector HUD — read-only telemetry overlay for Elite Dangerous.

The cone displays an estimated inertial velocity vector in ship-body coordinates.
The scalar game Speed supplies magnitude only; calibrated acceleration changes the
world-space velocity state. Acceleration is never passed directly to the cone.
This is a reconstruction from community memory telemetry, not an official
three-axis velocity vector supplied by Frontier.
"""

from __future__ import annotations

import ctypes
import csv
import io
import subprocess
import json
import math
import os
import queue
import struct
import sys
import threading
import time
from datetime import datetime
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import xml.etree.ElementTree as ET

from ship_state import EliteFilesReader, ShipProfileManager

APP_NAME = "ED Flight Vector HUD"
APP_VERSION = "0.7.12-CLICKSAFE-ZEROBIAS-SHIP-MODULE"
ROTATION_MODEL_ID = "R_yaw_Y @ R_pitch_X @ R_roll_Z; body_to_world"
BODY_FRAME_CONVENTION = "X=right;Y=up;Z=forward"
# In a PyInstaller one-file build, resources are extracted to _MEIPASS,
# while user settings must live beside the EXE and survive application restarts.
if getattr(sys, "frozen", False):
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    APP_DIR = Path(sys.executable).resolve().parent
else:
    RESOURCE_DIR = Path(__file__).resolve().parent
    APP_DIR = RESOURCE_DIR
DEFAULT_OFFSETS = RESOURCE_DIR / "offsets_odyssey.json"
SETTINGS_FILE = APP_DIR / "settings.json"
# User data is stored outside the EXE directory so upgrades/rebuilds do not lose it.
LOCAL_DATA_ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
USER_DATA_DIR = LOCAL_DATA_ROOT / "ED Flight Vector HUD"
LOG_DIR = USER_DATA_DIR / "Logs"
STATE_LOG_FILE = LOG_DIR / "state_transitions.jsonl"
DEBUG_FILE = APP_DIR / "telemetry_debug.txt"
UI_DEBUG_FILE = APP_DIR / "ui_loop_debug.txt"
TASKBAR_ICON_FILE = RESOURCE_DIR / "ed_flightvector_hud.ico"
WINDOWS_APP_USER_MODEL_ID = "EDFlightVectorHUD.Desktop"

# The UI marks telemetry stale after 250 ms. Manual alignment uses a slightly
# wider window to tolerate one delayed frame, but never accepts old samples.
LIVE_SAMPLE_TIMEOUT_S = 0.25
ALIGNMENT_SAMPLE_MAX_AGE_S = 0.35
SINGLE_INSTANCE_MUTEX = r"Local\ED_Flight_Vector_HUD_Single_Instance"

def acquire_single_instance_mutex(kernel32=None, last_error_getter=None):
    """Return (acquired, keeper). A named mutex prevents overlapping HUD windows.

    `kernel32` and `last_error_getter` are injectable so the ownership logic can
    be tested off-Windows without creating a real desktop process.
    """
    if kernel32 is None:
        if os.name != "nt":
            return True, None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    create_mutex = kernel32.CreateMutexW
    close_handle = kernel32.CloseHandle
    try:
        create_mutex.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        create_mutex.restype = ctypes.c_void_p
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
    except (AttributeError, TypeError):
        # Fake API objects used by unit tests do not expose ctypes prototypes.
        pass

    if last_error_getter is None:
        last_error_getter = ctypes.get_last_error if os.name == "nt" else (lambda: 0)

    if os.name == "nt":
        ctypes.set_last_error(0)
    handle = create_mutex(None, False, SINGLE_INSTANCE_MUTEX)
    if not handle:
        error = last_error_getter()
        raise OSError(error, "Не удалось создать mutex единственного экземпляра HUD")

    ERROR_ALREADY_EXISTS = 183
    if last_error_getter() == ERROR_ALREADY_EXISTS:
        close_handle(handle)
        return False, None

    # Keep both the DLL object and handle alive until the main loop exits.
    return True, (kernel32, handle)


def release_single_instance_mutex(keeper):
    if not keeper:
        return
    kernel32, handle = keeper
    try:
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def set_windows_app_user_model_id(shell32=None):
    """Give Windows Explorer a stable taskbar grouping identity for this app."""
    if shell32 is None:
        if os.name != "nt":
            return False
        shell32 = ctypes.windll.shell32
    try:
        setter = shell32.SetCurrentProcessExplicitAppUserModelID
        try:
            setter.argtypes = [ctypes.c_wchar_p]
            setter.restype = ctypes.c_long
        except (AttributeError, TypeError):
            pass
        return int(setter(WINDOWS_APP_USER_MODEL_ID)) == 0
    except Exception:
        return False


def normalize_window_opacity(value, default=0.94, minimum=0.70):
    """Return a safe Tk/Win32 opacity value; reject corrupt/legacy near-zero values."""
    try:
        opacity = float(value)
    except (TypeError, ValueError, OverflowError):
        opacity = float(default)
    if not math.isfinite(opacity):
        opacity = float(default)
    return max(float(minimum), min(1.0, opacity))


def _set_ctypes_signature(function, argtypes, restype):
    """Set Win32 prototypes when given a real ctypes function; tolerate test doubles."""
    try:
        function.argtypes = argtypes
        function.restype = restype
    except (AttributeError, TypeError):
        pass


def apply_windows_taskbar_style(hwnd, user32=None, opacity=0.94, click_through=True,
                                taskbar_window=True):
    """Apply a borderless layered HWND with reliable mouse pass-through.

    Tk may return a widget HWND rather than the outer top-level HWND. Resolve
    GA_ROOT before changing styles. The main HUD uses APPWINDOW so it retains a
    taskbar button; auxiliary ship data uses TOOLWINDOW so it does not create a
    second taskbar button. WS_EX_TRANSPARENT on a layered window passes mouse
    hit-testing to the application underneath; WS_EX_NOACTIVATE prevents focus
    theft when click-through is temporarily disabled.
    """
    if user32 is None:
        if os.name != "nt":
            return False
        user32 = ctypes.WinDLL("user32", use_last_error=True)

    GWL_STYLE = -16
    GWL_EXSTYLE = -20
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_SYSMENU = 0x00080000
    WS_MINIMIZEBOX = 0x00020000
    WS_MAXIMIZEBOX = 0x00010000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_APPWINDOW = 0x00040000
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    LWA_ALPHA = 0x00000002
    GA_ROOT = 2
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020

    try:
        get_long = user32.GetWindowLongPtrW
        set_long = user32.SetWindowLongPtrW
        set_pos = user32.SetWindowPos
        set_layered = user32.SetLayeredWindowAttributes
        get_ancestor = getattr(user32, "GetAncestor", None)
        _set_ctypes_signature(get_long, [ctypes.c_void_p, ctypes.c_int], ctypes.c_ssize_t)
        _set_ctypes_signature(set_long, [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t], ctypes.c_ssize_t)
        _set_ctypes_signature(
            set_pos,
            [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
             ctypes.c_int, ctypes.c_int, ctypes.c_uint],
            ctypes.c_int,
        )
        _set_ctypes_signature(
            set_layered,
            [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ubyte, ctypes.c_uint],
            ctypes.c_int,
        )
        if get_ancestor is not None:
            _set_ctypes_signature(get_ancestor, [ctypes.c_void_p, ctypes.c_uint], ctypes.c_void_p)
            resolved = get_ancestor(hwnd, GA_ROOT)
            if resolved:
                hwnd = resolved

        style = int(get_long(hwnd, GWL_STYLE))
        style &= ~(WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX)
        set_long(hwnd, GWL_STYLE, style)

        ex_style = int(get_long(hwnd, GWL_EXSTYLE))
        ex_style &= ~(WS_EX_TOOLWINDOW | WS_EX_APPWINDOW | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
        ex_style |= WS_EX_LAYERED
        if taskbar_window:
            ex_style |= WS_EX_APPWINDOW
        else:
            ex_style |= WS_EX_TOOLWINDOW
        if click_through:
            ex_style |= WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        set_long(hwnd, GWL_EXSTYLE, ex_style)

        pos_ok = set_pos(
            hwnd, None, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        if not pos_ok:
            raise OSError(ctypes.get_last_error() if os.name == "nt" else 0,
                          "SetWindowPos failed while refreshing HUD window styles")

        # Read back the styles: Tk/the window manager can recreate or wrap an
        # HWND, so a successful SetWindowLongPtr return is not enough.
        actual_style = int(get_long(hwnd, GWL_STYLE))
        actual_ex_style = int(get_long(hwnd, GWL_EXSTYLE))
        if actual_style & WS_CAPTION:
            raise RuntimeError("WS_CAPTION remained set on the top-level HWND")
        if click_through and not (actual_ex_style & WS_EX_TRANSPARENT):
            raise RuntimeError("WS_EX_TRANSPARENT was not retained")
        if click_through and not (actual_ex_style & WS_EX_NOACTIVATE):
            raise RuntimeError("WS_EX_NOACTIVATE was not retained")
        if taskbar_window and not (actual_ex_style & WS_EX_APPWINDOW):
            raise RuntimeError("WS_EX_APPWINDOW was not retained")

        alpha_byte = int(round(normalize_window_opacity(opacity) * 255))
        if not set_layered(hwnd, 0, alpha_byte, LWA_ALPHA):
            raise OSError(ctypes.get_last_error() if os.name == "nt" else 0,
                          "SetLayeredWindowAttributes failed while setting HUD opacity")
        return True
    except Exception:
        return False


def write_debug_report(lines: list[str]):
    """Overwrite a compact diagnostic report beside the EXE; never write to the game."""
    try:
        DEBUG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass

DEFAULT_SETTINGS = {
    "alpha": 0.94,
    "poll_hz": 30,
    # Default working interpretation is radians; UI also exposes a degrees option.
    "angles_degrees": False,
    "rotation_unit": "radians",
    "click_through": True,
    # Ship/loadout information is an independent optional overlay window.
    "show_ship_panel": False,
}

# Coordinate convention used by the HUD:
# X = right (Sway), Y = up (Heave), Z = forward (Surge).
# Pointer values are based on the Odyssey section of Wagnard's community XML.


def load_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: Path, data):
    try:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception:
        return False


def save_json_atomic_verified(path: Path, data, validator=None):
    """Atomically save JSON, reopen it, and optionally validate the read-back value."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    payload = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        with path.open("r", encoding="utf-8") as stream:
            read_back = json.load(stream)
        if read_back != data:
            raise ValueError("Содержимое после повторного чтения отличается от записанного")
        if validator is not None and not validator(read_back):
            raise ValueError("Файл сохранён, но проверка структуры после чтения не пройдена")
        return read_back
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


class LifecycleStateLog:
    """Small JSONL audit trail for calibration/vector state transitions."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def write(self, event: str, *, calibration_state=None, vector_state=None, detail=""):
        record = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "event": event,
            "calibration_state": calibration_state,
            "vector_state": vector_state,
            "detail": str(detail)[:1200],
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
        except Exception:
            # State logging must never interrupt live telemetry or calibration.
            pass


def parse_offsets_json(path: Path) -> dict[str, list[int]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    fields = data.get("fields", data)
    wanted = ("Speed", "Sway", "Heave", "Surge", "Pitch", "Roll", "Yaw")
    result = {}
    for name in wanted:
        vals = fields.get(name)
        if not isinstance(vals, list) or len(vals) < 2:
            raise ValueError(f"В offset-файле отсутствует цепочка {name}")
        result[name] = [int(v, 16) if isinstance(v, str) else int(v) for v in vals]
    return result


def parse_offsets_xml(path: Path) -> dict[str, list[int]]:
    tree = ET.parse(path)
    root = tree.getroot()
    section = root.find("Odyssey")
    if section is None:
        raise ValueError("В XML не найден раздел <Odyssey>")
    wanted = ("Speed", "Sway", "Heave", "Surge", "Pitch", "Roll", "Yaw")
    result = {}
    for name in wanted:
        node = section.find(name)
        if node is None:
            raise ValueError(f"В XML отсутствует поле {name}")
        count = int(node.attrib.get("Offsets", "0"))
        values = []
        for i in range(count):
            key = f"Offset_{i}"
            if key not in node.attrib:
                raise ValueError(f"В {name} отсутствует {key}")
            values.append(int(node.attrib[key], 16))
        if len(values) < 2:
            raise ValueError(f"Некорректная цепочка указателей: {name}")
        result[name] = values
    return result


@dataclass
class TelemetrySample:
    speed: float
    sway: float
    heave: float
    surge: float
    pitch: float
    roll: float
    yaw: float
    timestamp: float
    source: str = "EliteDangerous64.exe"


class WindowsMemorySource:
    """Read-only Windows process memory reader. No memory writes are performed."""

    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    TH32CS_SNAPPROCESS = 0x00000002
    TH32CS_SNAPMODULE = 0x00000008
    TH32CS_SNAPMODULE32 = 0x00000010
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    def __init__(self, offsets: dict[str, list[int]]):
        if os.name != "nt":
            raise OSError("Прямое чтение телеметрии поддерживается только в Windows 64-bit")
        self.offsets = offsets
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_api()
        self.handle = None
        self.pid = None
        self.module_base = None
        self.last_scan = 0.0
        self.last_values: dict[str, float] = {}
        self.last_trace: dict[str, list[str]] = {}
        self.connection_status = "Поиск процесса EliteDangerous64.exe"
        self.last_error = ""
        self.last_pid = None
        self.last_module_base = None
        self.process_scan_report: list[str] = []
        self.process_candidates: list[tuple[int, str]] = []

    def _configure_api(self):
        k = self.kernel32
        k.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.Process32FirstW.restype = ctypes.c_int
        k.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.Process32NextW.restype = ctypes.c_int
        k.Module32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.Module32FirstW.restype = ctypes.c_int
        k.Module32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.Module32NextW.restype = ctypes.c_int
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.OpenProcess.restype = ctypes.c_void_p
        k.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        k.ReadProcessMemory.restype = ctypes.c_int
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        k.CloseHandle.restype = ctypes.c_int

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32), ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32), ("szExeFile", ctypes.c_wchar * 260),
        ]

    class MODULEENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32), ("th32ModuleID", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32), ("GlblcntUsage", ctypes.c_uint32),
            ("ProccntUsage", ctypes.c_uint32), ("modBaseAddr", ctypes.c_void_p),
            ("modBaseSize", ctypes.c_uint32), ("hModule", ctypes.c_void_p),
            ("szModule", ctypes.c_wchar * 256), ("szExePath", ctypes.c_wchar * 260),
        ]

    def close(self):
        if self.handle:
            self.kernel32.CloseHandle(self.handle)
        self.handle = None
        self.pid = None
        self.module_base = None

    def set_offsets(self, offsets):
        self.offsets = offsets
        self.close()

    @staticmethod
    def parse_tasklist_csv(output: str) -> list[int]:
        """Parse tasklist /FO CSV output and return matching game PIDs."""
        found = []
        try:
            rows = csv.reader(io.StringIO(output or ""))
            for row in rows:
                if len(row) < 2:
                    continue
                image_name = row[0].strip().strip('"').lower()
                if image_name != "elitedangerous64.exe":
                    continue
                pid_text = row[1].strip().replace(",", "")
                if pid_text.isdigit():
                    pid = int(pid_text)
                    if pid > 0 and pid not in found:
                        found.append(pid)
        except Exception:
            pass
        return found

    def _find_pids_toolhelp(self) -> tuple[list[int], list[str]]:
        """Enumerate all matching processes using the native Toolhelp API."""
        pids: list[int] = []
        report: list[str] = []
        ctypes.set_last_error(0)
        snap = self.kernel32.CreateToolhelp32Snapshot(self.TH32CS_SNAPPROCESS, 0)
        if snap == self.INVALID_HANDLE_VALUE or not snap:
            err = ctypes.get_last_error()
            report.append(f"Toolhelp snapshot: FAILED WinError {err}")
            return pids, report
        try:
            entry = self.PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ctypes.set_last_error(0)
            ok = self.kernel32.Process32FirstW(snap, ctypes.byref(entry))
            if not ok:
                report.append(f"Process32FirstW: FAILED WinError {ctypes.get_last_error()}")
                return pids, report
            seen = 0
            while ok:
                seen += 1
                image_name = str(entry.szExeFile).strip()
                if image_name.lower() == "elitedangerous64.exe":
                    pid = int(entry.th32ProcessID)
                    if pid > 0 and pid not in pids:
                        pids.append(pid)
                ok = self.kernel32.Process32NextW(snap, ctypes.byref(entry))
            err = ctypes.get_last_error()
            report.append(f"Toolhelp snapshot: OK; entries={seen}; matches={pids}; last_error={err}")
        finally:
            self.kernel32.CloseHandle(snap)
        return pids, report

    def _find_pids_tasklist(self) -> tuple[list[int], list[str]]:
        """Fallback enumerator using the Windows built-in tasklist command."""
        try:
            completed = subprocess.run(
                ["tasklist.exe", "/FI", "IMAGENAME eq EliteDangerous64.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=4, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
            )
            pids = self.parse_tasklist_csv(completed.stdout)
            stdout_summary = " | ".join(line.strip() for line in completed.stdout.splitlines() if line.strip())
            stderr_summary = " | ".join(line.strip() for line in completed.stderr.splitlines() if line.strip())
            report = [
                f"tasklist: exit={completed.returncode}; matches={pids}; stdout={stdout_summary[:400]!r}"
            ]
            if stderr_summary:
                report.append(f"tasklist stderr={stderr_summary[:300]!r}")
            return pids, report
        except Exception as exc:
            return [], [f"tasklist fallback: FAILED {type(exc).__name__}: {exc}"]

    def _find_pids(self) -> list[int]:
        """Combine native enumeration with tasklist fallback and retain diagnostics."""
        toolhelp_pids, toolhelp_report = self._find_pids_toolhelp()
        tasklist_pids, tasklist_report = self._find_pids_tasklist()
        ordered = []
        for pid in toolhelp_pids + tasklist_pids:
            if pid not in ordered:
                ordered.append(pid)
        self.process_scan_report = toolhelp_report + tasklist_report
        self.process_candidates = [(pid, "Toolhelp/tasklist") for pid in ordered]
        self.process_scan_report.append(f"Combined candidate PIDs: {ordered}")
        return ordered

    def _find_module_base(self, pid):
        flags = self.TH32CS_SNAPMODULE | self.TH32CS_SNAPMODULE32
        ctypes.set_last_error(0)
        snap = self.kernel32.CreateToolhelp32Snapshot(flags, pid)
        if snap == self.INVALID_HANDLE_VALUE or not snap:
            self.process_scan_report.append(
                f"Module snapshot PID {pid}: FAILED WinError {ctypes.get_last_error()}"
            )
            return None
        try:
            entry = self.MODULEENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ctypes.set_last_error(0)
            ok = self.kernel32.Module32FirstW(snap, ctypes.byref(entry))
            if not ok:
                self.process_scan_report.append(
                    f"Module32FirstW PID {pid}: FAILED WinError {ctypes.get_last_error()}"
                )
                return None
            while ok:
                if str(entry.szModule).lower() == "elitedangerous64.exe":
                    base = int(entry.modBaseAddr or 0)
                    self.process_scan_report.append(f"Module base PID {pid}: 0x{base:X}")
                    return base
                ok = self.kernel32.Module32NextW(snap, ctypes.byref(entry))
            self.process_scan_report.append(
                f"Module snapshot PID {pid}: executable module not present; last_error={ctypes.get_last_error()}"
            )
        finally:
            self.kernel32.CloseHandle(snap)
        return None

    def _connect(self):
        now = time.monotonic()
        # Retry continuously: HUD can start before the game or while it is loading.
        if now - self.last_scan < 0.5:
            return False
        self.last_scan = now
        self.close()
        candidate_pids = self._find_pids()
        if not candidate_pids:
            self.connection_status = "ОЖИДАНИЕ • процесс игры не найден"
            self.last_error = "Process enumeration returned no matching PID"
            return False

        failures = []
        for pid in candidate_pids:
            base = self._find_module_base(pid)
            if not base:
                failures.append(f"PID {pid}: module base unavailable")
                continue
            ctypes.set_last_error(0)
            handle = self.kernel32.OpenProcess(
                self.PROCESS_QUERY_INFORMATION | self.PROCESS_VM_READ, False, pid
            )
            if not handle:
                err = ctypes.get_last_error()
                failures.append(f"PID {pid}: OpenProcess WinError {err}")
                self.process_scan_report.append(failures[-1])
                continue
            self.pid, self.module_base, self.handle = pid, base, handle
            self.last_pid, self.last_module_base = pid, base
            self.connection_status = f"ИГРА НАЙДЕНА • ожидание телеметрии • PID {pid}"
            self.last_error = ""
            self.process_scan_report.append(f"Selected PID {pid}; module_base=0x{base:X}; OpenProcess=OK")
            return True

        self.connection_status = "ИГРА НАЙДЕНА • ошибка доступа/модуля"
        self.last_error = "; ".join(failures) or "No candidate process could be opened"
        self.process_scan_report.extend(failures)
        return False

    def _read(self, address: int, size: int) -> bytes:
        if not self.handle or address <= 0:
            raise RuntimeError("Процесс игры недоступен")
        buf = ctypes.create_string_buffer(size)
        read = ctypes.c_size_t(0)
        ok = self.kernel32.ReadProcessMemory(self.handle, ctypes.c_void_p(address), buf,
                                             size, ctypes.byref(read))
        if not ok or read.value != size:
            err = ctypes.get_last_error()
            raise RuntimeError(
                f"ReadProcessMemory: адрес 0x{address:X}, нужно {size} байт, "
                f"получено {read.value}; WinError {err}"
            )
        return buf.raw

    def _read_float(self, address: int) -> float:
        return struct.unpack("<f", self._read(address, 4))[0]

    def _read_pointer(self, address: int) -> int:
        return struct.unpack("<Q", self._read(address, 8))[0]

    def _read_chain(self, chain: list[int], field_name: str = "?") -> float:
        # Wagnard XML uses a normal multi-level pointer chain:
        # module_base + Offset_0, then dereference and add each following offset.
        # The final offset is also preceded by a dereference; it is the field offset
        # only after the pointer at the previous level has been read.
        if len(chain) < 2:
            raise ValueError(f"{field_name}: цепочка должна содержать минимум два смещения")
        address = self.module_base + chain[0]
        trace = [f"{field_name}: base+{chain[0]:X} = 0x{address:X}"]
        try:
            for index, offset in enumerate(chain[1:], start=1):
                pointer = self._read_pointer(address)
                if pointer < 0x10000 or pointer > 0x00007FFFFFFFFFFF:
                    raise RuntimeError(
                        f"{field_name}: невалидный указатель на шаге {index}; "
                        f"чтение из 0x{address:X} дало 0x{pointer:X}"
                    )
                next_address = pointer + offset
                trace.append(
                    f"step {index}: [0x{address:X}] -> 0x{pointer:X} + {offset:X} = 0x{next_address:X}"
                )
                address = next_address
            value = self._read_float(address)
            if not math.isfinite(value):
                raise RuntimeError(f"{field_name}: NaN/Inf по адресу 0x{address:X}")
            trace.append(f"float @ 0x{address:X} = {value:.8g}")
            self.last_trace[field_name] = trace
            self.last_values[field_name] = float(value)
            return float(value)
        except Exception as exc:
            trace.append(f"ERROR: {exc}")
            self.last_trace[field_name] = trace
            self.last_error = str(exc)
            raise

    def diagnostics(self) -> list[str]:
        lines = [
            f"ED Flight Vector HUD {APP_VERSION}",
            f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Process PID: {self.pid if self.pid is not None else self.last_pid}",
            f"Module base: {('0x%X' % (self.module_base or self.last_module_base)) if (self.module_base or self.last_module_base) else 'not found'}",
            "Offsets: " + json.dumps(self.offsets, ensure_ascii=False),
            f"Connection: {self.connection_status}",
            f"Last error: {self.last_error or 'none'}",
            "Process enumeration diagnostics:",
            *[f"  {item}" for item in self.process_scan_report[-20:]],
            "Raw telemetry values (read directly from process memory):",
        ]
        for name in ("Speed", "Sway", "Heave", "Surge", "Pitch", "Roll", "Yaw"):
            value = self.last_values.get(name)
            lines.append(f"  {name}: {value!r}")
            lines.extend(f"    {item}" for item in self.last_trace.get(name, []))
        return lines

    def read_sample(self) -> TelemetrySample | None:
        if not self.handle:
            if not self._connect():
                return None
        try:
            values = {name: self._read_chain(chain, name) for name, chain in self.offsets.items()}
            # Basic sanity guard against stale/wrong pointer chains.
            if values["Speed"] < 0 or values["Speed"] > 1.0e12:
                raise RuntimeError("Неправдоподобное значение скорости — проверь offsets")
            for axis in ("Sway", "Heave", "Surge"):
                if abs(values[axis]) > 500:
                    raise RuntimeError("Неправдоподобное значение ускорения — проверь offsets")
            self.connection_status = f"LIVE • PID {self.pid}"
            self.last_error = ""
            return TelemetrySample(
                speed=max(0.0, values["Speed"]),
                sway=values["Sway"], heave=values["Heave"], surge=values["Surge"],
                pitch=values["Pitch"], roll=values["Roll"], yaw=values["Yaw"],
                timestamp=time.monotonic(),
            )
        except Exception as exc:
            error_text = str(exc)
            self.last_error = error_text

            # A null pointer is not proof that EliteDangerous64.exe disappeared.
            # During startup/menu/ship loading, the telemetry root may not exist
            # yet. Keep the process handle and retry the chain on the next poll.
            # The previous implementation closed the handle here, causing a
            # reconnect/read-error loop and misleading connection status.
            if "невалидный указатель" in error_text and "дало 0x0" in error_text:
                self.connection_status = (
                    f"ОЖИДАНИЕ • игра найдена, телеметрия ещё не готова • PID {self.pid}"
                )
                return None

            # Other read errors may mean the process exited, the handle became
            # invalid, or offsets are stale. Drop the handle and re-detect safely.
            self.close()
            raise


# ---------- Universal vector reconstruction and self-calibration ----------

def mat_mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def mat_vec(m, v):
    return [sum(m[i][j] * v[j] for j in range(3)) for i in range(3)]


def mat_transpose(m):
    return [[m[j][i] for j in range(3)] for i in range(3)]


def rotation_matrix(yaw: float, pitch: float, roll: float, degrees=False):
    """Body-to-world rotation for body axes X=right, Y=up, Z=forward.

    Assumed Euler composition: R_yaw(+Y) @ R_pitch(+X) @ R_roll(+Z),
    i.e. roll about the nose axis is applied first, then pitch, then yaw.
    The source provides raw floats without a published unit annotation. The
    working default is radians; users can switch to degrees in Settings. The
    raw fields are documented as orientation, but game sign/order are still
    being validated against live X/Y/Z output captured by the diagnostics log.
    """
    if degrees:
        yaw, pitch, roll = map(math.radians, (yaw, pitch, roll))
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cr, sr = math.cos(roll), math.sin(roll)
    ry = [[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]]
    rx = [[1.0, 0.0, 0.0], [0.0, cp, sp], [0.0, -sp, cp]]
    rz = [[cr, -sr, 0.0], [sr, cr, 0.0], [0.0, 0.0, 1.0]]
    return mat_mul(mat_mul(ry, rx), rz)


def matrix_determinant3(matrix):
    """Return a 3x3 determinant; a valid rotation should have determinant +1."""
    return (
        matrix[0][0] * (matrix[1][1] * matrix[2][2] - matrix[1][2] * matrix[2][1])
        - matrix[0][1] * (matrix[1][0] * matrix[2][2] - matrix[1][2] * matrix[2][0])
        + matrix[0][2] * (matrix[1][0] * matrix[2][1] - matrix[1][1] * matrix[2][0])
    )


def rotation_matrix_quality(matrix):
    """Return orthogonality error and determinant for rotation diagnostics."""
    gram = mat_mul(mat_transpose(matrix), matrix)
    orthogonality_error = max(
        abs(gram[row][col] - (1.0 if row == col else 0.0))
        for row in range(3) for col in range(3)
    )
    return orthogonality_error, matrix_determinant3(matrix)


def _norm3(v):
    return math.sqrt(sum(x * x for x in v))


def velocity_cone_input(vector_result):
    """Return only a validated body-frame VELOCITY vector for cone rendering.

    Deliberately do not fall back to legacy component fields or acceleration
    values. If an estimator result does not explicitly carry velocity_body_mps,
    the cone must remain unavailable rather than display an acceleration vector.
    """
    if not isinstance(vector_result, dict) or not vector_result.get("valid", False):
        return None
    vector = vector_result.get("velocity_body_mps")
    if not isinstance(vector, (list, tuple)) or len(vector) != 3:
        return None
    try:
        values = tuple(float(value) for value in vector)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    # At (near) zero speed there is no meaningful travel direction to render.
    if math.sqrt(sum(value * value for value in values)) < 0.5:
        return None
    return values


def _dot3(a, b):
    return sum(float(a[i]) * float(b[i]) for i in range(3))


def _cross3(a, b):
    return [
        float(a[1]) * float(b[2]) - float(a[2]) * float(b[1]),
        float(a[2]) * float(b[0]) - float(a[0]) * float(b[2]),
        float(a[0]) * float(b[1]) - float(a[1]) * float(b[0]),
    ]


def _unit3(v):
    magnitude = _norm3(v)
    if magnitude <= 1e-9:
        return None
    return [float(component) / magnitude for component in v]


def velocity_cone_geometry(vector, center=(0.0, 0.0), *, base_radius=18.0,
                           length=42.0, segments=24, focal_length=145.0,
                           camera_distance=150.0):
    """Project a solid velocity cone from a fixed cockpit camera.

    Body axes are X=right, Y=up, Z=forward. The virtual camera sits behind
    the ship at negative Z and looks toward +Z. The cone base is at the ship
    reference point; its apex points along the body-frame velocity vector.
    Therefore +Z presents the base, a lateral vector presents the side, and
    -Z presents the apex.
    """
    if vector is None:
        return None
    try:
        if len(vector) != 3:
            return None
        vector = [float(component) for component in vector]
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(component) for component in vector):
        return None
    axis = _unit3(vector)
    magnitude = _norm3(vector)
    if axis is None or not math.isfinite(magnitude) or magnitude < 0.5:
        return None

    # Build a stable orthonormal ring basis perpendicular to the cone axis.
    reference = [0.0, 1.0, 0.0] if abs(axis[1]) < 0.90 else [1.0, 0.0, 0.0]
    u = _unit3(_cross3(reference, axis))
    if u is None:
        return None
    v = _cross3(axis, u)

    base_points_3d = []
    for index in range(max(8, int(segments))):
        angle = (2.0 * math.pi * index) / max(8, int(segments))
        base_points_3d.append([
            base_radius * (u[i] * math.cos(angle) + v[i] * math.sin(angle))
            for i in range(3)
        ])
    apex_3d = [axis[i] * length for i in range(3)]

    cx, cy = map(float, center)

    def project(point):
        denominator = max(camera_distance * 0.25, camera_distance + point[2])
        scale = focal_length / denominator
        return (cx + point[0] * scale, cy - point[1] * scale)

    base_points_2d = [project(point) for point in base_points_3d]
    apex_2d = project(apex_3d)

    # Cross-section rings and generators make the cone volume visible from
    # the forward (+Z) hemisphere too. A filled base disk alone looks like
    # a flat circle and hides the apex offset whenever Z is positive.
    ring_fractions = (0.25, 0.50, 0.75)
    rings_3d = []
    rings_2d = []
    for fraction in ring_fractions:
        ring_3d = [
            [axis[i] * length * fraction + point[i] * (1.0 - fraction)
             for i in range(3)]
            for point in base_points_3d
        ]
        rings_3d.append(tuple(tuple(point) for point in ring_3d))
        rings_2d.append(tuple(project(point) for point in ring_3d))
    generator_indices = tuple(range(0, len(base_points_3d), max(1, len(base_points_3d) // 8)))

    # Visible side facets: camera is on the -Z side, so outward normals
    # facing negative Z are the front-facing surfaces. Wireframe rings and
    # generators are drawn independently of this test, so the cone remains
    # three-dimensional when its base faces the cockpit camera.
    faces = []
    for index in range(len(base_points_3d)):
        p1 = base_points_3d[index]
        p2 = base_points_3d[(index + 1) % len(base_points_3d)]
        edge1 = [p1[i] - apex_3d[i] for i in range(3)]
        edge2 = [p2[i] - apex_3d[i] for i in range(3)]
        normal = _cross3(edge1, edge2)
        if normal[2] < -1e-8:
            avg_depth = (apex_3d[2] + p1[2] + p2[2]) / 3.0
            faces.append({
                "index": index,
                "points": (apex_2d, base_points_2d[index], base_points_2d[(index + 1) % len(base_points_2d)]),
                "depth": avg_depth,
                "normal": tuple(normal),
            })
    # Draw far facets first and the near facets last.
    faces.sort(key=lambda face: face["depth"], reverse=True)

    if axis[2] >= 0.92:
        view_mode = "BASE"
    elif axis[2] <= -0.92:
        view_mode = "APEX"
    elif abs(axis[2]) <= 0.25:
        view_mode = "SIDE"
    else:
        view_mode = "OBLIQUE"

    return {
        "axis": tuple(axis),
        "magnitude": magnitude,
        "base_points_3d": tuple(tuple(point) for point in base_points_3d),
        "base_points_2d": tuple(base_points_2d),
        "rings_3d": tuple(rings_3d),
        "rings_2d": tuple(rings_2d),
        "ring_fractions": ring_fractions,
        "generator_indices": generator_indices,
        "apex_3d": tuple(apex_3d),
        "apex_2d": apex_2d,
        "faces": tuple(faces),
        "base_visible": axis[2] > 1e-6,
        "apex_visible": axis[2] <= 1e-6,
        "view_mode": view_mode,
    }


def rotation_unit_from_settings(settings: dict) -> str:
    """Keep an explicit 0.7.2 unit choice; legacy 0.7.1 defaults to radians."""
    unit = settings.get("rotation_unit")
    return unit if unit in ("radians", "degrees") else "radians"


def attitude_degrees(sample: TelemetrySample, angles_degrees: bool = False) -> tuple[float, float, float]:
    """Return Pitch/Roll/Yaw as degrees for display without changing stored raw values."""
    values = (float(sample.pitch), float(sample.roll), float(sample.yaw))
    return values if angles_degrees else tuple(math.degrees(value) for value in values)


def attitude_readout(sample: TelemetrySample, angles_degrees: bool = False) -> str:
    """Keep incoming P/R/Y visible and show a degree interpretation second."""
    pitch, roll, yaw = map(float, (sample.pitch, sample.roll, sample.yaw))
    if angles_degrees:
        return f"ATT RAW°  P {pitch:+.1f}  R {roll:+.1f}  Y {yaw:+.1f}"
    p_deg, r_deg, y_deg = attitude_degrees(sample, False)
    return (f"ATT RAW  P {pitch:+.3f}  R {roll:+.3f}  Y {yaw:+.3f}"
            f"  |  DEG* {p_deg:+.0f}/{r_deg:+.0f}/{y_deg:+.0f}")


def _local_acceleration(sample: TelemetrySample, gains: dict[str, float]):
    """Convert signed raw ship-axis telemetry to calibrated body acceleration (m/s²)."""
    surge_gain = gains["surge_forward"] if sample.surge >= 0.0 else gains["surge_reverse"]
    return [
        sample.sway * gains["sway_symmetric"],
        sample.heave * gains["heave_symmetric"],
        sample.surge * surge_gain,
    ]


def _world_acceleration(sample: TelemetrySample, gains: dict[str, float], angles_degrees=False):
    body_accel = _local_acceleration(sample, gains)
    body_to_world = rotation_matrix(sample.yaw, sample.pitch, sample.roll, angles_degrees)
    return mat_vec(body_to_world, body_accel)


def _trapezoid_world_acceleration(previous: TelemetrySample, current: TelemetrySample,
                                  gains: dict[str, float], angles_degrees=False):
    """Average world-frame acceleration at the interval endpoints."""
    a0 = _world_acceleration(previous, gains, angles_degrees)
    a1 = _world_acceleration(current, gains, angles_degrees)
    return [(a0[i] + a1[i]) * 0.5 for i in range(3)]


def _angle_delta(a, b):
    return (a - b + 180.0) % 360.0 - 180.0


def _solve_linear_system(matrix, rhs):
    """Small Gauss-Jordan solver (4x4); keeps the EXE dependency-free."""
    n = len(rhs)
    work = [list(map(float, matrix[i])) + [float(rhs[i])] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda row: abs(work[row][col]))
        if abs(work[pivot][col]) < 1e-12:
            raise ArithmeticError("Матрица калибровки вырождена")
        work[col], work[pivot] = work[pivot], work[col]
        divisor = work[col][col]
        work[col] = [value / divisor for value in work[col]]
        for row in range(n):
            if row == col:
                continue
            factor = work[row][col]
            if factor:
                work[row] = [work[row][j] - factor * work[col][j] for j in range(n + 1)]
    return [work[i][-1] for i in range(n)]


def fit_universal_calibration(samples: list[TelemetrySample], angles_degrees=False):
    """Fit current ship/build acceleration scales from a controlled zero-speed run.

    Memory channels are treated as raw signed telemetry values, not assumed to be
    physical G. Four live scales are identified from the observed Speed magnitude:
    forward Surge, reverse Surge, symmetric Sway, and symmetric Heave.
    """
    if len(samples) < 100:
        raise ValueError("Недостаточно телеметрии: нужно не менее 100 измерений")
    if samples[0].speed > 0.75:
        raise ValueError("Калибровка должна начинаться практически с нулевой скорости (до 0,75 м/с)")

    coverage = {"Surge+": 0.0, "Surge−": 0.0, "Sway+": 0.0,
                "Sway−": 0.0, "Heave+": 0.0, "Heave−": 0.0}
    max_gap = 0.0
    initial = samples[0]
    max_angle_excursion = 0.0
    for sample in samples:
        for name in ("pitch", "roll", "yaw"):
            delta = abs(_angle_delta(getattr(sample, name), getattr(initial, name)))
            max_angle_excursion = max(max_angle_excursion, delta)
    if max_angle_excursion > 10.0:
        raise ValueError(
            f"Во время калибровки корабль заметно поворачивался ({max_angle_excursion:.1f}°). "
            "Повторите тест, удерживая нос примерно в одном направлении."
        )

    for previous, current in zip(samples, samples[1:]):
        dt = current.timestamp - previous.timestamp
        if dt <= 0:
            continue
        max_gap = max(max_gap, dt)
        if dt > 0.25:
            raise ValueError(
                f"В записи есть разрыв {dt:.2f} с. Нужна непрерывная калибровка без переключения окон/потери телеметрии."
            )
        values = (current.surge, current.sway, current.heave)
        names = (("Surge+", "Surge−"), ("Sway+", "Sway−"), ("Heave+", "Heave−"))
        for axis_index, value in enumerate(values):
            other_values = [abs(values[j]) for j in range(3) if j != axis_index]
            if abs(value) >= 0.20 and max(other_values) < 0.10:
                coverage[names[axis_index][0 if value > 0 else 1]] += dt

    short = [name for name, seconds in coverage.items() if seconds < 0.30]
    if short:
        details = ", ".join(f"{name}: {coverage[name]:.1f} с" for name in short)
        raise ValueError(
            "Не все направления получили отдельный тест (нужно хотя бы 0,3 с чистого импульса на каждое): " + details
        )

    speeds = [max(0.0, float(sample.speed)) for sample in samples]

    def simulate(gains, return_vector=False):
        forward, reverse, sway_gain, heave_gain = gains
        velocity = [0.0, 0.0, 0.0]
        predicted = [0.0]
        gains_dict = {
            "surge_forward": forward,
            "surge_reverse": reverse,
            "sway_symmetric": sway_gain,
            "heave_symmetric": heave_gain,
        }
        previous = samples[0]
        for current in samples[1:]:
            dt = current.timestamp - previous.timestamp
            if dt <= 0:
                predicted.append(_norm3(velocity))
                previous = current
                continue
            # Trapezoidal integration reduces one-sample phase lag at ~20–30 Hz.
            world_accel = _trapezoid_world_acceleration(
                previous, current, gains_dict, angles_degrees
            )
            for axis in range(3):
                velocity[axis] += world_accel[axis] * dt
            predicted.append(_norm3(velocity))
            previous = current
        if return_vector:
            # A final magnitude correction removes the sub-m/s integration residual
            # but does not change the reconstructed direction.
            target = speeds[-1]
            mag = _norm3(velocity)
            if target <= 0.5:
                velocity = [0.0, 0.0, 0.0]
            elif mag > 1e-6:
                velocity = [component * target / mag for component in velocity]
            return predicted, velocity
        return predicted

    def residuals(gains):
        predicted = simulate(gains)
        return [target - estimate for target, estimate in zip(speeds, predicted)]

    def robust_cost(residual):
        # Huber loss: ordinary samples dominate; isolated telemetry spikes are clipped.
        threshold = 2.0
        total = 0.0
        for value in residual:
            absolute = abs(value)
            total += 0.5 * value * value if absolute <= threshold else threshold * (absolute - 0.5 * threshold)
        return total

    params = [45.0, 30.0, 30.0, 30.0]
    damping = 1e-3
    for _iteration in range(35):
        residual = residuals(params)
        old_cost = robust_cost(residual)
        count, dimensions = len(residual), 4
        jacobian = [[0.0] * dimensions for _ in range(count)]
        for column in range(dimensions):
            step = max(0.05, abs(params[column]) * 0.002)
            plus = params.copy()
            minus = params.copy()
            plus[column] += step
            minus[column] -= step
            rp = residuals(plus)
            rm = residuals(minus)
            for row in range(count):
                jacobian[row][column] = (rp[row] - rm[row]) / (2.0 * step)

        normal = [[0.0] * dimensions for _ in range(dimensions)]
        gradient = [0.0] * dimensions
        for row, value in enumerate(residual):
            absolute = abs(value)
            weight = 1.0 if absolute <= 2.0 else 2.0 / absolute
            for j in range(dimensions):
                gradient[j] += weight * jacobian[row][j] * value
                for k in range(dimensions):
                    normal[j][k] += weight * jacobian[row][j] * jacobian[row][k]
        for j in range(dimensions):
            normal[j][j] += damping * max(1.0, normal[j][j])
        try:
            delta = _solve_linear_system(normal, [-value for value in gradient])
        except ArithmeticError:
            break
        delta = [max(-0.45 * params[j], min(0.45 * params[j], delta[j])) for j in range(dimensions)]
        candidate = [max(1.0, min(2000.0, params[j] + delta[j])) for j in range(dimensions)]
        new_cost = robust_cost(residuals(candidate))
        if new_cost < old_cost:
            params = candidate
            damping = max(1e-8, damping * 0.3)
            if max(abs(value) for value in delta) < 1e-4:
                break
        else:
            damping = min(1e8, damping * 10.0)

    final_residual = residuals(params)
    mae = sum(abs(value) for value in final_residual) / len(final_residual)
    rmse = math.sqrt(sum(value * value for value in final_residual) / len(final_residual))
    max_error = max(abs(value) for value in final_residual)
    p95_error = sorted(abs(value) for value in final_residual)[int(0.95 * (len(final_residual) - 1))]
    max_speed = max(speeds)
    allowed_rmse = max(1.5, max_speed * 0.02)
    if not all(math.isfinite(value) and 1.0 <= value <= 2000.0 for value in params):
        raise ValueError("Модель получила неправдоподобные коэффициенты; повторите калибровку")
    if rmse > allowed_rmse:
        raise ValueError(
            f"Калибровка не сошлась: RMSE {rmse:.2f} м/с (предел {allowed_rmse:.2f}). "
            "Проверьте чистоту отдельных импульсов и повторите тест."
        )

    predicted, final_vector = simulate(params, return_vector=True)
    profile = {
        "schema_version": 2,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model": "universal_trapezoid_raw_acceleration_scale",
        "gains_mps2_per_raw": {
            "surge_forward": params[0],
            "surge_reverse": params[1],
            "sway_symmetric": params[2],
            "heave_symmetric": params[3],
        },
        "metrics": {
            "samples": len(samples),
            "duration_s": samples[-1].timestamp - samples[0].timestamp,
            "mae_mps": mae,
            "rmse_mps": rmse,
            "p95_error_mps": p95_error,
            "max_error_mps": max_error,
            "max_sample_gap_s": max_gap,
            "axis_coverage_s": coverage,
        },
        "note": "Калибровка автоматически подстраивается под текущий корабль и текущую конфигурацию. Повторите после смены корабля или силовой установки.",
        "rotation_model": "provisional_yaw_pitch_roll_body_to_world",
    }
    return profile, final_vector


class VectorEstimator:
    """Estimate local ship velocity using per-current-build gains learned in-game."""

    def __init__(self, calibration=None, angles_degrees=False):
        self.angles_degrees = angles_degrees
        self.calibration = self._valid_profile(calibration)
        self.v_world = None
        self.last_time = None
        self.last_speed = 0.0
        self.last_sample = None
        self.direction_state = "КАЛИБРОВКА НЕ ВЫПОЛНЕНА"
        self.drift_pct = 0.0
        self.confidence = 0.0
        self.last_diagnostics = {}
        self.alignment_count = 0
        self.alignment_timestamp = None
        self.alignment_speed = None
        # Elite's motion telemetry exposes G-force channels, which can contain
        # a stationary specific-force/gravity baseline. Learn that baseline
        # from a short no-thrust, near-zero-speed period before integrating.
        self.zero_bias_world_mps2 = None
        self.zero_bias_body_mps2 = None
        self.zero_bias_reference_sample = None
        self.zero_bias_samples = []
        self.zero_bias_ready = False
        self.zero_bias_capture_duration_s = 1.0
        self.zero_bias_min_samples = 20
        self.zero_bias_state = "NOT_CAPTURED"
        self.zero_bias_spread_mps2 = None

    def _reset_zero_bias_capture(self):
        self.zero_bias_world_mps2 = None
        self.zero_bias_body_mps2 = None
        self.zero_bias_reference_sample = None
        self.zero_bias_samples = []
        self.zero_bias_ready = False
        self.zero_bias_state = "NOT_CAPTURED"
        self.zero_bias_spread_mps2 = None

    def _capture_zero_bias_sample(self, sample):
        """Capture stationary body acceleration and express its bias in world axes.

        This prevents a constant G-force baseline from being integrated for
        tens of seconds as if it were real translational acceleration.
        The ship must remain nearly stopped and keep attitude steady for 1 s.
        """
        gains = self.calibration["gains_mps2_per_raw"]
        body_accel = _local_acceleration(sample, gains)
        reference = self.zero_bias_reference_sample
        if reference is None:
            self.zero_bias_reference_sample = sample
            self.zero_bias_samples = [(float(sample.timestamp), body_accel)]
            self.zero_bias_state = "CAPTURING"
            return False

        elapsed = float(sample.timestamp) - float(self.zero_bias_samples[0][0])
        sample_gap = float(sample.timestamp) - float(self.zero_bias_samples[-1][0])
        attitude_now = attitude_degrees(sample, self.angles_degrees)
        attitude_ref = attitude_degrees(reference, self.angles_degrees)
        attitude_excursion = max(abs(_angle_delta(now, ref))
                                 for now, ref in zip(attitude_now, attitude_ref))
        if elapsed < 0.0 or sample_gap < 0.0 or sample_gap > 0.30 or attitude_excursion > 2.0:
            # Restart the stillness window rather than mixing incompatible
            # body frames or integrating across a telemetry gap.
            self.zero_bias_reference_sample = sample
            self.zero_bias_samples = [(float(sample.timestamp), body_accel)]
            self.zero_bias_state = "CAPTURING"
            return False

        self.zero_bias_samples.append((float(sample.timestamp), body_accel))
        # Bound memory if a very low polling rate makes the window unusually long.
        self.zero_bias_samples = self.zero_bias_samples[-120:]
        elapsed = self.zero_bias_samples[-1][0] - self.zero_bias_samples[0][0]
        if len(self.zero_bias_samples) < self.zero_bias_min_samples or elapsed < self.zero_bias_capture_duration_s:
            self.zero_bias_state = "CAPTURING"
            return False

        medians = []
        spreads = []
        for axis in range(3):
            values = sorted(item[1][axis] for item in self.zero_bias_samples)
            middle = len(values) // 2
            median = (values[middle] if len(values) % 2 else
                      (values[middle - 1] + values[middle]) * 0.5)
            deviations = sorted(abs(value - median) for value in values)
            p95 = deviations[min(len(deviations) - 1, int(0.95 * (len(deviations) - 1)))]
            medians.append(median)
            spreads.append(p95)
        self.zero_bias_spread_mps2 = max(spreads)
        if self.zero_bias_spread_mps2 > 2.5:
            # Inputs are not quiet enough to call this a stationary baseline.
            # Slide the window forward and continue collecting.
            self.zero_bias_samples = self.zero_bias_samples[-self.zero_bias_min_samples:]
            self.zero_bias_state = "UNSTABLE"
            return False

        self.zero_bias_body_mps2 = medians
        ref_matrix = rotation_matrix(reference.yaw, reference.pitch, reference.roll, self.angles_degrees)
        self.zero_bias_world_mps2 = mat_vec(ref_matrix, medians)
        self.zero_bias_ready = True
        self.zero_bias_state = "READY"
        return True

    @staticmethod
    def _valid_profile(profile):
        if not isinstance(profile, dict):
            return None
        if profile.get("schema_version") != 2:
            return None
        gains = profile.get("gains_mps2_per_raw", {})
        keys = ("surge_forward", "surge_reverse", "sway_symmetric", "heave_symmetric")
        try:
            values = [float(gains[key]) for key in keys]
        except (KeyError, TypeError, ValueError):
            return None
        if not all(math.isfinite(value) and 1.0 <= value <= 2000.0 for value in values):
            return None
        return profile

    @property
    def calibrated(self):
        return self.calibration is not None

    def set_calibration(self, profile, final_vector=None, last_sample=None):
        """Activate a validated profile; return True only when the estimator accepts it."""
        validated = self._valid_profile(profile)
        if validated is None:
            self.calibration = None
            self.reset()
            return False
        vector = None
        if final_vector is not None:
            try:
                candidate = [float(value) for value in final_vector]
            except (TypeError, ValueError):
                return False
            if len(candidate) != 3 or not all(math.isfinite(value) for value in candidate):
                return False
            vector = candidate
        self.calibration = validated
        self._reset_zero_bias_capture()
        self.v_world = vector
        if vector is not None:
            # This path is used only when the six-axis calibration routine has
            # supplied its integrated final velocity seed. Calibration itself
            # begins from a verified near-zero/no-thrust condition.
            self.zero_bias_body_mps2 = [0.0, 0.0, 0.0]
            self.zero_bias_world_mps2 = [0.0, 0.0, 0.0]
            self.zero_bias_ready = True
            self.zero_bias_state = "CALIBRATION_SEED"
        self.last_time = last_sample.timestamp if last_sample is not None else None
        self.last_speed = last_sample.speed if last_sample is not None else 0.0
        self.last_sample = last_sample
        self.direction_state = "КАЛИБРОВКА ГОТОВА" if self.v_world is not None else "НАПРАВЛЕНИЕ НЕ ИЗВЕСТНО • F10"
        self.drift_pct = 0.0
        self.confidence = 100.0 if self.v_world is not None else 0.0
        if self.v_world is not None:
            self.alignment_count += 1
            self.alignment_timestamp = self.last_time
            self.alignment_speed = self.last_speed
        return self.calibration is not None

    def reset(self):
        self.v_world = None
        self.last_time = None
        self.last_speed = 0.0
        self.direction_state = "НАПРАВЛЕНИЕ НЕ ИЗВЕСТНО • F10"
        self.drift_pct = 0.0
        self.confidence = 0.0
        self.last_diagnostics = {}
        self.alignment_timestamp = None
        self.alignment_speed = None
        self._reset_zero_bias_capture()

    def _record_diagnostics(self, sample, *, previous_sample=None, dt=None, body_acceleration=None,
                            world_acceleration=None, world_velocity_before_update=None,
                            world_velocity_pre_constraint=None, predicted_speed=None, speed_scale=None,
                            measured_speed_delta_mps=None, acceleration_parallel_mps2=None,
                            acceleration_transverse_mps2=None, velocity_direction_delta_deg=None,
                            world_acceleration_raw=None, state=None):
        """Capture every intermediate needed to audit world-to-body velocity math.

        Euler angle rates are finite differences of the orientation channels. They
        are diagnostics only, not a claim that these derivatives equal body angular
        velocity for arbitrary combined-axis rotations.
        """
        matrix = rotation_matrix(sample.yaw, sample.pitch, sample.roll, self.angles_degrees)
        orthogonality_error, determinant = rotation_matrix_quality(matrix)
        world_velocity = list(self.v_world) if self.v_world is not None else None
        local_velocity = (
            mat_vec(mat_transpose(matrix), world_velocity)
            if world_velocity is not None else None
        )
        cone_geometry = velocity_cone_geometry(local_velocity, center=(0.0, 0.0)) if local_velocity is not None else None
        cone_axis = cone_geometry.get("axis") if cone_geometry else None
        p_deg, r_deg, y_deg = attitude_degrees(sample, self.angles_degrees)
        angle_deltas = (None, None, None)
        angle_rates = (None, None, None)
        if previous_sample is not None and dt is not None and dt > 1e-6:
            prev_p, prev_r, prev_y = attitude_degrees(previous_sample, self.angles_degrees)
            angle_deltas = tuple(
                (current - previous + 180.0) % 360.0 - 180.0
                for current, previous in zip((p_deg, r_deg, y_deg), (prev_p, prev_r, prev_y))
            )
            angle_rates = tuple(value / dt for value in angle_deltas)
        self.last_diagnostics = {
            "sample_timestamp": float(sample.timestamp),
            "dt_s": dt,
            "rotation_unit": "degrees" if self.angles_degrees else "radians",
            "rotation_model": ROTATION_MODEL_ID,
            "body_frame_convention": BODY_FRAME_CONVENTION,
            "pitch_deg": p_deg,
            "roll_deg": r_deg,
            "yaw_deg": y_deg,
            "orientation_delta_pitch_deg": angle_deltas[0],
            "orientation_delta_roll_deg": angle_deltas[1],
            "orientation_delta_yaw_deg": angle_deltas[2],
            "euler_coordinate_rate_pitch_deg_s": angle_rates[0],
            "euler_coordinate_rate_roll_deg_s": angle_rates[1],
            "euler_coordinate_rate_yaw_deg_s": angle_rates[2],
            "rotation_matrix": matrix,
            "matrix_orthogonality_error": orthogonality_error,
            "matrix_determinant": determinant,
            "body_acceleration": list(body_acceleration) if body_acceleration is not None else None,
            "world_acceleration_raw": list(world_acceleration_raw) if world_acceleration_raw is not None else None,
            "world_acceleration": list(world_acceleration) if world_acceleration is not None else None,
            "world_acceleration_bias": list(self.zero_bias_world_mps2) if self.zero_bias_world_mps2 is not None else None,
            "zero_bias_body_mps2": list(self.zero_bias_body_mps2) if self.zero_bias_body_mps2 is not None else None,
            "zero_bias_ready": self.zero_bias_ready,
            "zero_bias_state": self.zero_bias_state,
            "zero_bias_samples": len(self.zero_bias_samples),
            "zero_bias_duration_s": (
                self.zero_bias_samples[-1][0] - self.zero_bias_samples[0][0]
                if len(self.zero_bias_samples) > 1 else 0.0
            ),
            "zero_bias_spread_mps2": self.zero_bias_spread_mps2,
            "world_velocity_pre_constraint": (
                list(world_velocity_pre_constraint)
                if world_velocity_pre_constraint is not None else None
            ),
            "predicted_speed_pre_constraint": predicted_speed,
            "speed_constraint_scale": speed_scale,
            "world_velocity": world_velocity,
            "body_velocity": local_velocity,
            "body_velocity_speed": _norm3(local_velocity) if local_velocity is not None else None,
            "cone_axis_body": list(cone_axis) if cone_axis is not None else None,
            "cone_view_mode": cone_geometry.get("view_mode", "NO_VECTOR") if cone_geometry else "NO_VECTOR",
            "speed_magnitude_error_mps": (
                abs(_norm3(local_velocity) - sample.speed) if local_velocity is not None else None
            ),
            "velocity_vector_kind": "INERTIAL_VELOCITY_ESTIMATE",
            "cone_input_kind": "BODY_FRAME_VELOCITY_ONLY",
            "world_velocity_before_update": (
                list(world_velocity_before_update) if world_velocity_before_update is not None else None
            ),
            "measured_speed_delta_mps": measured_speed_delta_mps,
            "acceleration_parallel_to_velocity_mps2": acceleration_parallel_mps2,
            "acceleration_transverse_to_velocity_mps2": acceleration_transverse_mps2,
            "velocity_direction_delta_deg": velocity_direction_delta_deg,
            "alignment_count": self.alignment_count,
            "alignment_timestamp": self.alignment_timestamp,
            "alignment_speed_mps": self.alignment_speed,
            "estimator_state": state or self.direction_state,
            "estimator_valid": bool(local_velocity is not None and self.calibrated and self.zero_bias_ready),
            "speed_fit_pct": self.confidence,
            "speed_fit_error_pct_pre_constraint": self.drift_pct,
        }

    def align_to_ship(self, sample: TelemetrySample | None, *, allow_moving=False):
        """Seed velocity tracking at rest; moving alignment is explicit and opt-in.

        The ordinary HUD hotkey must never infer velocity direction from the nose
        while Speed is non-zero. A scalar Speed value has no direction. The
        allow_moving=True path exists only for controlled demos/tests where the
        caller explicitly guarantees that nose and travel direction coincide.
        """
        if not self.calibrated or sample is None:
            self.reset()
            return False
        if sample.speed > 0.5 and not allow_moving:
            self.direction_state = "НА СКОРОСТИ НАПРАВЛЕНИЕ НЕИЗВЕСТНО • НУЖЕН СТАРТ ИЗ ПОКОЯ"
            return False
        if sample.speed <= 0.5:
            self.v_world = [0.0, 0.0, 0.0]
            self.direction_state = "НУЛЕВАЯ СКОРОСТЬ • ОТСЛЕЖИВАНИЕ ИЗ ПОКОЯ"
        else:
            matrix = rotation_matrix(sample.yaw, sample.pitch, sample.roll, self.angles_degrees)
            self.v_world = mat_vec(matrix, [0.0, 0.0, sample.speed])
            self.zero_bias_body_mps2 = [0.0, 0.0, 0.0]
            self.zero_bias_world_mps2 = [0.0, 0.0, 0.0]
            self.zero_bias_ready = True
            self.zero_bias_state = "EXPLICIT_MOVING_TEST_SEED"
            self.direction_state = "НАЧАЛЬНЫЙ ВЕКТОР ПРИНЯТ ПО ОСИ НОСА (ЯВНОЕ ДОПУЩЕНИЕ)"
        self.last_time = sample.timestamp
        self.last_speed = sample.speed
        self.last_sample = sample
        self.confidence = 35.0 if sample.speed > 0.5 else 100.0
        self.alignment_count += 1
        self.alignment_timestamp = sample.timestamp
        self.alignment_speed = sample.speed
        self._record_diagnostics(sample, dt=0.0, state=self.direction_state)
        return True

    def update(self, sample: TelemetrySample):
        """Estimate inertial velocity, then express it in the current ship-body frame.

        Acceleration is integrated as a derivative of world velocity. The scalar
        Speed channel corrects magnitude only; it cannot set direction. The cone
        receives only velocity_body_mps, never acceleration_body_mps2.
        """
        speed = max(0.0, float(sample.speed))
        previous_sample = self.last_sample
        dt = None
        body_acceleration = None
        world_acceleration = None
        world_acceleration_raw = None
        world_velocity_before_update = list(self.v_world) if self.v_world is not None else None
        world_velocity_pre_constraint = list(self.v_world) if self.v_world is not None else None
        measured_speed_delta_mps = speed - self.last_speed if self.v_world is not None else None
        acceleration_parallel_mps2 = None
        acceleration_transverse_mps2 = None
        velocity_direction_delta_deg = None
        predicted_speed = None
        speed_scale = None

        if not self.calibrated:
            self.last_sample = sample
            self.last_speed = speed
            self._record_diagnostics(sample, previous_sample=previous_sample, state="КАЛИБРОВКА НЕ ВЫПОЛНЕНА")
            return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                    "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                    "velocity_body_mps": None, "velocity_world_mps": None,
                    "acceleration_body_mps2": None,
                    "state": "КАЛИБРОВКА НЕ ВЫПОЛНЕНА • CTRL+SHIFT+F12"}

        # Do not begin inertial integration until a stationary acceleration
        # baseline has been captured. A constant Heave/Sway/Surge G-force bias
        # otherwise accumulates into a completely fictitious velocity vector.
        if not self.zero_bias_ready:
            if speed > 0.5:
                self._reset_zero_bias_capture()
                self.v_world = None
                self.last_time = float(sample.timestamp)
                self.last_sample = sample
                self.last_speed = speed
                self.direction_state = "НУЖНА НУЛЕВАЯ БАЗА • ОСТАНОВИСЬ НА 1 СЕКУНДУ БЕЗ ТЯГИ"
                self._record_diagnostics(sample, previous_sample=previous_sample, state=self.direction_state)
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                        "velocity_body_mps": None, "velocity_world_mps": None,
                        "acceleration_body_mps2": None, "state": self.direction_state}
            captured = self._capture_zero_bias_sample(sample)
            self.v_world = [0.0, 0.0, 0.0]
            self.last_time = float(sample.timestamp)
            self.last_speed = speed
            self.last_sample = sample
            if captured:
                self.direction_state = "НУЛЕВАЯ БАЗА ГОТОВА • МОЖНО НАЧИНАТЬ ДВИЖЕНИЕ"
            else:
                elapsed = (self.zero_bias_samples[-1][0] - self.zero_bias_samples[0][0]
                           if len(self.zero_bias_samples) > 1 else 0.0)
                self.direction_state = (
                    f"СБОР НУЛЕВОГО СМЕЩЕНИЯ {elapsed:.1f}/{self.zero_bias_capture_duration_s:.1f}с • НЕ ТРОГАЙ ТЯГУ"
                )
            self._record_diagnostics(sample, previous_sample=previous_sample, dt=0.0, state=self.direction_state)
            return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                    "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                    "velocity_body_mps": None, "velocity_world_mps": [0.0, 0.0, 0.0],
                    "acceleration_body_mps2": None, "state": self.direction_state}

        if self.v_world is None:
            if speed <= 0.5:
                self.v_world = [0.0, 0.0, 0.0]
                self.direction_state = "НУЛЕВАЯ СКОРОСТЬ • ОТСЛЕЖИВАНИЕ ИЗ ПОКОЯ"
                previous_sample = sample
                self.last_time = float(sample.timestamp)
                self.last_sample = sample
                self.last_speed = speed
            else:
                self.last_sample = sample
                self.last_speed = speed
                self.last_time = float(sample.timestamp)
                self._record_diagnostics(sample, previous_sample=previous_sample, state="ВЕКТОР НЕ ИНИЦИАЛИЗИРОВАН")
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                        "velocity_body_mps": None, "velocity_world_mps": None,
                        "acceleration_body_mps2": None,
                        "state": "ВЕКТОР НЕ ИНИЦИАЛИЗИРОВАН • НУЖЕН СТАРТ ИЗ ПОКОЯ"}

        now = float(sample.timestamp)
        dt = now - (self.last_time if self.last_time is not None else now)
        if dt < 0.0:
            self.v_world = None
            self.last_time = now
            self.last_sample = sample
            self.last_speed = speed
            self.direction_state = "ВРЕМЯ ТЕЛЕМЕТРИИ СБРОШЕНО • НУЖНА ПОВТОРНАЯ ИНИЦИАЛИЗАЦИЯ"
            self._record_diagnostics(sample, previous_sample=previous_sample, dt=dt, state=self.direction_state)
            return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                    "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                    "velocity_body_mps": None, "velocity_world_mps": None,
                    "acceleration_body_mps2": None,
                    "state": self.direction_state}

        if dt > 0.30:
            if speed <= 0.5:
                self.v_world = [0.0, 0.0, 0.0]
                self.direction_state = "ПАУЗА ТЕЛЕМЕТРИИ • НУЛЕВАЯ СКОРОСТЬ"
            else:
                self.v_world = None
                self.last_time = now
                self.last_sample = sample
                self.last_speed = speed
                self.direction_state = "РАЗРЫВ ТЕЛЕМЕТРИИ • НУЖЕН НОВЫЙ СТАРТ ИЗ ПОКОЯ"
                self._record_diagnostics(sample, previous_sample=previous_sample, dt=dt, state=self.direction_state)
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                        "velocity_body_mps": None, "velocity_world_mps": None,
                        "acceleration_body_mps2": None,
                        "state": self.direction_state}
        elif dt > 0.0:
            gains = self.calibration["gains_mps2_per_raw"]
            body_acceleration = _local_acceleration(sample, gains)
            if previous_sample is None:
                world_acceleration_raw = _world_acceleration(sample, gains, self.angles_degrees)
            else:
                world_acceleration_raw = _trapezoid_world_acceleration(
                    previous_sample, sample, gains, self.angles_degrees
                )
            bias = self.zero_bias_world_mps2 or [0.0, 0.0, 0.0]
            world_acceleration = [world_acceleration_raw[i] - bias[i] for i in range(3)]
            # Integrate bias-corrected inertial acceleration into the existing
            # world velocity. Raw G-force inputs are never passed to the cone.
            # This is the only path by which acceleration can change direction.
            # It is never supplied directly to the visual cone.
            for axis in range(3):
                self.v_world[axis] += world_acceleration[axis] * dt

            previous_unit = _unit3(world_velocity_before_update) if world_velocity_before_update else None
            if previous_unit is not None:
                acceleration_parallel_mps2 = _dot3(world_acceleration, previous_unit)
                transverse = [world_acceleration[i] - acceleration_parallel_mps2 * previous_unit[i]
                              for i in range(3)]
                acceleration_transverse_mps2 = _norm3(transverse)
            before_unit = previous_unit
            after_unit = _unit3(self.v_world)
            if before_unit is not None and after_unit is not None:
                cosine = max(-1.0, min(1.0, _dot3(before_unit, after_unit)))
                velocity_direction_delta_deg = math.degrees(math.acos(cosine))

        world_velocity_pre_constraint = list(self.v_world)
        predicted_speed = _norm3(world_velocity_pre_constraint)
        if speed <= 0.5:
            self.v_world = [0.0, 0.0, 0.0]
            self.drift_pct = 0.0
            self.confidence = 100.0
            speed_scale = 0.0 if predicted_speed <= 1e-9 else 0.0
        else:
            self.drift_pct = abs(predicted_speed - speed) / max(speed, 1.0) * 100.0
            self.confidence = max(0.0, min(100.0, 100.0 - self.drift_pct * 2.0))
            if predicted_speed > 1e-5:
                speed_scale = speed / predicted_speed
                self.v_world = [component * speed_scale for component in world_velocity_pre_constraint]
            else:
                self.last_time = now
                self.last_sample = sample
                self.last_speed = speed
                self.direction_state = "НАПРАВЛЕНИЕ НЕ ОПРЕДЕЛЕНО • НУЖЕН СТАРТ ИЗ ПОКОЯ"
                self._record_diagnostics(
                    sample, previous_sample=previous_sample, dt=dt, body_acceleration=body_acceleration,
                    world_acceleration=world_acceleration,
                    world_acceleration_raw=world_acceleration_raw,
                    world_velocity_before_update=world_velocity_before_update,
                    world_velocity_pre_constraint=world_velocity_pre_constraint,
                    predicted_speed=predicted_speed, speed_scale=None,
                    measured_speed_delta_mps=measured_speed_delta_mps,
                    acceleration_parallel_mps2=acceleration_parallel_mps2,
                    acceleration_transverse_mps2=acceleration_transverse_mps2,
                    velocity_direction_delta_deg=velocity_direction_delta_deg,
                    state=self.direction_state,
                )
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": self.drift_pct,
                        "velocity_body_mps": None, "velocity_world_mps": None,
                        "acceleration_body_mps2": list(body_acceleration) if body_acceleration is not None else None,
                        "state": self.direction_state}

        self.last_time = now
        self.last_speed = speed
        self.last_sample = sample
        body_to_world = rotation_matrix(sample.yaw, sample.pitch, sample.roll, self.angles_degrees)
        local_velocity = mat_vec(mat_transpose(body_to_world), self.v_world)
        if self.direction_state not in (
            "ОСЬ НОСА ПРИНЯТА ЗА НАПРАВЛЕНИЕ ПОЛЁТА",
            "НАПРАВЛЕНИЕ ПРИБЛИЗИТЕЛЬНО • МАЛЫЙ ВЕКТОР",
        ):
            self.direction_state = "ВЕКТОР РАССЧИТАН • МОДУЛЬ СВЕРЕН СО SPEED"
        self._record_diagnostics(
            sample, previous_sample=previous_sample, dt=dt, body_acceleration=body_acceleration,
            world_acceleration=world_acceleration,
            world_acceleration_raw=world_acceleration_raw,
            world_velocity_before_update=world_velocity_before_update,
            world_velocity_pre_constraint=world_velocity_pre_constraint,
            predicted_speed=predicted_speed, speed_scale=speed_scale,
            measured_speed_delta_mps=measured_speed_delta_mps,
            acceleration_parallel_mps2=acceleration_parallel_mps2,
            acceleration_transverse_mps2=acceleration_transverse_mps2,
            velocity_direction_delta_deg=velocity_direction_delta_deg,
            state=self.direction_state,
        )
        return {
            "speed": speed,
            "vector_speed": _norm3(local_velocity),
            # Legacy component keys are retained for existing logs/settings,
            # but the renderer exclusively consumes velocity_body_mps.
            "sway": local_velocity[0],
            "heave": local_velocity[1],
            "surge": local_velocity[2],
            "velocity_body_mps": list(local_velocity),
            "velocity_world_mps": list(self.v_world),
            "acceleration_body_mps2": list(body_acceleration) if body_acceleration is not None else None,
            "valid": True,
            "confidence": self.confidence,
            "speed_fit_pct": self.confidence,
            "drift_pct": self.drift_pct,
            "state": self.direction_state,
        }



class TelemetryCsvLogger:
    """Append every successful live telemetry sample to a per-launch CSV file."""

    FIELDS = [
        "timestamp_local", "elapsed_s", "event", "pid", "speed_mps",
        "sway_raw", "heave_raw", "surge_raw", "pitch", "roll", "yaw",
        "heading_status_deg", "sys_pips", "eng_pips", "wep_pips", "current_mass_t", "fuel_main_t",
        "fuel_reservoir_t", "cargo_t", "ship", "ship_id", "ship_name",
        "ship_ident", "profile_key", "mobility_fingerprint", "engine_blueprint",
        "engine_level", "engine_optimal_mass_t", "engine_performance_pct",
        "status_timestamp", "detail",
    ]

    def __init__(self):
        local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        self.log_dir = local_app_data / "ED Flight Vector HUD" / "Logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path = self.log_dir / f"telemetry_{stamp}_{os.getpid()}.csv"
        self.started = time.monotonic()
        self._last_flush = self.started
        self._file = self.path.open("w", encoding="utf-8-sig", newline="")
        self._writer = csv.DictWriter(self._file, fieldnames=self.FIELDS)
        self._writer.writeheader()
        self._file.flush()

    def _write(self, *, event, pid="", speed="", sway="", heave="", surge="",
               pitch="", roll="", yaw="", ship_state=None, detail=""):
        state = ship_state or {}
        engine = state.get("engine") or {}
        self._writer.writerow({
            "timestamp_local": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "elapsed_s": f"{time.monotonic() - self.started:.3f}",
            "event": event,
            "pid": pid,
            "speed_mps": speed,
            "sway_raw": sway,
            "heave_raw": heave,
            "surge_raw": surge,
            "pitch": pitch,
            "roll": roll,
            "yaw": yaw,
            "heading_status_deg": state.get("heading_deg", ""),
            "sys_pips": state.get("sys_pips", ""),
            "eng_pips": state.get("eng_pips", ""),
            "wep_pips": state.get("wep_pips", ""),
            "current_mass_t": state.get("current_mass_t", ""),
            "fuel_main_t": state.get("fuel_main_t", ""),
            "fuel_reservoir_t": state.get("fuel_reservoir_t", ""),
            "cargo_t": state.get("cargo_t", ""),
            "ship": state.get("ship", ""),
            "ship_id": state.get("ship_id", ""),
            "ship_name": state.get("ship_name", ""),
            "ship_ident": state.get("ship_ident", ""),
            "profile_key": state.get("profile_key", ""),
            "mobility_fingerprint": state.get("mobility_fingerprint", ""),
            "engine_blueprint": engine.get("blueprint", ""),
            "engine_level": engine.get("level", ""),
            "engine_optimal_mass_t": engine.get("optimal_mass_t", ""),
            "engine_performance_pct": engine.get("performance_pct", ""),
            "status_timestamp": state.get("status_timestamp", ""),
            "detail": detail,
        })
        now = time.monotonic()
        if now - self._last_flush >= 0.5:
            self._file.flush()
            self._last_flush = now

    def event(self, event, detail="", pid=""):
        self._write(event=event, detail=detail, pid=pid)

    def sample(self, sample: TelemetrySample, pid, ship_state=None):
        self._write(
            event="SAMPLE", pid=pid, speed=f"{sample.speed:.6f}",
            sway=f"{sample.sway:.8f}", heave=f"{sample.heave:.8f}",
            surge=f"{sample.surge:.8f}", pitch=f"{sample.pitch:.6f}",
            roll=f"{sample.roll:.6f}", yaw=f"{sample.yaw:.6f}", ship_state=ship_state,
        )

    def close(self):
        try:
            self._file.flush()
            self._file.close()
        except Exception:
            pass


class VectorDiagnosticsCsvLogger:
    """Record raw attitude, rotation matrix and both velocity coordinate frames."""

    MATRIX_FIELDS = [f"r{row}{col}" for row in range(3) for col in range(3)]
    VECTOR_FIELDS = [
        "body_accel_x_mps2", "body_accel_y_mps2", "body_accel_z_mps2",
        "world_accel_raw_x_mps2", "world_accel_raw_y_mps2", "world_accel_raw_z_mps2",
        "world_accel_bias_x_mps2", "world_accel_bias_y_mps2", "world_accel_bias_z_mps2",
        "zero_bias_body_x_mps2", "zero_bias_body_y_mps2", "zero_bias_body_z_mps2",
        "world_accel_x_mps2", "world_accel_y_mps2", "world_accel_z_mps2",
        "world_vx_pre_constraint_mps", "world_vy_pre_constraint_mps",
        "world_vz_pre_constraint_mps", "world_vx_mps", "world_vy_mps", "world_vz_mps",
        "body_vx_mps", "body_vy_mps", "body_vz_mps",
        "cone_axis_x", "cone_axis_y", "cone_axis_z",
    ]
    FIELDS = [
        "timestamp_local", "elapsed_s", "event", "sample_monotonic_s", "dt_s",
        "source", "profile_identity", "rotation_unit", "rotation_model", "body_frame_convention",
        "speed_mps", "sway_raw", "heave_raw", "surge_raw",
        "pitch_raw", "roll_raw", "yaw_raw", "pitch_deg", "roll_deg", "yaw_deg",
        "orientation_delta_pitch_deg", "orientation_delta_roll_deg", "orientation_delta_yaw_deg",
        "euler_coordinate_rate_pitch_deg_s", "euler_coordinate_rate_roll_deg_s",
        "euler_coordinate_rate_yaw_deg_s",
        *MATRIX_FIELDS, "matrix_orthogonality_error", "matrix_determinant",
        *VECTOR_FIELDS,
        "predicted_speed_pre_constraint_mps", "speed_constraint_scale",
        "body_velocity_speed_mps", "cone_view_mode", "speed_magnitude_error_mps",
        "velocity_vector_kind", "cone_input_kind",
        "before_world_vx_mps", "before_world_vy_mps", "before_world_vz_mps",
        "measured_speed_delta_mps", "acceleration_parallel_to_velocity_mps2",
        "acceleration_transverse_to_velocity_mps2", "velocity_direction_delta_deg",
        "speed_fit_error_pct_pre_constraint", "speed_fit_pct",
        "zero_bias_ready", "zero_bias_state", "zero_bias_samples", "zero_bias_duration_s", "zero_bias_spread_mps2",
        "alignment_count", "alignment_timestamp", "alignment_speed_mps",
        "estimator_valid", "estimator_state", "cal_surge_forward", "cal_surge_reverse",
        "cal_sway", "cal_heave", "queue_drop_count", "detail",
    ]

    def __init__(self, log_dir=None):
        self.log_dir = Path(log_dir) if log_dir is not None else LOG_DIR
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path = self.log_dir / f"vector_diagnostics_{stamp}_{os.getpid()}.csv"
        self.started = time.monotonic()
        self._last_flush = self.started
        self.samples_written = 0
        self._file = self.path.open("w", encoding="utf-8-sig", newline="")
        self._writer = csv.DictWriter(self._file, fieldnames=self.FIELDS)
        self._writer.writeheader()
        self._file.flush()

    @staticmethod
    def _put_vector(row, field_names, vector):
        for index, field_name in enumerate(field_names):
            row[field_name] = (
                f"{float(vector[index]):.8f}"
                if isinstance(vector, (list, tuple)) and len(vector) == 3
                and vector[index] is not None else ""
            )

    def write(self, event, sample=None, result=None, diagnostics=None,
              estimator=None, profile_identity="", queue_drop_count=0, detail=""):
        result = result or {}
        diag = diagnostics or {}
        row = {field: "" for field in self.FIELDS}
        row.update({
            "timestamp_local": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "elapsed_s": f"{time.monotonic() - self.started:.3f}",
            "event": event,
            "sample_monotonic_s": getattr(sample, "timestamp", "") if sample is not None else "",
            "dt_s": diag.get("dt_s", ""),
            "source": getattr(sample, "source", "") if sample is not None else "",
            "profile_identity": profile_identity,
            "rotation_unit": diag.get("rotation_unit", ""),
            "rotation_model": diag.get("rotation_model", ROTATION_MODEL_ID),
            "body_frame_convention": diag.get("body_frame_convention", BODY_FRAME_CONVENTION),
            "speed_mps": getattr(sample, "speed", "") if sample is not None else "",
            "sway_raw": getattr(sample, "sway", "") if sample is not None else "",
            "heave_raw": getattr(sample, "heave", "") if sample is not None else "",
            "surge_raw": getattr(sample, "surge", "") if sample is not None else "",
            "pitch_raw": getattr(sample, "pitch", "") if sample is not None else "",
            "roll_raw": getattr(sample, "roll", "") if sample is not None else "",
            "yaw_raw": getattr(sample, "yaw", "") if sample is not None else "",
            "pitch_deg": diag.get("pitch_deg", ""),
            "roll_deg": diag.get("roll_deg", ""),
            "yaw_deg": diag.get("yaw_deg", ""),
            "orientation_delta_pitch_deg": diag.get("orientation_delta_pitch_deg", ""),
            "orientation_delta_roll_deg": diag.get("orientation_delta_roll_deg", ""),
            "orientation_delta_yaw_deg": diag.get("orientation_delta_yaw_deg", ""),
            "euler_coordinate_rate_pitch_deg_s": diag.get("euler_coordinate_rate_pitch_deg_s", ""),
            "euler_coordinate_rate_roll_deg_s": diag.get("euler_coordinate_rate_roll_deg_s", ""),
            "euler_coordinate_rate_yaw_deg_s": diag.get("euler_coordinate_rate_yaw_deg_s", ""),
            "matrix_orthogonality_error": diag.get("matrix_orthogonality_error", ""),
            "matrix_determinant": diag.get("matrix_determinant", ""),
            "predicted_speed_pre_constraint_mps": diag.get("predicted_speed_pre_constraint", ""),
            "speed_constraint_scale": diag.get("speed_constraint_scale", ""),
            "body_velocity_speed_mps": diag.get("body_velocity_speed", ""),
            "cone_view_mode": diag.get("cone_view_mode", ""),
            "speed_magnitude_error_mps": diag.get("speed_magnitude_error_mps", ""),
            "velocity_vector_kind": diag.get("velocity_vector_kind", ""),
            "cone_input_kind": diag.get("cone_input_kind", ""),
            "measured_speed_delta_mps": diag.get("measured_speed_delta_mps", ""),
            "acceleration_parallel_to_velocity_mps2": diag.get("acceleration_parallel_to_velocity_mps2", ""),
            "acceleration_transverse_to_velocity_mps2": diag.get("acceleration_transverse_to_velocity_mps2", ""),
            "velocity_direction_delta_deg": diag.get("velocity_direction_delta_deg", ""),
            "speed_fit_error_pct_pre_constraint": diag.get("speed_fit_error_pct_pre_constraint", ""),
            "speed_fit_pct": result.get("speed_fit_pct", diag.get("speed_fit_pct", "")),
            "zero_bias_ready": diag.get("zero_bias_ready", ""),
            "zero_bias_state": diag.get("zero_bias_state", ""),
            "zero_bias_samples": diag.get("zero_bias_samples", ""),
            "zero_bias_duration_s": diag.get("zero_bias_duration_s", ""),
            "zero_bias_spread_mps2": diag.get("zero_bias_spread_mps2", ""),
            "alignment_count": diag.get("alignment_count", ""),
            "alignment_timestamp": diag.get("alignment_timestamp", ""),
            "alignment_speed_mps": diag.get("alignment_speed_mps", ""),
            "estimator_valid": result.get("valid", diag.get("estimator_valid", "")),
            "estimator_state": result.get("state", diag.get("estimator_state", "")),
            "queue_drop_count": queue_drop_count,
            "detail": detail,
        })
        matrix = diag.get("rotation_matrix")
        if isinstance(matrix, (list, tuple)) and len(matrix) == 3:
            for r in range(3):
                for c in range(3):
                    row[f"r{r}{c}"] = f"{float(matrix[r][c]):.10f}"
        self._put_vector(row, ("body_accel_x_mps2", "body_accel_y_mps2", "body_accel_z_mps2"),
                         diag.get("body_acceleration"))
        self._put_vector(row, ("world_accel_raw_x_mps2", "world_accel_raw_y_mps2", "world_accel_raw_z_mps2"),
                         diag.get("world_acceleration_raw"))
        self._put_vector(row, ("world_accel_bias_x_mps2", "world_accel_bias_y_mps2", "world_accel_bias_z_mps2"),
                         diag.get("world_acceleration_bias"))
        self._put_vector(row, ("zero_bias_body_x_mps2", "zero_bias_body_y_mps2", "zero_bias_body_z_mps2"),
                         diag.get("zero_bias_body_mps2"))
        self._put_vector(row, ("world_accel_x_mps2", "world_accel_y_mps2", "world_accel_z_mps2"),
                         diag.get("world_acceleration"))
        self._put_vector(row, ("before_world_vx_mps", "before_world_vy_mps", "before_world_vz_mps"),
                         diag.get("world_velocity_before_update"))
        self._put_vector(row, ("world_vx_pre_constraint_mps", "world_vy_pre_constraint_mps", "world_vz_pre_constraint_mps"),
                         diag.get("world_velocity_pre_constraint"))
        self._put_vector(row, ("world_vx_mps", "world_vy_mps", "world_vz_mps"),
                         diag.get("world_velocity"))
        self._put_vector(row, ("body_vx_mps", "body_vy_mps", "body_vz_mps"),
                         diag.get("body_velocity"))
        self._put_vector(row, ("cone_axis_x", "cone_axis_y", "cone_axis_z"),
                         diag.get("cone_axis_body"))
        gains = estimator.calibration.get("gains_mps2_per_raw", {}) if estimator and estimator.calibrated else {}
        row["cal_surge_forward"] = gains.get("surge_forward", "")
        row["cal_surge_reverse"] = gains.get("surge_reverse", "")
        row["cal_sway"] = gains.get("sway_symmetric", "")
        row["cal_heave"] = gains.get("heave_symmetric", "")
        self._writer.writerow(row)
        if event == "SAMPLE":
            self.samples_written += 1
        now = time.monotonic()
        if now - self._last_flush >= 0.5 or event != "SAMPLE":
            self._file.flush()
            self._last_flush = now

    def close(self):
        try:
            self._file.flush()
            self._file.close()
        except Exception:
            pass


def format_ship_context_debug(state):
    if not state:
        return ["Ship state: unavailable"]
    engine = state.get("engine") or {}
    return [
        "Ship state (read-only Journal/Status):",
        f"  Commander FID: {state.get('fid') or '—'}",
        f"  Ship: {state.get('ship') or '—'}",
        f"  ShipID: {state.get('ship_id') or '—'}",
        f"  Ship name / ident: {state.get('ship_name') or '—'} / {state.get('ship_ident') or '—'}",
        f"  Unladen mass: {state.get('unladen_mass_t')!r} t",
        f"  Fuel main / reservoir: {state.get('fuel_main_t')!r} / {state.get('fuel_reservoir_t')!r} t",
        f"  Cargo mass: {state.get('cargo_t')!r} t",
        f"  Current mass estimate: {state.get('current_mass_t')!r} t",
        f"  SYS/ENG/WEP pips: {state.get('sys_pips')!r} / {state.get('eng_pips')!r} / {state.get('wep_pips')!r}",
        f"  Heading: {state.get('heading_deg')!r}",
        "  Pointer attitude: P/R/Y orientation floats; radians default; assumed Euler transform is recorded",
        f"  Mobility fingerprint: {state.get('mobility_fingerprint') or '—'}",
        f"  Profile key: {state.get('profile_identity') or '—'}",
        f"  Main engines: {json.dumps(engine, ensure_ascii=False)}",
        f"  Journal directory: {state.get('journal_file') or 'not found'}",
        f"  Status file: {state.get('status_file') or 'not found'}",
    ]


# ---------- Background telemetry worker ----------
class TelemetryWorker(threading.Thread):
    def __init__(self, offsets, poll_hz=30, demo=False, state_reader=None):
        super().__init__(daemon=True)
        # Keep a short backlog instead of overwriting old samples. The vector
        # integrator must process the time sequence, not only the newest frame.
        self.queue = queue.Queue(maxsize=512)
        self.queue_drop_count = 0
        self.stop_event = threading.Event()
        self.poll_hz = max(5, min(60, int(poll_hz)))
        self.demo = demo
        self.source = None
        self.offsets = offsets
        self.state_reader = state_reader or EliteFilesReader()
        self.ship_state = {}
        self.last_state_poll = 0.0
        self.error_text = "Ожидание EliteDangerous64.exe"
        self.zero_since = None
        self.last_debug_write = 0.0
        self.log_path = ""
        self._last_logged_status = None
        self._calibration_lock = threading.Lock()
        self._calibration_active = False
        self._calibration_samples = []
        self._calibration_limit = 5000
        # Live-loop diagnostics: these counters are surfaced in the HUD itself.
        self.sample_count = 0
        self.iteration_count = 0
        self.last_sample_time = None
        self.last_read_duration = 0.0
        self.last_worker_error = ""
        self.last_source_init_attempt = 0.0
        self.last_value_snapshot = None
        self.value_change_count = 0
        self.channel_change_counts = {name: 0 for name in ("speed", "sway", "heave", "surge", "pitch", "roll", "yaw")}
        self.last_changed_channels = []

    @property
    def calibration_active(self):
        with self._calibration_lock:
            return self._calibration_active

    def begin_calibration_capture(self, first_sample):
        with self._calibration_lock:
            self._calibration_samples = [first_sample]
            self._calibration_active = True

    def finish_calibration_capture(self):
        with self._calibration_lock:
            self._calibration_active = False
            result = list(self._calibration_samples)
            self._calibration_samples = []
            return result

    def calibration_progress(self):
        with self._calibration_lock:
            count = len(self._calibration_samples)
            duration = (self._calibration_samples[-1].timestamp - self._calibration_samples[0].timestamp) if count > 1 else 0.0
            return count, duration

    def calibration_axis_coverage(self):
        """Return observed clean-pulse duration for all six signed ship axes."""
        with self._calibration_lock:
            samples = list(self._calibration_samples)
        coverage = {"Surge+": 0.0, "Surge−": 0.0, "Sway+": 0.0,
                    "Sway−": 0.0, "Heave+": 0.0, "Heave−": 0.0}
        for previous, current in zip(samples, samples[1:]):
            dt = current.timestamp - previous.timestamp
            if dt <= 0.0 or dt > 0.25:
                continue
            values = (current.surge, current.sway, current.heave)
            names = (("Surge+", "Surge−"), ("Sway+", "Sway−"), ("Heave+", "Heave−"))
            for axis_index, value in enumerate(values):
                other_values = [abs(values[j]) for j in range(3) if j != axis_index]
                if abs(value) >= 0.20 and max(other_values) < 0.10:
                    coverage[names[axis_index][0 if value > 0 else 1]] += dt
        return coverage

    def _record_sample_metrics(self, sample):
        """Count actual value changes separately from successful polling iterations."""
        names = ("speed", "sway", "heave", "surge", "pitch", "roll", "yaw")
        current = {name: float(getattr(sample, name)) for name in names}
        changed = []
        previous = self.last_value_snapshot
        if previous is not None:
            for name in names:
                if abs(current[name] - previous[name]) > 1e-5:
                    self.channel_change_counts[name] += 1
                    self.value_change_count += 1
                    changed.append(name.upper())
        self.last_changed_channels = changed
        self.last_value_snapshot = current

    def _capture_calibration_sample(self, sample):
        with self._calibration_lock:
            if self._calibration_active and len(self._calibration_samples) < self._calibration_limit:
                self._calibration_samples.append(sample)

    def _log_status_change(self, logger, status, pid=""):
        if logger and status != self._last_logged_status:
            try:
                logger.event("STATUS", detail=status, pid=pid)
            except Exception:
                pass
            self._last_logged_status = status

    def set_offsets(self, offsets):
        self.offsets = offsets
        if self.source:
            self.source.set_offsets(offsets)

    def stop(self):
        # The worker owns the memory handle. Closing it from the GUI thread while
        # ReadProcessMemory is running can interrupt the next sample; close in finally.
        self.stop_event.set()

    def _put_latest(self, item):
        """Enqueue in order; drop only the oldest item if the safety bound is hit."""
        try:
            self.queue.put_nowait(item)
        except queue.Full:
            try:
                self.queue.get_nowait()
                self.queue_drop_count += 1
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(item)
            except queue.Full:
                self.queue_drop_count += 1

    def run(self):
        started = time.monotonic()
        logger = None
        try:
            if not self.demo:
                try:
                    logger = TelemetryCsvLogger()
                    self.log_path = str(logger.path)
                    logger.event("APP_START", detail=f"{APP_NAME} {APP_VERSION}")
                except Exception as exc:
                    self.log_path = f"Не удалось создать CSV: {exc}"
                    self.last_worker_error = f"CSV logger: {type(exc).__name__}: {exc}"

            while not self.stop_event.is_set():
                tick = time.monotonic()
                self.iteration_count += 1
                try:
                    # Retry source construction if an initial Windows API setup failed.
                    if not self.demo and os.name == "nt" and self.source is None:
                        if tick - self.last_source_init_attempt >= 1.0:
                            self.last_source_init_attempt = tick
                            try:
                                self.source = WindowsMemorySource(self.offsets)
                                self.last_worker_error = ""
                            except Exception as exc:
                                self.error_text = f"SOURCE INIT ERROR • {exc}"
                                self.last_worker_error = f"{type(exc).__name__}: {exc}"

                    if not self.demo and tick - self.last_state_poll >= 1.0:
                        try:
                            self.ship_state = self.state_reader.read()
                        except Exception as exc:
                            # Ship metadata must never stop memory telemetry polling.
                            self.last_worker_error = f"SHIP STATE • {type(exc).__name__}: {exc}"
                        self.last_state_poll = tick

                    if self.demo:
                        t = tick - started
                        sample = TelemetrySample(
                            speed=285.0 + 24.0 * math.sin(t * 0.31),
                            sway=0.18 * math.sin(t * 0.55),
                            heave=0.07 * math.sin(t * 0.9),
                            surge=0.13 * math.cos(t * 0.42),
                            pitch=math.radians(4.0 * math.sin(t * 0.18)),
                            roll=math.radians(8.0 * math.sin(t * 0.22)),
                            yaw=math.radians((t * 7.0) % 360.0),
                            timestamp=tick,
                            source="DEMO",
                        )
                        self.sample_count += 1
                        self.last_sample_time = sample.timestamp
                        self._record_sample_metrics(sample)
                        self.last_worker_error = ""
                        self._put_latest((sample, "ДЕМО • пример движения"))
                    elif self.source:
                        read_started = time.monotonic()
                        try:
                            sample = self.source.read_sample()
                            self.last_read_duration = time.monotonic() - read_started
                            if sample:
                                self.sample_count += 1
                                self.last_sample_time = sample.timestamp
                                self._record_sample_metrics(sample)
                                self.last_worker_error = ""
                                self._capture_calibration_sample(sample)
                                has_motion_data = any(abs(v) > 0.001 for v in
                                                      (sample.speed, sample.sway, sample.heave, sample.surge))
                                if has_motion_data:
                                    self.zero_since = None
                                    self.error_text = f"LIVE • {APP_VERSION}"
                                else:
                                    if self.zero_since is None:
                                        self.zero_since = tick
                                    self.error_text = f"LIVE • RAW ZERO" if tick - self.zero_since >= 2.0 else "LIVE • reading"
                                try:
                                    if logger:
                                        self._log_status_change(logger, f"LIVE • PID {self.source.pid}", self.source.pid)
                                        logger.sample(sample, self.source.pid, self.ship_state)
                                except Exception as log_exc:
                                    self.log_path = f"Ошибка записи CSV: {log_exc}"
                                self._put_latest((sample, self.error_text))
                            else:
                                self.error_text = self.source.connection_status
                                self._log_status_change(logger, self.error_text, self.source.last_pid or "")
                                self._put_latest((None, self.error_text))
                        except Exception as exc:
                            self.last_read_duration = time.monotonic() - read_started
                            self.error_text = f"READ ERR • {type(exc).__name__}: {exc}"
                            self.last_worker_error = self.error_text
                            self._log_status_change(logger, self.error_text, self.source.last_pid or "")
                            self._put_latest((None, self.error_text))

                        if tick - self.last_debug_write >= 1.0:
                            debug_lines = self.source.diagnostics()
                            debug_lines.extend(format_ship_context_debug(self.ship_state))
                            debug_lines.extend([
                                f"HUD App PID: {os.getpid()}",
                                f"Worker samples: {self.sample_count}",
                                f"Worker loops: {self.iteration_count}",
                                f"Changed values total: {self.value_change_count}",
                                f"Changed values by channel: {json.dumps(self.channel_change_counts, ensure_ascii=False)}",
                                f"Last changed channels: {self.last_changed_channels}",
                                f"Last read duration: {self.last_read_duration:.6f}s",
                                f"Last sample age: {max(0.0, time.monotonic() - self.last_sample_time):.3f}s" if self.last_sample_time else "Last sample age: none",
                                f"Worker error: {self.last_worker_error or 'none'}",
                                f"Worker alive: {self.is_alive()}",
                            ])
                            debug_lines.append(f"Continuous CSV log: {self.log_path or 'not available'}")
                            write_debug_report(debug_lines)
                            self.last_debug_write = tick
                    else:
                        message = self.error_text if os.name == "nt" else "LIVE TELEMETRY ONLY AVAILABLE ON WINDOWS"
                        self._put_latest((None, message))

                except Exception as exc:
                    # A single unexpected exception must not kill the polling thread.
                    self.last_worker_error = f"WORKER LOOP • {type(exc).__name__}: {exc}"
                    self.error_text = f"WORKER ERROR • {type(exc).__name__}"
                    self._put_latest((None, self.error_text))
                    try:
                        write_debug_report([
                            f"ED Flight Vector HUD {APP_VERSION}",
                            f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                            f"Worker samples: {self.sample_count}",
                            f"Worker loops: {self.iteration_count}",
                            f"Worker error: {self.last_worker_error}",
                            f"Worker alive: {self.is_alive()}",
                        ])
                    except Exception:
                        pass

                elapsed = time.monotonic() - tick
                self.stop_event.wait(max(0.002, (1.0 / self.poll_hz) - elapsed))
        except Exception as exc:
            # Keep an explicit terminal error instead of silently appearing frozen.
            self.last_worker_error = f"WORKER FATAL • {type(exc).__name__}: {exc}"
            self.error_text = "WORKER STOPPED"
            try:
                write_debug_report([
                    f"ED Flight Vector HUD {APP_VERSION}",
                    f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                    f"Worker samples: {self.sample_count}",
                    f"Worker loops: {self.iteration_count}",
                    f"Worker fatal error: {self.last_worker_error}",
                ])
            except Exception:
                pass
        finally:
            if self.source:
                try:
                    self.source.close()
                except Exception:
                    pass
            if logger:
                try:
                    logger.event("APP_STOP", detail=f"HUD worker stopped; samples={self.sample_count}; error={self.last_worker_error or 'none'}")
                    logger.close()
                except Exception:
                    pass


# ---------- HUD ----------
class FlightVectorHUD:
    BG = "#07111d"
    PANEL = "#0b1a2a"
    PANEL_EDGE = "#1d354b"
    TEXT = "#dceaf5"
    MUTED = "#7891a7"
    GRID = "#244057"
    ACCENT = "#5ce0b5"
    ACCENT2 = "#69c9ff"
    WARN = "#f6c56d"

    def _load_calibration_profile(self):
        """Load only the exact profile for the currently identified ship and mobility fit."""
        context = getattr(self, "ship_context", None) or {}
        if self.demo:
            return None, None, ""
        if not context.get("profile_key") or not context.get("mobility_fingerprint"):
            return None, None, ""
        data, source, error = self.profile_manager.load(context)
        if data is not None and VectorEstimator._valid_profile(data) is not None:
            self.current_profile_path = Path(source)
            return data, source, ""
        self.current_profile_path = self.profile_manager.path_for(context)
        return None, str(self.current_profile_path) if self.current_profile_path else None, error

    def _active_calibration_path(self):
        """Return the path for this exact ship+fit; never use an unscoped calibration."""
        context = getattr(self, "ship_context", None)
        return self.profile_manager.path_for(context) if context else None

    def _activate_profile_for_ship(self, context):
        """Switch estimator/profile only when the exact ship+mobility identity changes."""
        if not context:
            return
        identity = context.get("profile_identity") or "NO_SHIP_IDENTITY"
        self.ship_context = dict(context)
        if identity == getattr(self, "active_profile_identity", None):
            return
        self.active_profile_identity = identity
        if self.demo:
            return
        profile, source, error = self.profile_manager.load(context)
        if profile is not None and VectorEstimator._valid_profile(profile) is not None:
            self.estimator.set_calibration(profile)
            self.current_profile_path = Path(source)
            self.calibration_source = source
            self.last_calibration_error = ""
            self._set_lifecycle(calibration_state="SAVED", vector_state="NEEDS_ALIGNMENT",
                                detail=f"loaded profile for {identity}")
        else:
            self.estimator.set_calibration(None)
            self.current_profile_path = self.profile_manager.path_for(context)
            self.calibration_source = str(self.current_profile_path) if self.current_profile_path else "нет"
            self.last_calibration_error = error or "Для этого корабля и комплектации ещё нет собственной калибровки."
            self._set_lifecycle(calibration_state="MISSING", vector_state="BLOCKED_CALIBRATION",
                                detail=f"no matching ship profile for {identity}")
            self.latest_vector = {"speed": self.latest_sample.speed if self.latest_sample else 0.0,
                                  "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                                  "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                                  "state": "НУЖНА КАЛИБРОВКА ЭТОГО КОРАБЛЯ"}
        self._draw()

    def _set_lifecycle(self, calibration_state=None, vector_state=None, detail=""):
        old_cal = getattr(self, "calibration_state", None)
        old_vec = getattr(self, "vector_state", None)
        if calibration_state is not None:
            self.calibration_state = calibration_state
        if vector_state is not None:
            self.vector_state = vector_state
        if old_cal != self.calibration_state or old_vec != self.vector_state:
            self.state_log.write(
                "STATE_TRANSITION", calibration_state=self.calibration_state,
                vector_state=self.vector_state,
                detail=f"from=({old_cal},{old_vec}) to=({self.calibration_state},{self.vector_state}); {detail}".strip(),
            )

    def __init__(self, demo=False):
        self.settings = DEFAULT_SETTINGS.copy()
        self.settings.update(load_json(SETTINGS_FILE, {}))
        # Keep a corrupted/legacy near-zero opacity from making the entire HUD
        # look like a blank white window. The configured value is window opacity.
        self.settings["alpha"] = normalize_window_opacity(self.settings.get("alpha", DEFAULT_SETTINGS["alpha"]))
        # Legacy 0.7.1 saved a degree flag without a verified unit choice.
        # Default those settings to radians, but preserve an explicit 0.7.2 choice.
        self.settings["rotation_unit"] = rotation_unit_from_settings(self.settings)
        self.settings["angles_degrees"] = self.settings["rotation_unit"] == "degrees"
        try:
            self.offsets = parse_offsets_json(DEFAULT_OFFSETS)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"Не удалось загрузить встроенные offsets:\n{exc}")
            raise

        self.demo = demo
        USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.state_log = LifecycleStateLog(STATE_LOG_FILE)
        self.ship_state_reader = EliteFilesReader()
        self.ship_context = self.ship_state_reader.read(force=True)
        if demo:
            # Demo values are deliberately synthetic: they show every panel without
            # implying that the demo has connected to a live commander or ship.
            self.ship_context = {
                "journal_available": True, "status_available": True,
                "commander": "DEMO COMMANDER", "fid": "DEMO",
                "ship": "lakonminer", "ship_id": "DEMO-01",
                "ship_name": "VECTOR DEMO", "ship_ident": "DEMO",
                "unladen_mass_t": 570.0, "fuel_main_t": 40.0,
                "fuel_reservoir_t": 0.5, "cargo_t": 110.0,
                "current_mass_t": 720.0, "heading_deg": 277.0,
                "eng_pips": 2.5, "sys_pips": 1.0, "wep_pips": 0.5,
                "status_timestamp": "DEMO", "module_count": 33,
                "engine": {"item": "int_engine_size5_class5",
                           "blueprint": "Engine_Dirty", "level": 5,
                           "optimal_mass_t": 735.0, "performance_pct": 140.0,
                           "health": 1.0, "on": True},
                "profile_key": "DEMO:1",
                "mobility_fingerprint": "DEMO-FIT-070",
                "profile_identity": "DEMO:1:DEMO-FIT-070",
            }
        self.profile_manager = ShipProfileManager(USER_DATA_DIR)
        self.active_profile_identity = self.ship_context.get("profile_identity") or "NO_SHIP_IDENTITY"
        saved_calibration, calibration_source, calibration_load_error = self._load_calibration_profile()
        self.estimator = VectorEstimator(saved_calibration, self.settings["angles_degrees"])
        self.calibration_state = "SAVED" if self.estimator.calibrated else ("INVALID" if calibration_load_error else "MISSING")
        self.vector_state = "NEEDS_ALIGNMENT" if self.estimator.calibrated else "BLOCKED_CALIBRATION"
        self.calibration_source = calibration_source or "нет"
        self.current_profile_path = Path(calibration_source) if calibration_source else self._active_calibration_path()
        self.state_log.write(
            "APP_START", calibration_state=self.calibration_state, vector_state=self.vector_state,
            detail=f"version={APP_VERSION}; calibration_source={self.calibration_source}; load_error={calibration_load_error or 'none'}"
        )
        if demo:
            demo_profile = {
                "schema_version": 2,
                "gains_mps2_per_raw": {
                    "surge_forward": 45.22, "surge_reverse": 30.15,
                    "sway_symmetric": 30.15, "heave_symmetric": 30.15,
                },
            }
            self.estimator.set_calibration(demo_profile)
        self.worker = TelemetryWorker(self.offsets, self.settings["poll_hz"], demo=demo,
                                      state_reader=self.ship_state_reader)
        self.vector_diagnostics_logger = None
        self.vector_diagnostics_error = ""
        try:
            self.vector_diagnostics_logger = VectorDiagnosticsCsvLogger()
            self.vector_diagnostics_logger.write(
                "APP_START", estimator=self.estimator,
                profile_identity=self.active_profile_identity,
                detail=f"{APP_NAME} {APP_VERSION}; rotation model=body XYZ, yaw-pitch-roll",
            )
        except Exception as exc:
            self.vector_diagnostics_error = f"{type(exc).__name__}: {exc}"

        if os.name == "nt":
            # Set the shell grouping identity before Tk creates the top-level HWND.
            set_windows_app_user_model_id()
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("520x310+52+64")
        self.root.resizable(False, False)
        # Explicit borderless popup; Win32 WS_EX_APPWINDOW keeps its taskbar button.
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.BG)
        try:
            if TASKBAR_ICON_FILE.exists():
                self.root.iconbitmap(default=str(TASKBAR_ICON_FILE))
        except tk.TclError:
            pass
        self.taskbar_style_applied = False
        self.window_style_error = ""
        if os.name != "nt":
            try:
                self.root.attributes("-alpha", self.settings["alpha"])
            except tk.TclError:
                pass

        self.canvas = tk.Canvas(self.root, width=520, height=310, bg=self.BG,
                                highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.latest_sample = None
        self.latest_vector = {"speed": 0.0, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0, "valid": False}
        self.status = f"DEMO • {APP_VERSION}" if demo else f"ОЖИДАНИЕ ИГРЫ • {APP_VERSION}"
        self.notice_text = ""
        self.notice_until = 0.0
        self.last_calibration_error = calibration_load_error or ""
        if demo and self.estimator.calibrated:
            self.calibration_state = "SAVED"
            self.vector_state = "NEEDS_ALIGNMENT"
            self.state_log.write("DEMO_PROFILE_ACTIVE", calibration_state=self.calibration_state,
                                 vector_state=self.vector_state, detail="built-in demo calibration profile")
        self.click_through = bool(self.settings.get("click_through", True))
        self.drag_origin = None
        self.settings_window = None
        self.ship_window = None
        self.ship_canvas = None
        self.ship_panel_enabled = bool(self.settings.get("show_ship_panel", False))
        self.settings_calibration_button = None
        self.settings_calibration_progress = None
        self._settings_restore_click_through = None
        self.toast_window = None
        self.hotkey_thread = None
        self.hotkey_thread_id = None
        self._hotkey_stop = threading.Event()
        self._closed = False
        self.calibration_context = None
        self.ui_tick_count = 0
        self.ui_last_tick = None
        self.ui_hz = 0.0
        self.ui_error = ""
        self.ui_last_error_time = 0.0
        self.last_ui_debug_write = 0.0
        self.last_alignment_status = "NOT_ATTEMPTED"
        self.last_alignment_time = 0.0
        self.last_alignment_sample_age = None
        self.last_alignment_speed = None
        self.last_alignment_detail = ""
        self._build_bindings()
        if os.name == "nt":
            try:
                # Realize the canvas before applying layered/taskbar window styles.
                self.root.update_idletasks()
                self.taskbar_style_applied = apply_windows_taskbar_style(
                    self.root.winfo_id(), opacity=self.settings["alpha"],
                    click_through=self.click_through, taskbar_window=True,
                )
                if not self.taskbar_style_applied:
                    self.window_style_error = "Win32 taskbar/layered style setup failed"
            except Exception as exc:
                self.taskbar_style_applied = False
                self.window_style_error = f"{type(exc).__name__}: {exc}"
        if self.ship_panel_enabled:
            self._create_ship_panel_window()
        self.worker.start()
        # Paint immediately once the object is fully initialized, then keep 30 Hz.
        self._draw()
        self.root.after(30, self._poll_queue)
        self.root.after(80, self._draw)
        self.root.after(250, self._apply_click_through)
        if os.name == "nt":
            self._start_hotkeys()

    def _build_bindings(self):
        self.canvas.bind("<ButtonPress-1>", self._drag_start)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._drag_stop)
        self.canvas.bind("<Button-3>", lambda _e: self.open_settings())
        self.root.bind("<Escape>", lambda _e: self.close())

    def _start_hotkeys(self):
        app = self

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSG(ctypes.Structure):
            _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                        ("wParam", ctypes.c_size_t), ("lParam", ctypes.c_ssize_t),
                        ("time", ctypes.c_uint), ("pt", POINT)]

        MOD_CONTROL, MOD_SHIFT, WM_HOTKEY = 0x0002, 0x0004, 0x0312
        VK_F7, VK_F8, VK_F9, VK_F10, VK_F11, VK_F12 = 0x76, 0x77, 0x78, 0x79, 0x7A, 0x7B
        ready = threading.Event()

        def loop():
            # RegisterHotKey(None, ...) belongs to the calling thread's message queue,
            # so registration and GetMessage must happen on this same worker thread.
            app._hotkey_thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            msg = MSG()
            user32 = ctypes.windll.user32
            registered = []
            for hotkey_id, vk in ((1, VK_F9), (2, VK_F10), (3, VK_F8), (4, VK_F11), (5, VK_F12), (6, VK_F7)):
                if user32.RegisterHotKey(None, hotkey_id, MOD_CONTROL | MOD_SHIFT, vk):
                    registered.append(hotkey_id)
            ready.set()
            while not app._hotkey_stop.is_set():
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    hid = int(msg.wParam)
                    if hid == 1:
                        app.root.after(0, app.toggle_click_through)
                    elif hid == 2:
                        app.root.after(0, app.reset_vector)
                    elif hid == 3:
                        app.root.after(0, app.toggle_visible)
                    elif hid == 4:
                        app.root.after(0, app.close)
                    elif hid == 5:
                        app.root.after(0, app.toggle_calibration)
                    elif hid == 6:
                        app.root.after(0, app.open_settings)
            for hotkey_id in registered:
                user32.UnregisterHotKey(None, hotkey_id)

        self.hotkey_thread = threading.Thread(target=loop, daemon=True)
        self.hotkey_thread.start()
        ready.wait(1.0)

    def _apply_click_through(self):
        if os.name != "nt":
            return
        try:
            self.taskbar_style_applied = apply_windows_taskbar_style(
                self.root.winfo_id(), opacity=self.settings["alpha"],
                click_through=self.click_through, taskbar_window=True,
            )
            if not self.taskbar_style_applied:
                self.window_style_error = "Win32 taskbar/layered style refresh failed"
        except Exception as exc:
            self.taskbar_style_applied = False
            self.window_style_error = f"{type(exc).__name__}: {exc}"

    def toggle_click_through(self):
        if self.settings_window is not None:
            try:
                if self.settings_window.winfo_exists():
                    self.status = "ЗАКРОЙТЕ НАСТРОЙКИ ПЕРЕД СМЕНОЙ CLICK-THROUGH"
                    self._draw()
                    return
            except tk.TclError:
                self.settings_window = None
        self.click_through = not self.click_through
        self.settings["click_through"] = self.click_through
        self._apply_click_through()
        self._draw()

    def toggle_visible(self):
        """Minimize/restore through the taskbar instead of withdrawing the HWND."""
        try:
            if self.root.state() in ("iconic", "withdrawn"):
                self.root.deiconify()
                self.root.attributes("-topmost", True)
                ship_window = getattr(self, "ship_window", None)
                if ship_window is not None:
                    ship_window.deiconify()
                    ship_window.attributes("-topmost", True)
                try:
                    self.root.lift()
                except tk.TclError:
                    pass
            else:
                self.root.iconify()
                ship_window = getattr(self, "ship_window", None)
                if ship_window is not None:
                    ship_window.iconify()
        except tk.TclError:
            pass

    def reset_vector(self):
        """F10: preserve an active velocity estimate; initialize only at rest.

        Re-seeding a moving ship from its nose would replace velocity direction
        with body-forward direction and destroy the measured inertial drift.
        """
        now = time.monotonic()
        sample = self.latest_sample
        worker_alive = bool(getattr(self.worker, "is_alive", lambda: False)())
        sample_age = max(0.0, now - sample.timestamp) if sample is not None else None
        sample_speed = float(sample.speed) if sample is not None else None
        source = getattr(self.worker, "source", None)
        source_pid = getattr(source, "pid", None) if source is not None else None

        def reject(reason, title, message, lifecycle_state=None):
            self.last_alignment_status = "REJECTED"
            self.last_alignment_time = now
            self.last_alignment_sample_age = sample_age
            self.last_alignment_speed = sample_speed
            self.last_alignment_detail = reason
            if lifecycle_state is None:
                if not self.estimator.calibrated:
                    lifecycle_state = "BLOCKED_CALIBRATION"
                elif self.latest_vector.get("valid", False):
                    lifecycle_state = self.vector_state
                else:
                    lifecycle_state = "NEEDS_ALIGNMENT"
            self._set_lifecycle(vector_state=lifecycle_state, detail=f"manual F10 alignment rejected: {reason}")
            self.status = reason
            self.state_log.write(
                "MANUAL_ALIGNMENT_REJECTED", calibration_state=self.calibration_state,
                vector_state=self.vector_state,
                detail=(f"reason={reason}; pid={source_pid}; worker_alive={worker_alive}; "
                        f"sample_age_s={sample_age}; speed_mps={sample_speed}; "
                        f"rx={getattr(self.worker, 'sample_count', 0)}"),
            )
            self._show_toast(title, message, self.WARN)
            self._draw()
            return False

        if not self.estimator.calibrated:
            return reject(
                "НЕТ АКТИВНОГО ПРОФИЛЯ КАЛИБРОВКИ",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                "Для этого корабля и комплектации сначала нужна сохранённая калибровка. Повторно калибровать уже сохранённый профиль не требуется.",
                "BLOCKED_CALIBRATION",
            )
        if not worker_alive:
            return reject(
                "ПОТОК ТЕЛЕМЕТРИИ ОСТАНОВЛЕН",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                "Поток чтения Elite Dangerous не работает. Сначала восстанови LIVE-подключение.",
            )
        if sample is None:
            return reject(
                "НЕТ ПОЛУЧЕННЫХ ДАННЫХ ТЕЛЕМЕТРИИ",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                "HUD ещё не получил ни одного образца из игры. Привязка не выполнялась.",
            )
        if sample_age is None or sample_age > ALIGNMENT_SAMPLE_MAX_AGE_S:
            age_text = "неизвестен" if sample_age is None else f"{sample_age:.2f} с"
            return reject(
                f"ТЕЛЕМЕТРИЯ УСТАРЕЛА ({age_text})",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                f"Последнее измерение старше {ALIGNMENT_SAMPLE_MAX_AGE_S:.2f} с. Дождись свежего LIVE-образца и повтори привязку.",
            )
        # If tracking already exists, F10 must not overwrite inertial velocity
        # with +Z along the current nose. That old behavior made the cone appear
        # to follow thrust/nose direction whenever the user pressed F10 in flight.
        if self.estimator.v_world is not None:
            self.last_alignment_status = "PRESERVED"
            self.last_alignment_time = now
            self.last_alignment_sample_age = sample_age
            self.last_alignment_speed = sample_speed
            self.last_alignment_detail = "active inertial velocity estimate preserved; no moving re-alignment"
            self.status = "ВЕКТОР СКОРОСТИ СОХРАНЁН • ПЕРЕПРИВЯЗКА НА ХОДУ ЗАПРЕЩЕНА"
            self.state_log.write(
                "MANUAL_ALIGNMENT_PRESERVED", calibration_state=self.calibration_state,
                vector_state=self.vector_state,
                detail=(f"F10 ignored to preserve inertial velocity; speed_mps={sample_speed:.4f}; "
                        f"pid={source_pid}; sample_age_s={sample_age:.4f}"),
            )
            self._show_toast(
                "ВЕКТОР СКОРОСТИ СОХРАНЁН",
                "Оценка скорости уже ведётся. F10 не будет заменять фактический вектор направлением носа. Для нового старта остановись почти до 0 м/с — HUD начнёт отслеживание из покоя автоматически.",
                self.ACCENT2,
            )
            self._draw()
            return True

        if sample_speed is None or sample_speed > 0.5:
            return reject(
                "НАПРАВЛЕНИЕ СКОРОСТИ НЕИЗВЕСТНО • НАЧАТЬ ИЗ ПОКОЯ",
                "НУЖНО НАЧАТЬ ИЗ ПОКОЯ",
                "Игра отдаёт модуль скорости, но не её направление. Нельзя безопасно принять нос за направление полёта на ходу: остановись до 0,5 м/с и начни движение. После начала движения HUD сам восстановит вектор по ускорениям.",
            )

        ok = self.estimator.align_to_ship(sample)
        if not ok:
            return reject(
                "РАСЧЁТЧИК НЕ ПРИНЯЛ ОБРАЗЕЦ",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                "Расчётчик отклонил образец телеметрии. Существующий профиль калибровки не удалён.",
            )

        # Materialize the aligned vector immediately. Otherwise the toast could
        # say SUCCESS while the main panel still renders the previous invalid vector.
        try:
            self.latest_vector = self.estimator.update(sample)
        except Exception as exc:
            self.estimator.reset()
            return reject(
                f"ОШИБКА РАСЧЁТА ПОСЛЕ ПРИВЯЗКИ: {type(exc).__name__}: {exc}",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                "Начальная ориентация не прошла проверку расчётчиком. Состояние оставлено неактивным; профиль калибровки сохранён.",
            )

        if not self.latest_vector.get("valid", False):
            if not self.estimator.zero_bias_ready:
                self.last_alignment_status = "CAPTURING_ZERO_BIAS"
                self.last_alignment_time = now
                self.last_alignment_sample_age = sample_age
                self.last_alignment_speed = sample_speed
                self.last_alignment_detail = "stationary zero-bias capture started; velocity tracking is not active yet"
                self._set_lifecycle(
                    vector_state="CAPTURING_ZERO_BIAS",
                    detail="F10 accepted at rest; collecting one-second stationary acceleration baseline",
                )
                self.status = "СБОР НУЛЕВОГО СМЕЩЕНИЯ • НЕ ТРОГАЙ ТЯГУ"
                self._show_toast(
                    "СБОР НУЛЕВОГО СМЕЩЕНИЯ",
                    "Оставь корабль почти неподвижным на 1 секунду. Не нажимай тягу и не вращай корабль. После этого HUD начнёт отслеживать скорость автоматически.",
                    self.ACCENT2,
                    3500,
                )
                self._draw()
                return True
            self.estimator.reset()
            return reject(
                "РАСЧЁТЧИК НЕ ВЕРНУЛ ДОПУСТИМЫЙ ВЕКТОР",
                "ПРИВЯЗКА НЕ ВЫПОЛНЕНА",
                "Полученный вектор не прошёл проверку. HUD не будет показывать ложное подтверждение.",
            )

        self.last_alignment_status = "SUCCESS"
        self.last_alignment_time = now
        self.last_alignment_sample_age = sample_age
        self.last_alignment_speed = sample_speed
        self.last_alignment_detail = "fresh near-zero-speed sample accepted; inertial tracking seeded from rest"
        self._set_lifecycle(vector_state="ACTIVE", detail="manual F10 initialization accepted at near-zero speed")
        self.status = "ОТСЛЕЖИВАНИЕ СКОРОСТИ ИНИЦИАЛИЗИРОВАНО ИЗ ПОКОЯ"
        self.state_log.write(
            "MANUAL_ALIGNMENT_SUCCESS", calibration_state=self.calibration_state,
            vector_state=self.vector_state,
            detail=(f"pid={source_pid}; worker_alive={worker_alive}; sample_age_s={sample_age:.4f}; "
                    f"speed_mps={sample_speed:.4f}; rx={getattr(self.worker, 'sample_count', 0)}; "
                    f"local_xyz=({self.latest_vector.get('sway')}, {self.latest_vector.get('heave')}, "
                    f"{self.latest_vector.get('surge')})"),
        )
        vector_logger = getattr(self, "vector_diagnostics_logger", None)
        if vector_logger is not None:
            try:
                vector_logger.write(
                    "ALIGNMENT", sample, self.latest_vector,
                    self.estimator.last_diagnostics, self.estimator,
                    profile_identity=self.active_profile_identity,
                    queue_drop_count=self.worker.queue_drop_count,
                    detail="Manual Ctrl+Shift+F10 accepted at near-zero speed; velocity starts at zero and is reconstructed from acceleration history",
                )
            except Exception as exc:
                self.vector_diagnostics_error = f"{type(exc).__name__}: {exc}"
        self._show_toast(
            "ОТСЛЕЖИВАНИЕ ЗАПУЩЕНО",
            "Вектор скорости начат с нуля. Теперь ускорения постепенно изменяют мировую скорость, а конус показывает её относительно корпуса.",
            self.ACCENT2,
        )
        self._draw()
        return True

    def _show_toast(self, title: str, message: str, color: str | None = None, duration_ms: int = 5500):
        """Show a non-modal, always-on-top confirmation without blocking telemetry capture."""
        try:
            if self.toast_window is not None and self.toast_window.winfo_exists():
                self.toast_window.destroy()
        except tk.TclError:
            pass
        try:
            toast = tk.Toplevel(self.root)
            toast.overrideredirect(True)
            toast.attributes("-topmost", True)
            toast.configure(bg="#0b1a2a")
            accent = color or self.ACCENT
            frame = tk.Frame(toast, bg="#0b1a2a", highlightbackground=accent, highlightthickness=2)
            frame.pack(fill="both", expand=True)
            tk.Label(frame, text=title, bg="#0b1a2a", fg=accent,
                     font=("Segoe UI", 12, "bold"), anchor="w").pack(fill="x", padx=14, pady=(10, 3))
            tk.Label(frame, text=message, bg="#0b1a2a", fg=self.TEXT,
                     font=("Segoe UI", 9), justify="left", wraplength=430,
                     anchor="w").pack(fill="x", padx=14, pady=(0, 10))
            self.root.update_idletasks()
            x = self.root.winfo_rootx() + max(10, (self.root.winfo_width() - 460) // 2)
            y = self.root.winfo_rooty() + 48
            toast.geometry(f"460x104+{x}+{y}")
            self.toast_window = toast
            toast.after(duration_ms, lambda w=toast: self._close_toast(w))
        except Exception:
            # The persistent status banner below remains the fallback notification.
            self.toast_window = None

    def _close_toast(self, window):
        try:
            if window.winfo_exists():
                window.destroy()
        except tk.TclError:
            pass
        if self.toast_window is window:
            self.toast_window = None

    def _update_calibration_controls(self):
        active = self.worker.calibration_active
        if self.settings_calibration_button is not None:
            try:
                self.settings_calibration_button.configure(
                    text="Завершить и сохранить калибровку" if active else "Начать калибровку"
                )
            except tk.TclError:
                self.settings_calibration_button = None
        if self.settings_calibration_progress is not None:
            try:
                if active:
                    count, duration = self.worker.calibration_progress()
                    coverage = self.worker.calibration_axis_coverage()
                    short = "  ".join(f"{key} {value:.1f}s" for key, value in coverage.items())
                    self.settings_calibration_progress.configure(
                        text=f"Запись идёт: {duration:.1f} с • {count} отсчётов\n{short}"
                    )
                elif self.estimator.calibrated:
                    metrics = self.estimator.calibration.get("metrics", {})
                    self.settings_calibration_progress.configure(
                        text=f"Калибровка сохранена • RMSE {metrics.get('rmse_mps', 0.0):.2f} м/с"
                    )
                else:
                    self.settings_calibration_progress.configure(text="Калибровка ещё не выполнена")
            except tk.TclError:
                self.settings_calibration_progress = None

    def toggle_calibration(self):
        """Capture, fit, atomically persist, re-read, and activate a calibration profile."""
        if self.worker.calibration_active:
            samples = self.worker.finish_calibration_capture()
            self._set_lifecycle(calibration_state="VALIDATING", vector_state="BLOCKED_CALIBRATION",
                                detail=f"calibration capture finished; samples={len(samples)}")
            self.status = "КАЛИБРОВКА ЗАВЕРШЕНА • ПРОВЕРЯЮ ДАННЫЕ"
            self.notice_text = "CALIBRATION FINISHED • VALIDATING DATA"
            self.notice_until = time.monotonic() + 10.0
            self._update_calibration_controls()
            self._show_toast(
                "КАЛИБРОВКА ЗАВЕРШЕНА",
                f"Получено {len(samples)} измерений. Проверяю направления, качество модели и сохранение профиля…",
                self.ACCENT2, 2200,
            )
            self._draw()
            previous_profile = self.estimator.calibration
            previous_vector = list(self.estimator.v_world) if self.estimator.v_world is not None else None
            previous_sample = self.estimator.last_sample
            try:
                profile, final_vector = fit_universal_calibration(
                    samples, self.settings.get("angles_degrees", False)
                )
                if not isinstance(final_vector, (list, tuple)) or len(final_vector) != 3:
                    raise ValueError("Расчётный модуль не вернул трёхкомпонентный начальный вектор")
                if not all(math.isfinite(float(value)) for value in final_vector):
                    raise ValueError("Начальный вектор содержит NaN/Inf")
                calibration_context = self.calibration_context or self.ship_context
                active_path = self.profile_manager.path_for(calibration_context)
                if active_path is None:
                    raise RuntimeError("Не удалось подтвердить FID, ShipID и комплектацию корабля. Калибровка не сохранена.")
                active_path.parent.mkdir(parents=True, exist_ok=True)
                profile_to_save = dict(profile)
                profile_to_save["ship_profile"] = {
                    "profile_key": calibration_context.get("profile_key"),
                    "mobility_fingerprint": calibration_context.get("mobility_fingerprint"),
                    "ship": calibration_context.get("ship"),
                    "ship_name": calibration_context.get("ship_name"),
                    "ship_ident": calibration_context.get("ship_ident"),
                }
                read_back = save_json_atomic_verified(
                    active_path, profile_to_save,
                    validator=lambda value: VectorEstimator._valid_profile(value) is not None,
                )
                if read_back.get("gains_mps2_per_raw") != profile.get("gains_mps2_per_raw"):
                    raise ValueError("Проверка файла: коэффициенты после повторного чтения не совпадают")
                activated = self.estimator.set_calibration(read_back, final_vector, samples[-1])
                if not activated or not self.estimator.calibrated:
                    raise RuntimeError("Профиль сохранён, но расчётный модуль его не активировал")
                self.latest_sample = samples[-1]
                candidate_vector = self.estimator.update(samples[-1])
                if not candidate_vector.get("valid", False):
                    raise RuntimeError(
                        "Профиль принят, но начальный вектор не активирован: "
                        + str(candidate_vector.get("state", "неизвестное состояние"))
                    )
                self.latest_vector = candidate_vector
                self.calibration_source = str(active_path)
                self.current_profile_path = active_path
                self._set_lifecycle(calibration_state="SAVED", vector_state="ACTIVE",
                                    detail="profile atomically saved, read back, validated, and accepted by estimator")
                metrics = read_back["metrics"]
                gains = read_back["gains_mps2_per_raw"]
                self.status = f"КАЛИБРОВКА АКТИВИРОВАНА • RMSE {metrics['rmse_mps']:.2f} м/с"
                self.notice_text = f"CALIBRATION VERIFIED • VECTOR ACTIVE • RMSE {metrics['rmse_mps']:.2f} m/s"
                self.notice_until = time.monotonic() + 12.0
                self.last_calibration_error = ""
                details = (
                    f"Профиль сохранён и повторно прочитан: {active_path}\n"
                    f"Surge +/−: {gains['surge_forward']:.2f} / {gains['surge_reverse']:.2f}\n"
                    f"Sway ±: {gains['sway_symmetric']:.2f} • Heave ±: {gains['heave_symmetric']:.2f}\n"
                    f"RMSE: {metrics['rmse_mps']:.2f} м/с • {metrics['samples']} отсчётов\n"
                    "Расчётный модуль подтвердил активацию профиля и начального вектора."
                )
                self._show_toast("КАЛИБРОВКА ПРОВЕРЕНА И АКТИВИРОВАНА", details, self.ACCENT, 11000)
            except Exception as exc:
                self.last_calibration_error = str(exc)
                # Roll back the on-disk profile if activation failed after writing the candidate.
                try:
                    rollback_path = self._active_calibration_path()
                    if previous_profile is not None:
                        save_json_atomic_verified(
                            rollback_path, previous_profile,
                            validator=lambda value: VectorEstimator._valid_profile(value) is not None,
                        )
                    else:
                        rollback_path.unlink(missing_ok=True)
                except Exception as rollback_exc:
                    self.last_calibration_error += f"; ошибка отката файла: {rollback_exc}"
                # Keep the previous working profile active when a new calibration fails.
                if previous_profile is not None:
                    self.estimator.set_calibration(previous_profile, previous_vector, previous_sample)
                    self._set_lifecycle(calibration_state="SAVED", vector_state="NEEDS_ALIGNMENT",
                                        detail=f"new calibration rejected; previous profile retained: {exc}")
                else:
                    self.estimator.set_calibration(None)
                    self._set_lifecycle(calibration_state="INVALID", vector_state="BLOCKED_CALIBRATION",
                                        detail=f"calibration failed: {exc}")
                self.status = f"ОШИБКА КАЛИБРОВКИ • {str(exc)[:26]}"
                self.notice_text = "CALIBRATION FAILED • PROFILE NOT ACTIVATED"
                self.notice_until = time.monotonic() + 15.0
                self._show_toast("КАЛИБРОВКА НЕ ПОДТВЕРЖДЕНА", str(exc), self.WARN, 10000)
            self._update_calibration_controls()
            self._draw()
            return

        if self.latest_sample is None:
            messagebox.showwarning(
                "Калибровка не начата",
                "Сначала дождитесь, чтобы HUD получил телеметрию корабля. В верхней строке должна отображаться GAME SPEED.",
                parent=self.root,
            )
            return
        if not self.demo and not self._active_calibration_path():
            messagebox.showwarning(
                "Корабль ещё не распознан",
                "Для калибровки нужен точный профиль текущего корабля: Commander FID, ShipID и отпечаток комплектации двигателей. Дождись чтения Journal Loadout.",
                parent=self.root,
            )
            return
        if self.latest_sample.speed > 0.75:
            messagebox.showwarning(
                "Калибровка не начата",
                f"Для начала калибровки нужна почти нулевая скорость (до 0,75 м/с).\nСейчас: {self.latest_sample.speed:.2f} м/с.",
                parent=self.root,
            )
            return
        if any(abs(value) > 0.10 for value in
               (self.latest_sample.surge, self.latest_sample.sway, self.latest_sample.heave)):
            messagebox.showwarning(
                "Калибровка не начата",
                "Отпусти тягу по всем осям и дождись, пока показания ускорений станут почти нулевыми.",
                parent=self.root,
            )
            return

        self.calibration_context = dict(self.ship_context or {})
        self.worker.begin_calibration_capture(self.latest_sample)
        self.estimator.reset()
        self.last_calibration_error = ""
        self._set_lifecycle(calibration_state="RECORDING", vector_state="BLOCKED_CALIBRATION",
                            detail="six-axis calibration capture started")
        self.notice_text = "CALIBRATION STARTED • 6 AXIS PULSES"
        self.notice_until = 0.0
        self.status = "КАЛИБРОВКА НАЧАЛАСЬ • ВЫПОЛНИ 6 ИМПУЛЬСОВ"
        self._update_calibration_controls()
        self._show_toast(
            "КАЛИБРОВКА НАЧАЛАСЬ",
            "Выполни по одному импульсу: вперёд, назад, влево, вправо, вверх, вниз. Используй свои назначенные клавиши ED. Отпускай тягу между импульсами. Завершить: Ctrl+Shift+F12.",
            self.ACCENT2, 10000,
        )
        self._draw()

    def clear_calibration(self):
        if not messagebox.askyesno(
            "Удалить калибровку?",
            "Будут удалены коэффициенты текущей конфигурации. Для отображения вектора потребуется новая калибровка.",
            parent=self.root,
        ):
            return
        self.worker.finish_calibration_capture()
        self.estimator.set_calibration(None)
        removed_paths = []
        path = self._active_calibration_path()
        try:
            if path is not None and path.exists():
                path.unlink()
                removed_paths.append(str(path))
        except Exception as exc:
            self.last_calibration_error = f"Не удалось удалить {path}: {exc}"
        self._set_lifecycle(calibration_state="MISSING", vector_state="BLOCKED_CALIBRATION",
                            detail="calibration deleted: " + (", ".join(removed_paths) or "no file found"))
        self.latest_vector = {"speed": self.latest_sample.speed if self.latest_sample else 0.0,
                              "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0, "valid": False}
        self.status = "КАЛИБРОВКА УДАЛЕНА • CTRL+SHIFT+F12"
        self.notice_text = "CALIBRATION REMOVED"
        self.notice_until = time.monotonic() + 6.0
        self._show_toast("КАЛИБРОВКА УДАЛЕНА", "Для расчёта направления скорости потребуется новая калибровка.", self.WARN)
        self._update_calibration_controls()
        self._draw()

    def _drag_start(self, event):
        if self.click_through:
            return
        # Allow dragging only in the header strip.
        if event.y <= 34:
            self.drag_origin = (event.x_root, event.y_root,
                                self.root.winfo_x(), self.root.winfo_y())

    def _drag_move(self, event):
        if self.click_through or not self.drag_origin:
            return
        sx, sy, wx, wy = self.drag_origin
        new_x = wx + event.x_root - sx
        new_y = wy + event.y_root - sy
        self.root.geometry(f"+{new_x}+{new_y}")
        if self.ship_window is not None:
            try:
                self.ship_window.geometry(f"+{new_x + 528}+{new_y}")
            except tk.TclError:
                pass

    def _drag_stop(self, event):
        was_dragging = self.drag_origin is not None
        self.drag_origin = None
        if self.click_through or not was_dragging:
            return
        if event.y <= 34 and event.x >= 776:
            self.close()
        elif event.y <= 34 and event.x >= 738:
            self.open_settings()

    def _poll_queue(self):
        """Consume telemetry and always reschedule the UI heartbeat, even on errors."""
        if self._closed:
            return
        tick = time.monotonic()
        try:
            self.ui_tick_count += 1
            if self.ui_last_tick is not None:
                dt = tick - self.ui_last_tick
                if dt > 0:
                    instant_hz = 1.0 / dt
                    self.ui_hz = instant_hz if self.ui_hz <= 0 else (0.75 * self.ui_hz + 0.25 * instant_hz)
            self.ui_last_tick = tick

            while True:
                try:
                    sample, status = self.worker.queue.get_nowait()
                except queue.Empty:
                    break
                self.status = status
                if sample is not None:
                    # Always publish raw inputs first. A vector-estimator exception
                    # must not prevent the live telemetry fields from refreshing.
                    self.latest_sample = sample
                    try:
                        if self.demo and self.estimator.calibrated and self.estimator.v_world is None:
                            self.estimator.align_to_ship(sample, allow_moving=True)
                        self.latest_vector = self.estimator.update(sample)
                        if not self.estimator.calibrated:
                            missing_state = "INVALID" if self.calibration_state == "INVALID" else "MISSING"
                            self._set_lifecycle(calibration_state=missing_state, vector_state="BLOCKED_CALIBRATION",
                                                detail="live sample received without a valid calibration")
                        elif not self.estimator.zero_bias_ready:
                            self._set_lifecycle(calibration_state="SAVED", vector_state="CAPTURING_ZERO_BIAS",
                                                detail=str(self.latest_vector.get("state", "capturing stationary acceleration baseline")))
                        elif self.latest_vector.get("valid", False):
                            self._set_lifecycle(calibration_state="SAVED", vector_state="ACTIVE",
                                                detail="estimator produced a valid local velocity vector")
                        else:
                            self._set_lifecycle(calibration_state="SAVED", vector_state="NEEDS_ALIGNMENT",
                                                detail=str(self.latest_vector.get("state", "vector not initialized")))
                    except Exception as exc:
                        self.ui_error = f"VECTOR UPDATE • {type(exc).__name__}: {exc}"
                        self.ui_last_error_time = tick
                        self.estimator.last_diagnostics = {
                            "sample_timestamp": float(sample.timestamp),
                            "rotation_unit": "degrees" if self.estimator.angles_degrees else "radians",
                            "estimator_state": f"CALCULATION ERROR: {type(exc).__name__}: {exc}",
                            "estimator_valid": False,
                        }
                        self.latest_vector = {
                            "speed": sample.speed, "vector_speed": None,
                            "surge": 0.0, "sway": 0.0, "heave": 0.0,
                            "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                            "velocity_body_mps": None, "velocity_world_mps": None,
                            "acceleration_body_mps2": None,
                            "state": "ОШИБКА РАСЧЁТА ВЕКТОРА",
                        }
                    if getattr(self, "vector_diagnostics_logger", None) is not None:
                        try:
                            self.vector_diagnostics_logger.write(
                                "SAMPLE", sample, self.latest_vector,
                                self.estimator.last_diagnostics, self.estimator,
                                profile_identity=self.active_profile_identity,
                                queue_drop_count=self.worker.queue_drop_count,
                            )
                        except Exception as exc:
                            self.vector_diagnostics_error = f"{type(exc).__name__}: {exc}"
                else:
                    # Keep last raw sample on temporary read failures so the user can
                    # inspect its values; the age/STALE badge will show it is not live.
                    self.status = status

            if self.worker.ship_state:
                try:
                    self._activate_profile_for_ship(self.worker.ship_state)
                except Exception as exc:
                    self.ui_error = f"SHIP PROFILE • {type(exc).__name__}: {exc}"
                    self.ui_last_error_time = tick

            try:
                self._draw()
            except Exception as exc:
                self.ui_error = f"UI DRAW • {type(exc).__name__}: {exc}"
                self.ui_last_error_time = tick

            if tick - self.last_ui_debug_write >= 1.0:
                sample = self.latest_sample
                age = max(0.0, tick - sample.timestamp) if sample is not None else None
                try:
                    UI_DEBUG_FILE.write_text("\n".join([
                        f"ED Flight Vector HUD {APP_VERSION}",
                        f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                        f"App PID: {os.getpid()}",
                        f"Alignment status: {self.last_alignment_status}",
                        f"Alignment detail: {self.last_alignment_detail or 'none'}",
                        f"Alignment sample age: {self.last_alignment_sample_age}",
                        f"Alignment speed: {self.last_alignment_speed}",
                        f"UI ticks: {self.ui_tick_count}",
                        f"UI rate: {self.ui_hz:.2f} Hz",
                        f"UI last error: {self.ui_error or 'none'}",
                        f"Taskbar style applied: {self.taskbar_style_applied}",
                        f"Main window borderless requested: True",
                        f"Click-through requested: {self.click_through}",
                        f"Window style error: {self.window_style_error or 'none'}",
                        f"Window opacity: {self.settings.get('alpha', DEFAULT_SETTINGS['alpha'])}",
                        f"Ship panel enabled: {self.ship_panel_enabled}",
                        f"Zero bias ready: {self.estimator.zero_bias_ready}",
                        f"Zero bias state: {self.estimator.zero_bias_state}",
                        f"Zero bias world m/s2: {self.estimator.zero_bias_world_mps2}",
                        f"Worker alive: {self.worker.is_alive()}",
                        f"Worker samples: {self.worker.sample_count}",
                        f"Worker loops: {self.worker.iteration_count}",
                        f"Worker queue depth: {self.worker.queue.qsize()}",
                        f"Worker queue dropped items: {self.worker.queue_drop_count}",
                        f"Worker changed values: {self.worker.value_change_count}",
                        f"Changed channels: {json.dumps(self.worker.channel_change_counts, ensure_ascii=False)}",
                        f"Last sample age: {age:.3f}s" if age is not None else "Last sample age: none",
                        f"Worker error: {self.worker.last_worker_error or 'none'}",
                        f"Connection: {self.status}",
                        f"Vector diagnostics CSV: {self.vector_diagnostics_logger.path if self.vector_diagnostics_logger else self.vector_diagnostics_error or 'not available'}",
                        f"Vector diagnostics rows: {self.vector_diagnostics_logger.samples_written if self.vector_diagnostics_logger else 0}",
                        f"Estimator world velocity: {getattr(self.estimator, 'v_world', None)}",
                        f"Estimator body velocity: {self.estimator.last_diagnostics.get('body_velocity')}",
                        f"Estimator orientation deg P/R/Y: ({self.estimator.last_diagnostics.get('pitch_deg')}, {self.estimator.last_diagnostics.get('roll_deg')}, {self.estimator.last_diagnostics.get('yaw_deg')})",
                        f"Estimator orientation delta deg P/R/Y: ({self.estimator.last_diagnostics.get('orientation_delta_pitch_deg')}, {self.estimator.last_diagnostics.get('orientation_delta_roll_deg')}, {self.estimator.last_diagnostics.get('orientation_delta_yaw_deg')})",
                        f"Rotation model: {ROTATION_MODEL_ID}",
                        f"Body axes: {BODY_FRAME_CONVENTION}",
                    ]) + "\n", encoding="utf-8")
                except Exception:
                    pass
                self.last_ui_debug_write = tick
        except Exception as exc:
            self.ui_error = f"UI POLL • {type(exc).__name__}: {exc}"
            self.ui_last_error_time = tick
            try:
                write_debug_report([
                    f"ED Flight Vector HUD {APP_VERSION}",
                    f"UI error: {self.ui_error}",
                    f"UI ticks: {self.ui_tick_count}",
                    f"UI rate: {self.ui_hz:.2f} Hz",
                    f"Worker samples: {self.worker.sample_count}",
                    f"Worker loops: {self.worker.iteration_count}",
                    f"Worker error: {self.worker.last_worker_error or 'none'}",
                ])
            except Exception:
                pass
        finally:
            # This is deliberately in finally. One bad frame can never permanently
            # stop future UI updates while leaving the last rendered frame on screen.
            if not self._closed:
                try:
                    # Target 30 Hz wall-clock cadence. Rendering time is included,
                    # rather than adding a full 30 ms sleep after every drawn frame.
                    elapsed = time.monotonic() - tick
                    delay_ms = max(1, int(round((1.0 / 30.0 - elapsed) * 1000.0)))
                    self.root.after(delay_ms, self._poll_queue)
                except tk.TclError:
                    pass

    def _draw_text(self, x, y, text, fill=None, size=10, anchor="center", weight="normal", canvas=None):
        target = canvas if canvas is not None else self.canvas
        target.create_text(x, y, text=text, fill=fill or self.TEXT,
                           font=("Segoe UI", size, weight), anchor=anchor)

    def _draw_panel(self, x, y, w, h, title, x_name, y_name, vx, vy, x_value, y_value,
                    range_speed, subtitle):
        c = self.canvas
        c.create_rectangle(x, y, x + w, y + h, fill=self.PANEL, outline=self.PANEL_EDGE, width=1)
        self._draw_text(x + 12, y + 14, title, self.TEXT, 10, "w", "bold")
        self._draw_text(x + w - 12, y + 14, subtitle, self.MUTED, 8, "e")

        cx = x + w / 2
        cy = y + 125
        radius = 73
        c.create_oval(cx - radius, cy - radius, cx + radius, cy + radius,
                      outline=self.GRID, width=1)
        c.create_oval(cx - radius * .5, cy - radius * .5, cx + radius * .5,
                      cy + radius * .5, outline="#1a3044", width=1, dash=(2, 4))
        c.create_line(cx - radius, cy, cx + radius, cy, fill=self.GRID, width=1)
        c.create_line(cx, cy - radius, cx, cy + radius, fill=self.GRID, width=1)
        c.create_oval(cx - 2, cy - 2, cx + 2, cy + 2, fill=self.MUTED, outline="")

        # Coordinates are normalized to the configured display range.
        nx = max(-1.0, min(1.0, vx / range_speed)) if range_speed > 0 else 0.0
        ny = max(-1.0, min(1.0, vy / range_speed)) if range_speed > 0 else 0.0
        px = cx + nx * radius
        py = cy - ny * radius
        c.create_line(cx, cy, px, py, fill=self.ACCENT, width=2, arrow=tk.LAST, arrowshape=(8, 10, 4))
        c.create_oval(px - 6, py - 6, px + 6, py + 6, fill=self.ACCENT, outline="#e0fff4", width=1)

        self._draw_text(cx, y + 36, y_name + " +", self.MUTED, 8)
        self._draw_text(cx, y + 214, y_name + " −", self.MUTED, 8)
        self._draw_text(x + 10, cy + 1, x_name + " −", self.MUTED, 8, "w")
        self._draw_text(x + w - 10, cy + 1, x_name + " +", self.MUTED, 8, "e")
        x_label = f"{x_name}: {x_value:+.1f} m/s" if x_value is not None else f"{x_name}: —"
        y_label = f"{y_name}: {y_value:+.1f} m/s" if y_value is not None else f"{y_name}: —"
        self._draw_text(x + 12, y + h - 12, x_label, self.ACCENT2 if x_value is not None else self.WARN, 8, "w")
        self._draw_text(x + w - 12, y + h - 12, y_label, self.ACCENT2 if y_value is not None else self.WARN, 8, "e")

    def _draw_axis_card(self, x, y, w, h, axis, name, positive, negative, value,
                        scale, color, valid=True):
        c = self.canvas
        c.create_rectangle(x, y, x + w, y + h, fill="#0a1927", outline=self.PANEL_EDGE, width=1)
        self._draw_text(x + 13, y + 13, f"{axis}  /  {name}", self.TEXT, 9, "w", "bold")
        shown = f"{value:+.1f} m/s" if valid and value is not None else "— m/s"
        self._draw_text(x + w - 13, y + 13, shown, color if valid else self.WARN, 12, "e", "bold")
        left, right = x + 24, x + w - 24
        mid = (left + right) / 2
        bar_y = y + 43
        c.create_line(left, bar_y, right, bar_y, fill="#243b4f", width=8, capstyle=tk.ROUND)
        c.create_line(mid, bar_y - 9, mid, bar_y + 9, fill="#7790a4", width=1)
        if valid and value is not None and scale > 0:
            frac = max(-1.0, min(1.0, float(value) / scale))
            end = mid + frac * ((right - left) / 2)
            c.create_line(mid, bar_y, end, bar_y, fill=color, width=8, capstyle=tk.ROUND)
            c.create_oval(end - 4, bar_y - 4, end + 4, bar_y + 4,
                          fill=color, outline="#eafcff", width=1)
        tag = positive if valid and (value or 0) >= 0 else negative
        self._draw_text(x + 13, y + h - 10, negative, self.MUTED, 7, "w")
        self._draw_text(x + w - 13, y + h - 10, positive, self.MUTED, 7, "e")
        self._draw_text(mid, y + h - 10, tag if valid else "ОЖИДАНИЕ ВЕКТОРА",
                        color if valid else self.WARN, 7, "center", "bold")

    def _draw_vector_view(self, x, y, w, h, vector, valid):
        """Draw a 3D velocity cone in a fixed cockpit reference view.

        The camera looks along the ship's +Z axis. A forward velocity shows
        the cone base, lateral drift shows its side, and reverse velocity shows
        the apex. Axis values remain independent numerical readouts.
        """
        c = self.canvas
        c.create_rectangle(x, y, x + w, y + h, fill=self.PANEL, outline=self.PANEL_EDGE, width=1)
        self._draw_text(x + 12, y + 13, "3D ВЕКТОР СКОРОСТИ", self.TEXT, 9, "w", "bold")
        self._draw_text(x + w - 12, y + 13, "ВИД ИЗ КАБИНЫ  •  +Z В ЭКРАН", self.MUTED, 7, "e")

        vx, vy, vz = vector if vector is not None else (None, None, None)
        values = {"X": vx, "Y": vy, "Z": vz}
        axis_colors = {"X": self.ACCENT2, "Y": "#b8a5ff", "Z": "#f4c66b"}
        card_centers = {"X": x + 70, "Y": x + w * 0.50, "Z": x + w - 70}
        for axis in ("X", "Y", "Z"):
            color = axis_colors[axis]
            shown = f"{values[axis]:+.1f} m/s" if valid and values[axis] is not None else "— m/s"
            bx, by = card_centers[axis], y + 39
            box_w, box_h = 92, 20
            c.create_rectangle(bx - box_w / 2, by - box_h / 2,
                               bx + box_w / 2, by + box_h / 2,
                               fill="#071522", outline=color if valid else self.PANEL_EDGE, width=1)
            self._draw_text(bx, by, f"{axis}  {shown}", color if valid else self.WARN,
                            7, "center", "bold")

        cx, cy = x + w * 0.50, y + 105
        # Fixed cockpit reference axes: +X to the right, +Y upward, +Z into screen.
        c.create_oval(cx - 43, cy - 36, cx + 43, cy + 36,
                      outline="#20394c", width=1, dash=(2, 4))
        c.create_line(cx - 57, cy, cx + 57, cy, fill="#294458", width=1, dash=(3, 4))
        c.create_line(cx, cy - 44, cx, cy + 44, fill="#294458", width=1, dash=(3, 4))
        self._draw_text(cx - 62, cy, "−X", self.MUTED, 6, "e")
        self._draw_text(cx + 62, cy, "+X", self.ACCENT2, 6, "w")
        self._draw_text(cx, cy - 47, "+Y", "#b8a5ff", 6, "center")
        self._draw_text(cx, cy + 47, "−Y", self.MUTED, 6, "center")

        geometry = velocity_cone_geometry(vector, center=(cx, cy)) if valid else None
        if geometry is not None:
            base2 = geometry["base_points_2d"]
            apex2 = geometry["apex_2d"]

            # The base is deliberately translucent/open: filling it as an
            # opaque disk made every positive-Z vector look like a flat plane
            # and completely hid the apex displacement for oblique motion.
            if geometry["base_visible"]:
                flat = [coordinate for point in base2 for coordinate in point]
                c.create_polygon(*flat, fill="#0c3948", stipple="gray25",
                                 outline="", width=0)

            # Lightly shaded front-facing facets provide volume from side and
            # rear views. They are supplemental; the wireframe below is always
            # drawn, including when Z is positive.
            for face in geometry["faces"]:
                points = [coordinate for point in face["points"] for coordinate in point]
                normal_size = max(1e-9, _norm3(face["normal"]))
                nz = min(1.0, abs(face["normal"][2]) / normal_size)
                fill = "#12475a" if nz > 0.45 else "#0b2d40"
                c.create_polygon(*points, fill=fill, stipple="gray50",
                                 outline="", width=0)

            # Draw three tapered cross-section rings along the cone. These
            # rings shrink toward the apex and make depth obvious in the +Z
            # base-on view instead of collapsing to a single ellipse.
            ring_colors = ("#4ba99e", "#398b86", "#286d70")
            for ring, ring_color in zip(geometry["rings_2d"], ring_colors):
                flat_ring = [coordinate for point in ring for coordinate in point]
                c.create_line(*flat_ring, fill=ring_color, width=1,
                              smooth=True, splinesteps=24)

            # Eight longitudinal generators expose the apex offset in every
            # direction. In particular, positive Z with non-zero X/Y now
            # visibly tilts the cone instead of showing a centered disk.
            for index in geometry["generator_indices"]:
                base_point = base2[index]
                c.create_line(base_point[0], base_point[1], apex2[0], apex2[1],
                              fill="#5ce0b5", width=1)

            # Front rim, base center axis, and apex marker. The apex is always
            # drawn at its projected position, not at the HUD center.
            flat_base = [coordinate for point in base2 for coordinate in point]
            c.create_line(*flat_base, fill="#80f3d0", width=2,
                          smooth=True, splinesteps=24)
            c.create_line(cx, cy, apex2[0], apex2[1],
                          fill="#5ce0b5", width=1, dash=(2, 3))
            c.create_oval(apex2[0] - 4, apex2[1] - 4,
                          apex2[0] + 4, apex2[1] + 4,
                          fill="#5ce0b5", outline="#eafff8", width=1)

            total = geometry["magnitude"]
            azimuth = math.degrees(math.atan2(vx, vz))
            elevation = math.degrees(math.asin(max(-1.0, min(1.0, vy / total))))
            view_names = {"BASE": "ОСНОВАНИЕ", "SIDE": "СБОКУ", "APEX": "ВЕРШИНА", "OBLIQUE": "ПОД УГЛОМ"}
            vec_line = (f"{total:.1f} м/с  •  AZ {azimuth:+.0f}°  •  EL {elevation:+.0f}°"
                        f"  •  {view_names.get(geometry['view_mode'], '3D')}")
            vec_color = self.ACCENT
        else:
            self._draw_text(cx, cy, "НЕТ ВЕКТОРА", self.WARN, 8, "center", "bold")
            vec_line = "НАПРАВЛЕНИЕ НЕ ДОСТУПНО  •  НУЖНА АКТУАЛЬНАЯ ТЕЛЕМЕТРИЯ"
            vec_color = self.WARN
        self._draw_text(x + 12, y + 157, vec_line, vec_color, 6, "w", "bold")

        sample = self.latest_sample
        channels = [
            ("ACCEL X / SWAY", sample.sway if sample is not None else None, self.ACCENT2),
            ("ACCEL Y / HEAVE", sample.heave if sample is not None else None, "#b8a5ff"),
            ("ACCEL Z / SURGE", sample.surge if sample is not None else None, "#f4c66b"),
        ]
        cell_gap = 10
        cell_w = (w - 24 - cell_gap * 2) / 3
        for i, (label, value, color) in enumerate(channels):
            left = x + 12 + i * (cell_w + cell_gap)
            shown = f"{value:+.3f} G" if value is not None else "— G"
            self._draw_text(left, y + 177, f"{label}   {shown}", color, 6, "w", "bold")
            bar_left, bar_right, bar_y = left + 2, left + cell_w - 3, y + 193
            mid = (bar_left + bar_right) / 2
            c.create_line(bar_left, bar_y, bar_right, bar_y, fill="#23394c", width=5, capstyle=tk.ROUND)
            c.create_line(mid, bar_y - 5, mid, bar_y + 5, fill="#7891a7", width=1)
            if value is not None:
                endpoint = mid + max(-1.0, min(1.0, float(value))) * ((bar_right - bar_left) / 2)
                c.create_line(mid, bar_y, endpoint, bar_y, fill=color, width=5, capstyle=tk.ROUND)
                c.create_oval(endpoint - 3, bar_y - 3, endpoint + 3, bar_y + 3, fill=color, outline="")

        if sample is not None:
            attitude = attitude_readout(sample, self.settings.get("angles_degrees", False))
            self._draw_text(x + 12, y + 222, attitude, "#c9b9ff", 6, "w", "bold")
        else:
            self._draw_text(x + 12, y + 222, "ATTITUDE   PITCH —   ROLL —   YAW —", self.MUTED, 7, "w")

    def _ship_display_name(self, ship_id):
        """Convert Journal ship identifiers into compact cockpit labels."""
        if not ship_id:
            return "UNKNOWN SHIP"
        key = str(ship_id).strip().lower()
        known = {
            "imperialcourier": "IMPERIAL COURIER",
            "type9_heavy": "TYPE-9 HEAVY",
            "type10": "TYPE-10 DEFENDER",
            "type11": "TYPE-11 PROSPECTOR",
            "python_nx": "PYTHON MK II",
            "python": "PYTHON",
            "krait_mkii": "KRAIT MK II",
            "ferdelance": "FER-DE-LANCE",
            "federation_corvette": "FEDERAL CORVETTE",
            "belugaliner": "BELUGA LINER",
            "mandalay": "MANDALAY",
        }
        if key in known:
            return known[key]
        return key.replace("_", " ").replace("-", " ").upper()

    def _draw_ship_panel(self, x, y, w, h, state, canvas=None):
        c = canvas if canvas is not None else self.canvas
        c.create_rectangle(x, y, x + w, y + h, fill=self.PANEL, outline=self.PANEL_EDGE, width=1)
        self._draw_text(x + 10, y + 13, "КОРАБЛЬ / ТТХ", self.TEXT, 9, "w", "bold", canvas=c)
        if not state or not state.get("ship"):
            self._draw_text(x + 10, y + 58, "ОЖИДАНИЕ JOURNAL LOADOUT", self.WARN, 8, "w", "bold", canvas=c)
            self._draw_text(x + 10, y + 78, "Вектор доступен после чтения телеметрии", self.MUTED, 7, "w", canvas=c)
            self._draw_pips_panel(x, y + 146, w, state or {}, canvas=c)
            return

        self._draw_text(x + 10, y + 38, self._ship_display_name(state.get("ship")), self.ACCENT2, 10, "w", "bold", canvas=c)
        ship_name = state.get("ship_name") or "без имени"
        ident = state.get("ship_ident") or "без ID"
        self._draw_text(x + 10, y + 54,
                        f"{ship_name}  •  {ident}  •  #{state.get('ship_id') or '—'}",
                        self.MUTED, 7, "w", canvas=c)

        mass = state.get("current_mass_t")
        fuel = state.get("fuel_main_t")
        cargo = state.get("cargo_t")
        stats = []
        if mass is not None: stats.append(f"МАССА {mass:.0f} т")
        if fuel is not None: stats.append(f"ТОПЛИВО {fuel:.1f} т")
        if cargo is not None: stats.append(f"ГРУЗ {cargo:.0f} т")
        self._draw_text(x + 10, y + 82, "   |   ".join(stats) if stats else "ТТХ ожидают Status.json",
                        self.TEXT, 6, "w", "bold", canvas=c)

        engine = state.get("engine") or {}
        engine_label = str(engine.get("blueprint") or "штатные двигатели")
        if engine.get("level") is not None:
            engine_label += f" G{engine.get('level')}"
        modifiers = []
        if engine.get("optimal_mass_t") is not None:
            modifiers.append(f"OPT {engine['optimal_mass_t']:.0f} т")
        if engine.get("performance_pct") is not None:
            modifiers.append(f"PERF {engine['performance_pct']:.0f}%")
        self._draw_text(x + 10, y + 108, "ДВИГАТЕЛИ", self.MUTED, 6, "w", "bold", canvas=c)
        self._draw_text(x + 10, y + 123, engine_label[:26] + ("  " + " / ".join(modifiers) if modifiers else ""),
                        self.ACCENT2, 6, "w", canvas=c)
        self._draw_pips_panel(x, y + 145, w, state, canvas=c)

        profile = state.get("profile_key") or "FID/ShipID —"
        fingerprint = (state.get("mobility_fingerprint") or "")[:8]
        if self.estimator.calibrated:
            profile_status, profile_color = "CAL OK", self.ACCENT
        else:
            profile_status, profile_color = "НУЖНА КАЛИБРОВКА", self.WARN
        self._draw_text(x + 10, y + h - 12,
                        f"{profile}  /  FIT {fingerprint or '—'}  /  {profile_status}",
                        profile_color, 6, "w", "bold", canvas=c)

    def _draw_pips_panel(self, x, y, w, state, canvas=None):
        """Show all three live distributor pips from Status.json, not ENG alone."""
        c = canvas if canvas is not None else self.canvas
        pips = [
            ("SYS", state.get("sys_pips"), "#69c9ff"),
            ("ENG", state.get("eng_pips"), self.ACCENT),
            ("WEP", state.get("wep_pips"), "#f4c66b"),
        ]
        gap = 7
        cell_w = (w - 20 - gap * 2) / 3
        for i, (label, value, color) in enumerate(pips):
            left = x + 10 + i * (cell_w + gap)
            shown = f"{value:.1f}" if value is not None else "—"
            self._draw_text(left, y + 7, f"{label} {shown}/4", color, 7, "w", "bold", canvas=c)
            bar_y = y + 20
            c.create_rectangle(left, bar_y, left + cell_w, bar_y + 6, fill="#1c3143", outline="")
            if value is not None:
                fill_w = cell_w * max(0.0, min(1.0, float(value) / 4.0))
                c.create_rectangle(left, bar_y, left + fill_w, bar_y + 6, fill=color, outline="")

    def _create_ship_panel_window(self):
        """Create the optional, mouse-transparent ship/loadout information window."""
        if self.ship_window is not None:
            try:
                if self.ship_window.winfo_exists():
                    self.ship_window.deiconify()
                    return
            except tk.TclError:
                self.ship_window = None
        win = tk.Toplevel(self.root)
        win.title(f"{APP_NAME} — ТТХ корабля")
        win.overrideredirect(True)
        win.resizable(False, False)
        win.geometry(f"300x240+{self.root.winfo_x() + 528}+{self.root.winfo_y()}")
        win.attributes("-topmost", True)
        win.configure(bg=self.BG)
        canvas = tk.Canvas(win, width=300, height=240, bg=self.BG,
                           highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)
        self.ship_window = win
        self.ship_canvas = canvas
        if os.name == "nt":
            try:
                win.update_idletasks()
                apply_windows_taskbar_style(
                    win.winfo_id(), opacity=self.settings["alpha"],
                    click_through=True, taskbar_window=False,
                )
            except Exception:
                pass
        win.protocol("WM_DELETE_WINDOW", lambda: self._set_ship_panel_enabled(False))
        self._draw_ship_overlay()

    def _destroy_ship_panel_window(self):
        win = self.ship_window
        self.ship_window = None
        self.ship_canvas = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _set_ship_panel_enabled(self, enabled):
        self.ship_panel_enabled = bool(enabled)
        self.settings["show_ship_panel"] = self.ship_panel_enabled
        if self.ship_panel_enabled:
            self._create_ship_panel_window()
        else:
            self._destroy_ship_panel_window()
        self._draw()

    def _draw_ship_overlay(self):
        canvas = self.ship_canvas
        if canvas is None or self.ship_window is None:
            return
        try:
            if not self.ship_window.winfo_exists():
                return
            canvas.delete("all")
            self._draw_ship_panel(0, 0, 300, 240, self.ship_context, canvas=canvas)
        except tk.TclError:
            pass

    def _draw(self):
        if self._closed:
            return
        c = self.canvas
        c.delete("all")
        c.create_rectangle(0, 0, 520, 310, fill=self.BG, outline=self.PANEL_EDGE, width=1)
        c.create_rectangle(0, 0, 520, 36, fill="#0b1a2a", outline="")
        mode_tag = "  •  DEMO" if self.demo else ""
        self._draw_text(12, 11, f"ED / FLIGHT VECTOR  •  {APP_VERSION}{mode_tag}", self.TEXT, 9, "w", "bold")
        self._draw_text(12, 26, "LIVE TELEMETRY  •  BODY-RELATIVE VELOCITY ESTIMATE  •  RAW ACCEL INPUTS", self.MUTED, 6, "w")

        sample = self.latest_sample
        now = time.monotonic()
        sample_age = max(0.0, now - sample.timestamp) if sample is not None else None
        live = sample is not None and sample_age is not None and sample_age <= LIVE_SAMPLE_TIMEOUT_S
        source = getattr(self.worker, "source", None)
        pid = getattr(source, "pid", None) if source is not None else None
        worker_alive = self.worker.is_alive()
        rx_count = getattr(self.worker, "sample_count", 0)
        if self.demo:
            connection_text = f"DEMO  •  RX {rx_count}  Δ{self.worker.value_change_count}  •  UI {self.ui_hz:.0f}Hz"
            connection_color = self.ACCENT2
        elif live and worker_alive:
            connection_text = f"LIVE PID {pid or '—'}  RX {rx_count}  Δ{self.worker.value_change_count}  UI {self.ui_hz:.0f}Hz"
            connection_color = self.ACCENT
        elif sample is not None and sample_age is not None:
            connection_text = f"STALE {sample_age:.1f}s  •  RX {rx_count} Δ{self.worker.value_change_count}  •  WORKER {'OK' if worker_alive else 'STOPPED'}"
            connection_color = self.WARN if worker_alive else "#ff7777"
        elif not worker_alive:
            connection_text = f"WORKER STOPPED  •  RX {rx_count}"
            connection_color = "#ff7777"
        elif source is not None and getattr(source, "last_pid", None):
            connection_text = f"GAME FOUND  •  WAITING TELEMETRY  •  PID {source.last_pid}"
            connection_color = self.WARN
        elif rx_count > 0:
            # This combination cannot arise in a single healthy worker: the HUD
            # has a cumulative RX count but no published sample. Surface it rather
            # than falsely claiming that the game was never detected.
            connection_text = f"RX DESYNC  •  {rx_count} SAMPLES  •  CHECK INSTANCE"
            connection_color = "#ff7777"
        else:
            connection_text, connection_color = "WAITING FOR ELITE DANGEROUS", self.WARN
        c.create_oval(390, 7, 398, 15, fill=connection_color, outline="")
        self._draw_text(508, 11, connection_text[:26], connection_color, 6, "e", "bold")

        speed = sample.speed if sample is not None else None
        vector_valid = (
            bool(self.latest_vector.get("valid", False))
            and not self.worker.calibration_active
            and live
            and worker_alive
        )
        vector_speed = self.latest_vector.get("vector_speed") if vector_valid else None
        if self.worker.calibration_active:
            count, duration = self.worker.calibration_progress()
            vector_status = f"КАЛИБРОВКА {duration:.0f}с / {count} ИЗМЕРЕНИЙ"
        elif self.estimator.calibrated and not self.estimator.zero_bias_ready:
            vector_status = self.estimator.direction_state
        elif self.calibration_state != "SAVED":
            vector_status = "ВХОДНЫЕ ДАННЫЕ LIVE  •  НУЖНА КАЛИБРОВКА ВЕКТОРА" if live else "ОЖИДАНИЕ LIVE-ТЕЛЕМЕТРИИ ДЛЯ КАЛИБРОВКИ"
        elif not live or not worker_alive:
            vector_status = "ПРОФИЛЬ ЕСТЬ  •  НЕТ АКТУАЛЬНОЙ ТЕЛЕМЕТРИИ"
        elif not vector_valid:
            vector_status = "ПРОФИЛЬ ЕСТЬ  •  ДЛЯ НАПРАВЛЕНИЯ НУЖЕН СТАРТ ИЗ ПОКОЯ"
        else:
            # This percentage checks the scalar magnitude only, never direction.
            vector_status = f"ВЕКТОР СКОРОСТИ ACTIVE  •  МОДУЛЬ OK {self.latest_vector.get('speed_fit_pct', self.latest_vector.get('confidence', 0)):.0f}%"
        speed_line = (f"GAME {speed:.1f} m/s  •  VECTOR {vector_speed:.1f} m/s" if speed is not None and vector_speed is not None
                      else (f"GAME {speed:.1f} m/s  •  VECTOR —" if speed is not None else "GAME —  •  VECTOR —"))
        self._draw_text(508, 26, f"{vector_status[:27]} | {speed_line}", self.TEXT, 5, "e", "bold")

        body_y, body_h = 44, 250
        # The cone consumes only the explicitly named BODY-FRAME VELOCITY.
        # Raw Sway/Heave/Surge acceleration channels are displayed separately
        # below and can never be used as the cone input by this render path.
        cone_velocity = velocity_cone_input(self.latest_vector) if vector_valid else None
        self._draw_vector_view(10, body_y, 500, body_h, cone_velocity,
                               cone_velocity is not None)

        c.create_rectangle(10, 300, 510, 307, fill="#0b1a2a", outline=self.PANEL_EDGE, width=1)
        footer_diag = f"RX {rx_count}  •  Δ {self.worker.value_change_count}  •  UI {self.ui_hz:.0f} Hz  •  LOOP {'OK' if worker_alive else 'STOP'}"
        if self.ui_error and time.monotonic() - self.ui_last_error_time < 8.0:
            footer_diag += f"  •  {self.ui_error[:70]}"
        elif self.worker.last_worker_error:
            footer_diag += f"  •  {self.worker.last_worker_error[:70]}"
        self._draw_text(16, 304, footer_diag, self.WARN if (self.ui_error or self.worker.last_worker_error or not worker_alive) else self.MUTED, 5, "w")
        mode = "CLICK-THROUGH ON" if self.click_through else "CLICK-THROUGH OFF"
        self._draw_text(505, 304, mode, self.ACCENT if self.click_through else self.WARN, 5, "e", "bold")

        if not self.click_through:
            c.create_rectangle(448, 3, 474, 31, fill="#13283b", outline="#31516b")
            self._draw_text(461, 17, "SET", self.ACCENT2, 7, weight="bold")
            c.create_rectangle(478, 3, 504, 31, fill="#13283b", outline="#31516b")
            self._draw_text(491, 17, "×", self.TEXT, 10, weight="bold")
        self._draw_ship_overlay()

    def open_settings(self):
        # Settings must be reachable even while the overlay is click-through.
        existing = self.settings_window
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    try:
                        existing.grab_set()
                    except tk.TclError:
                        pass
                    existing.focus_force()
                    return
            except tk.TclError:
                self.settings_window = None

        self._settings_restore_click_through = self.click_through
        if self.click_through:
            self.click_through = False
            self._apply_click_through()
            self.root.update_idletasks()
            self._draw()

        win = tk.Toplevel(self.root)
        self.settings_window = win
        win.title(f"Настройки ED Flight Vector HUD {APP_VERSION}")
        win.geometry("540x660+120+70")
        win.minsize(500, 560)
        win.resizable(True, True)
        win.attributes("-topmost", True)
        win.configure(bg=self.BG)
        win.lift()
        try:
            win.grab_set()
            win.focus_force()
        except tk.TclError:
            pass
        ttk_style = ttk.Style(win)
        try:
            ttk_style.theme_use("clam")
        except tk.TclError:
            pass

        def close_settings():
            try:
                if win.winfo_exists():
                    try:
                        win.grab_release()
                    except tk.TclError:
                        pass
                    win.destroy()
            except tk.TclError:
                pass
            if self.settings_window is win:
                self.settings_window = None
            self.settings_calibration_button = None
            self.settings_calibration_progress = None
            restore = self._settings_restore_click_through
            self._settings_restore_click_through = None
            if restore is not None:
                self.click_through = bool(restore)
                self.settings["click_through"] = self.click_through
                self._apply_click_through()
            self._draw()

        win.protocol("WM_DELETE_WINDOW", close_settings)
        win.bind("<Escape>", lambda _event: close_settings())

        tk.Label(win, text="УПРАВЛЕНИЕ ED FLIGHT VECTOR HUD", bg=self.BG, fg=self.TEXT,
                 font=("Segoe UI", 13, "bold")).pack(anchor="w", padx=18, pady=(16, 8))
        tk.Label(
            win,
            text=("0.7.12: 3D-конус показывает оценку скорости относительно корпуса. "
                  "Перед стартом HUD собирает 1 секунду нулевого смещения G-force при скорости до 0,5 м/с: не нажимай тягу и не вращай корабль. "
                  "Потом Sway/Heave/Surge изменяют мировой вектор скорости, а P/R/Y переводят его в оси корпуса. "
                  "Окно без рамки и не должно принимать мышь; настройки открываются Ctrl+Shift+F7. "
                  "ТТХ корабля вынесены в отдельное окно и включаются ниже."),
            bg=self.BG, fg=self.MUTED, justify="left", wraplength=460,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=18, pady=(0, 10))

        rotation_unit_var = tk.StringVar(value=self.settings.get("rotation_unit", "radians"))
        self.rotation_unit_var = rotation_unit_var
        unit_box = tk.Frame(win, bg="#0b1a2a", highlightbackground=self.PANEL_EDGE, highlightthickness=1)
        unit_box.pack(fill="x", padx=18, pady=(0, 8))
        tk.Label(unit_box, text="ЕДИНИЦЫ УГЛОВ ДЛЯ РАСЧЁТА PITCH / ROLL / YAW",
                 bg="#0b1a2a", fg=self.TEXT, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=10, pady=(7, 2))
        for value, label in (("radians", "Радианы (по умолчанию)"), ("degrees", "Градусы")):
            tk.Radiobutton(
                unit_box, text=label, value=value, variable=rotation_unit_var,
                bg="#0b1a2a", fg=self.TEXT, selectcolor="#17334a",
                activebackground="#0b1a2a", activeforeground=self.ACCENT,
                font=("Segoe UI", 8), anchor="w"
            ).pack(anchor="w", padx=12, pady=1)
        tk.Label(unit_box, text="RAW P/R/Y остаются видимыми в основном HUD. Изменение единиц не удаляет калибровку, но сбрасывает оценку направления. Для нового старта остановись до 0,5 м/с; F10 на ходу не принимает нос за направление полёта.",
                 bg="#0b1a2a", fg=self.MUTED, justify="left", wraplength=460,
                 font=("Segoe UI", 7)).pack(anchor="w", padx=10, pady=(2, 8))

        if self.estimator.calibrated:
            gains = self.estimator.calibration["gains_mps2_per_raw"]
            metrics = self.estimator.calibration.get("metrics", {})
            cal_text = (
                "КАЛИБРОВКА: СОХРАНЕНА И ПРИНЯТА РАСЧЁТНЫМ МОДУЛЕМ\n"
                f"Вектор: {'АКТИВЕН' if self.vector_state == 'ACTIVE' else 'НУЖЕН СТАРТ ИЗ ПОКОЯ'}\n"
                f"Surge + {gains['surge_forward']:.2f} | Surge − {gains['surge_reverse']:.2f}\n"
                f"Sway ± {gains['sway_symmetric']:.2f} | Heave ± {gains['heave_symmetric']:.2f}\n"
                f"RMSE {metrics.get('rmse_mps', 0.0):.2f} м/с • {metrics.get('samples', 0)} измерений\n"
                f"Профиль: {self.current_profile_path or self._active_calibration_path()}\n"
                f"Журнал состояний: {STATE_LOG_FILE}"
            )
            cal_color = self.ACCENT
        else:
            reason = f"\nПричина: {self.last_calibration_error}" if self.last_calibration_error else ""
            cal_text = "ДЛЯ ЭТОГО КОРАБЛЯ НУЖНА НОВАЯ КАЛИБРОВКА\nПрофили создаются отдельно для каждого ShipID и комплектации двигателей." + reason
            cal_color = self.WARN
        if self.last_calibration_error:
            cal_text += "\n\nПоследняя ошибка: " + self.last_calibration_error
        tk.Label(win, text=cal_text, bg="#0b1a2a", fg=cal_color, justify="left",
                 font=("Segoe UI", 9, "bold"), padx=10, pady=9).pack(fill="x", padx=18, pady=5)

        tk.Label(
            win,
            text=("КАК КАЛИБРОВАТЬ: в открытом космосе почти остановись (Speed ≤ 0,75 м/с), "
                  "включи FA Off и нажми «Начать калибровку». Затем коротко и ПО ОДНОЙ оси "
                  "нажми свои игровые клавиши: вперёд, назад, влево, вправо, вверх, вниз. "
                  "Назначение клавиш не важно: HUD определяет ось по фактической телеметрии. "
                  "Если Shift/Ctrl у тебя настроены на вертикальную тягу, используй их для вверх/вниз. "
                  "Для боковой тяги используй свои клавиши влево/вправо. Не вращай корабль и не используй Boost. "
                  "После шести импульсов нажми «Завершить и сохранить калибровку»."),
            bg=self.BG, fg=self.TEXT, justify="left", wraplength=460,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=18, pady=(8, 10))

        row = tk.Frame(win, bg=self.BG)
        row.pack(fill="x", padx=18, pady=4)
        self.settings_calibration_button = tk.Button(
            row, text="Начать калибровку", command=self.toggle_calibration,
            bg=self.ACCENT, fg="#06121a", activebackground="#8af0d0", relief="flat",
            padx=10, pady=9, font=("Segoe UI", 9, "bold")
        )
        self.settings_calibration_button.pack(side="left", fill="x", expand=True)
        tk.Button(
            row, text="Удалить калибровку", command=self.clear_calibration,
            bg="#4a2630", fg=self.TEXT, activebackground="#713543", relief="flat",
            padx=10, pady=9, font=("Segoe UI", 9)
        ).pack(side="left", padx=(8, 0))

        self.settings_calibration_progress = tk.Label(
            win, text="", bg="#0b1a2a", fg=self.ACCENT2,
            justify="left", anchor="w", font=("Segoe UI", 8), padx=10, pady=7
        )
        self.settings_calibration_progress.pack(fill="x", padx=18, pady=(4, 8))
        self._update_calibration_controls()

        alpha_var = tk.DoubleVar(value=float(self.settings["alpha"]))

        def add_slider(label, var, frm, to, resolution):
            wrap = tk.Frame(win, bg=self.BG)
            wrap.pack(fill="x", padx=18, pady=3)
            tk.Label(wrap, text=label, bg=self.BG, fg=self.MUTED,
                     font=("Segoe UI", 9)).pack(anchor="w")
            tk.Scale(wrap, from_=frm, to=to, resolution=resolution,
                     orient="horizontal", variable=var, showvalue=True,
                     bg=self.BG, fg=self.TEXT, troughcolor="#1b354b",
                     highlightthickness=0, activebackground=self.ACCENT,
                     length=480).pack(fill="x")

        add_slider("Непрозрачность окна (выше = чётче)", alpha_var, 0.70, 1.0, 0.01)

        ship_panel_var = tk.BooleanVar(value=self.ship_panel_enabled)
        ship_panel_row = tk.Frame(win, bg="#0b1a2a", highlightbackground=self.PANEL_EDGE, highlightthickness=1)
        ship_panel_row.pack(fill="x", padx=18, pady=(8, 4))
        tk.Checkbutton(
            ship_panel_row,
            text="Показывать отдельное окно «Корабль / ТТХ»",
            variable=ship_panel_var,
            bg="#0b1a2a", fg=self.TEXT, selectcolor="#17334a",
            activebackground="#0b1a2a", activeforeground=self.ACCENT,
            font=("Segoe UI", 9), anchor="w",
        ).pack(anchor="w", padx=10, pady=8)

        def import_xml():
            path = filedialog.askopenfilename(parent=win, title="Выберите XML с offsets",
                                              filetypes=[("XML offsets", "*.xml"), ("Все файлы", "*.*")])
            if not path:
                return
            try:
                offsets = parse_offsets_xml(Path(path))
                self.offsets = offsets
                self.worker.set_offsets(offsets)
                self.estimator.reset()
                messagebox.showinfo("Offsets загружены", "Цепочки Odyssey успешно импортированы.\nКалибровка вектора сброшена — выполните её заново.", parent=win)
            except Exception as exc:
                messagebox.showerror("Ошибка XML", str(exc), parent=win)

        tk.Button(win, text="Импортировать свежий XML offsets…", command=import_xml,
                  bg="#17334a", fg=self.TEXT, activebackground="#244b68",
                  activeforeground=self.TEXT, relief="flat", padx=10, pady=7).pack(anchor="w", padx=18, pady=(4, 2))

        def save_close():
            self.settings["alpha"] = float(alpha_var.get())
            self.settings["show_ship_panel"] = bool(ship_panel_var.get())
            selected_unit = rotation_unit_var.get()
            if selected_unit not in ("radians", "degrees"):
                selected_unit = "radians"
            unit_changed = selected_unit != self.settings.get("rotation_unit", "radians")
            self.settings["rotation_unit"] = selected_unit
            self.settings["angles_degrees"] = selected_unit == "degrees"
            self.estimator.angles_degrees = self.settings["angles_degrees"]
            if unit_changed:
                self.estimator.reset()
                self.latest_vector = {
                    "speed": self.latest_sample.speed if self.latest_sample else 0.0,
                    "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                    "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                    "state": "УГЛЫ ПЕРЕКЛЮЧЕНЫ • НУЖНА ПРИВЯЗКА F10",
                }
                self._set_lifecycle(vector_state="NEEDS_ALIGNMENT" if self.estimator.calibrated else "BLOCKED_CALIBRATION",
                                    detail=f"rotation units changed to {selected_unit}; vector reset, calibration retained")
            self.settings["alpha"] = normalize_window_opacity(self.settings["alpha"])
            self._set_ship_panel_enabled(self.settings["show_ship_panel"])
            if os.name == "nt":
                self._apply_click_through()
                if self.ship_window is not None:
                    apply_windows_taskbar_style(self.ship_window.winfo_id(), opacity=self.settings["alpha"],
                                                click_through=True, taskbar_window=False)
            else:
                try:
                    self.root.attributes("-alpha", self.settings["alpha"])
                except tk.TclError:
                    pass
            if not save_json(SETTINGS_FILE, self.settings):
                messagebox.showerror("Ошибка сохранения", f"Не удалось сохранить настройки: {SETTINGS_FILE}", parent=win)
                return
            close_settings()

        tk.Button(win, text="Сохранить настройки", command=save_close, bg=self.ACCENT,
                  fg="#06121a", activebackground="#8af0d0", relief="flat",
                  padx=24, pady=8, font=("Segoe UI", 9, "bold")).pack(side="bottom", pady=12)

    def close(self):
        if self._closed:
            return
        self._closed = True
        restore_click = self._settings_restore_click_through
        self.settings["click_through"] = bool(restore_click) if restore_click is not None else self.click_through
        save_json(SETTINGS_FILE, self.settings)
        self.worker.stop()
        self._destroy_ship_panel_window()
        if getattr(self, "vector_diagnostics_logger", None) is not None:
            self.vector_diagnostics_logger.close()
        self._hotkey_stop.set()
        if os.name == "nt" and self.hotkey_thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self.hotkey_thread_id, 0x0012, 0, 0)
            except Exception:
                pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.mainloop()


def main():
    demo = "--demo" in sys.argv
    if os.name != "nt" and not demo:
        print("ED Flight Vector HUD работает в Windows 10/11 x64. Для предпросмотра запустите: python ed_flightvector_hud.py --demo")
        return 2

    mutex_keeper = None
    if os.name == "nt":
        # Use the named mutex as the only single-instance authority.
        # Do NOT scan tasklist by EXE image name here: PyInstaller --onefile
        # starts a bootloader parent and an extracted child with the same
        # image name. A name-based scan mistakes that parent for another HUD
        # and blocks the first launch. A named mutex is shared by real app
        # instances and does not produce this self-detection false positive.
        try:
            acquired, mutex_keeper = acquire_single_instance_mutex()
        except Exception as exc:
            ctypes.windll.user32.MessageBoxW(
                None, f"Не удалось проверить единственный экземпляр HUD:\n{exc}",
                APP_NAME, 0x10,
            )
            return 3
        if not acquired:
            ctypes.windll.user32.MessageBoxW(
                None,
                "ED Flight Vector HUD уже запущен в другом процессе.\n\n"
                "Закрой прежнее окно HUD (Ctrl+Shift+F11) и запусти новую версию ещё раз.",
                APP_NAME, 0x30,
            )
            return 5

    try:
        app = FlightVectorHUD(demo=demo)
        app.run()
        return 0
    finally:
        release_single_instance_mutex(mutex_keeper)


if __name__ == "__main__":
    raise SystemExit(main())
