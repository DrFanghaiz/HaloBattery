"""In-app Windows 11 acrylic updater dialog.

Provides clear, self-contained visual feedback for checking updates, reviewing
release notes, downloading with live progress/speed/retry/cancel, verifying
SHA-256, and handing off to the staged installer — never relying solely on
Windows toast notifications that Focus Assist may hide.

Runs lazily inside `flyout.FlyoutHost`'s tkinter thread, so closing the window
frees all canvases and images with zero resident footprint. Pure geometry and
progress-bar helpers are decoupled from tkinter and unit-tested headlessly.
"""
from __future__ import annotations

import logging
import math
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import flyout, i18n, updates

log = logging.getLogger("halo_battery")

# ------------------------------------------------------------------ layout constants (96 DPI)
WIDTH = 468
PAD = 22
HEADER_H = 34
SUBTITLE_H = 18
FOOTER_H = 34
CLOSE_BOX = 30
PROGRESS_H = 8
FADE_MS = 160
SLIDE_PX = 8
ANIM_TICK_MS = 33              # ~30 FPS shimmer / indeterminate motion while active

_ACTIVE_DIALOG = None


# ------------------------------------------------------------------ pure helpers
def format_transfer_meta(done: int, total: int, speed_bps: float,
                         phase: str = "downloading", language: str = "en") -> str:
    """Tabular transfer metadata line, e.g. '10.8 MB / 16.8 MB · 1.2 MB/s'."""
    if phase == "retrying":
        base = f"{updates.format_bytes(done)} / {updates.format_bytes(total)}" if total > 0 else updates.format_bytes(done)
        return f"{base} · {i18n.translate('updater.retrying_short', language=language)}" if done > 0 else i18n.translate("updater.retrying_short", language=language)
    if phase in ("verifying", "unpacking", "installing"):
        return updates.format_bytes(total or done) if (total or done) > 0 else ""
    parts: List[str] = []
    if total > 0:
        parts.append(f"{updates.format_bytes(done)} / {updates.format_bytes(total)}")
    elif done > 0:
        parts.append(updates.format_bytes(done))
    if speed_bps > 0:
        parts.append(updates.format_speed(speed_bps))
    return " · ".join(parts)


def parse_note_lines(notes: str, language: str = "en") -> List[Tuple[str, str]]:
    """Parse Markdown release notes into ('heading'|'bullet'|'text', content) lines."""
    if not (notes or "").strip():
        return []
    try:
        from . import whatsnew
        _summary, sections = whatsnew.parse_notes(notes)
    except Exception:
        sections = []
    out: List[Tuple[str, str]] = []
    for heading, items in sections:
        if heading:
            key = f"whatsnew.{heading.lower()}"
            translated = i18n.translate(key, language=language)
            out.append(("heading", translated if translated != key else heading))
        for item in items:
            cleaned = (item or "").strip()
            if cleaned:
                out.append(("bullet", cleaned))
    if not out:
        for raw in (notes or "").splitlines():
            s = raw.strip().lstrip("#-*• ").strip()
            if s:
                out.append(("bullet", s))
    return out


def fit_dialog_size(work: Tuple[int, int, int, int], scale: float,
                    state: str, has_notes: bool = False) -> Tuple[int, int, int]:
    """Responsive (width, height, notes_area_height) clamped cleanly inside monitor `work`."""
    px = lambda n: max(1, round(n * scale))
    work_w = max(px(280), work[2] - work[0])
    work_h = max(px(200), work[3] - work[1])
    margin_x = px(20)
    margin_y = px(24)
    w = min(work_w - margin_x, max(px(330), px(WIDTH)))

    if state == "available" and has_notes:
        base_h = px(PAD * 2 + HEADER_H + SUBTITLE_H + 14 + 66 + 14 + FOOTER_H + 16)
        max_h = max(px(240), work_h - margin_y)
        notes_h = min(px(200), max(px(88), max_h - base_h))
        h = min(max_h, base_h + notes_h)
        return w, h, notes_h

    if state == "available":
        target_h = px(PAD * 2 + HEADER_H + SUBTITLE_H + 14 + 104 + 16 + FOOTER_H)
    elif state in ("downloading", "retrying", "verifying", "unpacking", "installing"):
        target_h = px(PAD * 2 + HEADER_H + SUBTITLE_H + 14 + 106 + 16 + FOOTER_H)
    elif state == "error":
        target_h = px(PAD * 2 + HEADER_H + SUBTITLE_H + 14 + 116 + 16 + FOOTER_H)
    else:
        target_h = px(PAD * 2 + HEADER_H + SUBTITLE_H + 14 + 88 + 16 + FOOTER_H)
    h = min(max(px(190), work_h - margin_y), target_h)
    return w, h, 0


