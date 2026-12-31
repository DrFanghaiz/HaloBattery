"""Time-based views of one device's archived and current history."""
from __future__ import annotations

import csv
import time
from datetime import datetime
from typing import NamedTuple, Optional, Sequence

from .history import MAX_GAP, RESET_RISE


class Point(NamedTuple):
    ts: float
    level: int
    charging: bool
    online: bool
    idle: Optional[float]
    cycle: int
    gap: bool = False   # break immediately before this point, measured before sampling


class Charge(NamedTuple):
    start: float
    end: float
    seconds: float
    start_level: int
    end_level: int


def points(device: dict) -> list[Point]:
    """Use the original archive indices even when the table hides empty cycles."""
    raw = [Point(p[0], p[1], bool(p[2]), bool(p[3]), p[4] if len(p) > 4 else None, index)
           for index, cycle in enumerate([*(device.get("cycles") or ()), device])
           for p in cycle.get("points") or () if len(p) >= 4]
    raw.sort(key=lambda p: p.ts)
    for i in range(1, len(raw)):
        a, b = raw[i - 1], raw[i]
        if (b.ts - a.ts > MAX_GAP or a.cycle != b.cycle
                or (not b.charging and b.level >= a.level + RESET_RISE)):
            raw[i] = b._replace(gap=True)
    return raw


def select(raw: Sequence[Point], days: Optional[int] = None, cycle: Optional[int] = None,
           now: Optional[float] = None) -> list[Point]:
    """Window relative to the clock, so a disconnected device can have no recent data."""
    end = time.time() if now is None else now
    start = end - days * 86400 if days is not None else None
    return [p for p in raw if (cycle is None or p.cycle == cycle)
            and (start is None or start <= p.ts <= end)]


def downsample(raw: Sequence[Point], limit: int = 360) -> list[Point]:
    """Keep both sides of each event even when they exceed the display budget."""
    if len(raw) <= limit:
        return list(raw)
    keep = {0, len(raw) - 1}
    for i in range(1, len(raw)):
        a, b = raw[i - 1], raw[i]
        if b.gap or a.charging != b.charging or a.online != b.online or a.cycle != b.cycle:
            keep.update((i - 1, i))
    spare = limit - len(keep)
    if spare > 0:
        rest = [i for i in range(len(raw)) if i not in keep]
        keep.update(rest[int((j + 0.5) * len(rest) / spare)] for j in range(spare))
    return [raw[i] for i in sorted(keep)]


def hourly_drain(raw: Sequence[Point]) -> list[Optional[float]]:
    """Percentage points per online hour, indexed by local hour of day.

    Include flat intervals. Split a reading that straddles the hour by elapsed
    time. A small upward jitter must not count as extra drain on the way back.
    """
    seconds = [0.0] * 24
    drops = [0.0] * 24
    low = None
    for a, b in zip(raw, raw[1:]):
        dt = b.ts - a.ts
        if (a.charging or b.charging or not a.online or not b.online or b.gap
                or a.cycle != b.cycle or not 0 < dt <= MAX_GAP):
            low = None
            continue
        if low is None:
            low = a.level
        drop = max(0, low - b.level)
        low -= drop
        # Use an integer hour boundary so rounding fractional poll times never
        # attributes a tiny interval to the following hour.
        t = datetime.fromtimestamp(int(a.ts))
        boundary = int(a.ts) + 3600 - t.minute * 60 - t.second
        first = min(b.ts, boundary) - a.ts
        seconds[t.hour] += first
        drops[t.hour] += drop * first / dt
        if first < dt:
            hour = datetime.fromtimestamp(b.ts).hour
            seconds[hour] += dt - first
            drops[hour] += drop * (dt - first) / dt
    return [d * 3600 / s if s else None for d, s in zip(drops, seconds)]


def charges(raw: Sequence[Point]) -> list[Charge]:
    """Newest first. The last observed charging reading is the only known endpoint."""
    records = []
    start = None
    for i, p in enumerate(raw):
        if not p.charging or not p.online:
            continue
        if start is None:
            start = p
        nxt = raw[i + 1] if i + 1 < len(raw) else None
        if not nxt or nxt.gap or not nxt.online or not nxt.charging or nxt.cycle != p.cycle:
            records.append(Charge(start.ts, p.ts, p.ts - start.ts, start.level, p.level))
            start = None
    return records[::-1]


def export_csv(path, raw: Sequence[Point], device_name: str) -> None:
    """Export original readings, including idle seconds, in spreadsheet-friendly UTF-8."""
    if device_name.lstrip().startswith(("=", "+", "-", "@")):
        device_name = "'" + device_name
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(("device", "cycle", "timestamp", "local_time", "level_pct",
                         "charging", "online", "idle_seconds", "gap_before"))
        for p in raw:
            when = datetime.fromtimestamp(p.ts).astimezone().isoformat(timespec="seconds")
            writer.writerow((device_name, p.cycle + 1, p.ts, when, p.level,
                             int(p.charging), int(p.online), p.idle, int(p.gap)))


def runtime_series(rows):
    """Observed online hours between 80% and 20%, oldest discharge first."""
    result = []
    for row in reversed(rows):
        samples = row["samples"]
        if not row["end"]:
            continue
        start = None
        for i, (t, level) in enumerate(samples):
            if start is None:
                if level == 80:
                    start = t
                continue
            prev_t, prev_level = samples[i-1]
            if t <= prev_t or not 0 < prev_level - level <= 6:
                break
            if level <= 20:
                if level == 20:
                    result.append((row["end"], (t - start) / 3600))
                break
    return result
