#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only Elite Dangerous Journal/Status reader and per-ship profile helpers."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any


def default_journal_dir() -> Path:
    override = os.environ.get("ED_JOURNAL_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / "Saved Games" / "Frontier Developments" / "Elite Dangerous"


def _finite_number(value: Any) -> float | None:
    try:
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    except (TypeError, ValueError):
        return None


def _normalize_engineering(module: dict[str, Any]) -> dict[str, Any]:
    engineering = module.get("Engineering") or {}
    if not isinstance(engineering, dict):
        engineering = {}
    modifiers = []
    for item in engineering.get("Modifiers", []) or []:
        if not isinstance(item, dict):
            continue
        label = item.get("Label")
        value = _finite_number(item.get("Value"))
        if label and value is not None:
            modifiers.append({"label": str(label), "value": round(value, 6)})
    return {
        "blueprint": engineering.get("BlueprintName") or engineering.get("BlueprintID"),
        "level": engineering.get("Level"),
        "quality": _finite_number(engineering.get("Quality")),
        "modifiers": sorted(modifiers, key=lambda x: x["label"]),
    }


def _module_signature(module: dict[str, Any]) -> dict[str, Any]:
    return {
        "slot": module.get("Slot"),
        "item": module.get("Item"),
        "engineering": _normalize_engineering(module),
    }


def _engine_summary(module: dict[str, Any] | None) -> dict[str, Any] | None:
    if not module:
        return None
    engineering = module.get("Engineering") or {}
    modifiers = {
        item.get("Label"): _finite_number(item.get("Value"))
        for item in (engineering.get("Modifiers", []) if isinstance(engineering, dict) else [])
        if isinstance(item, dict) and item.get("Label")
    }
    blueprint = str(engineering.get("BlueprintName") or "") if isinstance(engineering, dict) else ""
    level = engineering.get("Level") if isinstance(engineering, dict) else None
    return {
        "item": module.get("Item", "—"),
        "blueprint": blueprint or "Стандартные двигатели",
        "level": level,
        "optimal_mass_t": modifiers.get("EngineOptimalMass"),
        "performance_pct": modifiers.get("EngineOptPerformance"),
        "health": _finite_number(module.get("Health")),
        "on": bool(module.get("On", True)),
    }


def _read_tail_lines(path: Path, max_bytes: int = 16 * 1024 * 1024) -> list[str]:
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - max_bytes), os.SEEK_SET)
        raw = stream.read()
    # If we started in the middle of a file, drop the potentially truncated first line.
    if size > max_bytes:
        raw = raw.split(b"\n", 1)[-1]
    return raw.decode("utf-8-sig", errors="replace").splitlines()