def _palette(light: bool, accent_override: Optional[Tuple[int, int, int]] = None) -> dict:
    """WCAG AA verified dark/light acrylic palette matching stats.py and whatsnew.py."""
    from . import whatsnew
    pal = (whatsnew.palette_from_accent(accent_override)
           if accent_override is not None else whatsnew.windows_accent_palette())
    base_pal = whatsnew.colours(light, pal)
    tint = "#C8F3F3F3" if light else "#C41C1C1C"
    base_rgb = (243, 243, 243) if light else (28, 28, 28)
    ok_col = "#0E7A3E" if light else "#4AD685"
    err_col = "#B71C1C" if light else "#FF6B6B"
    warn_col = "#9A5B00" if light else "#F6B94E"
    return {
        "tint_abgr": flyout.abgr(tint),
        "base_rgb": base_rgb,
        "key": "#010203" if not light else "#FEFDFA",
        "text": "#1A1A1A" if light else "#F2F2F2",
        "muted": "#4F4F4F" if light else "#B3B3B3",
        "line": flyout.over("#18000000" if light else "#20FFFFFF", base_rgb),
        "border": "#C8C8C8" if light else "#3D3D3D",
        "accent": base_pal["accent"],
        "accent_hover": base_pal["accent_hover"],
        "on_accent": base_pal["on_accent"],
        "ok": ok_col,
        "err": err_col,
        "warn": warn_col,
    }


def _hex_rgb(code: str) -> Tuple[int, int, int]:
    h = code.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def render_progress_bar(width: int, height: int, ratio: Optional[float],
                        light: bool, *, accent_hex: str = "",
                        indeterminate_phase: Optional[float] = None,
                        shimmer_phase: Optional[float] = None,
                        dpi_scale: float = 1.0):
    """Render a supersampled anti-aliased progress pill (determinate or indeterminate)."""
    from PIL import Image, ImageDraw
    w, h = max(16, int(width)), max(4, int(height))
    ss = 4 if dpi_scale <= 1.25 else (3 if dpi_scale <= 2.0 else 2)
    bw, bh = w * ss, h * ss
    rad = bh // 2

    c = _palette(light)
    bg_rgb = c["base_rgb"]
    track_rgb = (212, 212, 212) if light else (58, 58, 58)
    fill_rgb = _hex_rgb(accent_hex) if accent_hex else _hex_rgb(c["accent"])

    canvas = Image.new("RGBA", (bw, bh), bg_rgb + (255,))
    layer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=rad, fill=track_rgb + (255,))

    if indeterminate_phase is not None or ratio is None:
        p = float(indeterminate_phase or 0.0) % 1.0
        # Smooth ease-in-out sliding pill spanning ~34% of bar width
        seg_w = max(bh * 2, round(bw * 0.34))
        travel = bw + seg_w
        eased = 0.5 - 0.5 * math.cos(p * math.pi)
        x0 = round(eased * travel) - seg_w
        x1 = x0 + seg_w
        cx0, cx1 = max(0, x0), min(bw - 1, x1)
        if cx1 - cx0 >= 2:
            d.rounded_rectangle((cx0, 0, cx1, bh - 1), radius=rad, fill=fill_rgb + (255,))
    else:
        r = max(0.0, min(1.0, float(ratio)))
        fw = round(bw * r)
        if fw >= max(2, ss):
            d.rounded_rectangle((0, 0, min(bw - 1, max(bh, fw) - 1), bh - 1),
                                radius=rad, fill=fill_rgb + (255,))
            if shimmer_phase is not None and 0.02 < r < 0.995:
                sp = float(shimmer_phase) % 1.0
                sw = max(bh * 2, round(bw * 0.18))
                sx0 = round(-sw + sp * (fw + sw))
                sx1 = min(fw - 1, sx0 + sw)
                sx0 = max(0, sx0)
                if sx1 - sx0 >= 4:
                    shimmer = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
                    sd = ImageDraw.Draw(shimmer)
                    sheen = (255, 255, 255, 90 if not light else 110)
                    sd.rounded_rectangle((sx0, 0, sx1, bh - 1), radius=rad, fill=sheen)
                    layer = Image.alpha_composite(layer, shimmer)

    # Clip to outer rounded pill mask
    mask = Image.new("L", (bw, bh), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, bw - 1, bh - 1), radius=rad, fill=255)
    clipped = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    clipped.paste(layer, (0, 0), mask)
    out = Image.alpha_composite(canvas, clipped).convert("RGB")
    return out.resize((w, h), Image.LANCZOS)


