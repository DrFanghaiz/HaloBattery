"""Battery statistics & history dialog: Windows 11 acrylic card view.

Follows the same borderless acrylic + DWM rounded-corner presentation as
`whatsnew.py` and runs inside `flyout.FlyoutHost`'s lazy tkinter thread, so
closing the window releases all canvases and images with zero resident overhead.

Pure data & chart helpers (`summarize_devices`, `sparkline_points`,
`format_sparkline_caption`, `render_history_chart`, `format_device_summary`)
are decoupled from tkinter and fully unit-tested without a display.
"""
from __future__ import annotations

import datetime
import logging
import os
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import flyout, i18n

log = logging.getLogger("halo_battery")

# ------------------------------------------------------------------ layout constants (at 96 DPI)
WIDTH = 520
PAD = 22
HEADER_H = 34
TAB_H = 28
TAB_GAP = 6
CARD_GAP = 10
CARD_H = 74
CHART_H = 136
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
    if not samples and use_s <= 0:
        return None
    start_lvl = int(samples[0][1]) if samples else None
    end_lvl = int(samples[-1][1]) if samples else None
    use_h = max(0.0, float(use_s) / 3600.0)
    rate_h: Optional[float] = None
    if start_lvl is not None and end_lvl is not None and use_h >= 0.25 and start_lvl > end_lvl:
        rate_h = (start_lvl - end_lvl) / use_h
    return {
        "end": float(end_ts) if end_ts is not None else None,
        "start_level": start_lvl,
        "end_level": end_lvl,
        "use_hours": use_h,
        "rate_per_hour": rate_h,
        "is_current": is_current,
    }


