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

APP_NAME = "ED Flight Vector HUD"
APP_VERSION = "0.5-CONNECTION-STATE-FIX"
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
DEBUG_FILE = APP_DIR / "telemetry_debug.txt"

def write_debug_report(lines: list[str]):
    """Overwrite a compact diagnostic report beside the EXE; never write to the game."""
    try:
        DEBUG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass

DEFAULT_SETTINGS = {
    "display_range": 500.0,
    "accel_gain": 1.0,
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
    except Exception:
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

    def _find_pid(self):
        snap = self.kernel32.CreateToolhelp32Snapshot(self.TH32CS_SNAPPROCESS, 0)
        if snap == self.INVALID_HANDLE_VALUE:
            return None
        try:
            entry = self.PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self.kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() == "elitedangerous64.exe":
                    return int(entry.th32ProcessID)
                ok = self.kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            self.kernel32.CloseHandle(snap)
        return None

    def _find_module_base(self, pid):
        flags = self.TH32CS_SNAPMODULE | self.TH32CS_SNAPMODULE32
        snap = self.kernel32.CreateToolhelp32Snapshot(flags, pid)
        if snap == self.INVALID_HANDLE_VALUE:
            return None
        try:
            entry = self.MODULEENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = self.kernel32.Module32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szModule.lower() == "elitedangerous64.exe":
                    return int(entry.modBaseAddr or 0)
                ok = self.kernel32.Module32NextW(snap, ctypes.byref(entry))
        finally:
            self.kernel32.CloseHandle(snap)
        return None

    def _connect(self):
        now = time.monotonic()
        # Keep retrying while the HUD is already open; the game may start later.
        if now - self.last_scan < 0.5:
            return False
        self.last_scan = now
        self.close()
        pid = self._find_pid()
        if not pid:
            self.connection_status = "ОЖИДАНИЕ • процесс игры не найден"
            return False
        base = self._find_module_base(pid)
        if not base:
            err = ctypes.get_last_error()
            self.connection_status = f"ОШИБКА • модуль игры не найден ({err})"
            return False
        handle = self.kernel32.OpenProcess(self.PROCESS_QUERY_INFORMATION | self.PROCESS_VM_READ,
                                           False, pid)
        if not handle:
            err = ctypes.get_last_error()
            self.connection_status = f"ОШИБКА • OpenProcess WinError {err}"
            return False
        self.pid, self.module_base, self.handle = pid, base, handle
        self.last_pid, self.last_module_base = pid, base
        # Finding the process and having valid ship telemetry are separate states.
        # The root pointer can legitimately be null while the game is loading,
        # in the main menu, or before the player enters a ship.
        self.connection_status = f"ИГРА НАЙДЕНА • ожидание телеметрии • PID {pid}"
        self.last_error = ""
        return True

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
            "Raw values (read directly from process memory):",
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


# ---------- Vector reconstruction ----------

def mat_mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def mat_vec(m, v):
    return [sum(m[i][j] * v[j] for j in range(3)) for i in range(3)]


def mat_transpose(m):
    return [[m[j][i] for j in range(3)] for i in range(3)]


def rotation_matrix(yaw: float, pitch: float, roll: float, degrees=True):
    if degrees:
        yaw, pitch, roll = map(math.radians, (yaw, pitch, roll))
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    cr, sr = math.cos(roll), math.sin(roll)
    # Right/up/forward coordinate convention. Positive pitch raises the nose.
    ry = [[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]]
    rx = [[1.0, 0.0, 0.0], [0.0, cp, sp], [0.0, -sp, cp]]
    rz = [[cr, -sr, 0.0], [sr, cr, 0.0], [0.0, 0.0, 1.0]]
    return mat_mul(mat_mul(ry, rx), rz)


class VectorEstimator:
    """Estimate local ship velocity from scalar speed + body-axis acceleration."""

    G = 9.80665

    def __init__(self, gain=1.0, angles_degrees=True):
        self.gain = gain
        self.angles_degrees = angles_degrees
        self.v_world = None
        self.last_time = None
        self.last_speed = 0.0

    def reset(self):
        self.v_world = None
        self.last_time = None
        self.last_speed = 0.0

    def update(self, sample: TelemetrySample):
        speed = max(0.0, sample.speed)
        matrix = rotation_matrix(sample.yaw, sample.pitch, sample.roll, self.angles_degrees)
        now = sample.timestamp
        if self.v_world is None:
            # On first contact, assume the ship's velocity is aligned with its nose.
            self.v_world = mat_vec(matrix, [0.0, 0.0, speed])
            self.last_time = now
            self.last_speed = speed
        else:
            dt = max(0.0, min(0.15, now - (self.last_time or now)))
            if dt > 0:
                # DR Sim Manager documents Surge/Sway/Heave as G-force acceleration.
                accel_local = [sample.sway, sample.heave, sample.surge]
                accel_local = [x * self.G * self.gain for x in accel_local]
                accel_world = mat_vec(matrix, accel_local)
                self.v_world = [self.v_world[i] + accel_world[i] * dt for i in range(3)]
            if speed < 0.5:
                self.v_world = [0.0, 0.0, 0.0]
            else:
                mag = math.sqrt(sum(x * x for x in self.v_world))
                if mag < 0.05:
                    self.v_world = mat_vec(matrix, [0.0, 0.0, speed])
                else:
                    self.v_world = [x * speed / mag for x in self.v_world]
            self.last_time = now
            self.last_speed = speed
        local = mat_vec(mat_transpose(matrix), self.v_world)
        return {"sway": local[0], "heave": local[1], "surge": local[2], "speed": speed}


class TelemetryCsvLogger:
    """Append every successful live telemetry sample to a per-launch CSV file."""

    FIELDS = [
        "timestamp_local", "elapsed_s", "event", "pid", "speed_mps",
        "sway_g", "heave_g", "surge_g", "pitch", "roll", "yaw", "detail",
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
               pitch="", roll="", yaw="", detail=""):
        self._writer.writerow({
            "timestamp_local": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "elapsed_s": f"{time.monotonic() - self.started:.3f}",
            "event": event,
            "pid": pid,
            "speed_mps": speed,
            "sway_g": sway,
            "heave_g": heave,
            "surge_g": surge,
            "pitch": pitch,
            "roll": roll,
            "yaw": yaw,
            "detail": detail,
        })
        now = time.monotonic()
        if now - self._last_flush >= 0.5:
            self._file.flush()
            self._last_flush = now

    def event(self, event, detail="", pid=""):
        self._write(event=event, detail=detail, pid=pid)

    def sample(self, sample: TelemetrySample, pid):
        self._write(
            event="SAMPLE", pid=pid, speed=f"{sample.speed:.6f}",
            sway=f"{sample.sway:.8f}", heave=f"{sample.heave:.8f}",
            surge=f"{sample.surge:.8f}", pitch=f"{sample.pitch:.6f}",
            roll=f"{sample.roll:.6f}", yaw=f"{sample.yaw:.6f}",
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
                                    logger.sample(sample, self.source.pid)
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
                        debug_lines.append(f"Continuous CSV log: {self.log_path or 'not available'}")
                        write_debug_report(debug_lines)
                        self.last_debug_write = tick
                else:
                    self._put_latest((None, self.error_text))
                if not self.demo and self.source is None and tick - self.last_debug_write >= 1.0:
                    write_debug_report([
                        f"ED Flight Vector HUD {APP_VERSION}",
                        f"Time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
                        f"Status: {self.error_text}",
                        f"Continuous CSV log: {self.log_path or 'not available'}",
                        "Memory source could not be initialized; see status above.",
                    ])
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

    def __init__(self, demo=False):
        self.settings = DEFAULT_SETTINGS.copy()
        self.settings.update(load_json(SETTINGS_FILE, {}))
        try:
            self.offsets = parse_offsets_json(DEFAULT_OFFSETS)
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"Не удалось загрузить встроенные offsets:\n{exc}")
            raise

        self.demo = demo
        self.estimator = VectorEstimator(self.settings["accel_gain"], self.settings["angles_degrees"])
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
        self.latest_vector = {"speed": 0.0, "surge": 0.0, "sway": 0.0, "heave": 0.0}
        self.status = "DEMO v0.3" if demo else "ОЖИДАНИЕ ИГРЫ • v0.3"
        self.click_through = bool(self.settings.get("click_through", True))
        self.drag_origin = None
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
        VK_F8, VK_F9, VK_F10, VK_F11 = 0x77, 0x78, 0x79, 0x7A
        ready = threading.Event()

        def loop():
            # RegisterHotKey(None, ...) belongs to the calling thread's message queue,
            # so registration and GetMessage must happen on this same worker thread.
            app._hotkey_thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
            msg = MSG()
            user32 = ctypes.windll.user32
            registered = []
            for hotkey_id, vk in ((1, VK_F9), (2, VK_F10), (3, VK_F8), (4, VK_F11)):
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
        self.estimator.reset()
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
                    self.latest_vector = self.estimator.update(sample)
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
        self._draw_text(x + 12, y + h - 12,
                        f"{x_name}: {x_value:+.1f} m/s", self.ACCENT2, 8, "w")
        self._draw_text(x + w - 12, y + h - 12,
                        f"{y_name}: {y_value:+.1f} m/s", self.ACCENT2, 8, "e")

    def _draw(self):
        if self._closed:
            return
        c = self.canvas
        c.delete("all")
        c.create_rectangle(0, 0, 840, 385, fill=self.BG, outline=self.PANEL_EDGE, width=1)
        c.create_rectangle(0, 0, 840, 42, fill="#0b1a2a", outline="")
        self._draw_text(16, 13, "ED  /  FLIGHT VECTOR  •  v0.3", self.TEXT, 11, "w", "bold")
        self._draw_text(16, 30, "LOCAL SHIP AXES  •  ESTIMATED VELOCITY", self.MUTED, 7, "w")

        speed = self.latest_vector.get("speed", 0.0)
        sway = self.latest_vector.get("sway", 0.0)
        heave = self.latest_vector.get("heave", 0.0)
        surge = self.latest_vector.get("surge", 0.0)
        rng = max(50.0, float(self.settings.get("display_range", 500.0)))

        status_color = self.ACCENT if (self.latest_sample and "показания 0" not in self.status) else self.WARN
        self._draw_text(600, 14, self.status[:35], status_color, 8, "e", "bold")
        self._draw_text(600, 29, f"SPEED  {speed:,.1f} m/s".replace(",", " "), self.TEXT, 9, "e", "bold")
        self._draw_text(824, 14, "×", self.MUTED, 13, "e", "bold")
        self._draw_text(824, 30, "EXIT", self.MUTED, 6, "e")

        x0, y0, pw, ph, gap = 12, 52, 264, 250, 12
        self._draw_panel(x0, y0, pw, ph, "TOP  /  XY", "SWAY", "SURGE",
                         sway, surge, sway, surge, rng, f"±{rng:.0f}")
        self._draw_panel(x0 + pw + gap, y0, pw, ph, "SIDE  /  XZ", "SURGE", "HEAVE",
                         surge, heave, surge, heave, rng, f"±{rng:.0f}")
        self._draw_panel(x0 + 2 * (pw + gap), y0, pw, ph, "FRONT  /  YZ", "SWAY", "HEAVE",
                         sway, heave, sway, heave, rng, f"±{rng:.0f}")

        c.create_rectangle(12, 312, 828, 372, fill="#0b1a2a", outline=self.PANEL_EDGE, width=1)
        self._draw_text(24, 327, f"SURGE  {surge:+.1f} m/s", self.ACCENT2, 9, "w", "bold")
        self._draw_text(245, 327, f"SWAY  {sway:+.1f} m/s", self.ACCENT2, 9, "w", "bold")
        self._draw_text(450, 327, f"HEAVE  {heave:+.1f} m/s", self.ACCENT2, 9, "w", "bold")
        mode = "CLICK-THROUGH: ON" if self.click_through else "CLICK-THROUGH: OFF"
        self._draw_text(24, 354, "Ctrl+Shift+F9  click-through  •  F10  reset  •  F8  hide/show  •  F11  exit",
                        self.MUTED, 8, "w")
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
        if self.click_through:
            return
        win = tk.Toplevel(self.root)
        win.title("Настройки HUD")
        win.geometry("400x330+160+160")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.configure(bg=self.BG)
        ttk_style = ttk.Style(win)
        try:
            ttk_style.theme_use("clam")
        except tk.TclError:
            pass
        tk.Label(win, text="НАСТРОЙКИ ВЕКТОРА", bg=self.BG, fg=self.TEXT,
                 font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=18, pady=(16, 10))

        range_var = tk.DoubleVar(value=float(self.settings["display_range"]))
        gain_var = tk.DoubleVar(value=float(self.settings["accel_gain"]))
        alpha_var = tk.DoubleVar(value=float(self.settings["alpha"]))

        def add_slider(label, var, frm, to, resolution, fmt):
            wrap = tk.Frame(win, bg=self.BG)
            wrap.pack(fill="x", padx=18, pady=4)
            val = tk.Label(wrap, text=label, bg=self.BG, fg=self.MUTED,
                           font=("Segoe UI", 9))
            val.pack(anchor="w")
            scale = tk.Scale(wrap, from_=frm, to=to, resolution=resolution,
                             orient="horizontal", variable=var, showvalue=True,
                             bg=self.BG, fg=self.TEXT, troughcolor="#1b354b",
                             highlightthickness=0, activebackground=self.ACCENT,
                             length=350, label="")
            scale.pack(fill="x")
            return scale

        add_slider("Диапазон проекций (м/с)", range_var, 100, 5000, 50, "%.0f")
        add_slider("Усиление интеграции ускорения", gain_var, 0.2, 2.5, 0.05, "%.2f")
        add_slider("Прозрачность окна", alpha_var, 0.55, 1.0, 0.01, "%.2f")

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
                messagebox.showinfo("Offsets загружены", "Цепочки Odyssey успешно импортированы.", parent=win)
            except Exception as exc:
                messagebox.showerror("Ошибка XML", str(exc), parent=win)

        tk.Button(win, text="Импортировать свежий XML offsets…", command=import_xml,
                  bg="#17334a", fg=self.TEXT, activebackground="#244b68",
                  activeforeground=self.TEXT, relief="flat", padx=10, pady=7).pack(anchor="w", padx=18, pady=(7, 3))

        def save_close():
            self.settings["display_range"] = float(range_var.get())
            self.settings["accel_gain"] = float(gain_var.get())
            self.settings["alpha"] = float(alpha_var.get())
            self.estimator.gain = self.settings["accel_gain"]
            try:
                self.root.attributes("-alpha", self.settings["alpha"])
            except tk.TclError:
                pass
            save_json(SETTINGS_FILE, self.settings)
            win.destroy()
            self._draw()

        tk.Button(win, text="Сохранить", command=save_close, bg=self.ACCENT,
                  fg="#06121a", activebackground="#8af0d0", relief="flat",
                  padx=24, pady=7, font=("Segoe UI", 9, "bold")).pack(side="bottom", pady=14)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.settings["click_through"] = self.click_through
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