# ------------------------------------------------------------------ tkinter dialog
class UpdaterController:
    """Thread-safe bridge allowing background update threads to update the open dialog.

    Because `FlyoutHost.call()` posts asynchronously onto the Tk thread, updates
    issued immediately after `show()` are buffered and flushed as soon as the
    dialog window is created on the UI thread.
    """

    def __init__(self, host: flyout.FlyoutHost):
        import threading
        self._host = host
        self._lock = threading.Lock()
        self._dialog: Optional["_UpdaterDialog"] = None
        self._pending: dict = {}
        self._closed = False

    def _attach(self, dialog: "_UpdaterDialog") -> None:
        with self._lock:
            if self._closed:
                dialog.close()
                return
            self._dialog = dialog
            pending, self._pending = dict(self._pending), {}
        if pending:
            dialog.apply_state(**pending)

    def _detached(self) -> None:
        with self._lock:
            self._dialog = None
            self._closed = True

    def update(self, **fields) -> None:
        """Schedule a thread-safe state update on the UI thread."""
        with self._lock:
            if self._closed:
                return
            self._pending.update(fields)

        def _flush():
            with self._lock:
                dlg = self._dialog
                if dlg is None or self._closed:
                    return
                pending, self._pending = dict(self._pending), {}
            if pending and dlg.win is not None:
                dlg.apply_state(**pending)

        self._host.call(_flush)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            dlg = self._dialog
        if dlg is not None:
            self._host.call(dlg.close)

    @property
    def is_open(self) -> bool:
        with self._lock:
            return not self._closed and (self._dialog is None or self._dialog.win is not None)