class EliteFilesReader:
    """Poll Status.json and the newest Journal file without blocking the HUD loop."""

    def __init__(self, journal_dir: Path | None = None):
        self.journal_dir = Path(journal_dir) if journal_dir else default_journal_dir()
        self._journal_sig: tuple[str, int, int] | None = None
        self._status_sig: tuple[int, int] | None = None
        self._journal_data: dict[str, Any] = {}
        self._status_data: dict[str, Any] = {}
        self._context: dict[str, Any] = {}
        self.last_error = ""

    def _read_journal(self) -> None:
        if not self.journal_dir.exists():
            self._journal_data = {}
            return
        files = list(self.journal_dir.glob("Journal.*.log"))
        if not files:
            self._journal_data = {}
            return
        latest = max(files, key=lambda p: p.stat().st_mtime)
        st = latest.stat()
        signature = (str(latest), st.st_mtime_ns, st.st_size)
        if signature == self._journal_sig:
            return

        commander: dict[str, Any] = {}
        loadout: dict[str, Any] = {}
        # The current journal file is normally small. A bounded tail prevents a huge
        # old session from delaying the overlay while preserving the newest Loadout.
        for line in _read_tail_lines(latest):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("event")
            if kind == "Commander":
                commander = event
            elif kind == "Loadout":
                loadout = event
        self._journal_sig = signature
        self._journal_data = {
            "journal_file": str(latest),
            "commander": commander,
            "loadout": loadout,
        }

    def _read_status(self) -> None:
        path = self.journal_dir / "Status.json"
        if not path.exists():
            self._status_data = {}
            return
        st = path.stat()
        signature = (st.st_mtime_ns, st.st_size)
        if signature == self._status_sig:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("Status.json должен содержать объект JSON")
            self._status_data = data
            self._status_sig = signature
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            self.last_error = f"Status.json: {exc}"

    def read(self, force: bool = False) -> dict[str, Any]:
        try:
            if force:
                self._journal_sig = None
                self._status_sig = None
            self._read_journal()
            self._read_status()
            commander = self._journal_data.get("commander", {}) or {}
            loadout = self._journal_data.get("loadout", {}) or {}
            status = self._status_data or {}
            modules = loadout.get("Modules", []) or []
            if not isinstance(modules, list):
                modules = []
            engine_module = next((m for m in modules if isinstance(m, dict) and m.get("Slot") == "MainEngines"), None)
            distributor = next((m for m in modules if isinstance(m, dict) and m.get("Slot") == "PowerDistributor"), None)
            fid = str(commander.get("FID") or "").strip()
            ship_id = loadout.get("ShipID")
            profile_key = f"{fid}:{ship_id}" if fid and ship_id is not None else ""
            unladen = _finite_number(loadout.get("UnladenMass"))
            fuel = status.get("Fuel") if isinstance(status.get("Fuel"), dict) else {}
            fuel_main = _finite_number(fuel.get("FuelMain"))
            fuel_reservoir = _finite_number(fuel.get("FuelReservoir"))
            cargo = _finite_number(status.get("Cargo"))
            current_mass = None
            if unladen is not None:
                current_mass = unladen + (fuel_main or 0.0) + (cargo or 0.0)

            # Calibration is tied to the exact ship plus mobility-sensitive fit.
            # Include unladen mass, main engines and distributor because changing
            # any of these can alter the acceleration response.
            mobility_signature = {
                "unladen_mass_t": unladen,
                "main_engines": _module_signature(engine_module) if engine_module else None,
                "power_distributor": _module_signature(distributor) if distributor else None,
            }
            fingerprint = hashlib.sha256(
                json.dumps(mobility_signature, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            ).hexdigest() if profile_key else ""
            pips = status.get("Pips") if isinstance(status.get("Pips"), list) else []
            pips = [(_finite_number(v) or 0.0) / 2.0 for v in pips[:3]]
            while len(pips) < 3:
                pips.append(0.0)
            heading = _finite_number(status.get("Heading"))

            self._context = {
                "journal_available": bool(self._journal_data.get("journal_file")),
                "status_available": bool(self._status_data),
                "journal_file": self._journal_data.get("journal_file", ""),
                "status_file": str(self.journal_dir / "Status.json"),
                "commander": str(commander.get("Name") or ""),
                "fid": fid,
                "ship": str(loadout.get("Ship") or ""),
                "ship_id": str(ship_id) if ship_id is not None else "",
                "ship_name": str(loadout.get("ShipName") or ""),
                "ship_ident": str(loadout.get("ShipIdent") or ""),
                "unladen_mass_t": unladen,
                "fuel_main_t": fuel_main,
                "fuel_reservoir_t": fuel_reservoir,
                "cargo_t": cargo,
                "current_mass_t": current_mass,
                "heading_deg": heading,
                "eng_pips": pips[1],
                "sys_pips": pips[0],
                "wep_pips": pips[2],
                "status_timestamp": str(status.get("timestamp") or ""),
                "module_count": len(modules),
                "engine": _engine_summary(engine_module),
                "profile_key": profile_key,
                "mobility_fingerprint": fingerprint,
                "profile_identity": f"{profile_key}:{fingerprint[:12]}" if profile_key else "",
                "read_error": self.last_error,
            }
        except (OSError, ValueError) as exc:
            self.last_error = str(exc)
            self._context = {"journal_available": False, "status_available": False, "read_error": self.last_error}
        return dict(self._context)


class ShipProfileManager:
    """One calibration per commander+ShipID+mobility fingerprint."""

    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "Profiles"
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _safe(text: str) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "unknown")[:80]

    def path_for(self, context: dict[str, Any] | None) -> Path | None:
        if not context:
            return None
        key = context.get("profile_key")
        fingerprint = context.get("mobility_fingerprint")
        if not key or not fingerprint:
            return None
        return self.root / f"{self._safe(key)}_{self._safe(fingerprint[:12])}.json"

    def load(self, context: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None, str]:
        path = self.path_for(context)
        if path is None or not path.exists():
            return None, str(path) if path else None, ""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data, str(path), ""
        except (OSError, json.JSONDecodeError) as exc:
            return None, str(path), str(exc)

    def save(self, context: dict[str, Any] | None, profile: dict[str, Any]) -> Path:
        path = self.path_for(context)
        if path is None:
            raise ValueError("Невозможно сохранить профиль без FID, ShipID и отпечатка комплектации")
        payload = dict(profile)
        payload["ship_profile"] = {
            "profile_key": context.get("profile_key"),
            "mobility_fingerprint": context.get("mobility_fingerprint"),
            "ship": context.get("ship"),
            "ship_name": context.get("ship_name"),
            "ship_ident": context.get("ship_ident"),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        raw = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        check = json.loads(path.read_text(encoding="utf-8"))
        if check != payload:
            raise ValueError("Профиль после записи не совпал с исходными данными")
        return path
