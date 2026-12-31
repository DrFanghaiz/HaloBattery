"""Per-device time to the low alert. All computations stay local.

Each complete discharge gives one piecewise-linear curve of remaining online
seconds against battery level. A prediction is the median at that level.
Only archived discharges train it. Replay each archive with earlier curves
before adding it to the model, so its own future never enters its forecast.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
import math
from statistics import median
import time
from typing import Optional

from .history import History, MAX_GAP, MIN_SPAN, RESET_RISE

MIN_CYCLES = 3
MAX_DROP = 6  # Sora V3 can report 100 -> 94 on its first drop.


@dataclass(frozen=True)
class Forecast:
    cycles: int
    tested: int
    mae_hours: Optional[float]
    linear_mae_hours: Optional[float]
    seconds: Optional[float]
    daily_hours: Optional[float]
    idle_fraction: Optional[float]
    eta: Optional[float]
    last_80: Optional[tuple[float, float]] = None  # linear and observed hours to alert
    validated: bool = False


def _trace(cycle, low):
    """Require a continuous near-full to low trace, stopping at the first alert."""
    samples = cycle.get("samples") or ()
    if not samples or not (95 <= samples[0][1] <= 100 and samples[0][0] == 0):
        return ()
    if samples[-1][1] > low:
        return ()
    # Old histories can mix separate discharges even when samples look clean.
    last = None
    for _, level, charging, online, _ in cycle.get("points", ()):
        if last is not None and (charging or (online and level >= last + RESET_RISE)):
            return ()
        if online and not charging:
            last = level
    for i in range(1, len(samples)):
        t0, l0 = samples[i - 1]
        t1, l1 = samples[i]
        if not (t0 < t1 and math.isfinite(t1) and 0 <= l1 and 0 < l0 - l1 <= MAX_DROP):
            return ()
        if l1 <= low:
            if MIN_SPAN <= t1 <= cycle.get("use", 0):
                return tuple((t, l) for t, l in samples[:i + 1])
            break
    return ()


@lru_cache(maxsize=4)
def _fit(traces, low):
    """Cache by immutable discharge samples, not by device name or live level."""
    by_level = defaultdict(list)
    errors = []
    baseline = History()
    for trace in traces:
        end = trace[-1][0]
        if by_level:
            # Compare on the same prefixes and at the same target. Give each
            # discharge equal weight even if a device skipped a reading.
            mark = 90
            trial = []
            for i, (t, level) in enumerate(trace[:-1]):
                if level > mark:
                    continue
                mark -= 10
                baseline.devices["trial"] = {"use": t, "samples": trace[:i + 1]}
                rate = baseline.rate("trial")
                if rate and level in by_level:
                    actual = end - t
                    trial.append((abs(median(by_level[level]) - actual),
                                  abs((level - low) / rate - actual)))
            if trial:
                errors.append(tuple(sum(col) / len(col) for col in zip(*trial)))

        # Interpolate only between adjacent, observed readings. There is no
        # extrapolation beyond the high or low end of a discharge.
        for (t0, l0), (t1, l1) in zip(trace, trace[1:]):
            for level in range(l0, max(low, l1), -1):
                elapsed = t0 + (t1 - t0) * (l0 - level) / (l0 - l1)
                by_level[level].append(end - elapsed)

    profile = {l: median(values) for l, values in by_level.items() if len(values) >= MIN_CYCLES}
    if not errors:
        return profile, 0, None, None
    mae, linear = (sum(col) / len(col) / 3600 for col in zip(*errors))
    return profile, len(errors), mae, linear


def _habits(cycles, now):
    """Recent online discharge per calendar day, including days without use.

    Only count short contiguous online intervals. System input idle is a
    property of the whole PC, never proof that a particular mouse is asleep.
    """
    today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=14)
    first = next((c["points"][0][0] for c in cycles if c.get("points")), None)
    stop = today.timestamp()
    if first is None or first >= stop:
        return None, None
    if first > start.timestamp():
        day = datetime.fromtimestamp(first).replace(hour=0, minute=0, second=0, microsecond=0)
        start = day + timedelta(days=1) if first > day.timestamp() else day
    days = (today - start).days
    if days < 3:
        return None, None
    begin = start.timestamp()
    online_s = 0.0
    idle_count = measured = 0
    used_days = set()
    for cycle in cycles:
        points = cycle.get("points") or ()
        if not points or points[-1][0] < begin:
            continue
        prev = None
        for ts, _, charging, online, idle in points:
            if not (begin <= ts < stop and online and not charging):
                prev = None
                continue
            if prev is not None and 0 < ts - prev <= MAX_GAP:
                online_s += ts - prev
                used_days.add(datetime.fromtimestamp(ts).date())
            if idle is not None and 0 <= idle < math.inf:
                measured += 1
                idle_count += idle >= 300
            prev = ts
    if len(used_days) < 3 or online_s < MIN_SPAN:
        return None, None
    return online_s / 3600 / days, idle_count / measured if measured else None


def analyze(entry: dict, level: Optional[int], low: int = 20, *, now=None,
            details: bool = True) -> Forecast:
    """Pass a single history entry and a live discharge level, or None when offline.

    eta is a coarse Unix timestamp from the observed daily average. Use the
    date, not the exact clock time. A zero threshold disables the forecast.
    """
    now = time.time() if now is None else now
    archive = tuple(entry.get("cycles", ()))
    daily, idle = _habits(archive + (entry,), now) if details else (None, None)
    if not 0 < low < 90:
        return Forecast(0, 0, None, None, None, daily, idle, None)
    traces = tuple(t for c in archive if (t := _trace(c, low)))
    profile, tested, mae, linear = _fit(traces, low)
    seconds = eta = None
    samples = entry.get("samples")
    # Compare to the nearest second so numerical noise cannot break a tie.
    passed = tested >= MIN_CYCLES - 1 and round(mae * 3600) < round(linear * 3600)
    if passed and level in profile and samples and samples[-1][1] == level:
        held = entry["use"] - samples[-1][0]
        if 0 <= held < profile[level]:
            seconds = profile[level] - held
            if daily:
                eta = now + seconds * 24 / daily
    last_80 = None
    if details and traces and low < 80:
        trace = traces[-1]
        for i, (t, l) in enumerate(trace):
            if l == 80:
                baseline = History()
                baseline.devices["trial"] = {"use": t, "samples": trace[:i+1]}
                rate = baseline.rate("trial")
                if rate:
                    last_80 = ((80 - low) / rate / 3600, (trace[-1][0] - t) / 3600)
                break
    return Forecast(len(traces), tested, mae, linear, seconds, daily, idle, eta, last_80, passed)