class _UpdaterDialog:
    def __init__(self, host: flyout.FlyoutHost, *, current_version: str,
                 install_ok: bool, install_why: str = "", language: str = "en",
                 on_check: Optional[Callable[[], None]] = None,
                 on_install: Optional[Callable[[], None]] = None,
                 on_cancel: Optional[Callable[[], None]] = None,
                 on_open_url: Optional[Callable[[], None]] = None,
                 on_close: Optional[Callable[[], None]] = None):
        import tkinter as tk
        from tkinter import font as tkfont

        self.host = host
        self.tk = tk
        self.current_version = current_version
        self.install_ok = install_ok
        self.install_why = install_why
        self.language = language
        self.on_check = on_check
        self.on_install = on_install
        self.on_cancel = on_cancel
        self.on_open_url = on_open_url
        self.on_close = on_close

        self.state = "checking"
        self.release: Optional[updates.Release] = None
        self.progress_pct: float = 0.0
        self.display_pct: float = 0.0
        self.done_bytes: int = 0
        self.total_bytes: int = 0
        self.speed_bps: float = 0.0
        self.error_text: str = ""
        self.notes_lines: List[Tuple[str, str]] = []
        self.notes_scroll: int = 0
        self.notes_max_scroll: int = 0

        self.light = flyout.apps_use_light_theme()
        self.c = _palette(self.light)
        cx, cy = host._w.cursor() if host._w is not None else (960, 540)
        work, scale = host._w.monitor(cx, cy) if host._w is not None else ((0, 0, 1920, 1040), 1.0)
        self.work, self.scale = work, scale

        fams = set(tkfont.families(host._root))
        self.text_family = next((f for f in flyout.TEXT_FONTS if f in fams), "Segoe UI")
        self.icon_family = next((f for f in flyout.ICON_FONTS if f in fams), "Segoe UI")
        self.close_glyph = "\uE8BB" if self.icon_family in flyout.ICON_FONTS else "✕"

        self.f_title = tkfont.Font(root=host._root, family=self.text_family, size=-self.px(18), weight="bold")
        self.f_heading = tkfont.Font(root=host._root, family=self.text_family, size=-self.px(15), weight="bold")
        self.f_bold = tkfont.Font(root=host._root, family=self.text_family, size=-self.px(13), weight="bold")
        self.f_body = tkfont.Font(root=host._root, family=self.text_family, size=-self.px(12))
        self.f_small = tkfont.Font(root=host._root, family=self.text_family, size=-self.px(11))
        self.f_icon = tkfont.Font(root=host._root, family=self.icon_family, size=-self.px(10))

        self.hover: Optional[str] = None
        self.btn_boxes: Dict[str, Tuple[int, int, int, int]] = {}
        self.images: List[object] = []
        self._drag: Optional[Tuple[int, int]] = None
        self._anim_id = None
        self._fade_id = None
        self._anim_t0 = time.perf_counter()

        self.w, self.h, self.notes_h = fit_dialog_size(self.work, self.scale, self.state, False)
        wl, wt, wr, wb = self.work
        self.x = max(wl, wl + (wr - wl - self.w) // 2)
        self.y = max(wt, wt + (wb - wt - self.h) // 2)

        self.catcher = tk.Toplevel(host._root)
        self.catcher.withdraw()
        self.catcher.overrideredirect(True)
        self.catcher.configure(bg=self.c["border"])
        self.catcher.attributes("-alpha", 0.01)
        self.catcher.attributes("-topmost", True)

        self.win = tk.Toplevel(host._root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.configure(bg=self.c["key"])
        self.win.attributes("-transparentcolor", self.c["key"])
        self.win.attributes("-alpha", 0.0)
        self.win.attributes("-topmost", True)

        self.canvas = tk.Canvas(self.win, width=self.w, height=self.h,
                                bg=self.c["key"], highlightthickness=0, bd=0)
        self.canvas.pack()

        for widget in (self.catcher, self.win, self.canvas):
            widget.bind("<Motion>", self._on_motion)
            widget.bind("<ButtonPress-1>", self._on_press)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<ButtonRelease-1>", self._on_release)
            widget.bind("<MouseWheel>", self._on_wheel)
            widget.bind("<Leave>", lambda _e: self._set_hover(None))
            widget.bind("<Escape>", self._on_escape)

        geo = f"{self.w}x{self.h}+{self.x}+{self.y + self.px(SLIDE_PX)}"
        self.catcher.geometry(geo)
        self.win.geometry(geo)
        self.draw()
        for t in (self.catcher, self.win):
            t.deiconify()
        self.win.update_idletasks()
        self._decorate()
        self._fade_start = time.perf_counter()
        self._fade()
        self._sync_anim()

    def px(self, n: float) -> int:
        return max(1, round(n * self.scale))

    def _tr(self, key: str, **kw) -> str:
        return i18n.translate(key, language=self.language, **kw)

    def _card_bg(self) -> str:
        base = self.c["base_rgb"]
        return flyout.over("#0C000000" if self.light else "#12FFFFFF", base)

    def _card_hover_bg(self) -> str:
        base = self.c["base_rgb"]
        return flyout.over("#18000000" if self.light else "#20FFFFFF", base)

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
        self._fade_id = None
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
            self._fade_id = self.win.after(12, self._fade)

    def _is_animated_state(self) -> bool:
        return self.state in ("checking", "downloading", "retrying", "verifying", "unpacking", "installing")

    def _sync_anim(self) -> None:
        if self.win is None:
            return
        if self._is_animated_state():
            if self._anim_id is None:
                self._anim_id = self.win.after(ANIM_TICK_MS, self._tick_anim)
        elif self._anim_id is not None:
            try:
                self.win.after_cancel(self._anim_id)
            except Exception:
                pass
            self._anim_id = None

    def _tick_anim(self) -> None:
        self._anim_id = None
        if self.win is None or not self._is_animated_state():
            return
        if self.state == "downloading":
            # Smoothly interpolate displayed progress bar towards real percentage
            diff = self.progress_pct - self.display_pct
            self.display_pct = self.progress_pct if abs(diff) < 0.25 else self.display_pct + diff * 0.28
        self.draw()
        self._anim_id = self.win.after(ANIM_TICK_MS, self._tick_anim)

    def apply_state(self, **fields) -> None:
        old_state = self.state
        if "state" in fields:
            self.state = fields["state"]
        if "release" in fields:
            self.release = fields["release"]
            self.notes_lines = parse_note_lines(self.release.notes if self.release else "", language=self.language)
            self.notes_scroll = 0
        if "progress" in fields and fields["progress"] is not None:
            self.progress_pct = max(0.0, min(100.0, float(fields["progress"])))
            if self.state != "downloading":
                self.display_pct = self.progress_pct
        if "done_bytes" in fields and fields["done_bytes"] is not None:
            self.done_bytes = int(fields["done_bytes"])
        if "total_bytes" in fields and fields["total_bytes"] is not None:
            self.total_bytes = int(fields["total_bytes"])
        if "speed_bps" in fields and fields["speed_bps"] is not None:
            self.speed_bps = float(fields["speed_bps"])
        if "error" in fields:
            self.error_text = str(fields["error"] or "")
        if "install_ok" in fields:
            self.install_ok = bool(fields["install_ok"])
        if "install_why" in fields:
            self.install_why = str(fields["install_why"] or "")

        if self.state == "downloading" and old_state not in ("downloading", "retrying"):
            # Preserve progress when reopening mid-download; start from 0 for a fresh download
            self.display_pct = self.progress_pct
            self.progress_pct = max(0.0, self.progress_pct)

        new_w, new_h, new_nh = fit_dialog_size(self.work, self.scale, self.state, bool(self.notes_lines))
        self.notes_h = new_nh
        if (new_w, new_h) != (self.w, self.h):
            self.w, self.h = new_w, new_h
            wl, wt, wr, wb = self.work
            self.x = max(wl, min(self.x, wr - self.w))
            self.y = max(wt, min(self.y, wb - self.h))
            geo = f"{self.w}x{self.h}+{self.x}+{self.y}"
            try:
                self.win.geometry(geo)
                self.canvas.configure(width=self.w, height=self.h)
                if self.catcher is not None:
                    self.catcher.geometry(geo)
            except Exception:
                pass
        self.draw()
        self._sync_anim()

    def _draw_progress(self, x: int, y: int, width: int, ratio: Optional[float],
                       *, indeterminate: bool = False, accent_hex: str = "") -> None:
        h = self.px(PROGRESS_H)
        elapsed = time.perf_counter() - self._anim_t0
        try:
            from PIL import ImageTk
            img = render_progress_bar(
                width, h, None if indeterminate else ratio, self.light,
                accent_hex=accent_hex,
                indeterminate_phase=(elapsed * 0.72) % 1.0 if indeterminate else None,
                shimmer_phase=(elapsed * 0.65) % 1.0 if not indeterminate else None,
                dpi_scale=self.scale,
            )
            photo = ImageTk.PhotoImage(img, master=self.win)
            self.images.append(photo)
            self.canvas.create_image(x, y, image=photo, anchor="nw")
        except Exception:
            flyout.rounded_rect(self.canvas, x, y, x + width, y + h, h // 2, self.c["line"])

    def _layout_notes_rows(self, text_w: int) -> List[Tuple[str, str]]:
        """Wrap parsed release note items to fit inside `text_w`."""
        wrapped: List[Tuple[str, str]] = []
        bullet_indent = self.px(12)
        for kind, text in self.notes_lines:
            if kind == "heading":
                wrapped.append(("heading", flyout.ellipsize(text, text_w, self.f_bold.measure)))
            else:
                lines = flyout.wrap(text, max(self.px(40), text_w - bullet_indent), self.f_small.measure)
                for idx, ln in enumerate(lines):
                    wrapped.append(("bullet_first" if idx == 0 else "bullet_cont", ln))
        return wrapped

    def draw(self) -> None:
        cv = self.canvas
        if cv is None:
            return
        cv.delete("all")
        self.images.clear()
        self.btn_boxes.clear()
        c = self.c
        pad = self.px(PAD)
        inner_w = self.w - pad * 2
        y = pad

        if not flyout.is_windows_11():
            cv.create_rectangle(0, 0, self.w - 1, self.h - 1, outline=c["border"])

        # Header + Close button
        cv.create_text(pad, y + self.px(HEADER_H) // 2, text=self._tr("updater.title"),
                       font=self.f_title, fill=c["text"], anchor="w")
        can_close = self.state not in ("verifying", "unpacking", "installing")
        if can_close:
            cb = self.px(CLOSE_BOX)
            close_box = (self.w - pad - cb, y + (self.px(HEADER_H) - cb) // 2,
                         self.w - pad, y + (self.px(HEADER_H) + cb) // 2)
            self.btn_boxes["close_x"] = close_box
            if self.hover == "close_x":
                flyout.rounded_rect(cv, *close_box, self.px(5), self._card_hover_bg())
            cv.create_text((close_box[0] + close_box[2]) // 2, (close_box[1] + close_box[3]) // 2,
                           text=self.close_glyph, font=self.f_icon, fill=c["text"], anchor="center")
        y += self.px(HEADER_H)

        sub_txt = self._tr("updater.current_version", version=self.current_version) + f" · {updates.REPO}"
        cv.create_text(pad, y + self.px(2),
                       text=flyout.ellipsize(sub_txt, inner_w, self.f_small.measure),
                       font=self.f_small, fill=c["muted"], anchor="nw")
        y += self.px(SUBTITLE_H) + self.px(12)

        card_bg = self._card_bg()
        footer_y = self.h - pad - self.px(FOOTER_H)

        if self.state == "checking":
            ch = max(self.px(78), footer_y - y - self.px(14))
            flyout.rounded_rect(cv, pad, y, pad + inner_w, y + ch, self.px(8), card_bg)
            cv.create_text(pad + self.px(14), y + self.px(16), text=self._tr("updater.checking"),
                           font=self.f_bold, fill=c["text"], anchor="nw")
            self._draw_progress(pad + self.px(14), y + self.px(48), inner_w - self.px(28),
                                None, indeterminate=True)
            self._draw_footer(footer_y, secondary=[("close", self._tr("stats.close"))])

        elif self.state == "up_to_date":
            ch = max(self.px(78), footer_y - y - self.px(14))
            flyout.rounded_rect(cv, pad, y, pad + inner_w, y + ch, self.px(8), card_bg)
            # Semantic green status indicator dot (P-0006)
            dot_r = self.px(5)
            dx, dy = pad + self.px(18), y + self.px(26)
            cv.create_oval(dx - dot_r, dy - dot_r, dx + dot_r, dy + dot_r, outline="", fill=c["ok"])
            cv.create_text(dx + self.px(12), dy, text=self._tr("updater.up_to_date_title"),
                           font=self.f_heading, fill=c["ok"], anchor="w")
            cv.create_text(pad + self.px(14), y + self.px(48),
                           text=flyout.ellipsize(self._tr("notification.update_current", version=self.current_version),
                                                 inner_w - self.px(28), self.f_body.measure),
                           font=self.f_body, fill=c["muted"], anchor="nw")
            self._draw_footer(
                footer_y,
                secondary=[("recheck", self._tr("updater.recheck"))],
                primary=("close", self._tr("stats.close")),
            )

        elif self.state == "available":
            ver = self.release.version if self.release else ""
            ver_h = self.px(64)
            flyout.rounded_rect(cv, pad, y, pad + inner_w, y + ver_h, self.px(8), card_bg)
            cv.create_text(pad + self.px(14), y + self.px(10),
                           text=self._tr("updater.available_title"),
                           font=self.f_small, fill=c["muted"], anchor="nw")
            ver_line = f"v{self.current_version}  →  v{ver}"
            cv.create_text(pad + self.px(14), y + self.px(30), text=ver_line,
                           font=self.f_heading, fill=c["accent"], anchor="nw")
            meta_parts = []
            if self.release and self.release.published:
                meta_parts.append(self.release.published)
            if self.release and self.release.zip_size:
                meta_parts.append(updates.format_bytes(self.release.zip_size))
            if meta_parts:
                meta_str = " · ".join(meta_parts)
                cv.create_text(pad + inner_w - self.px(14), y + self.px(33), text=meta_str,
                               font=self.f_small, fill=c["muted"], anchor="ne")
            y += ver_h + self.px(10)

            if self.notes_lines and self.notes_h > 0:
                ro_reserve = self.px(26) if not self.install_ok else 0
                nh = max(self.px(64), footer_y - y - self.px(14) - ro_reserve)
                flyout.rounded_rect(cv, pad, y, pad + inner_w, y + nh, self.px(8), card_bg)
                pad_n = self.px(12)
                rows = self._layout_notes_rows(inner_w - pad_n * 2 - self.px(8))
                line_h = self.f_small.metrics("linespace") + self.px(3)
                vis_n = max(1, (nh - pad_n * 2) // max(1, line_h))
                self.notes_max_scroll = max(0, len(rows) - vis_n)
                self.notes_scroll = max(0, min(self.notes_scroll, self.notes_max_scroll))
                ny = y + pad_n
                for kind, txt in rows[self.notes_scroll:self.notes_scroll + vis_n]:
                    if kind == "heading":
                        cv.create_text(pad + pad_n, ny, text=txt, font=self.f_bold, fill=c["text"], anchor="nw")
                    elif kind == "bullet_first":
                        cv.create_text(pad + pad_n, ny, text="•", font=self.f_small, fill=c["accent"], anchor="nw")
                        cv.create_text(pad + pad_n + self.px(11), ny, text=txt,
                                       font=self.f_small, fill=c["text"], anchor="nw")
                    else:
                        cv.create_text(pad + pad_n + self.px(11), ny, text=txt,
                                       font=self.f_small, fill=c["muted"], anchor="nw")
                    ny += line_h
                if self.notes_max_scroll > 0:
                    track_h = max(self.px(16), nh - pad_n * 2)
                    thumb_h = max(self.px(18), round(track_h * vis_n / max(1, len(rows))))
                    ty0 = y + pad_n + round((track_h - thumb_h) * self.notes_scroll / self.notes_max_scroll)
                    bx1 = pad + inner_w - self.px(5)
                    bx0 = bx1 - max(2, self.px(3))
                    flyout.rounded_rect(cv, bx0, ty0, bx1, ty0 + thumb_h, max(1, self.px(2)), c["muted"])
                if not self.install_ok:
                    hint = self._tr("updater.readonly_hint", reason=self.install_why or "")
                    cv.create_text(pad + self.px(2), y + nh + self.px(7),
                                   text=flyout.ellipsize(hint, inner_w - self.px(4), self.f_small.measure),
                                   font=self.f_small, fill=c["muted"], anchor="nw")
            elif not self.install_ok:
                ch = max(self.px(44), footer_y - y - self.px(14))
                flyout.rounded_rect(cv, pad, y, pad + inner_w, y + ch, self.px(8), card_bg)
                hint = self._tr("updater.readonly_hint", reason=self.install_why or "")
                for idx, ln in enumerate(flyout.wrap(hint, inner_w - self.px(24), self.f_small.measure)[:2]):
                    cv.create_text(pad + self.px(12), y + self.px(10) + idx * (self.f_small.metrics("linespace") + 2),
                                   text=ln, font=self.f_small, fill=c["muted"], anchor="nw")

            if self.install_ok:
                self._draw_footer(
                    footer_y,
                    secondary=[("open_page", self._tr("updater.open_page")), ("close", self._tr("updater.later"))],
                    primary=("install", self._tr("updater.install_now")),
                )
            else:
                self._draw_footer(
                    footer_y,
                    secondary=[("close", self._tr("stats.close"))],
                    primary=("open_page", self._tr("updater.open_page")),
                )

        elif self.state in ("downloading", "retrying", "verifying", "unpacking", "installing"):
            ch = max(self.px(96), footer_y - y - self.px(14))
            flyout.rounded_rect(cv, pad, y, pad + inner_w, y + ch, self.px(8), card_bg)
            ver = self.release.version if self.release else ""
            phase_key = f"updater.phase.{self.state}"
            phase_txt = self._tr(phase_key, version=ver)
            cv.create_text(pad + self.px(14), y + self.px(14),
                           text=flyout.ellipsize(phase_txt, inner_w - self.px(84), self.f_bold.measure),
                           font=self.f_bold, fill=c["text"], anchor="nw")
            is_det = self.state == "downloading" and self.total_bytes > 0
            if is_det:
                pct_str = f"{round(self.display_pct)}%"
                cv.create_text(pad + inner_w - self.px(14), y + self.px(12), text=pct_str,
                               font=self.f_heading, fill=c["accent"], anchor="ne")
            bar_color = c["warn"] if self.state == "retrying" else c["accent"]
            self._draw_progress(
                pad + self.px(14), y + self.px(44), inner_w - self.px(28),
                self.display_pct / 100.0 if is_det else None,
                indeterminate=not is_det,
                accent_hex=bar_color,
            )
            meta = format_transfer_meta(self.done_bytes, self.total_bytes, self.speed_bps,
                                        phase=self.state, language=self.language)
            if meta:
                cv.create_text(pad + self.px(14), y + self.px(64),
                               text=flyout.ellipsize(meta, inner_w - self.px(28), self.f_small.measure),
                               font=self.f_small, fill=c["muted"], anchor="nw")
            if self.state in ("downloading", "retrying"):
                self._draw_footer(footer_y, secondary=[("cancel", self._tr("updater.cancel"))])
            else:
                self._draw_footer(footer_y, secondary=[])

        elif self.state == "error":
            ch = max(self.px(102), footer_y - y - self.px(14))
            flyout.rounded_rect(cv, pad, y, pad + inner_w, y + ch, self.px(8), card_bg)
            dot_r = self.px(5)
            dx, dy = pad + self.px(18), y + self.px(22)
            cv.create_oval(dx - dot_r, dy - dot_r, dx + dot_r, dy + dot_r, outline="", fill=c["err"])
            cv.create_text(dx + self.px(12), dy, text=self._tr("updater.error_title"),
                           font=self.f_bold, fill=c["err"], anchor="w")
            err_lines = flyout.wrap(self.error_text or self._tr("updater.error_unknown"),
                                    inner_w - self.px(28), self.f_small.measure)
            if len(err_lines) > 3:
                err_lines = err_lines[:2] + [flyout.ellipsize(" ".join(err_lines[2:]),
                                                              inner_w - self.px(28), self.f_small.measure)]
            ey = y + self.px(40)
            lh = self.f_small.metrics("linespace") + self.px(2)
            for ln in err_lines:
                cv.create_text(pad + self.px(14), ey, text=ln, font=self.f_small, fill=c["muted"], anchor="nw")
                ey += lh
            self._draw_footer(
                footer_y,
                secondary=[("open_page", self._tr("updater.open_page")), ("close", self._tr("stats.close"))],
                primary=("retry", self._tr("updater.retry")),
            )

    def _draw_footer(self, y: int, *, secondary: Sequence[Tuple[str, str]] = (),
                     primary: Optional[Tuple[str, str]] = None) -> None:
        cv, c, pad = self.canvas, self.c, self.px(PAD)
        fh = self.px(FOOTER_H)
        inner_w = self.w - pad * 2
        gap = self.px(8)
        b_pad = self.px(22)
        p_pad = self.px(26)

        sec_widths = [max(self.px(64), self.f_body.measure(lbl) + b_pad) for _k, lbl in secondary]
        pri_w = max(self.px(76), self.f_bold.measure(primary[1]) + p_pad) if primary else 0
        count = len(sec_widths) + (1 if primary else 0)
        total_w = sum(sec_widths) + pri_w + max(0, count - 1) * gap
        if total_w > inner_w and total_w > 0:
            avail = max(self.px(60), inner_w - max(0, count - 1) * gap)
            k = avail / max(1, sum(sec_widths) + pri_w)
            sec_widths = [max(self.px(48), round(sw * k)) for sw in sec_widths]
            pri_w = max(self.px(56), round(pri_w * k)) if primary else 0

        sx = pad
        for (key, lbl), bw in zip(secondary, sec_widths):
            box = (sx, y, sx + bw, y + fh)
            self.btn_boxes[key] = box
            flyout.rounded_rect(cv, *box, self.px(5),
                                self._card_hover_bg() if self.hover == key else self._card_bg())
            cv.create_text((box[0] + box[2]) // 2, y + fh // 2,
                           text=flyout.ellipsize(lbl, max(self.px(24), bw - self.px(8)), self.f_body.measure),
                           font=self.f_body, fill=c["text"], anchor="center")
            sx += bw + gap

        if primary:
            key, lbl = primary
            box = (self.w - pad - pri_w, y, self.w - pad, y + fh)
            self.btn_boxes[key] = box
            flyout.rounded_rect(cv, *box, self.px(5),
                                c["accent_hover"] if self.hover == key else c["accent"])
            cv.create_text((box[0] + box[2]) // 2, y + fh // 2,
                           text=flyout.ellipsize(lbl, max(self.px(24), pri_w - self.px(8)), self.f_bold.measure),
                           font=self.f_bold, fill=c["on_accent"], anchor="center")

    def _hit(self, x: int, y: int) -> Optional[str]:
        for name, (x0, y0, x1, y1) in self.btn_boxes.items():
            if x0 <= x <= x1 and y0 <= y <= y1:
                return name
        return None

    def _set_hover(self, target: Optional[str]) -> None:
        if target != self.hover:
            self.hover = target
            self.draw()

    def _on_motion(self, event) -> None:
        self._set_hover(self._hit(event.x_root - self.x, event.y_root - self.y))

    def _on_wheel(self, event) -> None:
        if self.state != "available" or self.notes_max_scroll <= 0:
            return
        step = -1 if event.delta > 0 else 1
        new_sc = max(0, min(self.notes_max_scroll, self.notes_scroll + step))
        if new_sc != self.notes_scroll:
            self.notes_scroll = new_sc
            self.draw()

    def _on_press(self, event) -> None:
        lx, ly = event.x_root - self.x, event.y_root - self.y
        if self._hit(lx, ly) is None and ly < self.px(PAD + HEADER_H + SUBTITLE_H):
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

    def _on_escape(self, _event=None) -> None:
        if self.state in ("verifying", "unpacking", "installing"):
            return
        if self.state in ("downloading", "retrying") and callable(self.on_cancel):
            self.on_cancel()
        self.close()

    def _on_release(self, event) -> None:
        self._drag = None
        target = self._hit(event.x_root - self.x, event.y_root - self.y)
        if target is None:
            return
        if target in ("close", "close_x"):
            if self.state in ("downloading", "retrying") and callable(self.on_cancel):
                self.on_cancel()
            self.close()
        elif target == "cancel":
            if callable(self.on_cancel):
                self.on_cancel()
            self.close()
        elif target == "open_page":
            if callable(self.on_open_url):
                self.on_open_url()
        elif target == "recheck":
            self.apply_state(state="checking", error="")
            if callable(self.on_check):
                self.on_check()
        elif target == "install":
            self.apply_state(state="downloading", progress=0, done_bytes=0,
                             total_bytes=self.release.zip_size if self.release else 0, speed_bps=0.0, error="")
            if callable(self.on_install):
                self.on_install()
        elif target == "retry":
            if self.release is not None and self.install_ok:
                self.apply_state(state="downloading", progress=0, done_bytes=0,
                                 total_bytes=self.release.zip_size, speed_bps=0.0, error="")
                if callable(self.on_install):
                    self.on_install()
            else:
                self.apply_state(state="checking", error="")
                if callable(self.on_check):
                    self.on_check()

    def close(self) -> None:
        global _ACTIVE_DIALOG
        if _ACTIVE_DIALOG is self:
            _ACTIVE_DIALOG = None
        for attr in ("_anim_id", "_fade_id"):
            tid = getattr(self, attr, None)
            if tid is not None and self.win is not None:
                try:
                    self.win.after_cancel(tid)
                except Exception:
                    pass
                setattr(self, attr, None)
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


def show(host: flyout.FlyoutHost, *, current_version: str, install_ok: bool,
         install_why: str = "", language: str = "en",
         on_check: Optional[Callable[[], None]] = None,
         on_install: Optional[Callable[[], None]] = None,
         on_cancel: Optional[Callable[[], None]] = None,
         on_open_url: Optional[Callable[[], None]] = None,
         on_close: Optional[Callable[[], None]] = None) -> Optional[UpdaterController]:
    """Open (or replace) the acrylic Updater window and return a thread-safe controller."""
    ctrl = UpdaterController(host)

    def _wrapped_close():
        ctrl._detached()
        if callable(on_close):
            on_close()

    def _open():
        global _ACTIVE_DIALOG
        if _ACTIVE_DIALOG is not None:
            try:
                _ACTIVE_DIALOG.close()
            except Exception:
                pass
        dlg = _UpdaterDialog(
            host, current_version=current_version, install_ok=install_ok,
            install_why=install_why, language=language,
            on_check=on_check, on_install=on_install, on_cancel=on_cancel,
            on_open_url=on_open_url, on_close=_wrapped_close,
        )
        _ACTIVE_DIALOG = dlg
        ctrl._attach(dlg)

    if not host.call(_open):
        return None
    return ctrl
