"""Read-only discovery of the active Elite Dangerous ship and runtime mass inputs.

This module deliberately does not calculate ship mobility or alter vector estimation.
It only reads the local Player Journal and Status.json so later physics work can use
verified, current inputs instead of guessed or manually entered ship data.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def default_journal_directory() -> Path | None:
    """Find the standard Windows Elite Dangerous journal directory."""
    candidates: list[Path] = []
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        candidates.append(Path(user_profile) / "Saved Games" / "Frontier Developments" / "Elite Dangerous")
    candidates.append(Path.home() / "Saved Games" / "Frontier Developments" / "Elite Dangerous")
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).casefold()
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_dir():
            return candidate
    return None


def _number(value: Any) -> float | None:
    """Return a finite non-negative numeric value; bools are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) and result >= 0.0 else None


def _integer(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _thruster_modules_json(modules: Any) -> str | None:
    """Serialize only fitted thruster/Engine slot records for build diagnostics."""
    if not isinstance(modules, list):
        return None
    selected = []
    for module in modules:
        if not isinstance(module, dict):
            continue
        slot = module.get("Slot")
        item = module.get("Item")
        slot_text = slot.casefold() if isinstance(slot, str) else ""
        item_text = item.casefold() if isinstance(item, str) else ""
        if slot_text in {"engine", "thrusters"} or "engine" in item_text or "thruster" in item_text:
            selected.append(module)
    if not selected:
        return None
    try:
        return json.dumps(selected, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None


def _module_fingerprint(modules: Any) -> tuple[int | None, str | None]:
    if not isinstance(modules, list):
        return None, None
    try:
        canonical = json.dumps(
            modules, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError):
        return len(modules), None
    return len(modules), hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ShipRuntimeSnapshot:
    journal_path: str | None
    status_path: str | None
    commander_fid: str | None
    ship: str | None
    ship_id: int | None
    ship_name: str | None
    ship_ident: str | None
    unladen_mass_t: float | None
    fuel_main_t: float | None
    fuel_reservoir_t: float | None
    cargo_mass_t: float | None
    current_mass_t: float | None
    eng_pips: float | None
    modules_count: int | None
    modules_fingerprint: str | None
    thruster_modules_json: str | None
    journal_timestamp: str | None
    status_timestamp: str | None
    heading_deg: float | None

    @property
    def profile_key(self) -> str | None:
        if self.commander_fid and self.ship_id is not None:
            return f"{self.commander_fid}:{self.ship_id}"
        return None


class JournalStatusReader:
    """Incrementally read the active Journal log and the current Status.json."""

    def __init__(self, journal_dir: Path | str | None = None, poll_interval_s: float = 0.75):
        self._auto_discover = journal_dir is None
        self.journal_dir = Path(journal_dir) if journal_dir is not None else default_journal_directory()
        self.poll_interval_s = max(0.1, float(poll_interval_s))
        self._journal_path: Path | None = None
        self._journal_offset = 0
        self._journal_pending = ""
        self._commander_fid: str | None = None
        self._loadout: dict[str, Any] | None = None
        self._status_path: Path | None = None
        self._status_mtime_ns: int | None = None
        self._status: dict[str, Any] = {}
        self._last_poll = 0.0
        self._snapshot = ShipRuntimeSnapshot(
            None, None, None, None, None, None, None, None, None, None, None, None,
            None, None, None, None, None, None, None,
        )
        self.errors: list[str] = []

    def _select_journal(self) -> Path | None:
        if self.journal_dir is None or not self.journal_dir.is_dir():
            return None
        candidates = list(self.journal_dir.glob("Journal.*.log"))
        if not candidates:
            return None
        try:
            return max(candidates, key=lambda path: path.stat().st_mtime_ns)
        except OSError:
            return None

    def _consume_event(self, record: dict[str, Any]) -> None:
        event = record.get("event")
        if event in ("LoadGame", "Commander"):
            fid = record.get("FID")
            if isinstance(fid, str) and fid.strip():
                self._commander_fid = fid.strip()
        elif event == "Loadout":
            # Keep the whole event as a build snapshot. Unknown/new fields are preserved
            # only for the fingerprint and are never interpreted as physical values here.
            self._loadout = record
        elif event == "ShipyardSwap":
            # Do not keep reporting the previous ship as current while a swap is in flight.
            self._loadout = None

    def _read_journal_increment(self) -> None:
        selected = self._select_journal()
        if selected is None:
            self._journal_path = None
            self._journal_offset = 0
            self._journal_pending = ""
            self._commander_fid = None
            self._loadout = None
            return
        try:
            size = selected.stat().st_size
            if selected != self._journal_path or size < self._journal_offset:
                self._journal_path = selected
                self._journal_offset = 0
                self._journal_pending = ""
                self._commander_fid = None
                self._loadout = None
            with selected.open("rb") as stream:
                stream.seek(self._journal_offset)
                chunk = stream.read()
                self._journal_offset = stream.tell()
        except OSError as exc:
            self.errors.append(f"Journal read failed: {exc}")
            return

        text = self._journal_pending + chunk.decode("utf-8", errors="replace")
        complete_lines = text.split("\n")
        self._journal_pending = complete_lines.pop()
        for line in complete_lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                self.errors.append("Journal contains a malformed complete JSON line")
                continue
            if isinstance(record, dict):
                self._consume_event(record)

    def _read_status(self) -> None:
        self._status_path = (
            self.journal_dir / "Status.json" if self.journal_dir is not None else None
        )
        if self._status_path is None:
            self._status = {}
            self._status_mtime_ns = None
            return
        try:
            stat = self._status_path.stat()
            if stat.st_mtime_ns == self._status_mtime_ns:
                return
            with self._status_path.open("r", encoding="utf-8-sig") as stream:
                value = json.load(stream)
            if not isinstance(value, dict):
                raise ValueError("Status.json root is not an object")
            self._status = value
            self._status_mtime_ns = stat.st_mtime_ns
        except FileNotFoundError:
            self._status = {}
            self._status_mtime_ns = None
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            self.errors.append(f"Status.json read failed: {exc}")
            self._status = {}
            self._status_mtime_ns = None

    def read_snapshot(self, force: bool = False) -> ShipRuntimeSnapshot:
        now = time.monotonic()
        if not force and now - self._last_poll < self.poll_interval_s:
            return self._snapshot
        self._last_poll = now
        self.errors = []
        if self._auto_discover:
            # The HUD may start before the game creates/initializes its journal folder.
            self.journal_dir = default_journal_directory()
        self._read_journal_increment()
        self._read_status()

        loadout = self._loadout or {}
        status = self._status
        fuel = status.get("Fuel") if isinstance(status.get("Fuel"), dict) else {}
        pips = status.get("Pips")
        eng_pips = None
        if isinstance(pips, list) and len(pips) == 3:
            raw_eng = _number(pips[1])
            # Status.json stores pips in half-pip units (0..8 per distributor).
            if raw_eng is not None and raw_eng <= 8 and raw_eng.is_integer():
                eng_pips = raw_eng / 2.0

        unladen_mass = _number(loadout.get("UnladenMass"))
        fuel_main = _number(fuel.get("FuelMain"))
        fuel_reservoir = _number(fuel.get("FuelReservoir"))
        cargo_mass = _number(status.get("Cargo"))
        heading_deg = _number(status.get("Heading"))
        current_mass = None
        # The flight-model mass curve counts the main tank but not the reserve tank.
        # FuelReservoir remains visible in diagnostics, but is not part of ship mass.
        if all(value is not None for value in (unladen_mass, fuel_main, cargo_mass)):
            current_mass = unladen_mass + fuel_main + cargo_mass

        modules = loadout.get("Modules")
        modules_count, fingerprint = _module_fingerprint(modules)
        thruster_modules_json = _thruster_modules_json(modules)
        ship_id = _integer(loadout.get("ShipID"))
        ship = loadout.get("Ship") if isinstance(loadout.get("Ship"), str) else None
        ship_name = loadout.get("ShipName") if isinstance(loadout.get("ShipName"), str) else None
        ship_ident = loadout.get("ShipIdent") if isinstance(loadout.get("ShipIdent"), str) else None

        self._snapshot = ShipRuntimeSnapshot(
            journal_path=str(self._journal_path) if self._journal_path else None,
            status_path=str(self._status_path) if self._status_path else None,
            commander_fid=self._commander_fid,
            ship=ship,
            ship_id=ship_id,
            ship_name=ship_name,
            ship_ident=ship_ident,
            unladen_mass_t=unladen_mass,
            fuel_main_t=fuel_main,
            fuel_reservoir_t=fuel_reservoir,
            cargo_mass_t=cargo_mass,
            current_mass_t=current_mass,
            eng_pips=eng_pips,
            modules_count=modules_count,
            modules_fingerprint=fingerprint,
            thruster_modules_json=thruster_modules_json,
            journal_timestamp=loadout.get("timestamp") if isinstance(loadout.get("timestamp"), str) else None,
            status_timestamp=status.get("timestamp") if isinstance(status.get("timestamp"), str) else None,
            heading_deg=heading_deg,
        )
        return self._snapshot

    def diagnostics(self, refresh: bool = True) -> list[str]:
        snapshot = self.read_snapshot(force=True) if refresh else self._snapshot
        lines = [
            "Ship state (read-only; not yet used by vector estimator):",
            f"  Journal directory: {self.journal_dir or 'not found'}",
            f"  Active journal: {snapshot.journal_path or 'not found'}",
            f"  Status file: {snapshot.status_path or 'not found'}",
            f"  Commander FID: {snapshot.commander_fid or 'not available'}",
            f"  Ship: {snapshot.ship or 'not available'}",
            f"  ShipID: {snapshot.ship_id if snapshot.ship_id is not None else 'not available'}",
            f"  Ship name / ident: {snapshot.ship_name or '-'} / {snapshot.ship_ident or '-'}",
            f"  Unladen mass: {snapshot.unladen_mass_t if snapshot.unladen_mass_t is not None else 'n/a'} t",
            f"  Fuel main / reservoir: {snapshot.fuel_main_t if snapshot.fuel_main_t is not None else 'n/a'} / "
            f"{snapshot.fuel_reservoir_t if snapshot.fuel_reservoir_t is not None else 'n/a'} t",
            f"  Cargo mass: {snapshot.cargo_mass_t if snapshot.cargo_mass_t is not None else 'n/a'} t",
            f"  Current mass estimate: {snapshot.current_mass_t if snapshot.current_mass_t is not None else 'n/a'} t",
            f"  ENG pips: {snapshot.eng_pips if snapshot.eng_pips is not None else 'n/a'}",
            f"  Status heading: {snapshot.heading_deg if snapshot.heading_deg is not None else 'n/a'} deg",
            f"  Status timestamp: {snapshot.status_timestamp or 'not available'}",
            f"  Fitted modules: {snapshot.modules_count if snapshot.modules_count is not None else 'n/a'}",
            f"  Modules fingerprint: {snapshot.modules_fingerprint or 'not available'}",
            f"  Thruster / Engine module records: {snapshot.thruster_modules_json or 'not found'}",
            f"  Profile key: {snapshot.profile_key or 'not available'}",
        ]
        lines.extend(f"  Warning: {error}" for error in self.errors)
        return lines
