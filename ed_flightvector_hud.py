#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ED Flight Vector HUD — read-only telemetry overlay for Elite Dangerous.

The speed value is read as a magnitude. The direction is estimated by integrating
ship-axis acceleration and constraining the result to the measured speed magnitude.
This is an estimate, not an official velocity vector from Frontier.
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

from ship_state import JournalStatusReader

APP_NAME = "ED Flight Vector HUD"
APP_VERSION = "0.6.5-ROTATION-REFERENCE-DIAGNOSTICS"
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
CALIBRATION_FILE = USER_DATA_DIR / "calibration.json"
LEGACY_CALIBRATION_FILE = APP_DIR / "calibration.json"
STATE_LOG_FILE = LOG_DIR / "state_transitions.jsonl"
DEBUG_FILE = APP_DIR / "telemetry_debug.txt"

def write_debug_report(lines: list[str]):
    """Overwrite a compact diagnostic report beside the EXE; never write to the game."""
    try:
        DEBUG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass

DEFAULT_SETTINGS = {
    "display_range": 500.0,
        "alpha": 0.94,
    "poll_hz": 30,
    "angles_degrees": True,
    "click_through": True,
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


def rotation_matrix(yaw: float, pitch: float, roll: float, degrees=True):
    """Body-to-world rotation for body axes X=right, Y=up, Z=forward.

    Euler convention: yaw about +Y, pitch about +X, roll about +Z.
    Angle units are configurable; Elite motion-plugin metadata labels these degrees.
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


def _norm3(v):
    return math.sqrt(sum(x * x for x in v))


def _local_acceleration(sample: TelemetrySample, gains: dict[str, float]):
    """Convert signed raw ship-axis telemetry to calibrated body acceleration (m/s²)."""
    surge_gain = gains["surge_forward"] if sample.surge >= 0.0 else gains["surge_reverse"]
    return [
        sample.sway * gains["sway_symmetric"],
        sample.heave * gains["heave_symmetric"],
        sample.surge * surge_gain,
    ]


def _world_acceleration(sample: TelemetrySample, gains: dict[str, float], angles_degrees=True):
    body_accel = _local_acceleration(sample, gains)
    body_to_world = rotation_matrix(sample.yaw, sample.pitch, sample.roll, angles_degrees)
    return mat_vec(body_to_world, body_accel)


def _trapezoid_world_acceleration(previous: TelemetrySample, current: TelemetrySample,
                                  gains: dict[str, float], angles_degrees=True):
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


def fit_universal_calibration(samples: list[TelemetrySample], angles_degrees=True):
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

    def __init__(self, calibration=None, angles_degrees=True):
        self.angles_degrees = angles_degrees
        self.calibration = self._valid_profile(calibration)
        self.v_world = None
        self.last_time = None
        self.last_speed = 0.0
        self.last_sample = None
        self.direction_state = "КАЛИБРОВКА НЕ ВЫПОЛНЕНА"
        self.drift_pct = 0.0
        self.confidence = 0.0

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
        self.v_world = vector
        self.last_time = last_sample.timestamp if last_sample is not None else None
        self.last_speed = last_sample.speed if last_sample is not None else 0.0
        self.last_sample = last_sample
        self.direction_state = "КАЛИБРОВКА ГОТОВА" if self.v_world is not None else "НАПРАВЛЕНИЕ НЕ ИЗВЕСТНО • F10"
        self.drift_pct = 0.0
        self.confidence = 100.0 if self.v_world is not None else 0.0
        return self.calibration is not None

    def reset(self):
        self.v_world = None
        self.last_time = None
        self.last_speed = 0.0
        self.direction_state = "НАПРАВЛЕНИЕ НЕ ИЗВЕСТНО • F10"
        self.drift_pct = 0.0
        self.confidence = 0.0

    def align_to_ship(self, sample: TelemetrySample | None):
        if not self.calibrated or sample is None:
            self.reset()
            return False
        if sample.speed <= 0.5:
            self.v_world = [0.0, 0.0, 0.0]
            self.direction_state = "НУЛЕВАЯ СКОРОСТЬ • ВЕКТОР ИНИЦИАЛИЗИРОВАН"
        else:
            matrix = rotation_matrix(sample.yaw, sample.pitch, sample.roll, self.angles_degrees)
            self.v_world = mat_vec(matrix, [0.0, 0.0, sample.speed])
            self.direction_state = "ОСЬ НОСА ПРИНЯТА ЗА НАПРАВЛЕНИЕ ПОЛЁТА"
        self.last_time = sample.timestamp
        self.last_speed = sample.speed
        self.last_sample = sample
        self.confidence = 35.0 if sample.speed > 0.5 else 100.0
        return True

    def update(self, sample: TelemetrySample):
        speed = max(0.0, sample.speed)
        previous_sample = self.last_sample

        if not self.calibrated:
            self.last_sample = sample
            self.last_speed = speed
            return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                    "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                    "state": "КАЛИБРОВКА НЕ ВЫПОЛНЕНА • CTRL+SHIFT+F12"}

        if self.v_world is None:
            if speed <= 0.5:
                self.align_to_ship(sample)
                self.direction_state = "НУЛЕВАЯ СКОРОСТЬ • ГОТОВ К ПОЛЁТУ"
                previous_sample = sample
            else:
                self.last_sample = sample
                self.last_speed = speed
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                        "state": "ВЕКТОР НЕ ИНИЦИАЛИЗИРОВАН • ВЫРОВНЯЙ НОС И НАЖМИ F10"}

        now = sample.timestamp
        dt = now - (self.last_time if self.last_time is not None else now)
        if dt < 0.0:
            self.v_world = None
            self.last_time = now
            self.last_sample = sample
            self.last_speed = speed
            self.direction_state = "ВРЕМЯ ТЕЛЕМЕТРИИ СБРОШЕНО • НУЖНА ПОВТОРНАЯ ИНИЦИАЛИЗАЦИЯ"
            return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                    "valid": False, "confidence": 0.0, "drift_pct": 0.0,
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
                self.direction_state = "РАЗРЫВ ТЕЛЕМЕТРИИ • ВЫРОВНЯЙ НОС И НАЖМИ F10"
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                        "state": self.direction_state}
        elif dt > 0.0:
            gains = self.calibration["gains_mps2_per_raw"]
            if previous_sample is None:
                world_accel = _world_acceleration(sample, gains, self.angles_degrees)
            else:
                world_accel = _trapezoid_world_acceleration(
                    previous_sample, sample, gains, self.angles_degrees
                )
            for axis in range(3):
                self.v_world[axis] += world_accel[axis] * dt

        if speed <= 0.5:
            self.v_world = [0.0, 0.0, 0.0]
            self.drift_pct = 0.0
            self.confidence = 100.0
        else:
            predicted_magnitude = _norm3(self.v_world)
            self.drift_pct = abs(predicted_magnitude - speed) / max(speed, 1.0) * 100.0
            self.confidence = max(0.0, min(100.0, 100.0 - self.drift_pct * 2.0))
            if predicted_magnitude > 1e-5:
                scale = speed / predicted_magnitude
                self.v_world = [component * scale for component in self.v_world]
            else:
                # A scalar speed cannot reveal direction when integrated acceleration
                # has not established a non-zero vector. Never invent a forward vector.
                self.last_time = now
                self.last_sample = sample
                self.last_speed = speed
                self.direction_state = "НАПРАВЛЕНИЕ НЕ ОПРЕДЕЛЕНО • ВЫРОВНЯЙ НОС И НАЖМИ F10"
                return {"speed": speed, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": self.drift_pct,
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
        return {
            "speed": speed,
            "vector_speed": _norm3(local_velocity),
            "sway": local_velocity[0],
            "heave": local_velocity[1],
            "surge": local_velocity[2],
            "valid": True,
            "confidence": self.confidence,
            "drift_pct": self.drift_pct,
            "state": self.direction_state,
        }



class TelemetryCsvLogger:
    """Append every successful live telemetry sample to a per-launch CSV file."""

    FIELDS = [
        "timestamp_local", "elapsed_s", "event", "pid", "speed_mps",
        "sway_raw", "heave_raw", "surge_raw", "pitch", "roll", "yaw",
        "heading_status_deg", "eng_pips", "current_mass_t", "status_timestamp", "detail",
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
               pitch="", roll="", yaw="", heading_status_deg="", eng_pips="",
               current_mass_t="", status_timestamp="", detail=""):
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
            "heading_status_deg": heading_status_deg,
            "eng_pips": eng_pips,
            "current_mass_t": current_mass_t,
            "status_timestamp": status_timestamp,
            "detail": detail,
        })
        now = time.monotonic()
        if now - self._last_flush >= 0.5:
            self._file.flush()
            self._last_flush = now

    def event(self, event, detail="", pid=""):
        self._write(event=event, detail=detail, pid=pid)

    def sample(self, sample: TelemetrySample, pid, ship_snapshot=None):
        def optional_number(value):
            return "" if value is None else f"{float(value):.6f}"

        self._write(
            event="SAMPLE", pid=pid, speed=f"{sample.speed:.6f}",
            sway=f"{sample.sway:.8f}", heave=f"{sample.heave:.8f}",
            surge=f"{sample.surge:.8f}", pitch=f"{sample.pitch:.6f}",
            roll=f"{sample.roll:.6f}", yaw=f"{sample.yaw:.6f}",
            heading_status_deg=optional_number(
                getattr(ship_snapshot, "heading_deg", None)
            ),
            eng_pips=optional_number(getattr(ship_snapshot, "eng_pips", None)),
            current_mass_t=optional_number(
                getattr(ship_snapshot, "current_mass_t", None)
            ),
            status_timestamp=(
                getattr(ship_snapshot, "status_timestamp", None) or ""
            ),
        )

    def close(self):
        try:
            self._file.flush()
            self._file.close()
        except Exception:
            pass


# ---------- Background telemetry worker ----------
class TelemetryWorker(threading.Thread):
    def __init__(self, offsets, poll_hz=30, demo=False):
        super().__init__(daemon=True)
        self.queue = queue.Queue(maxsize=2)
        self.stop_event = threading.Event()
        self.poll_hz = max(5, min(60, int(poll_hz)))
        self.demo = demo
        self.source = None
        self.offsets = offsets
        self.error_text = "Ожидание EliteDangerous64.exe"
        self.zero_since = None
        self.last_debug_write = 0.0
        self.log_path = ""
        self._last_logged_status = None
        self._calibration_lock = threading.Lock()
        self._calibration_active = False
        self._calibration_samples = []
        self._calibration_limit = 5000
        self.ship_reader = JournalStatusReader()
        self._last_ship_signature = None
        self._ship_state_error = ""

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
        self.stop_event.set()
        if self.source:
            self.source.close()

    def _put_latest(self, item):
        try:
            while True:
                self.queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self.queue.put_nowait(item)
        except queue.Full:
            pass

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
            if not self.demo and os.name == "nt":
                try:
                    self.source = WindowsMemorySource(self.offsets)
                except Exception as exc:
                    self.error_text = str(exc)
            while not self.stop_event.is_set():
                tick = time.monotonic()
                ship_snapshot = None
                if not self.demo:
                    try:
                        ship_snapshot = self.ship_reader.read_snapshot()
                        signature = (ship_snapshot.profile_key, ship_snapshot.modules_fingerprint)
                        if ship_snapshot.ship_id is not None and signature != self._last_ship_signature:
                            self._last_ship_signature = signature
                            if logger:
                                logger.event(
                                    "SHIP_STATE",
                                    detail=(
                                        f"ship={ship_snapshot.ship}; ship_id={ship_snapshot.ship_id}; "
                                        f"profile_key={ship_snapshot.profile_key}; "
                                        f"modules={ship_snapshot.modules_count}; "
                                        f"mass_estimate_t={ship_snapshot.current_mass_t}; "
                                        f"eng_pips={ship_snapshot.eng_pips}"
                                    ),
                                    pid=self.source.pid if self.source and self.source.pid else "",
                                )
                        self._ship_state_error = ""
                    except Exception as ship_exc:
                        self._ship_state_error = f"{type(ship_exc).__name__}: {ship_exc}"
                if self.demo:
                    t = tick - started
                    sample = TelemetrySample(
                        speed=285.0,
                        sway=0.18 * math.sin(t * 0.55),
                        heave=0.07 * math.sin(t * 0.9),
                        surge=0.13 * math.cos(t * 0.42),
                        pitch=4.0 * math.sin(t * 0.18),
                        roll=8.0 * math.sin(t * 0.22),
                        yaw=(t * 7.0) % 360.0,
                        timestamp=tick,
                        source="DEMO",
                    )
                    self._put_latest((sample, "ДЕМО • пример движения"))
                elif self.source:
                    try:
                        sample = self.source.read_sample()
                        if sample:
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
                                    logger.sample(sample, self.source.pid, ship_snapshot)
                            except Exception as log_exc:
                                self.log_path = f"Ошибка записи CSV: {log_exc}"
                            self._put_latest((sample, self.error_text))
                        else:
                            self.error_text = self.source.connection_status
                            self._log_status_change(logger, self.error_text, self.source.last_pid or "")
                            self._put_latest((None, self.error_text))
                    except Exception as exc:
                        self.error_text = f"READ ERR • {exc}"
                        self._log_status_change(logger, self.error_text, self.source.last_pid or "")
                        self._put_latest((None, self.error_text))
                    if tick - self.last_debug_write >= 1.0:
                        debug_lines = self.source.diagnostics()
                        debug_lines.extend(self.ship_reader.diagnostics(refresh=True))
                        if self._ship_state_error:
                            debug_lines.append(f"Ship-state reader error: {self._ship_state_error}")
                        debug_lines.append(f"Continuous CSV log: {self.log_path or 'not available'}")
                        write_debug_report(debug_lines)
                        self.last_debug_write = tick
                else:
                    self._put_latest((None, self.error_text))
                if not self.demo and self.source is None and tick - self.last_debug_write >= 1.0:
                    debug_report = [
                        f"ED Flight Vector HUD {APP_VERSION}",
                        f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                        f"Status: {self.error_text}",
                    ]
                    debug_report.extend(self.ship_reader.diagnostics(refresh=True))
                    if self._ship_state_error:
                        debug_report.append(f"Ship-state reader error: {self._ship_state_error}")
                    debug_report.extend([
                        f"Continuous CSV log: {self.log_path or 'not available'}",
                        "Memory source could not be initialized; see status above.",
                    ])
                    write_debug_report(debug_report)
                    self.last_debug_write = tick
                elapsed = time.monotonic() - tick
                self.stop_event.wait(max(0.002, (1.0 / self.poll_hz) - elapsed))
        finally:
            if logger:
                try:
                    logger.event("APP_STOP", detail="HUD closed")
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

    @staticmethod
    def _load_calibration_profile():
        """Load a valid profile from LocalAppData, migrating the legacy EXE-side file."""
        errors = []
        candidates = [CALIBRATION_FILE, LEGACY_CALIBRATION_FILE]
        for path in candidates:
            if not path.exists():
                continue
            try:
                with path.open("r", encoding="utf-8") as stream:
                    data = json.load(stream)
            except Exception as exc:
                errors.append(f"{path}: {exc}")
                continue
            if VectorEstimator._valid_profile(data) is None:
                errors.append(f"{path}: неподдерживаемая или повреждённая структура профиля")
                continue
            if path != CALIBRATION_FILE:
                try:
                    save_json_atomic_verified(
                        CALIBRATION_FILE, data,
                        validator=lambda value: VectorEstimator._valid_profile(value) is not None,
                    )
                    return data, str(CALIBRATION_FILE), ""
                except Exception as exc:
                    # Use the verified legacy file for this run; do not discard a valid profile.
                    return data, str(path), f"миграция в LocalAppData не выполнена: {exc}"
            return data, str(path), ""
        return None, None, "; ".join(errors)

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
        try:
            self.offsets = parse_offsets_json(DEFAULT_OFFSETS)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"Не удалось загрузить встроенные offsets:\n{exc}")
            raise

        self.demo = demo
        USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.state_log = LifecycleStateLog(STATE_LOG_FILE)
        saved_calibration, calibration_source, calibration_load_error = self._load_calibration_profile()
        self.estimator = VectorEstimator(saved_calibration, self.settings["angles_degrees"])
        self.calibration_state = "SAVED" if self.estimator.calibrated else ("INVALID" if calibration_load_error else "MISSING")
        self.vector_state = "NEEDS_ALIGNMENT" if self.estimator.calibrated else "BLOCKED_CALIBRATION"
        self.calibration_source = calibration_source or "нет"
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
        self.worker = TelemetryWorker(self.offsets, self.settings["poll_hz"], demo=demo)

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("840x385+80+100")
        self.root.resizable(False, False)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=self.BG)
        try:
            self.root.attributes("-alpha", float(self.settings["alpha"]))
        except tk.TclError:
            pass

        self.canvas = tk.Canvas(self.root, width=840, height=385, bg=self.BG,
                                highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.latest_sample = None
        self.latest_vector = {"speed": 0.0, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0, "valid": False}
        self.status = "DEMO • v0.6.2" if demo else "ОЖИДАНИЕ ИГРЫ • v0.6.2"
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
        self.settings_calibration_button = None
        self.settings_calibration_progress = None
        self._settings_restore_click_through = None
        self.toast_window = None
        self.hotkey_thread = None
        self.hotkey_thread_id = None
        self._hotkey_stop = threading.Event()
        self._closed = False
        self._build_bindings()
        self.worker.start()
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
            hwnd = self.root.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_LAYERED = 0x00080000
            WS_EX_TOOLWINDOW = 0x00000080
            user32 = ctypes.windll.user32
            get_long = user32.GetWindowLongPtrW
            set_long = user32.SetWindowLongPtrW
            get_long.restype = ctypes.c_ssize_t
            get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
            set_long.restype = ctypes.c_ssize_t
            set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            ex = get_long(hwnd, GWL_EXSTYLE)
            ex |= WS_EX_LAYERED | WS_EX_TOOLWINDOW
            if self.click_through:
                ex |= WS_EX_TRANSPARENT
            else:
                ex &= ~WS_EX_TRANSPARENT
            set_long(hwnd, GWL_EXSTYLE, ex)
        except Exception:
            pass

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
        try:
            if self.root.state() == "withdrawn":
                self.root.deiconify()
                self.root.attributes("-topmost", True)
            else:
                self.root.withdraw()
        except tk.TclError:
            pass

    def reset_vector(self):
        """F10: initialize direction along the ship nose (user must align it to drift)."""
        ok = self.estimator.align_to_ship(self.latest_sample)
        if ok:
            self._set_lifecycle(vector_state="ACTIVE", detail="manual F10 alignment accepted")
            self.status = "ВЕКТОР ВЫРОВНЕН ПО НОСУ • ПРОВЕРЬ НАПРАВЛЕНИЕ ДРЕЙФА"
            self._show_toast("НАЧАЛЬНОЕ НАПРАВЛЕНИЕ ЗАДАНО", "Нос корабля принят за направление движения. Проверь точность по инерционному дрейфу.", self.ACCENT2)
        else:
            self._set_lifecycle(vector_state="BLOCKED_CALIBRATION", detail="F10 rejected: no active calibration or sample")
            self.status = "СНАЧАЛА НУЖНА УНИВЕРСАЛЬНАЯ КАЛИБРОВКА • CTRL+SHIFT+F12"
            self._show_toast("ВЕКТОР НЕ ИНИЦИАЛИЗИРОВАН", "Сначала нужна сохранённая и активная калибровка и свежая телеметрия.", self.WARN)
        self._draw()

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
                    samples, self.settings.get("angles_degrees", True)
                )
                if not isinstance(final_vector, (list, tuple)) or len(final_vector) != 3:
                    raise ValueError("Расчётный модуль не вернул трёхкомпонентный начальный вектор")
                if not all(math.isfinite(float(value)) for value in final_vector):
                    raise ValueError("Начальный вектор содержит NaN/Inf")
                read_back = save_json_atomic_verified(
                    CALIBRATION_FILE, profile,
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
                self.calibration_source = str(CALIBRATION_FILE)
                self._set_lifecycle(calibration_state="SAVED", vector_state="ACTIVE",
                                    detail="profile atomically saved, read back, validated, and accepted by estimator")
                metrics = read_back["metrics"]
                gains = read_back["gains_mps2_per_raw"]
                self.status = f"КАЛИБРОВКА АКТИВИРОВАНА • RMSE {metrics['rmse_mps']:.2f} м/с"
                self.notice_text = f"CALIBRATION VERIFIED • VECTOR ACTIVE • RMSE {metrics['rmse_mps']:.2f} m/s"
                self.notice_until = time.monotonic() + 12.0
                self.last_calibration_error = ""
                details = (
                    f"Профиль сохранён и повторно прочитан: {CALIBRATION_FILE}\n"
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
                    if previous_profile is not None:
                        save_json_atomic_verified(
                            CALIBRATION_FILE, previous_profile,
                            validator=lambda value: VectorEstimator._valid_profile(value) is not None,
                        )
                    else:
                        CALIBRATION_FILE.unlink(missing_ok=True)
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
        for path in (CALIBRATION_FILE, LEGACY_CALIBRATION_FILE):
            try:
                if path.exists():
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
        if event.y <= 42:
            self.drag_origin = (event.x_root, event.y_root,
                                self.root.winfo_x(), self.root.winfo_y())

    def _drag_move(self, event):
        if self.click_through or not self.drag_origin:
            return
        sx, sy, wx, wy = self.drag_origin
        self.root.geometry(f"+{wx + event.x_root - sx}+{wy + event.y_root - sy}")

    def _drag_stop(self, event):
        was_dragging = self.drag_origin is not None
        self.drag_origin = None
        if self.click_through or not was_dragging:
            return
        if event.y <= 42 and event.x >= 812:
            self.close()
        elif event.y <= 42 and event.x >= 760:
            self.open_settings()

    def _poll_queue(self):
        if self._closed:
            return
        try:
            while True:
                sample, status = self.worker.queue.get_nowait()
                self.status = status
                if sample is not None:
                    self.latest_sample = sample
                    if self.demo and self.estimator.calibrated and self.estimator.v_world is None:
                        self.estimator.align_to_ship(sample)
                    self.latest_vector = self.estimator.update(sample)
                    if not self.estimator.calibrated:
                        missing_state = "INVALID" if self.calibration_state == "INVALID" else "MISSING"
                        self._set_lifecycle(calibration_state=missing_state, vector_state="BLOCKED_CALIBRATION",
                                            detail="live sample received without a valid calibration")
                    elif self.latest_vector.get("valid", False):
                        self._set_lifecycle(calibration_state="SAVED", vector_state="ACTIVE",
                                            detail="estimator produced a valid local velocity vector")
                    else:
                        self._set_lifecycle(calibration_state="SAVED", vector_state="NEEDS_ALIGNMENT",
                                            detail=str(self.latest_vector.get("state", "vector not initialized")))
                else:
                    # Keep a saved calibration state while reporting telemetry availability separately.
                    self.latest_sample = None
                    self.latest_vector = {
                        "speed": 0.0, "vector_speed": None, "surge": 0.0, "sway": 0.0, "heave": 0.0,
                        "valid": False, "confidence": 0.0, "drift_pct": 0.0,
                        "state": status,
                    }
                    self._set_lifecycle(vector_state="WAITING_TELEMETRY", detail=status)
        except queue.Empty:
            pass
        self._draw()
        self.root.after(30, self._poll_queue)

    def _draw_text(self, x, y, text, fill=None, size=10, anchor="center", weight="normal"):
        self.canvas.create_text(x, y, text=text, fill=fill or self.TEXT,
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

    def _draw(self):
        if self._closed:
            return
        c = self.canvas
        c.delete("all")
        c.create_rectangle(0, 0, 840, 385, fill=self.BG, outline=self.PANEL_EDGE, width=1)
        c.create_rectangle(0, 0, 840, 42, fill="#0b1a2a", outline="")
        self._draw_text(16, 13, "ED  /  FLIGHT VECTOR  •  v0.6.2", self.TEXT, 11, "w", "bold")
        self._draw_text(16, 30, "LOCAL SHIP AXES  •  ESTIMATED VELOCITY", self.MUTED, 7, "w")

        # Speed is a direct game telemetry value and must remain visible even when
        # the reconstructed vector is not yet calibrated or aligned.
        speed = self.latest_sample.speed if self.latest_sample is not None else None
        sway = self.latest_vector.get("sway", 0.0)
        heave = self.latest_vector.get("heave", 0.0)
        surge = self.latest_vector.get("surge", 0.0)
        vector_valid = bool(self.latest_vector.get("valid", False)) and not self.worker.calibration_active
        rng = max(50.0, float(self.settings.get("display_range", 500.0)))

        if self.worker.calibration_active:
            count, duration = self.worker.calibration_progress()
            display_status = f"CAL RECORDING • {duration:.0f}s / {count}"
        elif self.notice_text and (self.notice_until <= 0.0 or time.monotonic() < self.notice_until):
            display_status = self.notice_text
        elif self.latest_sample is None and not self.demo:
            display_status = (self.status or "WAITING FOR GAME")[:38]
        elif self.calibration_state != "SAVED":
            display_status = "CALIBRATION REQUIRED • CTRL+SHIFT+F12"
        elif not vector_valid:
            display_status = "CAL SAVED • VECTOR ALIGNMENT REQUIRED"
        else:
            drift = self.latest_vector.get("drift_pct", 0.0)
            fit_text = f"VECTOR ACTIVE • FIT {self.latest_vector.get('confidence', 0):.0f}% • Δ{drift:.1f}%"
            display_status = fit_text
        status_color = self.ACCENT if vector_valid else self.WARN
        self._draw_text(600, 14, display_status[:38], status_color, 8, "e", "bold")
        if speed is not None:
            game_speed_text = f"GAME {speed:,.1f} m/s".replace(",", " ")
        else:
            state_lower = (self.status or "").lower()
            if "ошибка" in state_lower or "read err" in state_lower or "error" in state_lower:
                game_speed_text = "GAME READ ERROR"
            else:
                game_speed_text = "GAME WAITING"
        vector_speed = self.latest_vector.get("vector_speed") if vector_valid else None
        vector_speed_text = f"VECTOR {vector_speed:,.1f}".replace(",", " ") if vector_speed is not None else "VECTOR —"
        self._draw_text(790, 29, f"{game_speed_text}  |  {vector_speed_text}", self.TEXT, 8, "e", "bold")
        self._draw_text(824, 14, "×", self.MUTED, 13, "e", "bold")
        self._draw_text(824, 30, "EXIT", self.MUTED, 6, "e")

        x0, y0, pw, ph, gap = 12, 52, 264, 250, 12
        x_value = sway if vector_valid else None
        y_value = surge if vector_valid else None
        self._draw_panel(x0, y0, pw, ph, "TOP  /  XY", "SWAY", "SURGE",
                         sway if vector_valid else 0.0, surge if vector_valid else 0.0,
                         x_value, y_value, rng, f"±{rng:.0f}")
        self._draw_panel(x0 + pw + gap, y0, pw, ph, "SIDE  /  XZ", "SURGE", "HEAVE",
                         surge if vector_valid else 0.0, heave if vector_valid else 0.0,
                         y_value, heave if vector_valid else None, rng, f"±{rng:.0f}")
        self._draw_panel(x0 + 2 * (pw + gap), y0, pw, ph, "FRONT  /  YZ", "SWAY", "HEAVE",
                         sway if vector_valid else 0.0, heave if vector_valid else 0.0,
                         x_value, heave if vector_valid else None, rng, f"±{rng:.0f}")

        c.create_rectangle(12, 312, 828, 372, fill="#0b1a2a", outline=self.PANEL_EDGE, width=1)
        if vector_valid:
            self._draw_text(24, 327, f"SURGE  {surge:+.1f} m/s", self.ACCENT2, 9, "w", "bold")
            self._draw_text(245, 327, f"SWAY  {sway:+.1f} m/s", self.ACCENT2, 9, "w", "bold")
            self._draw_text(450, 327, f"HEAVE  {heave:+.1f} m/s", self.ACCENT2, 9, "w", "bold")
        else:
            self._draw_text(24, 327, "SURGE  —", self.WARN, 9, "w", "bold")
            self._draw_text(245, 327, "SWAY  —", self.WARN, 9, "w", "bold")
            self._draw_text(450, 327, "HEAVE  —", self.WARN, 9, "w", "bold")
        self._update_calibration_controls()
        mode = "CLICK-THROUGH: ON" if self.click_through else "CLICK-THROUGH: OFF"
        self._draw_text(24, 354, "Ctrl+Shift+F7 Settings • +F9 Click • +F10 Align • +F12 Calibrate • +F8 Hide • +F11 Exit",
                        self.MUTED, 7, "w")
        self._draw_text(816, 354, mode, self.ACCENT if self.click_through else self.WARN,
                        8, "e", "bold")
        self._draw_text(816, 388, "", self.MUTED, 8)

        # In non-click-through mode the header buttons become available.
        if not self.click_through:
            c.create_rectangle(758, 5, 808, 37, fill="#13283b", outline="#31516b")
            self._draw_text(783, 21, "SET", self.ACCENT2, 8, weight="bold")
            c.create_rectangle(812, 5, 835, 37, fill="#13283b", outline="#31516b")
            self._draw_text(823, 21, "×", self.TEXT, 12, weight="bold")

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
        win.geometry("560x650+160+100")
        win.minsize(520, 600)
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
            text=("0.6.2: GAME SPEED читается напрямую из игры; VECTOR SPEED рассчитывается отдельно. "
                  "Для направления нужна калибровка и начальная привязка. HUD не использует заранее "
                  "заданные характеристики корабля или ED OMD."),
            bg=self.BG, fg=self.MUTED, justify="left", wraplength=510,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=18, pady=(0, 10))

        if self.estimator.calibrated:
            gains = self.estimator.calibration["gains_mps2_per_raw"]
            metrics = self.estimator.calibration.get("metrics", {})
            cal_text = (
                "КАЛИБРОВКА: СОХРАНЕНА И ПРИНЯТА РАСЧЁТНЫМ МОДУЛЕМ\n"
                f"Вектор: {'АКТИВЕН' if self.vector_state == 'ACTIVE' else 'НУЖНА НАЧАЛЬНАЯ ПРИВЯЗКА'}\n"
                f"Surge + {gains['surge_forward']:.2f} | Surge − {gains['surge_reverse']:.2f}\n"
                f"Sway ± {gains['sway_symmetric']:.2f} | Heave ± {gains['heave_symmetric']:.2f}\n"
                f"RMSE {metrics.get('rmse_mps', 0.0):.2f} м/с • {metrics.get('samples', 0)} измерений\n"
                f"Файл: {CALIBRATION_FILE}\n"
                f"Журнал состояний: {STATE_LOG_FILE}"
            )
            cal_color = self.ACCENT
        else:
            reason = f"\nПричина: {self.last_calibration_error}" if self.last_calibration_error else ""
            cal_text = "КАЛИБРОВКА ОТСУТСТВУЕТ ИЛИ НЕ ПРОШЛА ПРОВЕРКУ\nБез неё HUD показывает GAME SPEED, но не рассчитывает вектор." + reason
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
            bg=self.BG, fg=self.TEXT, justify="left", wraplength=510,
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

        range_var = tk.DoubleVar(value=float(self.settings["display_range"]))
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

        add_slider("Диапазон проекций (м/с)", range_var, 100, 5000, 50)
        add_slider("Прозрачность окна", alpha_var, 0.55, 1.0, 0.01)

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
            self.settings["display_range"] = float(range_var.get())
            self.settings["alpha"] = float(alpha_var.get())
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
    app = FlightVectorHUD(demo=demo)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