def summarize_devices(history_obj, live_statuses: Sequence = (), *,
                      display_name_fn: Optional[Callable] = None,
                      color_kind_fn: Optional[Callable] = None,
                      time_left_fn: Optional[Callable] = None,
                      language: str = "en") -> List[dict]:
    """Build normalized per-device statistics entries combining live status and history."""
    live_map = {st.key: st for st in live_statuses if st is not None}
    hist_devs = getattr(history_obj, "devices", {}) or {}
    all_keys = list(live_map.keys()) + [k for k in sorted(hist_devs.keys()) if k not in live_map]

    entries: List[dict] = []
    for key in all_keys:
        st = live_map.get(key)
        hd = hist_devs.get(key) if isinstance(hist_devs.get(key), dict) else {}
        if st is not None:
            name = display_name_fn(st) if display_name_fn else st.name
            level = st.level
            charging = bool(st.charging)
            online = bool(st.online)
            transport = getattr(st, "transport", "") or hd.get("transport", "")
            c_kind = color_kind_fn(st) if color_kind_fn else (
                "inactive" if not online else ("charging" if charging else "normal"))
            left_txt = time_left_fn(st) if time_left_fn else ""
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
            if level is not None and hasattr(history_obj, "seconds_left_range"):
                b = history_obj.seconds_left_range(key, level)
                if b is not None:
                    left_txt = i18n.format_left_range(b[0], b[1], language=language)
                else:
                    s = history_obj.seconds_left(key, level)
                    if s is not None:
                        left_txt = i18n.format_left(s, language=language)

        rate_s = history_obj.rate(key) if hasattr(history_obj, "rate") else None
        rate_h = (rate_s * 3600.0) if (rate_s is not None and rate_s > 0) else None
        use_s = float(hd.get("use", 0.0) or 0.0)
        samples = hd.get("samples") or []
        archived = hd.get("cycles") if isinstance(hd.get("cycles"), list) else []

        # Build chart points (up to 360 recent points across the latest archived cycle + current)
        chart_pts: List[Tuple[float, int, int, int]] = []
        if archived and isinstance(archived[-1], dict):
            for p in archived[-1].get("points") or ():
                if isinstance(p, (list, tuple)) and len(p) >= 4:
                    chart_pts.append((float(p[0]), max(0, min(100, int(p[1]))),
                                      int(bool(p[2])), int(bool(p[3]))))
        for p in hd.get("points") or ():
            if isinstance(p, (list, tuple)) and len(p) >= 4:
                chart_pts.append((float(p[0]), max(0, min(100, int(p[1]))),
                                  int(bool(p[2])), int(bool(p[3]))))
        chart_pts.sort(key=lambda x: x[0])
        if len(chart_pts) > 360:
            step = (len(chart_pts) - 1) / 359.0
            chart_pts = [chart_pts[round(i * step)] for i in range(359)] + [chart_pts[-1]]

        # Cycle rows: current active cycle first, then archived cycles newest-first
        cycle_rows: List[dict] = []
        cur_row = _cycle_row(samples, use_s, hd.get("seen"), is_current=True)
        if cur_row is not None:
            cycle_rows.append(cur_row)
        for cyc in reversed(archived):
            if not isinstance(cyc, dict):
                continue
            r = _cycle_row(cyc.get("samples") or (), float(cyc.get("use", 0.0) or 0.0),
                           cyc.get("end"), is_current=False)
            if r is not None:
                cycle_rows.append(r)

        entries.append({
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
            "point_count": len(hd.get("points") or ()),
            "cycle_count": len(archived),
            "seen": hd.get("seen"),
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
    lines.append(f"  {i18n.translate('stats.metric.level', language=language)}: {lvl}")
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
def render_history_chart(width: int, height: int,
                         points: Sequence[Tuple[float, int, int, int]],
                         kind: str, light: bool):
    """Render a 4x supersampled battery history chart over the dialog's acrylic tint."""
    from PIL import Image, ImageDraw
    from . import whatsnew
    w = max(80, int(width))
    h = max(48, int(height))
    scale = 4
    w4, h4 = w * scale, h * scale
    rad4 = 8 * scale

    p = whatsnew.PALETTE[light]
    _ta, tr, tg, tb = flyout.parse_argb(p["tint"])
    base = (tr, tg, tb)
    bg_hex = flyout.over("#0C000000" if light else "#10FFFFFF", base)
    _, br, bg_g, bb = flyout.parse_argb(bg_hex)
    grid_col = (0, 0, 0, 22) if light else (255, 255, 255, 24)
    _, line_r, line_g, line_b = flyout.parse_argb(flyout.bar_colour(kind if kind != "inactive" else "normal", light))
    _, chg_r, chg_g, chg_b = flyout.parse_argb(flyout.bar_colour("charging", light))
    sleep_col = (140, 140, 140, 140) if not light else (120, 120, 120, 140)

    mask = Image.new("L", (w4, h4), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w4 - 1, h4 - 1), radius=rad4, fill=255)
    art = Image.new("RGBA", (w4, h4), (br, bg_g, bb, 255))
    d = ImageDraw.Draw(art)

    pad_l, pad_r = 12 * scale, 12 * scale
    pad_t, pad_b = 12 * scale, 12 * scale
    plot_w = max(scale * 8, w4 - pad_l - pad_r)
    plot_h = max(scale * 8, h4 - pad_t - pad_b)

    # Light horizontal guides at 0%, 50%, 100%
    for frac in (0.0, 0.5, 1.0):
        gy = pad_t + round(frac * plot_h)
        d.line((pad_l, gy, w4 - pad_r, gy), fill=grid_col, width=max(1, scale // 2))

    clean = [(float(pt[0]), max(0, min(100, int(pt[1]))), int(bool(pt[2])), int(bool(pt[3])))
             for pt in points if len(pt) >= 4]
    if len(clean) >= 2:
        t0, t1 = clean[0][0], clean[-1][0]
        span = max(1.0, t1 - t0)
        coords = []
        for ts, lvl, chg, onl in clean:
            x = pad_l + (ts - t0) / span * plot_w
            y = pad_t + (1.0 - lvl / 100.0) * plot_h
            coords.append((x, y, chg, onl, ts))

        # Area gradient wash
        wash = Image.new("RGBA", (w4, h4), (0, 0, 0, 0))
        wd = ImageDraw.Draw(wash)
        poly = [(coords[0][0], pad_t + plot_h)] + [(x, y) for x, y, *_ in coords] + [(coords[-1][0], pad_t + plot_h)]
        wd.polygon(poly, fill=(line_r, line_g, line_b, 34 if not light else 26))
        art = Image.alpha_composite(art, wash)
        d = ImageDraw.Draw(art)

        lw = max(2, round(2.0 * scale))
        for a, b in zip(coords, coords[1:]):
            x0, y0, _c0, _o0, ts0 = a
            x1, y1, c1, _o1, ts1 = b
            if ts1 - ts0 > 3600.0:
                # Long gap (sleep / app closed): soft dashed connector
                dist = max(1.0, ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5)
                steps = max(2, int(dist / (5 * scale)))
                for k in range(0, steps, 2):
                    f0 = k / steps
                    f1 = min(1.0, (k + 1) / steps)
                    d.line((x0 + (x1 - x0) * f0, y0 + (y1 - y0) * f0,
                            x0 + (x1 - x0) * f1, y0 + (y1 - y0) * f1),
                           fill=sleep_col, width=max(1, round(1.3 * scale)))
            else:
                seg_col = (chg_r, chg_g, chg_b, 255) if c1 else (line_r, line_g, line_b, 255)
                d.line((x0, y0, x1, y1), fill=seg_col, width=lw)

        # Focused rightmost endpoint dot
        lx, ly, lc, _lo, _lt = coords[-1]
        dot_col = (chg_r, chg_g, chg_b, 255) if lc else (line_r, line_g, line_b, 255)
        halo_r = round(5.2 * scale)
        dot_r = round(3.0 * scale)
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
    out = Image.new("RGB", (w, h), key_rgb)
    src = small.load()
    dst = out.load()
    for y in range(h):
        for x in range(w):
            pr, pg, pb, pa = src[x, y]
            if pa == 0:
                continue
            k = pa / 255.0
            mr = round(pr * k + base[0] * (1.0 - k))
            mg = round(pg * k + base[1] * (1.0 - k))
            mb = round(pb * k + base[2] * (1.0 - k))
            if (mr, mg, mb) == key_rgb:
                mb = mb - 1 if mb > 0 else mb + 1
            dst[x, y] = (mr, mg, mb)
    return out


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
        self.win = self.catcher = self.canvas = None
        self.images: list = []
        self.tab_boxes: List[Tuple[int, int, int, int]] = []
        self.btn_boxes: Dict[str, Tuple[int, int, int, int]] = {}
        self.hover: Optional[str] = None
        self.copied_until = 0.0
        self._drag: Optional[Tuple[int, int]] = None
        self._fade_start = 0.0
        self.x = self.y = self.w = self.h = 0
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
        self.scale = scale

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

        self.w = self.px(WIDTH)
        self.h = self._compute_height()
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

        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", lambda e: self._set_hover(None))
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.win.bind("<Escape>", lambda e: self.close())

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

    def _compute_height(self) -> int:
        if not self.entries:
            return self.px(PAD * 2 + HEADER_H + 80 + FOOTER_H)
        e = self.entries[self.selected]
        rows = max(1, min(MAX_CYCLE_ROWS, len(e.get("cycles") or ())))
        tabs_h = (self.px(TAB_H) + self.px(12)) if len(self.entries) > 1 else 0
        return (self.px(PAD) + self.px(HEADER_H) + self.px(10) + tabs_h
                + self.px(CARD_H) + self.px(14)
                + self.px(18) + self.px(6) + self.px(CHART_H) + self.px(14)
                + self.px(18) + self.px(6) + self.px(TABLE_ROW_H) * (rows + 1)
                + self.px(16) + self.px(FOOTER_H) + self.px(PAD))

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
        self.images.clear()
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

        # Device switcher tabs (P-0001 lightweight pills)
        if len(self.entries) > 1:
            tx = pad
            th = self.px(TAB_H)
            for idx, item in enumerate(self.entries):
                label = item["name"]
                tw = min(self.px(170), self.f_bold.measure(label) + self.px(20))
                if tx + tw > self.w - pad:
                    break
                box = (tx, y, tx + tw, y + th)
                self.tab_boxes.append(box)
                selected = idx == self.selected
                bg = c["accent"] if selected else (self._card_hover_bg() if self.hover == f"tab:{idx}" else self._card_bg())
                fg = c["on_accent"] if selected else c["text"]
                flyout.rounded_rect(cv, *box, self.px(6), bg)
                cv.create_text((tx + tx + tw) // 2, y + th // 2, text=label,
                               font=self.f_bold if selected else self.f_body, fill=fg, anchor="center")
                tx += tw + self.px(TAB_GAP)
            y += th + self.px(12)

        e = self.entries[self.selected]

        # 3 equal-width KPI cards (P-0002 + P-0007)
        cw = (self.w - pad * 2 - self.px(CARD_GAP) * 2) // 3
        ch = self.px(CARD_H)
        lvl_str = str(e["level"]) if e["level"] is not None else "--"
        lvl_unit = "%" if e["level"] is not None else ""
        lvl_col = flyout.bar_colour(e["color_kind"], self.light) if e["color_kind"] != "normal" else c["text"]
        lvl_sub = e["transport"] or (self._tr("state.charging", state="") if e["charging"] else (
            datetime.datetime.fromtimestamp(e["seen"]).strftime("%m-%d %H:%M") if e.get("seen") else ""))
        rate_str = f"{e['rate_per_hour']:.2f}" if e["rate_per_hour"] is not None else "--"
        rate_unit = "%/h" if e["rate_per_hour"] is not None else ""
        rate_sub = self._tr("stats.current_use", hours=f"{e['use_hours']:.1f}")
        left_raw = e["time_left_text"] or "--"
        left_sub = self._tr("stats.cycles_count", n=e["cycle_count"])

        cards = (
            (self._tr("stats.metric.level"), lvl_str, lvl_unit, lvl_col, lvl_sub),
            (self._tr("stats.metric.rate"), rate_str, rate_unit, c["text"], rate_sub),
            (self._tr("stats.metric.left"), left_raw, "", c["text"], left_sub),
        )
        card_bg = self._card_bg()
        for i, (label, val, unit, vcol, sub) in enumerate(cards):
            cx0 = pad + i * (cw + self.px(CARD_GAP))
            flyout.rounded_rect(cv, cx0, y, cx0 + cw, y + ch, self.px(8), card_bg)
            cv.create_text(cx0 + self.px(10), y + self.px(8), text=label,
                           font=self.f_small, fill=c["muted"], anchor="nw")
            # Shrink long estimate text cleanly so it never overflows the card
            vf = self.f_metric if self.f_metric.measure(val + unit) <= cw - self.px(20) else self.f_bold
            cv.create_text(cx0 + self.px(10), y + self.px(26), text=val,
                           font=vf, fill=vcol, anchor="nw")
            if unit:
                uw = vf.measure(val)
                cv.create_text(cx0 + self.px(12) + uw, y + self.px(35), text=unit,
                               font=self.f_unit, fill=c["muted"], anchor="nw")
            if sub:
                cv.create_text(cx0 + self.px(10), y + ch - self.px(8), text=sub,
                               font=self.f_small, fill=c["muted"], anchor="sw")
        y += ch + self.px(14)

        # High-resolution battery trend chart (P-0003)
        cv.create_text(pad, y, text=self._tr("stats.chart.title"), font=self.f_bold, fill=c["text"], anchor="nw")
        pts = e.get("chart_points") or []
        if len(pts) >= 2:
            t0 = datetime.datetime.fromtimestamp(pts[0][0]).strftime("%m-%d %H:%M")
            t1 = datetime.datetime.fromtimestamp(pts[-1][0]).strftime("%m-%d %H:%M")
            meta = f"{t0} – {t1} · {self._tr('stats.chart.points', n=len(pts))}"
        else:
            meta = self._tr("stats.chart.points", n=len(pts))
        cv.create_text(self.w - pad, y + self.px(1), text=meta, font=self.f_small, fill=c["muted"], anchor="ne")
        y += self.px(18) + self.px(6)
        chart_w = self.w - pad * 2
        chart_h = self.px(CHART_H)
        try:
            from PIL import ImageTk
            pil_chart = render_history_chart(chart_w, chart_h, pts, e["color_kind"], self.light)
            photo = ImageTk.PhotoImage(pil_chart, master=self.win)
            self.images.append(photo)
            cv.create_image(pad, y, image=photo, anchor="nw")
        except Exception:
            flyout.rounded_rect(cv, pad, y, pad + chart_w, y + chart_h, self.px(8), card_bg)
        y += chart_h + self.px(14)

        # Column-aligned charge cycle table (P-0004)
        cv.create_text(pad, y, text=self._tr("stats.table.title"), font=self.f_bold, fill=c["text"], anchor="nw")
        y += self.px(18) + self.px(6)
        row_h = self.px(TABLE_ROW_H)
        col_x = (pad + self.px(8), pad + self.px(150), pad + self.px(290), self.w - pad - self.px(8))
        # Header row
        cv.create_text(col_x[0], y + row_h // 2, text=self._tr("stats.table.end"),
                       font=self.f_small, fill=c["muted"], anchor="w")
        cv.create_text(col_x[1], y + row_h // 2, text=self._tr("stats.table.delta"),
                       font=self.f_small, fill=c["muted"], anchor="w")
        cv.create_text(col_x[2], y + row_h // 2, text=self._tr("stats.table.use"),
                       font=self.f_small, fill=c["muted"], anchor="w")
        cv.create_text(col_x[3], y + row_h // 2, text=self._tr("stats.table.rate"),
                       font=self.f_small, fill=c["muted"], anchor="e")
        y += row_h
        cv.create_rectangle(pad, y - self.px(1), self.w - pad, y, outline="", fill=c["line"])

        cycles = e.get("cycles") or []
        if not cycles:
            cv.create_text(pad + self.px(8), y + row_h // 2, text=self._tr("stats.table.empty"),
                           font=self.f_small, fill=c["muted"], anchor="w")
        else:
            for idx, cyc in enumerate(cycles[:MAX_CYCLE_ROWS]):
                if idx % 2 == 0:
                    flyout.rounded_rect(cv, pad, y + self.px(1), self.w - pad, y + row_h - self.px(1),
                                        self.px(4), card_bg)
                if cyc["is_current"]:
                    when = self._tr("stats.table.current")
                elif cyc["end"]:
                    when = datetime.datetime.fromtimestamp(cyc["end"]).strftime("%m-%d %H:%M")
                else:
                    when = "--"
                delta = (f"{cyc['start_level']}% → {cyc['end_level']}%"
                         if cyc["start_level"] is not None and cyc["end_level"] is not None else "--")
                use_txt = f"{cyc['use_hours']:.1f} h"
                rate_txt = f"{cyc['rate_per_hour']:.2f} %/h" if cyc["rate_per_hour"] is not None else "--"
                fg = c["text"] if cyc["is_current"] else c["muted"]
                cv.create_text(col_x[0], y + row_h // 2, text=when, font=self.f_small, fill=fg, anchor="w")
                cv.create_text(col_x[1], y + row_h // 2, text=delta, font=self.f_small, fill=c["text"], anchor="w")
                cv.create_text(col_x[2], y + row_h // 2, text=use_txt, font=self.f_small, fill=fg, anchor="w")
                cv.create_text(col_x[3], y + row_h // 2, text=rate_txt, font=self.f_small, fill=fg, anchor="e")
                y += row_h

        self._draw_footer(self.h - pad - self.px(FOOTER_H))

    def _draw_footer(self, y: int) -> None:
        cv, c, pad = self.canvas, self.c, self.px(PAD)
        fh = self.px(FOOTER_H)
        copied = time.perf_counter() < self.copied_until
        copy_txt = self._tr("stats.copied") if copied else self._tr("stats.copy")
        copy_w = max(self.px(84), self.f_body.measure(copy_txt) + self.px(24))
        copy_box = (pad, y, pad + copy_w, y + fh)
        self.btn_boxes["copy"] = copy_box
        flyout.rounded_rect(cv, *copy_box, self.px(5),
                            self._card_hover_bg() if self.hover == "copy" else self._card_bg())
        cv.create_text((copy_box[0] + copy_box[2]) // 2, y + fh // 2, text=copy_txt,
                       font=self.f_body, fill=c["text"], anchor="center")

        if self.history_path:
            open_txt = self._tr("stats.open_file")
            open_w = max(self.px(96), self.f_body.measure(open_txt) + self.px(24))
            ox0 = copy_box[2] + self.px(8)
            open_box = (ox0, y, ox0 + open_w, y + fh)
            self.btn_boxes["open_file"] = open_box
            flyout.rounded_rect(cv, *open_box, self.px(5),
                                self._card_hover_bg() if self.hover == "open_file" else self._card_bg())
            cv.create_text((open_box[0] + open_box[2]) // 2, y + fh // 2, text=open_txt,
                           font=self.f_body, fill=c["text"], anchor="center")

        close_txt = self._tr("stats.close")
        close_w = max(self.px(78), self.f_bold.measure(close_txt) + self.px(28))
        close_box = (self.w - pad - close_w, y, self.w - pad, y + fh)
        self.btn_boxes["close"] = close_box
        flyout.rounded_rect(cv, *close_box, self.px(5),
                            c["accent_hover"] if self.hover == "close" else c["accent"])
        cv.create_text((close_box[0] + close_box[2]) // 2, y + fh // 2, text=close_txt,
                       font=self.f_bold, fill=c["on_accent"], anchor="center")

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

    def _on_motion(self, event) -> None:
        self._set_hover(self._hit(event.x, event.y))

    def _on_press(self, event) -> None:
        target = self._hit(event.x, event.y)
        if target is None and event.y < self.px(PAD + HEADER_H):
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
        target = self._hit(event.x, event.y)
        if target is None:
            return
        if target in ("close", "close_x"):
            self.close()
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
                new_h = self._compute_height()
                if new_h != self.h:
                    self.h = new_h
                    geo = f"{self.w}x{self.h}+{self.x}+{self.y}"
                    self.win.geometry(geo)
                    self.canvas.configure(height=self.h)
                    if self.catcher is not None:
                        self.catcher.geometry(geo)
                self.draw()

    def close(self) -> None:
        global _ACTIVE_DIALOG
        if _ACTIVE_DIALOG is self:
            _ACTIVE_DIALOG = None
        self.images.clear()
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
