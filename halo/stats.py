"""Battery statistics & history dialog: Windows 11 acrylic card view.

Follows the same borderless acrylic + DWM rounded-corner presentation as
`whatsnew.py` and runs inside `flyout.FlyoutHost`'s lazy tkinter thread, so
closing the window releases all canvases and images with zero resident overhead.

Pure data & chart helpers (`summarize_devices`, `sparkline_points`,
`format_sparkline_caption`, `render_history_chart`, `format_device_summary`)
are decoupled from tkinter and fully unit-tested without a display.
"""
from __future__ import annotations

from bisect import bisect_left
import datetime
import logging
import os
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import flyout, forecast, i18n, timeline

log = logging.getLogger("halo_battery")

# ------------------------------------------------------------------ layout constants (at 96 DPI)
WIDTH = 632
PAD = 22
HEADER_H = 34
TAB_H = 28
TAB_GAP = 6
CARD_GAP = 10
CARD_H = 84
CHART_H = 156
TOOLBAR_H = 34
TABLE_ROW_H = 24
MAX_CYCLE_ROWS = 6
FOOTER_H = 34
CLOSE_BOX = 30
FADE_MS = 160
SLIDE_PX = 8

_OPEN_LOCK = None
_ACTIVE_DIALOG = None


# ------------------------------------------------------------------ pure data helpers
def format_transport(transport: str, language: str = "en") -> str:
    """Turn a provider transport string ('8k receiver', 'cable', 'dongle', ...) into a concise tag."""
    raw = (transport or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if "cable" in low or "wired" in low or "usb" in low:
        return i18n.translate("transport.cable", language=language)
    if "bluetooth" in low or low == "bt":
        return i18n.translate("transport.bluetooth", language=language)
    if "8k" in low:
        return "8K"
    if "4k" in low:
        return "4K"
    if "2k" in low:
        return "2K"
    if "1k" in low:
        return "1K"
    if "dongle" in low or "receiver" in low:
        return i18n.translate("transport.dongle", language=language)
    return raw[:14]


def sparkline_points(entry: dict, *, max_points: int = 96,
                     window_seconds: float = 48 * 3600.0) -> List[Tuple[float, int, int]]:
    """Extract a clean, bounded (timestamp, level, charging) series for the Flyout sparkline.

    Combines the tail of the latest archived cycle (if recent) with current-cycle points
    so the curve stays informative even right after a recharge.
    """
    raw: List[Tuple[float, int, int]] = []
    cycles = entry.get("cycles") if isinstance(entry, dict) else None
    if isinstance(cycles, list) and cycles:
        last_cyc = cycles[-1]
        if isinstance(last_cyc, dict):
            for p in last_cyc.get("points") or ():
                if isinstance(p, (list, tuple)) and len(p) >= 3:
                    raw.append((float(p[0]), max(0, min(100, int(p[1]))), int(bool(p[2]))))
    pts = entry.get("points") if isinstance(entry, dict) else None
    if isinstance(pts, list):
        for p in pts:
            if isinstance(p, (list, tuple)) and len(p) >= 3:
                raw.append((float(p[0]), max(0, min(100, int(p[1]))), int(bool(p[2]))))
    if not raw:
        return []
    raw.sort(key=lambda x: x[0])
    cutoff = raw[-1][0] - window_seconds
    recent = [pt for pt in raw if pt[0] >= cutoff]
    if len(recent) < 3:
        recent = raw[-max_points:]
    if len(recent) > max_points:
        step = (len(recent) - 1) / (max_points - 1)
        sampled = [recent[round(i * step)] for i in range(max_points - 1)]
        sampled.append(recent[-1])
        return sampled
    return recent


def format_sparkline_caption(points: Sequence[Tuple[float, int, int]]) -> str:
    """Compact span label such as '100% -> 86% · 12h'."""
    if len(points) < 2:
        return ""
    l0, l1 = int(points[0][1]), int(points[-1][1])
    span_s = max(0.0, float(points[-1][0]) - float(points[0][0]))
    if span_s < 3600:
        span_txt = f"{max(1, round(span_s / 60))}m"
    elif span_s < 48 * 3600:
        span_txt = f"{span_s / 3600:.1f}h" if span_s < 10 * 3600 else f"{round(span_s / 3600)}h"
    else:
        span_txt = f"{span_s / 86400:.1f}d"
    return f"{l0}% → {l1}% · {span_txt}"


def _cycle_row(samples: Sequence, use_s: float, end_ts: Optional[float], *, is_current: bool) -> Optional[dict]:
    if (not samples and use_s <= 0) or (not is_current and use_s <= 0):
        return None
    # Older installations could record a drop before time first advanced.
    # Preserve the original history but start charting at the last zero-time reading.
    while len(samples) > 1 and samples[1][0] == 0:
        samples = samples[1:]
    start_lvl = int(samples[0][1]) if samples else None
    end_lvl = int(samples[-1][1]) if samples else None
    use_h = max(0.0, float(use_s) / 3600.0)
    rate_h: Optional[float] = None
    continuous = all(a[0] < b[0] for a, b in zip(samples, samples[1:]))
    if continuous and samples and use_h >= 0.25 and start_lvl > end_lvl:
        rate_h = (start_lvl - end_lvl) / use_h
    return {
        "end": float(end_ts) if end_ts is not None else None,
        "start_level": start_lvl,
        "end_level": end_lvl,
        "use_hours": use_h,
        "rate_per_hour": rate_h,
        "is_current": is_current,
        "samples": tuple(map(tuple, samples)) if continuous else (),
    }


def summarize_devices(history_obj, live_statuses: Sequence = (), *,
                      display_name_fn: Optional[Callable] = None,
                      color_kind_fn: Optional[Callable] = None,
                      time_left_fn: Optional[Callable] = None,
                      low_for_key: Optional[Callable] = None, estimates: bool = True,
                      language: str = "en") -> List[dict]:
    """Build normalized per-device statistics entries combining live status and history."""
    live_map = {st.key: st for st in live_statuses if st is not None}
    hist_devs = getattr(history_obj, "devices", {}) or {}
    all_keys = list(live_map.keys()) + [k for k in sorted(hist_devs.keys()) if k not in live_map]

    entries: List[dict] = []
    for key in all_keys:
        st = live_map.get(key)
        hd = hist_devs.get(key) if isinstance(hist_devs.get(key), dict) else {}
        reading = hd.get("reading")
        if not reading:
            reading = next((pt[:2] for pt in reversed(hd.get("points", [])) if pt[3]), None)
        if st is not None:
            name = display_name_fn(st) if display_name_fn else st.name
            level = st.level
            charging = bool(st.charging)
            online = bool(st.online)
            transport = getattr(st, "transport", "") or hd.get("transport", "")
            c_kind = color_kind_fn(st) if color_kind_fn else (
                "inactive" if not online else ("charging" if charging else "normal"))
            left_txt = time_left_fn(st) if time_left_fn and online and not charging else ""
        else:
            name = str(hd.get("model") or key)
            pts_raw = hd.get("points") or []
            smp_raw = hd.get("samples") or []
            level = int(pts_raw[-1][1]) if pts_raw else (int(smp_raw[-1][1]) if smp_raw else None)
            charging = bool(pts_raw[-1][2]) if pts_raw else False
            online = False
            transport = str(hd.get("transport") or "")
            c_kind = "inactive"
            left_txt = ""
        if not online:
            charging = False
            if reading:
                level = reading[1]

        rate_s = history_obj.rate(key) if hasattr(history_obj, "rate") else None
        rate_h = (rate_s * 3600.0) if (rate_s is not None and rate_s > 0) else None
        use_s = float(hd.get("use", 0.0) or 0.0)
        samples = hd.get("samples") or []
        archived = hd.get("cycles") if isinstance(hd.get("cycles"), list) else []

        raw = timeline.points(hd)
        chart_pts = timeline.downsample(raw)

        # Cycle rows: current active cycle first, then archived cycles newest-first
        cycle_rows: List[dict] = []
        cur_row = _cycle_row(samples, use_s, hd.get("seen"), is_current=True)
        if cur_row is not None:
            cycle_rows.append(dict(cur_row, index=len(archived)))
        for index in reversed(range(len(archived))):
            cyc = archived[index]
            if not isinstance(cyc, dict):
                continue
            r = _cycle_row(cyc.get("samples") or (), float(cyc.get("use", 0.0) or 0.0),
                           cyc.get("end"), is_current=False)
            if r is not None:
                cycle_rows.append(dict(r, index=index))

        low = low_for_key(key) if low_for_key else 20
        can_predict = (estimates and online and not charging and st.charging_known
                       and not st.approx and not st.polling_paused)
        result = forecast.analyze(hd, level if can_predict else None, low)
        if result.seconds is not None:
            left_txt = i18n.translate("forecast.to_low", language=language, low=low,
                                      hours=f"{max(0.1, result.seconds / 3600):.1f}")
        entries.append({
            "forecast": result,
            "low": low,
            "key": key,
            "name": name,
            "transport": format_transport(transport, language=language),
            "level": level,
            "charging": charging,
            "online": online,
            "color_kind": c_kind,
            "rate_per_hour": rate_h,
            "time_left_text": left_txt,
            "use_hours": use_s / 3600.0,
            "sample_count": len(samples),
            "point_count": len(raw),
            "raw": raw,
            "charges": timeline.charges(raw),
            "cycle_count": sum(not row["is_current"] for row in cycle_rows),
            "seen": reading[0] if reading else None,
            "chart_points": chart_pts,
            "cycles": cycle_rows,
        })
    return entries


def format_device_summary(entry: dict, language: str = "en") -> str:
    """Clean plain-text summary suitable for copying to clipboard."""
    lines = [f"{entry['name']}" + (f" ({entry['transport']})" if entry.get("transport") else "")]
    lvl = f"{entry['level']}%" if entry.get("level") is not None else "--"
    rate = f"{entry['rate_per_hour']:.2f} %/h" if entry.get("rate_per_hour") is not None else "--"
    left = entry.get("time_left_text") or "--"
    label = "stats.metric.level" if entry["online"] else "stats.last"
    if not entry["online"] and entry.get("seen"):
        lvl += datetime.datetime.fromtimestamp(entry["seen"]).strftime("  %Y-%m-%d %H:%M")
    lines.append(f"  {i18n.translate(label, language=language)}: {lvl}")
    lines.append(f"  {i18n.translate('stats.metric.rate', language=language)}: {rate}")
    lines.append(f"  {i18n.translate('stats.metric.left', language=language)}: {left}")
    lines.append(f"  {i18n.translate('stats.cycles_count', language=language, n=entry.get('cycle_count', 0))}"
                 f" | {i18n.translate('stats.chart.points', language=language, n=entry.get('point_count', 0))}")
    for cyc in entry.get("cycles", [])[:MAX_CYCLE_ROWS]:
        if cyc["is_current"]:
            when = i18n.translate("stats.table.current", language=language)
        elif cyc["end"]:
            when = datetime.datetime.fromtimestamp(cyc["end"]).strftime("%m-%d %H:%M")
        else:
            when = "--"
        delta = (f"{cyc['start_level']}% -> {cyc['end_level']}%"
                 if cyc["start_level"] is not None and cyc["end_level"] is not None else "--")
        use_h = f"{cyc['use_hours']:.1f}h"
        cr = f"{cyc['rate_per_hour']:.2f}%/h" if cyc["rate_per_hour"] is not None else "--"
        lines.append(f"  [{when}] {delta} | {use_h} | {cr}")
    return "\n".join(lines)


# ------------------------------------------------------------------ 4x anti-aliased chart
def fit_dialog_size(work: Tuple[int, int, int, int], scale: float,
                    tab_rows: int, cycle_count: int) -> Tuple[int, int, int, int]:
    """Compute responsive (width, height, chart_h, visible_rows) that always fits `work`.

    Guarantees header, KPI cards, chart, cycle table and footer stay 100% on-screen
    from 1280x720@100% and 1366x768@125% up to 4K@300% and narrow portrait screens.
    """
    px = lambda v: max(1, round(v * scale))
    work_w = max(240, int(work[2] - work[0]))
    work_h = max(240, int(work[3] - work[1]))
    margin = min(px(16), work_w // 16, work_h // 16)
    max_w = max(min(work_w, px(320)), work_w - margin * 2)
    w = min(px(WIDTH), max_w)
    max_h = max(min(work_h, px(340)), work_h - margin * 2)

    tabs_h = (tab_rows * px(TAB_H) + max(0, tab_rows - 1) * px(TAB_GAP) + px(12)) if tab_rows > 0 else 0
    row_h = px(TABLE_ROW_H)
    fixed_h = (px(PAD) + px(HEADER_H) + px(10) + tabs_h
               + px(CARD_H) + px(14)
               + px(TOOLBAR_H) + px(18) + px(6) + px(14)
               + px(24) + px(6) + row_h
               + px(16) + px(FOOTER_H) + px(PAD))

    chart_h = px(CHART_H)
    vis_rows = max(1, min(MAX_CYCLE_ROWS, cycle_count))
    total = fixed_h + chart_h + vis_rows * row_h
    if total > max_h:
        # Step 1: trim chart gently to 108dp before reducing cycle rows
        chart_mid = px(108)
        if chart_h > chart_mid:
            chart_h = max(chart_mid, chart_h - (total - max_h))
            total = fixed_h + chart_h + vis_rows * row_h
    if total > max_h and vis_rows > 1:
        # Step 2: show fewer visible cycle rows (mouse-wheel scrolls the rest)
        avail_rows = (max_h - fixed_h - chart_h) // max(1, row_h)
        vis_rows = max(1, min(vis_rows, avail_rows))
        total = fixed_h + chart_h + vis_rows * row_h
    if total > max_h:
        # Step 3: compact chart further on ultra-short viewports (never below 68dp)
        chart_h = max(px(68), max_h - fixed_h - vis_rows * row_h)
        total = min(max_h, fixed_h + chart_h + vis_rows * row_h)
    return w, total, chart_h, vis_rows


def render_history_chart(width: int, height: int,
                         points: Sequence[Tuple[float, int, int, int]],
                         kind: str, light: bool, *,
                         dpi_scale: float = 1.0,
                         pad_left_px: Optional[int] = None):
    """Render a supersampled battery history chart over the dialog's acrylic tint.

    All visual weights (line thickness, endpoint dot/halo, dash stride, gridlines,
    corner radius, padding) scale proportionally with `dpi_scale` so 100%-300% DPI
    screens look uniformly crisp.
    """
    from PIL import Image, ImageDraw
    from . import whatsnew
    w = max(80, int(width))
    h = max(48, int(height))
    ds = max(0.5, float(dpi_scale))
    scale = flyout._supersample_factor(ds)
    w4, h4 = w * scale, h * scale
    rad4 = max(scale, round(8 * ds * scale))

    p = whatsnew.PALETTE[light]
    _ta, tr, tg, tb = flyout.parse_argb(p["tint"])
    base = (tr, tg, tb)
    bg_hex = flyout.over("#0C000000" if light else "#10FFFFFF", base)
    _, br, bg_g, bb = flyout.parse_argb(bg_hex)
    grid_col = (0, 0, 0, 26) if light else (255, 255, 255, 28)
    _, line_r, line_g, line_b = flyout.parse_argb(flyout.bar_colour(kind if kind != "inactive" else "normal", light))
    _, chg_r, chg_g, chg_b = flyout.parse_argb(flyout.bar_colour("charging", light))
    sleep_col = (156, 156, 156, 175) if not light else (106, 106, 106, 180)

    mask = Image.new("L", (w4, h4), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w4 - 1, h4 - 1), radius=rad4, fill=255)
    art = Image.new("RGBA", (w4, h4), (br, bg_g, bb, 255))
    d = ImageDraw.Draw(art)

    pad_l_log = float(pad_left_px) if pad_left_px is not None else (12.0 * ds)
    pad_l = max(scale, round(pad_l_log * scale))
    pad_r = max(scale, round(12 * ds * scale))
    pad_t = max(scale, round(12 * ds * scale))
    pad_b = max(scale, round(12 * ds * scale))
    plot_w = max(scale * 8, w4 - pad_l - pad_r)
    plot_h = max(scale * 8, h4 - pad_t - pad_b)

    # Light horizontal guides at 0%, 50%, 100% (composited cleanly so alpha blends instead of overwriting)
    grid_w = max(1, round(0.85 * ds * scale))
    grid_layer = Image.new("RGBA", (w4, h4), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grid_layer)
    for frac in (0.0, 0.5, 1.0):
        gy = pad_t + round(frac * plot_h)
        gd.line((pad_l, gy, w4 - pad_r, gy), fill=grid_col, width=grid_w)
    art = Image.alpha_composite(art, grid_layer)
    d = ImageDraw.Draw(art)

    clean = [(float(pt[0]), max(0, min(100, int(pt[1]))), int(bool(pt[2])), int(bool(pt[3])),
              getattr(pt, "gap", None)) for pt in points if len(pt) >= 4]
    if len(clean) >= 2:
        t0, t1 = clean[0][0], clean[-1][0]
        span = max(1.0, t1 - t0)
        coords = []
        for ts, lvl, chg, onl, gap in clean:
            x = pad_l + (ts - t0) / span * plot_w
            y = pad_t + (1.0 - lvl / 100.0) * plot_h
            if gap is None:
                gap = bool(coords and ts - coords[-1][4] > 3600)
            coords.append((x, y, chg, onl, ts, gap))

        # Area gradient wash
        wash = Image.new("RGBA", (w4, h4), (0, 0, 0, 0))
        wd = ImageDraw.Draw(wash)
        start = 0
        for end in range(1, len(coords) + 1):
            if end < len(coords) and not coords[end][-1]:
                continue
            if end - start >= 2:
                poly = [(coords[start][0], pad_t + plot_h)]
                poly.extend((x, y) for x, y, *_ in coords[start:end])
                poly.append((coords[end-1][0], pad_t + plot_h))
                wd.polygon(poly, fill=(line_r, line_g, line_b, 34 if not light else 26))
            start = end
        art = Image.alpha_composite(art, wash)

        lw = max(2, round(2.0 * ds * scale))
        dash_w = max(1, round(1.3 * ds * scale))
        dash_unit = max(2.0, 5.0 * ds * scale)
        dash_layer = Image.new("RGBA", (w4, h4), (0, 0, 0, 0))
        dd = ImageDraw.Draw(dash_layer)
        has_dashes = False
        for a, b in zip(coords, coords[1:]):
            x0, y0, _c0, _o0, ts0, _ = a
            x1, y1, c1, _o1, ts1, gap = b
            if gap:
                has_dashes = True
                # Long gap (sleep / app closed): soft dashed connector
                dist = max(1.0, ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5)
                steps = max(2, int(dist / dash_unit))
                for k in range(0, steps, 2):
                    f0 = k / steps
                    f1 = min(1.0, (k + 1) / steps)
                    dd.line((x0 + (x1 - x0) * f0, y0 + (y1 - y0) * f0,
                             x0 + (x1 - x0) * f1, y0 + (y1 - y0) * f1),
                            fill=sleep_col, width=dash_w)
        if has_dashes:
            art = Image.alpha_composite(art, dash_layer)
        d = ImageDraw.Draw(art)
        for a, b in zip(coords, coords[1:]):
            x0, y0, _c0, _o0, ts0, _ = a
            x1, y1, c1, _o1, ts1, gap = b
            if not gap:
                seg_col = (chg_r, chg_g, chg_b, 255) if c1 else (line_r, line_g, line_b, 255)
                d.line((x0, y0, x1, y1), fill=seg_col, width=lw)

        # Focused rightmost endpoint dot
        lx, ly, lc, _lo, _lt, _ = coords[-1]
        dot_col = (chg_r, chg_g, chg_b, 255) if lc else (line_r, line_g, line_b, 255)
        halo_r = max(4, round(5.2 * ds * scale))
        dot_r = max(2, round(3.0 * ds * scale))
        halo = Image.new("RGBA", (w4, h4), (0, 0, 0, 0))
        ImageDraw.Draw(halo).ellipse(
            (lx - halo_r, ly - halo_r, lx + halo_r, ly + halo_r),
            fill=(dot_col[0], dot_col[1], dot_col[2], 78),
        )
        art = Image.alpha_composite(art, halo)
        d = ImageDraw.Draw(art)
        d.ellipse((lx - dot_r, ly - dot_r, lx + dot_r, ly + dot_r), fill=dot_col)

    art.putalpha(mask)
    small = art.resize((w, h), Image.Resampling.BOX)

    # Composite over the whatsnew palette tint/key (identical acrylic key technique)
    c = whatsnew.colours(light)
    _, kr, kg, kb = flyout.parse_argb(c["key"])
    key_rgb = (kr, kg, kb)
    return flyout.composite_over_key(small, base, key_rgb)


# ------------------------------------------------------------------ acrylic window
class _StatsDialog:
    def __init__(self, host: flyout.FlyoutHost, entries: List[dict], *,
                 selected_key: Optional[str] = None, history_path: str = "",
                 language: str = "en", on_close: Optional[Callable[[], None]] = None):
        from . import whatsnew
        self._whatsnew = whatsnew
        self.host = host
        self.entries = entries
        self.selected = 0
        if selected_key:
            for i, e in enumerate(entries):
                if e["key"] == selected_key:
                    self.selected = i
                    break
        self.history_path = history_path
        self.language = language
        self.on_close = on_close
        self.light = flyout.apps_use_light_theme()
        self.accent = self._whatsnew.windows_accent_palette()
        self.c = self._whatsnew.colours(self.light, self.accent)
        if self.light:
            # Ensure WCAG AA >= 4.5:1 on both acrylic panel and KPI card surfaces
            self.c["muted"] = flyout.over("#B81A1A1A", self.c["base_rgb"])
        self.win = self.catcher = self.canvas = None
        self._photo = self._chart_key = None
        self.tab_boxes: List[Tuple[int, int, int, int]] = []
        self.btn_boxes: Dict[str, Tuple[int, int, int, int]] = {}
        self.hover: Optional[str] = None
        self.copied_until = 0.0
        self._drag: Optional[Tuple[int, int]] = None
        self._fade_start = 0.0
        self.x = self.y = self.w = self.h = 0
        self.work: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self.chart_h = 0
        self.vis_rows = 1
        self.table_scroll = 0
        self.mode = "level"
        self.days = 7
        self.cycle = None
        self.comparison = []
        self.table = "cycles"
        self.graph_box = None
        self.view = []
        self.saved_until = 0.0
        self.scale = 1.0
        self._setup()

    def px(self, v: float) -> int:
        return max(1, round(v * self.scale))

    def _setup(self) -> None:
        tk = self.host._tk
        tk_font = self.host._font
        root = self.host._root
        w32 = self.host._w
        if w32 is not None:
            cx, cy = w32.cursor()
            work, scale = w32.monitor(cx, cy)
            taskbar = w32.taskbar(cx, cy)
            work = flyout.usable_area(work, taskbar)
        else:
            work = (0, 0, root.winfo_screenwidth(), root.winfo_screenheight())
            scale = 1.0
        self.work = work
        # Keep the controls reachable on very short, high-DPI work areas.
        self.scale = min(scale, (work[3] - work[1]) / 535, (work[2] - work[0]) / 425)

        families = self.host._families
        fam = next((f for f in flyout.ui_fonts(flyout.TEXT_FONTS, self.language) if f in families), "TkDefaultFont")
        icon_fam = next((f for f in flyout.ICON_FONTS if f in families), None)
        def mkfont(px_sz, weight="normal"):
            if fam == "TkDefaultFont":
                f = tk_font.nametofont("TkDefaultFont").copy()
                f.configure(size=-self.px(px_sz), weight=weight)
                return f
            return tk_font.Font(root, family=fam, size=-self.px(px_sz), weight=weight)

        self.f_title = mkfont(16, "bold")
        self.f_body = mkfont(12)
        self.f_bold = mkfont(12, "bold")
        self.f_small = mkfont(11)
        self.f_metric = mkfont(21, "bold")
        self.f_unit = mkfont(11, "bold")
        self.f_icon = tk_font.Font(root, family=icon_fam or self.f_body.actual("family"), size=-self.px(11))
        self.close_glyph = self._whatsnew.CLOSE_GLYPH if icon_fam else "×"

        self._refresh_layout()
        wl, wt, wr, wb = work
        self.x = wl + max(0, (wr - wl - self.w) // 2)
        self.y = wt + max(0, (wb - wt - self.h) // 2)

        key = self.c["key"]
        if sys.platform == "win32":
            self.catcher = self._make_win(key)
            self.catcher.attributes("-alpha", 0.005)
            self.catcher.geometry(f"{self.w}x{self.h}+{self.x}+{self.y + self.px(SLIDE_PX)}")
        self.win = self._make_win(key)
        flyout._attr(self.win, "-transparentcolor", key)
        self.win.attributes("-alpha", 0.0)
        self.win.geometry(f"{self.w}x{self.h}+{self.x}+{self.y + self.px(SLIDE_PX)}")
        self.canvas = tk.Canvas(self.win, width=self.w, height=self.h, bg=key, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)

        for wdg in (self.canvas, self.catcher):
            if wdg is None:
                continue
            wdg.bind("<Motion>", self._on_motion)
            wdg.bind("<Leave>", self._leave)
            wdg.bind("<ButtonPress-1>", self._on_press)
            wdg.bind("<B1-Motion>", self._on_drag)
            wdg.bind("<ButtonRelease-1>", self._on_release)
            wdg.bind("<MouseWheel>", self._on_wheel)
        for t in (self.win, self.catcher):
            if t is not None:
                t.bind("<Escape>", lambda e: self.close())
                t.bind("<Down>", lambda e: self._scroll(1))
                t.bind("<Up>", lambda e: self._scroll(-1))

        self.draw()
        for t in (self.catcher, self.win):
            if t is not None:
                t.deiconify()
        self.win.update_idletasks()
        self._decorate()
        self._fade_start = time.perf_counter()
        self._fade()
        try:
            self.win.focus_force()
        except Exception:
            pass

    def _make_win(self, bg: str):
        t = self.host._tk.Toplevel(self.host._root)
        t.withdraw()
        t.overrideredirect(True)
        t.configure(bg=bg, bd=0, highlightthickness=0)
        try:
            t.attributes("-topmost", True)
        except Exception:
            pass
        return t

    def _tab_layout(self, width: int) -> Tuple[List[Tuple[int, int, int, int, str]], int]:
        """Lay out device switcher pills across 1+ rows, ellipsizing long names cleanly."""
        if len(self.entries) <= 1:
            return [], 0
        pad = self.px(PAD)
        inner_w = max(self.px(160), width - pad * 2)
        th = self.px(TAB_H)
        gap = self.px(TAB_GAP)
        max_tab_w = min(self.px(176), max(self.px(88), (inner_w - gap) // 2))
        tx = pad
        ty = 0
        rows = 1
        out: List[Tuple[int, int, int, int, str]] = []
        for idx, item in enumerate(self.entries):
            raw = item["name"]
            text_w = self.f_bold.measure(raw)
            tw = min(max_tab_w, max(self.px(64), text_w + self.px(20)))
            if tx > pad and tx + tw > width - pad:
                tx = pad
                ty += th + gap
                rows += 1
            shown = flyout.ellipsize(raw, max(self.px(32), tw - self.px(16)), self.f_bold.measure)
            out.append((tx, ty, tx + tw, ty + th, shown))
            tx += tw + gap
        return out, rows

    def _refresh_layout(self) -> None:
        if not self.entries:
            w, _, ch, vr = fit_dialog_size(self.work, self.scale, 0, 1)
            self.w = w
            self.chart_h = ch
            self.vis_rows = vr
            self.h = min(self.work[3] - self.work[1], self.px(PAD * 2 + HEADER_H + 80 + FOOTER_H))
            return
        e = self.entries[self.selected]
        cycles = e[self.table]
        # First pass determines responsive width, then counts exact tab rows for that width
        w0, _, _, _ = fit_dialog_size(self.work, self.scale, 1 if len(self.entries) > 1 else 0, len(cycles))
        _, tab_rows = self._tab_layout(w0)
        self.w, self.h, self.chart_h, self.vis_rows = fit_dialog_size(
            self.work, self.scale, tab_rows, len(cycles),
        )
        max_sc = max(0, len(cycles) - self.vis_rows)
        self.table_scroll = max(0, min(self.table_scroll, max_sc))

    def _decorate(self) -> None:
        w = self.host._w
        if w is None or self.win is None:
            return
        try:
            hwnd = int(self.win.wm_frame(), 16)
        except Exception:
            return
        w.acrylic(hwnd, self.c["tint_abgr"])
        w.dwm_int(hwnd, 33, 2)
        if not self.light:
            w.dwm_int(hwnd, 20, 1)
        if self.catcher is not None:
            try:
                w.dwm_int(int(self.catcher.wm_frame(), 16), 33, 1)
            except Exception:
                pass
        w.activate(hwnd)

    def _fade(self) -> None:
        if self.win is None:
            return
        t = min(1.0, (time.perf_counter() - self._fade_start) * 1000.0 / FADE_MS)
        e = flyout.ease_out_cubic(t)
        cy = self.y + round(self.px(SLIDE_PX) * (1.0 - e))
        try:
            geo = f"{self.w}x{self.h}+{self.x}+{cy}"
            self.win.geometry(geo)
            if self.catcher is not None:
                self.catcher.geometry(geo)
            self.win.attributes("-alpha", e)
        except Exception:
            return
        if t < 1.0:
            self.win.after(12, self._fade)

    def _tr(self, key: str, **kw) -> str:
        return i18n.translate(key, language=self.language, **kw)

    def _card_bg(self) -> str:
        base = self.c["base_rgb"]
        return flyout.over("#0C000000" if self.light else "#12FFFFFF", base)

    def _card_hover_bg(self) -> str:
        base = self.c["base_rgb"]
        return flyout.over("#18000000" if self.light else "#20FFFFFF", base)

    def draw(self) -> None:
        cv = self.canvas
        if cv is None:
            return
        cv.delete("all")
        self.graph_box = None
        self.tab_boxes.clear()
        self.btn_boxes.clear()
        c = self.c
        pad = self.px(PAD)
        y = pad

        if not flyout.is_windows_11():
            cv.create_rectangle(0, 0, self.w - 1, self.h - 1, outline=c["border"])

        # Header + Close button
        cv.create_text(pad, y + self.px(HEADER_H) // 2, text=self._tr("stats.title"),
                       font=self.f_title, fill=c["text"], anchor="w")
        cb = self.px(CLOSE_BOX)
        close_box = (self.w - pad - cb, y + (self.px(HEADER_H) - cb) // 2,
                     self.w - pad, y + (self.px(HEADER_H) + cb) // 2)
        self.btn_boxes["close_x"] = close_box
        if self.hover == "close_x":
            flyout.rounded_rect(cv, *close_box, self.px(5), self._card_hover_bg())
        cv.create_text((close_box[0] + close_box[2]) // 2, (close_box[1] + close_box[3]) // 2,
                       text=self.close_glyph, font=self.f_icon, fill=c["text"], anchor="center")
        y += self.px(HEADER_H) + self.px(10)

        if not self.entries:
            cv.create_text(self.w // 2, y + self.px(32), text=self._tr("stats.empty"),
                           font=self.f_body, fill=c["muted"], anchor="center")
            self._draw_footer(self.h - pad - self.px(FOOTER_H))
            return

        # Device switcher tabs (P-0001 lightweight pills, wrapped & ellipsized cleanly)
        if len(self.entries) > 1:
            tabs, tab_rows = self._tab_layout(self.w)
            for idx, (tx0, ty_off, tx1, ty1_off, shown_lbl) in enumerate(tabs):
                box = (tx0, y + ty_off, tx1, y + ty1_off)
                self.tab_boxes.append(box)
                selected = idx == self.selected
                bg = c["accent"] if selected else (self._card_hover_bg() if self.hover == f"tab:{idx}" else self._card_bg())
                fg = c["on_accent"] if selected else c["text"]
                flyout.rounded_rect(cv, *box, self.px(6), bg)
                cv.create_text((box[0] + box[2]) // 2, (box[1] + box[3]) // 2, text=shown_lbl,
                               font=self.f_bold if selected else self.f_body, fill=fg, anchor="center")
            y += tab_rows * self.px(TAB_H) + max(0, tab_rows - 1) * self.px(TAB_GAP) + self.px(12)

        e = self.entries[self.selected]

        # 3 equal-width KPI cards (P-0002 + P-0007, guaranteed zero overflow in all 6 languages)
        inner_w = self.w - pad * 2
        cw = (inner_w - self.px(CARD_GAP) * 2) // 3
        ch = self.px(CARD_H)
        inner_cw = max(self.px(48), cw - self.px(20))
        lvl_str = str(e["level"]) if e["level"] is not None else "--"
        lvl_unit = "%" if e["level"] is not None else ""
        lvl_col = flyout.bar_colour(e["color_kind"], self.light) if e["color_kind"] != "normal" else c["text"]
        lvl_sub = e["transport"] or (self._tr("state.charging", state="") if e["charging"] else (
            datetime.datetime.fromtimestamp(e["seen"]).strftime("%m-%d %H:%M") if e.get("seen") else ""))
        if not e["online"]:
            lvl_sub = datetime.datetime.fromtimestamp(e["seen"]).strftime("%m-%d %H:%M") if e["seen"] else "--"
        rate_str = f"{e['rate_per_hour']:.2f}" if e["rate_per_hour"] is not None else "--"
        rate_unit = "%/h" if e["rate_per_hour"] is not None else ""
        rate_sub = self._tr("stats.current_use", hours=f"{e['use_hours']:.1f}")
        left_raw = e["time_left_text"] or "--"
        f = e["forecast"]
        left_sub = self._tr("stats.cycles_count", n=e["cycle_count"])
        if f.seconds is not None:
            left_sub = self._tr("forecast.active")
        elif e["time_left_text"]:
            left_sub = self._tr("forecast.baseline")

        cards = (
            (self._tr("stats.metric.level" if e["online"] else "stats.last"), lvl_str, lvl_unit, lvl_col, lvl_sub),
            (self._tr("stats.metric.rate"), rate_str, rate_unit, c["text"], rate_sub),
            (self._tr("stats.metric.left"), left_raw, "", c["text"], left_sub),
        )
        card_bg = self._card_bg()
        m_asc = self.f_metric.metrics("ascent")
        b_asc = self.f_bold.metrics("ascent")
        u_asc = self.f_unit.metrics("ascent")
        s_line = self.f_small.metrics("linespace")
        for i, (label, val, unit, vcol, sub) in enumerate(cards):
            cx0 = pad + i * (cw + self.px(CARD_GAP))
            flyout.rounded_rect(cv, cx0, y, cx0 + cw, y + ch, self.px(8), card_bg)
            lbl_shown = flyout.ellipsize(label, inner_cw, self.f_small.measure)
            cv.create_text(cx0 + self.px(10), y + self.px(8), text=lbl_shown,
                           font=self.f_small, fill=c["muted"], anchor="nw")
            unit_w = (self.px(2) + self.f_unit.measure(unit)) if unit else 0
            if self.f_metric.measure(val) + unit_w <= inner_cw:
                v_top = y + self.px(27)
                cv.create_text(cx0 + self.px(10), v_top, text=val, font=self.f_metric, fill=vcol, anchor="nw")
                if unit:
                    uw = self.f_metric.measure(val)
                    cv.create_text(cx0 + self.px(12) + uw, v_top + max(0, m_asc - u_asc),
                                   text=unit, font=self.f_unit, fill=c["muted"], anchor="nw")
            elif self.f_bold.measure(val) + unit_w <= inner_cw:
                v_top = y + self.px(30)
                cv.create_text(cx0 + self.px(10), v_top, text=val, font=self.f_bold, fill=vcol, anchor="nw")
                if unit:
                    uw = self.f_bold.measure(val)
                    cv.create_text(cx0 + self.px(12) + uw, v_top + max(0, b_asc - u_asc),
                                   text=unit, font=self.f_unit, fill=c["muted"], anchor="nw")
            else:
                # Wrap localized estimate strings cleanly to at most 2 crisp lines inside the card
                wrapped = flyout.wrap(val, inner_cw, self.f_small.measure)
                if len(wrapped) > 2:
                    wrapped = [wrapped[0], flyout.ellipsize(" ".join(wrapped[1:]), inner_cw, self.f_small.measure)]
                v_top = y + self.px(26) if len(wrapped) == 2 else y + self.px(30)
                for li, line_txt in enumerate(wrapped):
                    cv.create_text(cx0 + self.px(10), v_top + li * s_line,
                                   text=flyout.ellipsize(line_txt, inner_cw, self.f_small.measure),
                                   font=self.f_small, fill=vcol, anchor="nw")
            if sub:
                sub_shown = flyout.ellipsize(sub, inner_cw, self.f_small.measure)
                cv.create_text(cx0 + self.px(10), y + ch - self.px(7), text=sub_shown,
                               font=self.f_small, fill=c["muted"], anchor="sw")
        y += ch + self.px(14)

        y = self._draw_graph(e, y)
        self._draw_records(e, y)
        self._draw_footer(self.h - pad - self.px(FOOTER_H))

    def _choices(self, actions, selected, x, y, width):
        """Text tabs with the active option underlined."""
        cv, c, px = self.canvas, self.c, self.px
        sizes = [self.f_bold.measure(text) + px(18) for _, text in actions]
        factor = min(1.0, width / sum(sizes))
        for (key, label), natural in zip(actions, sizes):
            w = int(natural * factor)
            self.btn_boxes[key] = (x, y, x + w, y + px(24))
            if key == self.hover:
                flyout.rounded_rect(cv, *self.btn_boxes[key], px(4), self._card_hover_bg())
            if key == selected:
                cv.create_line(x + px(6), y + px(24), x + w - px(6), y + px(24),
                               width=px(2), fill=c["accent"])
            cv.create_text(x + w // 2, y + px(12), text=flyout.ellipsize(label, w - px(4), self.f_bold.measure),
                           fill=c["text"] if key == selected else c["muted"],
                           font=self.f_bold if key == selected else self.f_body)
            x += w

    def _draw_graph(self, e, y):
        cv, c, px = self.canvas, self.c, self.px
        pad = px(PAD)
        w = self.w - 2 * pad
        modes = ("level", "compare", "heat", "runtime", "forecast")
        timed = self.mode in ("level", "heat")
        period_w = min(px(174), round(w * .38)) if timed else 0
        self._choices([("mode:" + m, self._tr("stats." + m)) for m in modes],
                      "mode:" + self.mode, pad, y, w - period_w)
        if timed:
            self._choices([("days:1", "24h"), ("days:7", "7d"), ("days:30", "30d"),
                           ("days:0", self._tr("stats.all"))],
                          "days:" + str(self.days or 0) if self.cycle is None else "",
                          pad + w - period_w, y, period_w)
        y += px(TOOLBAR_H)
        top = y + px(18) + px(6)
        h = self.chart_h
        bottom = top + h
        left = pad + self.f_small.measure("100%") + px(14)
        right = self.w - pad - px(12)
        meta = ""
        if timed:
            self.view = timeline.select(e["raw"], self.days if self.cycle is None else None, self.cycle)
        if self.mode == "level" and self.view:
            t0, t1 = (datetime.datetime.fromtimestamp(pt.ts).strftime("%m-%d %H:%M")
                      for pt in (self.view[0], self.view[-1]))
            meta = f"{t0} – {t1}   ·   " + self._tr("stats.chart.points", n=len(self.view))
            if self.cycle is not None:
                meta = self._tr("stats.show_cycle") + "    " + meta
            pts = timeline.downsample(self.view)
            key = (e["key"], w, h, left, self.light, e["color_kind"], pts)
            if key != self._chart_key:
                from PIL import ImageTk
                image = render_history_chart(w, h, pts, e["color_kind"], self.light,
                                             dpi_scale=self.scale, pad_left_px=left - pad)
                self._photo = ImageTk.PhotoImage(image, master=self.win)
                self._chart_key = key
            cv.create_image(pad, top, image=self._photo, anchor="nw")
            self.graph_box = (left, top, right, bottom)
            if len(pts) == 1:
                cy = top + px(12) + (1 - pts[0].level / 100) * (h - 2 * px(12))
                cv.create_oval(left-px(3), cy-px(3), left+px(3), cy+px(3), fill=c["accent"], outline="")
        elif self.mode == "compare":
            meta = self._draw_comparison(e, left, top, right, bottom)
        elif self.mode == "heat" and self.view:
            rates = timeline.hourly_drain(self.view)
            peak = max((v for v in rates if v is not None), default=None)
            if peak is not None:
                meta = self._tr("stats.avg_hour")
                for i, rate in enumerate(rates):
                    col, row = i % 12, i // 12
                    x0, x1 = pad + col * w // 12, pad + (col + 1) * w // 12 - px(2)
                    y0, y1 = top + row * h // 2, top + (row + 1) * h // 2 - px(3)
                    fg = flyout.bar_colour("normal", self.light) if rate is not None else c["muted"]
                    strength = (rate / peak) if rate and peak else 0
                    bg = flyout.over(f"#{round(14 + strength * 64):02x}" + fg[1:], c["base_rgb"])
                    flyout.rounded_rect(cv, x0, y0, x1, y1, px(4), bg)
                    cv.create_text((x0+x1)//2, y0 + (y1-y0)*.3, text=f"{i:02d}h", font=self.f_small, fill=c["muted"])
                    cv.create_text((x0+x1)//2, y0 + (y1-y0)*.70,
                                   text=f"{rate:.1f}" if rate is not None else "–", font=self.f_small, fill=c["text"])
        elif self.mode == "forecast":
            meta = self._draw_forecast(e, pad, top, w, h)
        elif self.mode == "runtime":
            meta = self._tr("stats.band")
            series = timeline.runtime_series(e["cycles"])
            if series:
                count = min(len(series), max(1, w // px(65)))
                recent = series[-count:]
                peak = max(hours for _, hours in recent)
                for i, (end, hours) in enumerate(recent):
                    x = pad + (i + .5) * w / count
                    bar_width = min(px(38), w / count * .54)
                    base = bottom - px(20)
                    start = base - (h - px(42)) * hours / peak
                    cv.create_rectangle(x-bar_width/2, start, x+bar_width/2, base, fill=c["accent"], outline="")
                    cv.create_text(x, start - px(10), text=f"{hours:.1f} h", font=self.f_bold, fill=c["text"])
                    cv.create_text(x, bottom - px(8), text=datetime.datetime.fromtimestamp(end).strftime("%m-%d"),
                                   font=self.f_small, fill=c["muted"])
            else:
                cv.create_text(self.w//2, top+h//2, text=self._tr("stats.none"), font=self.f_body, fill=c["muted"])
        if not meta:
            msg = "stats.need_two" if self.mode == "compare" else "stats.none"
            cv.create_text(self.w//2, top+h//2, text=self._tr(msg), font=self.f_body, fill=c["muted"])
        elif self.mode in ("level", "compare"):
            for label, f in (("100%", 0), ("50%", .5), ("0%", 1)):
                cv.create_text(left-px(6), top+px(12)+f*(h-2*px(12)), text=label,
                               font=self.f_small, fill=c["muted"], anchor="e")
        self.chart_label = flyout.ellipsize(meta, w, self.f_small.measure)
        self.meta_id = cv.create_text(pad, y, text=self.chart_label, font=self.f_small, fill=c["muted"], anchor="nw")
        return bottom + px(14)

    def _draw_forecast(self, e, x, y, width, height):
        """Show the evidence for the forecast even before there are enough cycles."""
        cv, c, px = self.canvas, self.c, self.px
        f, low = e["forecast"], e["low"]
        if not 0 < low < 90:
            return self._tr("forecast.unavailable")
        if f.cycles < forecast.MIN_CYCLES:
            state = self._tr("forecast.progress", n=f.cycles, goal=forecast.MIN_CYCLES)
        else:
            state = self._tr("forecast.enough" if f.validated else "forecast.wait")
        meta = state + "      " + (f"≥95% → {low}%" if f.cycles < forecast.MIN_CYCLES
                                  else self._tr("forecast.coverage", n=f.cycles, low=low))
        dash = "–"
        def hours(value):
            return f"{value:.1f} h" if value is not None else dash

        daily = hours(f.daily_hours)
        idle = f"{f.idle_fraction:.0%}" if f.idle_fraction is not None else dash
        eta = datetime.datetime.fromtimestamp(f.eta).strftime("%Y-%m-%d") if f.eta else dash
        rows = [(self._tr("forecast.daily"), daily, self._tr("forecast.idle"), idle),
                (self._tr("forecast.eta"), eta, self._tr("forecast.replay"), str(f.tested))]
        if f.last_80:
            rows.append((self._tr("forecast.last", low=low), self._tr("forecast.linear") + " " + hours(f.last_80[0]),
                         self._tr("forecast.measured"), hours(f.last_80[1])))
        rows.append((self._tr("forecast.mae"), hours(f.mae_hours),
                     self._tr("forecast.curve"), hours(f.linear_mae_hours)))
        rh = height / len(rows)
        for i, row in enumerate(rows):
            baseline = y + (i + .5) * rh
            if i:
                cv.create_line(x, y+i*rh, x+width, y+i*rh, fill=c["line"])
            for j in (0, 2):
                start = x + j*width//4 + px(5)
                end = x + (j+2)*width//4 - px(10)
                val = row[j+1]
                value_w = self.f_bold.measure(val)
                text = flyout.ellipsize(row[j], max(px(20), end-start-value_w-px(5)), self.f_small.measure)
                cv.create_text(start, baseline, text=text, anchor="w", fill=c["muted"], font=self.f_small)
                cv.create_text(end, baseline, text=val, anchor="e", fill=c["text"], font=self.f_bold)
        return meta

    def _draw_comparison(self, e, left, top, right, bottom):
        # Align on cumulative online time. Never stretch a partial discharge to a full one.
        px, cv, c = self.px, self.canvas, self.c
        eligible = {r["index"]: r for r in e["cycles"] if len(r["samples"]) >= 2 and r["use_hours"] > 0}
        self.comparison = [k for k in self.comparison if k in eligible]
        self.comparison += [k for k in eligible if k not in self.comparison][:2-len(self.comparison)]
        if len(self.comparison) < 2:
            return ""
        rows = [eligible[k] for k in self.comparison]
        span = max(r["use_hours"] for r in rows)
        y0, y1 = top + px(12), bottom - px(12)
        for gy in (y0, (y0+y1)/2, y1):
            cv.create_line(left, gy, right, gy, fill=c["line"])
        labels = []
        for i, row in enumerate(rows):
            points = list(row["samples"])
            if points[-1][0] < row["use_hours"]*3600:
                points.append((row["use_hours"]*3600, points[-1][1]))
            xy = [(left + (right-left)*t/(span*3600), y1 - (y1-y0)*level/100) for t, level in points]
            colour = flyout.bar_colour("normal", self.light) if not i else c["muted"]
            cv.create_line(*xy, width=px(2), fill=colour, dash=None if not i else (px(5), px(3)))
            labels.append(("━━  " if not i else "┄┄  ") + self._cycle_name(row))
        return "      ".join(labels) + f"      0 → {span:.1f} h"

    def _cycle_name(self, row):
        if row["is_current"]:
            return self._tr("stats.table.current")
        return datetime.datetime.fromtimestamp(row["end"]).strftime("%m-%d %H:%M") if row["end"] else "–"

    def _draw_records(self, e, y):
        cv, c, px = self.canvas, self.c, self.px
        pad = px(PAD)
        records = e[self.table]
        charging = self.table == "charges"
        self._choices([(key, self._tr("stats." + key)) for key in ("cycles", "charges")],
                      self.table, pad, y, self.w - 2*pad - px(72))
        if records:
            last = min(len(records), self.table_scroll+self.vis_rows)
            cv.create_text(self.w-pad, y+px(12), text=f"{self.table_scroll+1}–{last} / {len(records)}",
                           font=self.f_small, fill=c["muted"], anchor="e")
        y += px(24)+px(6)
        rh = px(TABLE_ROW_H)
        w = self.w - 2 * pad
        widths = (.42, .32, .26) if charging else (.29, .28, .20, .23)
        columns = ("interval", "changes", "duration") if charging else ("table.end", "table.delta", "table.use", "table.rate")

        def line(values, fg, header=False):
            x = pad
            for i, (portion, text) in enumerate(zip(widths, values)):
                right = i >= 2
                cell = int(w * portion)
                label = flyout.ellipsize(text, cell-px(12), self.f_small.measure)
                cv.create_text(x+cell-px(6) if right else x+px(6), y+rh//2, text=label,
                               font=self.f_small, fill=c["muted"] if header else fg, anchor="e" if right else "w")
                x += cell

        line([self._tr("stats." + k) for k in columns], c["muted"], True)
        y += rh
        cv.create_line(pad, y, self.w-pad, y, fill=c["line"])
        if not records:
            msg = self._tr("stats.no_charges" if charging else "stats.table.empty")
            cv.create_text(pad, y+rh//2, text=flyout.ellipsize(msg, w, self.f_small.measure),
                           font=self.f_small, fill=c["muted"], anchor="w")
        for i, row in enumerate(records[self.table_scroll:self.table_scroll+self.vis_rows]):
            selected = False
            key = None
            if charging:
                a, b = datetime.datetime.fromtimestamp(row.start), datetime.datetime.fromtimestamp(row.end)
                end_fmt = "%H:%M" if a.date() == b.date() else "%m-%d %H:%M"
                values = [a.strftime("%m-%d %H:%M") + " – " + b.strftime(end_fmt),
                          f"{row.start_level}% → {row.end_level}%",
                          f"{row.seconds/60:.0f} min" if row.seconds else self._tr("stats.observed_once")]
            else:
                key = "row:" + str(row["index"])
                self.btn_boxes[key] = (pad, y, self.w-pad, y+rh)
                selected = row["index"] in self.comparison if self.mode == "compare" else row["index"] == self.cycle
                r = row["rate_per_hour"]
                values = [self._cycle_name(row), f'{row["start_level"]}% → {row["end_level"]}%',
                          f'{row["use_hours"]:.1f} h', f"{r:.2f} %/h" if r is not None else "–"]
            if selected or i % 2 == 0 or (key and self.hover == key):
                bg = self._card_hover_bg() if selected or (key and self.hover == key) else self._card_bg()
                flyout.rounded_rect(cv, pad, y+px(1), self.w-pad, y+rh-px(1), px(4), bg)
            line(values, c["link"] if selected else c["text"])
            y += rh

    def _draw_footer(self, y: int) -> None:
        cv, c, pad = self.canvas, self.c, self.px(PAD)
        fh = self.px(FOOTER_H)
        inner_w = self.w - pad * 2
        copied = time.perf_counter() < self.copied_until
        copy_txt = self._tr("stats.copied") if copied else self._tr("stats.copy")
        open_txt = self._tr("stats.open_file") if self.history_path else ""
        close_txt = self._tr("stats.close")

        actions = [("copy", copy_txt)]
        if open_txt:
            actions.append(("open_file", open_txt))
        if self.entries and self.entries[self.selected]["raw"]:
            actions.append(("csv", self._tr("stats.saved" if time.perf_counter() < self.saved_until else "stats.csv")))
        actions.append(("close", close_txt))
        gap = self.px(8)
        widths = [max(self.px(64), self.f_bold.measure(txt) + self.px(21)) for _, txt in actions]
        factor = min(1.0, (inner_w - gap * (len(actions)-1)) / sum(widths))
        x = pad
        for (key, txt), width in zip(actions, widths):
            width = int(width * factor)
            primary = key == "close"
            if primary:
                x = self.w - pad - width
            self.btn_boxes[key] = (x, y, x + width, y + fh)
            bg = self._card_hover_bg() if key == self.hover else self._card_bg()
            if primary:
                bg = c["accent_hover"] if self.hover == key else c["accent"]
            flyout.rounded_rect(cv, *self.btn_boxes[key], self.px(5), bg)
            font = self.f_bold if primary else self.f_body
            cv.create_text(x + width // 2, y + fh // 2,
                           text=flyout.ellipsize(txt, width - self.px(8), font.measure),
                           font=font, fill=c["on_accent"] if primary else c["text"])
            x += width + gap

    def _hit(self, x: int, y: int) -> Optional[str]:
        for name, (x0, y0, x1, y1) in self.btn_boxes.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return name
        for idx, (x0, y0, x1, y1) in enumerate(self.tab_boxes):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return f"tab:{idx}"
        return None

    def _set_hover(self, target: Optional[str]) -> None:
        if target != self.hover:
            self.hover = target
            self.draw()

    def _leave(self, event):
        self._set_hover(None)
        self.canvas.delete("cursor")
        if self.entries:
            self.canvas.itemconfigure(self.meta_id, text=self.chart_label)

    def _on_motion(self, event) -> None:
        lx, ly = event.x_root - self.x, event.y_root - self.y
        target = self._hit(lx, ly)
        self.canvas.configure(cursor="hand2" if target else "")
        self._set_hover(target)
        self.canvas.delete("cursor")
        if not self.graph_box:
            return
        x0, y0, x1, y1 = self.graph_box
        if not (x0 <= lx <= x1 and y0 <= ly <= y1):
            self.canvas.itemconfigure(self.meta_id, text=self.chart_label)
            return
        first = self.view[0].ts
        span = max(1.0, self.view[-1].ts-first)
        t = first + span * (lx-x0) / (x1-x0)
        idx = bisect_left(self.view, t, key=lambda p: p.ts)
        pt = min(self.view[max(0,idx-1):idx+1], key=lambda p: abs(p.ts-t))
        x = x0 + (pt.ts-first)/span*(x1-x0)
        y = y0 + self.px(12) + (y1-y0-2*self.px(12))*(1-pt.level/100)
        r = self.px(4)
        self.canvas.create_line(x, y0, x, y1, fill=self.c["muted"], tags="cursor")
        self.canvas.create_oval(x-r, y-r, x+r, y+r, fill=self.c["accent"], outline=self.c["base"], tags="cursor")
        label = datetime.datetime.fromtimestamp(pt.ts).strftime("%Y-%m-%d  %H:%M") + f"     {pt.level}%"
        if not pt.online or pt.charging:
            label += "     " + self._tr("stats.off" if not pt.online else "stats.power")
        self.canvas.itemconfigure(self.meta_id, text=label)

    def _on_wheel(self, event) -> None:
        self._scroll(-1 if event.delta > 0 else 1)

    def _scroll(self, step):
        if not self.entries:
            return
        cycles = self.entries[self.selected][self.table]
        max_sc = max(0, len(cycles) - self.vis_rows)
        if max_sc <= 0:
            return
        new_sc = max(0, min(max_sc, self.table_scroll + step))
        if new_sc != self.table_scroll:
            self.table_scroll = new_sc
            self.draw()

    def _on_press(self, event) -> None:
        lx, ly = event.x_root - self.x, event.y_root - self.y
        target = self._hit(lx, ly)
        if target is None and ly < self.px(PAD + HEADER_H):
            self._drag = (event.x_root - self.x, event.y_root - self.y)

    def _on_drag(self, event) -> None:
        if self._drag is None or self.win is None:
            return
        dx, dy = self._drag
        self.x, self.y = event.x_root - dx, event.y_root - dy
        geo = f"{self.w}x{self.h}+{self.x}+{self.y}"
        self.win.geometry(geo)
        if self.catcher is not None:
            self.catcher.geometry(geo)

    def _on_release(self, event) -> None:
        self._drag = None
        lx, ly = event.x_root - self.x, event.y_root - self.y
        target = self._hit(lx, ly)
        if target is None:
            return
        if target in ("close", "close_x"):
            self.close()
        elif target.startswith("mode:"):
            self.mode = target.split(":")[1]
            self.cycle = None
            self.draw()
        elif target.startswith("days:"):
            self.days = int(target.split(":")[1]) or None
            self.cycle = None
            self.draw()
        elif target in ("cycles", "charges"):
            self.table = target
            self.table_scroll = 0
            self._resize_and_draw()
        elif target.startswith("row:"):
            index = int(target.split(":")[1])
            if self.mode == "compare":
                self.comparison = [index] + [k for k in self.comparison if k != index][:1]
            else:
                self.mode = "level"
                self.cycle = None if index == self.cycle else index
            self.draw()
        elif target == "csv":
            from tkinter import filedialog, messagebox
            entry = self.entries[self.selected]
            path = filedialog.asksaveasfilename(parent=self.win, defaultextension=".csv",
                                               initialfile="HaloBattery.csv", filetypes=[("CSV", "*.csv")])
            if not path:
                return
            if not path.lower().endswith(".csv"):
                messagebox.showerror(self._tr("stats.csv"), self._tr("stats.csv_error"), parent=self.win)
                return
            try:
                timeline.export_csv(path, entry["raw"], entry["name"])
            except OSError as exc:
                messagebox.showerror(self._tr("stats.csv"), str(exc), parent=self.win)
                return
            self.saved_until = time.perf_counter() + 1.8
            self.draw()
            self.win.after(1900, lambda: self.win and self.draw())
        elif target == "copy" and self.entries:
            text = format_device_summary(self.entries[self.selected], language=self.language)
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(text)
                self.copied_until = time.perf_counter() + 1.8
                self.draw()
                self.win.after(1900, lambda: self.win and self.draw())
            except Exception as e:
                log.warning("stats copy: %s", e)
        elif target == "open_file" and self.history_path:
            try:
                if sys.platform == "win32" and os.path.exists(self.history_path):
                    subprocess.Popen(["explorer", "/select,", os.path.normpath(self.history_path)])
                elif sys.platform == "win32":
                    os.startfile(os.path.dirname(self.history_path))  # type: ignore[attr-defined]
            except OSError as e:
                log.warning("stats open file: %s", e)
        elif target.startswith("tab:"):
            idx = int(target.split(":", 1)[1])
            if 0 <= idx < len(self.entries) and idx != self.selected:
                self.selected = idx
                self.cycle = None
                self.comparison = []
                self.saved_until = self.copied_until = 0.0
                self.table_scroll = 0
                self._resize_and_draw()

    def _resize_and_draw(self):
        old_size = (self.w, self.h)
        self._refresh_layout()
        if (self.w, self.h) != old_size:
            wl, wt, wr, wb = self.work
            self.x = max(wl, min(self.x, wr - self.w))
            self.y = max(wt, min(self.y, wb - self.h))
            geo = f"{self.w}x{self.h}+{self.x}+{self.y}"
            self.win.geometry(geo)
            self.canvas.configure(width=self.w, height=self.h)
            if self.catcher is not None:
                self.catcher.geometry(geo)
        self.draw()

    def close(self) -> None:
        global _ACTIVE_DIALOG
        if _ACTIVE_DIALOG is self:
            _ACTIVE_DIALOG = None
        self._photo = self._chart_key = None
        for t in (self.win, self.catcher):
            if t is not None:
                try:
                    t.destroy()
                except Exception:
                    pass
        self.win = self.catcher = self.canvas = None
        if callable(self.on_close):
            try:
                self.on_close()
            except Exception:
                pass


def refresh_if_open(snapshot):
    """Refresh on the existing poll, with all widget access on the Tk thread."""
    dialog = _ACTIVE_DIALOG
    if dialog is None:
        return

    def refresh():
        if dialog is not _ACTIVE_DIALOG:
            return
        key = dialog.entries[dialog.selected]["key"] if dialog.entries else None
        dialog.entries = snapshot(dialog.language)
        dialog.selected = next((i for i, e in enumerate(dialog.entries) if e["key"] == key), 0)
        dialog._resize_and_draw()

    dialog.host.call(refresh)


def show(host: flyout.FlyoutHost, entries: List[dict], *,
         selected_key: Optional[str] = None, history_path: str = "",
         language: str = "en", on_close: Optional[Callable[[], None]] = None) -> bool:
    """Open (or replace) the acrylic Battery Statistics window in `host`'s tkinter thread."""
    def _open():
        global _ACTIVE_DIALOG
        if _ACTIVE_DIALOG is not None:
            try:
                _ACTIVE_DIALOG.close()
            except Exception:
                pass
        _ACTIVE_DIALOG = _StatsDialog(
            host, entries, selected_key=selected_key,
            history_path=history_path, language=language, on_close=on_close,
        )

    return host.call(_open)
