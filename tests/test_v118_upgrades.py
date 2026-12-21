"""Tests for personal 1.18.0 upgrades: lazy provider imports, animation upgrades,
Flyout sparkline / metric / easing, Battery Statistics module, and full-screen anim pause.

No real desktop windows or hardware are used.
"""
import os
import subprocess
import sys
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _sandbox  # noqa: F401, E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from halo import flyout, history, icons, stats  # noqa: E402
from providers.base import DeviceStatus  # noqa: E402
from test_hide_rename import HideRenameTestCase, hb, make_app  # noqa: E402


class LazyImportTests(unittest.TestCase):
    def test_importing_providers_package_stays_lazy(self):
        code = (
            "import sys, providers\n"
            "assert 'providers.razer' not in sys.modules\n"
            "assert 'providers.logitech' not in sys.modules\n"
            "cls = providers.NinjutsoProvider\n"
            "assert 'providers.ninjutso' in sys.modules\n"
            "assert 'providers.razer' not in sys.modules\n"
            "assert cls.name == 'ninjutso'\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_halo_battery_module_getattr_resolves_lazy_providers(self):
        import providers
        self.assertIs(hb.NinjutsoProvider, providers.NinjutsoProvider)
        with self.assertRaises(AttributeError):
            _ = hb.NoSuchSymbol12345

    def test_trim_working_set_respects_cooldown_and_never_raises(self):
        hb._last_trim_at = 0.0
        with mock.patch.object(hb.sys, "platform", "linux"):
            self.assertFalse(hb.trim_working_set(force=True))
            self.assertFalse(hb.trim_working_set(force=False))


class CometAnimationTests(unittest.TestCase):
    def test_comet_charging_frames_have_distinct_motion_and_match_dimensions(self):
        for light in (False, True):
            frames = icons.charging_frames(75, True, 20, light, badge="mouse", size=20)
            self.assertEqual(len(frames), icons.CHARGE_SWEEP_FRAMES)
            self.assertTrue(all(f.size == (20, 20) for f in frames))
            self.assertGreaterEqual(len({f.tobytes() for f in frames}), icons.CHARGE_SWEEP_FRAMES // 2)

    def test_comet_charging_frames_preserve_number_inside_ring(self):
        frames = icons.charging_frames(88, True, 20, False, "", text="88", size=24)
        plain = icons.charging_frames(88, True, 20, False, "", text="", size=24)
        self.assertNotEqual(frames[0].tobytes(), plain[0].tobytes())


class FlyoutVisualAndMotionTests(unittest.TestCase):
    def test_ease_out_cubic_boundaries_and_monotonicity(self):
        self.assertEqual(flyout.ease_out_cubic(0.0), 0.0)
        self.assertEqual(flyout.ease_out_cubic(1.0), 1.0)
        self.assertEqual(flyout.ease_out_cubic(-1.0), 0.0)
        self.assertEqual(flyout.ease_out_cubic(2.0), 1.0)
        vals = [flyout.ease_out_cubic(i / 10) for i in range(11)]
        self.assertEqual(vals, sorted(vals))
        self.assertGreater(flyout.ease_out_cubic(0.5), 0.5)

    def test_entrance_offset_follows_taskbar_edge(self):
        work = (0, 0, 1920, 1032)
        self.assertEqual(flyout.entrance_offset((0, 1032, 1920, 1080), work, 1.0), (0, flyout.SLIDE_PX))
        self.assertEqual(flyout.entrance_offset((0, 0, 1920, 48), (0, 48, 1920, 1080), 1.0), (0, -flyout.SLIDE_PX))
        self.assertEqual(flyout.entrance_offset((1872, 0, 1920, 1080), (0, 0, 1872, 1080), 1.0), (flyout.SLIDE_PX, 0))
        self.assertEqual(flyout.entrance_offset((0, 0, 48, 1080), (48, 0, 1920, 1080), 1.0), (-flyout.SLIDE_PX, 0))

    def test_strip_leading_metric_removes_redundant_percentage_only(self):
        m = ("86", "%", "normal", "8K")
        self.assertEqual(flyout._strip_leading_metric("86%，约可再使用 2–4 天", m), "约可再使用 2–4 天")
        self.assertEqual(flyout._strip_leading_metric("86%, charging", m), "charging")
        self.assertEqual(flyout._strip_leading_metric("86%", m), "")
        self.assertEqual(flyout._strip_leading_metric("charging", m), "charging")
        self.assertEqual(flyout._strip_leading_metric("86%, charging", None), "86%, charging")

    def test_bar_image_supports_shimmer_fill_ratio_and_low_threshold(self):
        for light in (False, True):
            c = flyout.colours(light)
            _, kr, kg, kb = flyout.parse_argb(c["key"])
            key_rgb = (kr, kg, kb)
            img0 = flyout.render_bar_image(140, 6, 70, "charging", light,
                                           fill_ratio=0.5, shimmer_phase=0.2, low_threshold=20)
            img1 = flyout.render_bar_image(140, 6, 70, "charging", light,
                                           fill_ratio=1.0, shimmer_phase=0.7, low_threshold=20)
            self.assertEqual(img0.size, (140, 6))
            self.assertNotEqual(img0.tobytes(), img1.tobytes())
            self.assertNotIn(key_rgb, [img1.getpixel((x, 3)) for x in range(3, 137)])

    def test_sparkline_image_antialiases_without_colour_key_holes(self):
        pts = [(1000.0 + i * 300.0, 90 - i, 1 if i >= 8 else 0) for i in range(12)]
        for light in (False, True):
            c = flyout.colours(light)
            _, kr, kg, kb = flyout.parse_argb(c["key"])
            key_rgb = (kr, kg, kb)
            img = flyout.render_sparkline_image(180, 38, pts, "normal", light)
            self.assertEqual(img.size, (180, 38))
            interior = [img.getpixel((x, 19)) for x in range(10, 170)]
            self.assertNotIn(key_rgb, interior)

    def test_header_with_metric_bar_and_sparkline_lays_out_cleanly(self):
        from pystray import Menu, MenuItem as Item
        pts = [(1000.0 + i * 300.0, 90 - i, 0) for i in range(6)]
        hdr = flyout.HeaderItem(
            lambda: "Ninjutso Sora V3",
            lambda: "85%, about 2 days left",
            metric=lambda: ("85", "%", "normal", "8K"),
            bar=lambda: (85, "normal", 20),
            sparkline=lambda: (pts, "normal", "90% → 85% · 25m"),
        )
        rows = flyout.build_rows(Menu(hdr, Item("Exit", lambda: None)))
        style = types.SimpleNamespace(px=lambda v: v, line=17, metric_line=28, caption_line=14, glyph=lambda g: g)
        w, h = flyout.layout(rows, style, lambda t: len(t) * 7, lambda g: 10)
        self.assertGreaterEqual(w, flyout.MIN_WIDTH)
        self.assertGreater(h, 140)
        # Redundant leading '85%, ' stripped for display while HeaderItem.detail() stays intact
        self.assertEqual(rows[0].lines, [("Ninjutso Sora V3", False), ("about 2 days left", True)])
        self.assertEqual(hdr.detail(), "85%, about 2 days left")


class StatsModuleTests(HideRenameTestCase):
    def _history_with_cycles(self):
        h = history.History()
        t0 = 1_700_000_000.0
        for i in range(12):
            h.record("ninjutso-v3", 100 - i, False, True, t0 + i * 600.0,
                     model="Ninjutso Sora V3", source="ninjutso", transport="8k receiver", idle=5.0)
        # Charge archives cycle 0
        h.record("ninjutso-v3", 100, True, True, t0 + 8000.0,
                 model="Ninjutso Sora V3", source="ninjutso", transport="cable", idle=1.0)
        for i in range(8):
            h.record("ninjutso-v3", 100 - i, False, True, t0 + 9000.0 + i * 600.0,
                     model="Ninjutso Sora V3", source="ninjutso", transport="8k receiver", idle=2.0)
        return h

    def test_summarize_devices_combines_live_and_archived_cycles(self):
        h = self._history_with_cycles()
        live = [DeviceStatus("ninjutso-v3", "Ninjutso Sora V3", 93, False, True, "ninjutso", transport="8k receiver")]
        entries = stats.summarize_devices(h, live, language="zh-CN")
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["name"], "Ninjutso Sora V3")
        self.assertEqual(e["transport"], "8K")
        self.assertEqual(e["cycle_count"], 1)
        self.assertEqual(len(e["cycles"]), 2)
        self.assertTrue(e["cycles"][0]["is_current"])
        self.assertFalse(e["cycles"][1]["is_current"])
        self.assertGreater(len(e["chart_points"]), 5)
        txt = stats.format_device_summary(e, language="zh-CN")
        self.assertIn("Ninjutso Sora V3", txt)
        self.assertIn("93%", txt)

    def test_sparkline_points_and_caption(self):
        h = self._history_with_cycles()
        pts = stats.sparkline_points(h.devices["ninjutso-v3"])
        self.assertGreaterEqual(len(pts), 3)
        cap = stats.format_sparkline_caption(pts)
        self.assertIn("→", cap)
        self.assertIn("%", cap)

    def test_render_history_chart_renders_clean_image_in_both_themes(self):
        pts = [(1000.0 + i * 600.0, max(10, 100 - i * 4), 1 if i == 10 else 0, 1) for i in range(15)]
        # Insert a long sleep gap
        pts.append((pts[-1][0] + 7200.0, 42, 0, 1))
        for light in (False, True):
            img = stats.render_history_chart(440, 136, pts, "normal", light)
            self.assertEqual(img.size, (440, 136))

    def test_anim_loop_pauses_ticks_while_fullscreen_quiet(self):
        import threading
        app = make_app({"quiet_fullscreen": True})
        app.anim_wake = threading.Event()
        ticked = []
        fake_ic = types.SimpleNamespace(frames=[object()], tick=lambda i: ticked.append(i))
        app.icons = {"k": fake_ic}
        waits = []

        def fake_wait(t):
            waits.append(t)
            app.stop_evt.set()
            return True

        app.stop_evt = mock.Mock(is_set=lambda: bool(waits), wait=fake_wait)
        with mock.patch.object(hb, "fullscreen_app_running", lambda: True):
            app.anim_loop()
        self.assertEqual(waits, [1.0])
        self.assertEqual(ticked, [])

    def test_menu_exposes_battery_statistics_entry(self):
        app = make_app({"language": "zh-CN"})
        menu = app.build_menu(None)
        rows = flyout.build_rows(menu)
        self.assertIn("电量统计与历史…", [r.text for r in rows])


class ResponsiveAndContrastTests(unittest.TestCase):
    @staticmethod
    def _contrast(hex1: str, hex2: str) -> float:
        def lum(h):
            rgb = flyout.parse_argb(h)[1:]
            def lin(v):
                v = v / 255.0
                return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
            r, g, b = (lin(c) for c in rgb)
            return 0.2126 * r + 0.7152 * g + 0.0722 * b
        l1, l2 = lum(hex1), lum(hex2)
        return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)

    def test_wcag_aa_contrast_across_dark_and_light_surfaces(self):
        from halo import whatsnew
        for light in (False, True):
            fc = flyout.colours(light)
            f_bg = "#%02x%02x%02x" % flyout.parse_argb(flyout.PALETTE[light]["tint"])[1:]
            wc = whatsnew.colours(light, None)
            card_bg = flyout.over("#0C000000" if light else "#12FFFFFF", wc["base_rgb"])
            self.assertGreaterEqual(self._contrast(fc["text"], f_bg), 4.5)
            self.assertGreaterEqual(self._contrast(fc["muted"], f_bg), 4.5)
            self.assertGreaterEqual(self._contrast(wc["muted"], card_bg), 4.5)
            for kind in ("normal", "charging", "low", "critical", "inactive"):
                col = flyout.bar_colour(kind, light)
                self.assertGreaterEqual(self._contrast(col, f_bg), 4.5, f"{light} {kind} panel")
                self.assertGreaterEqual(self._contrast(col, card_bg), 4.5, f"{light} {kind} card")

    def test_ellipsize_respects_max_width(self):
        m = lambda s: len(s) * 8
        self.assertEqual(flyout.ellipsize("Sora V3", 200, m), "Sora V3")
        trimmed = flyout.ellipsize("Logitech G PRO X SUPERLIGHT 2 DEX", 80, m)
        self.assertTrue(trimmed.endswith("…"))
        self.assertLessEqual(m(trimmed), 80)

    def test_flyout_panel_clamps_and_scrolls_on_short_screens(self):
        from pystray import Menu, MenuItem as Item
        menu = Menu(*[Item(f"Device provider {i}", lambda: None) for i in range(60)])
        host = flyout.FlyoutHost()
        st = types.SimpleNamespace(
            scale=1.5, px=lambda v: max(1, round(v * 1.5)), line=24,
            font=types.SimpleNamespace(measure=lambda s: len(s) * 10),
            chevron_font=types.SimpleNamespace(measure=lambda g: 14),
            check_font=types.SimpleNamespace(measure=lambda g: 14),
            glyph=lambda g: g,
        )
        p = flyout._Panel(host, menu, st, None, None)
        p.x, p.y = 100, 20
        work = (0, 0, 1366, 718)
        p.fit_work(work)
        self.assertLessEqual(p.h, 718)
        self.assertGreater(p.max_scroll, 0)
        self.assertEqual(p.hit(140, 20 + p.rows[0].y + 5), (0, None))
        p.scroll_y = p.rows[20].y
        idx, _part = p.hit(140, 20 + 5)
        self.assertEqual(idx, 20)
        p.hover = 20
        hb_box = p.highlight_box()
        self.assertIsNotNone(hb_box)
        self.assertGreaterEqual(hb_box[1], 0)
        self.assertLessEqual(hb_box[3], p.h)

    def test_flyout_layout_wraps_header_with_bold_title_font(self):
        from pystray import Menu, MenuItem as Item
        hdr = flyout.HeaderItem(
            lambda: "Logitech G PRO X SUPERLIGHT 2 DEX",
            lambda: "85%",
            edit=lambda icon: None,
            metric=lambda: ("85", "%", "normal", "8K"),
        )
        st = types.SimpleNamespace(
            px=lambda v: v, line=17, metric_line=28, caption_line=14,
            title_font=types.SimpleNamespace(measure=lambda s: len(s) * 9),
            glyph=lambda g: g,
        )
        rows = flyout.build_rows(Menu(hdr, Item("Exit", lambda: None)))
        w, _h = flyout.layout(rows, st, lambda s: len(s) * 7, lambda g: 10)
        room = flyout.header_text_width(w, st) - flyout.EDIT_GAP - flyout.BUTTON_W
        for txt, is_det in rows[0].lines:
            if not is_det:
                self.assertLessEqual(st.title_font.measure(txt), room)

    def test_stats_dialog_fits_all_resolutions_and_dpis(self):
        envs = [
            ((0, 0, 1280, 680), 1.0),
            ((0, 0, 1366, 718), 1.25),
            ((0, 0, 1920, 996), 1.75),
            ((0, 0, 3840, 2016), 3.0),
            ((0, 0, 1080, 1812), 2.25),
        ]
        for work, scale in envs:
            w, h, ch, vr = stats.fit_dialog_size(work, scale, tab_rows=2, cycle_count=6)
            self.assertLessEqual(w, work[2] - work[0], f"{work}@{scale}")
            self.assertLessEqual(h, work[3] - work[1], f"{work}@{scale}")
            self.assertGreaterEqual(ch, round(68 * scale))
            self.assertGreaterEqual(vr, 1)

    def test_high_dpi_chart_gridlines_stay_soft_and_proportional(self):
        pts = [(1000.0 + i * 600.0, max(10, 100 - i * 4), 1 if i == 10 else 0, 1) for i in range(15)]
        for light in (False, True):
            img1 = stats.render_history_chart(476, 136, pts, "normal", light, dpi_scale=1.0, pad_left_px=44)
            img3 = stats.render_history_chart(1428, 408, pts, "normal", light, dpi_scale=3.0, pad_left_px=132)
            self.assertEqual(img1.size, (476, 136))
            self.assertEqual(img3.size, (1428, 408))
            # Top 100% gridline must remain soft (never pure black or pure white from alpha overwrite)
            grid_px = img3.getpixel((300, 36))
            self.assertNotEqual(grid_px, (0, 0, 0))
            self.assertNotEqual(grid_px, (255, 255, 255))

    def test_light_taskbar_comet_head_is_darker_than_dark_taskbar_head(self):
        dark_f = icons.charging_frames(80, True, 20, False, badge="mouse", size=32)[12]
        light_f = icons.charging_frames(80, True, 20, True, badge="mouse", size=32)[12]
        # Sample bright green pixels (g > r + 40 and g > b + 40)
        def sample_greens(im):
            raw = im.tobytes()
            return [raw[i + 1] for i in range(0, len(raw), 4)
                    if raw[i + 3] > 200 and raw[i + 1] > raw[i] + 40 and raw[i + 1] > raw[i + 2] + 40]
        d_greens = sample_greens(dark_f)
        l_greens = sample_greens(light_f)
        self.assertTrue(d_greens and l_greens)
        self.assertGreater(max(d_greens), max(l_greens))


class WorkerResilienceAndWin32IsolationTests(unittest.TestCase):
    """Regression tests for v1.18.2: ctypes.windll isolation and background thread recovery."""

    @unittest.skipUnless(sys.platform == "win32", "Windows-only ctypes check")
    def test_foreground_covers_monitor_survives_mutated_windll_getwindowrect(self):
        import ctypes
        from ctypes import wintypes
        old_argtypes = getattr(ctypes.windll.user32.GetWindowRect, "argtypes", None)
        try:
            # Exact mutation previously triggered when opening the Windows 11 Flyout
            ctypes.windll.user32.GetWindowRect.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)
            ]
            res = hb._foreground_covers_monitor()
            self.assertIn(res, (True, False, None))
            self.assertIsInstance(hb.fullscreen_app_running(), bool)
        finally:
            ctypes.windll.user32.GetWindowRect.argtypes = old_argtypes

    def test_app_loop_survives_unexpected_exception_and_keeps_polling(self):
        app = hb.App.__new__(hb.App)
        app.stop_evt = threading.Event()
        app.wake = hb.WakeEvent()
        app.diag_requested = threading.Event()
        app.held = {}
        app.was_quiet = False
        app.cfg = dict(hb.DEFAULTS, status_file=False)

        polls = []
        applied = []

        def fake_sig():
            return ("sig", len(polls))

        def fake_poll():
            polls.append(len(polls) + 1)
            return [DeviceStatus("ninjutso-v3", "Ninjutso Sora V3", 92, True, True, "ninjutso", transport="cable")]

        def fake_apply(results):
            applied.append(results)
            if len(applied) >= 2:
                app.stop_evt.set()

        calls = {"quiet": 0}

        def flaky_quiet():
            calls["quiet"] += 1
            if calls["quiet"] == 1:
                raise RuntimeError("simulated shell probe failure")
            return False

        app.change_signature = fake_sig
        app.poll_once = fake_poll
        app.apply = fake_apply
        app.quiet = flaky_quiet
        app.write_status = lambda results: None
        app.wait_next = lambda sig: None

        with mock.patch.object(hb, "trim_working_set", lambda force=False: False), \
                mock.patch.object(app.stop_evt, "wait", lambda timeout=None: app.stop_evt.is_set()), \
                self.assertLogs(hb.log, level="ERROR") as logs:
            app.loop()

        self.assertEqual(len(polls), 2)
        self.assertEqual(len(applied), 2)
        self.assertTrue(any("simulated shell probe failure" in line for line in logs.output))

    def test_anim_loop_survives_unexpected_exception_and_keeps_ticking(self):
        app = hb.App.__new__(hb.App)
        app.stop_evt = threading.Event()
        app.anim_wake = threading.Event()
        app.anim_tick = 0
        ticks = []

        class FakeIcon:
            frames = ["f0", "f1"]

            def tick(self, idx):
                ticks.append(idx)
                app.stop_evt.set()

        app.icons = {"m": FakeIcon()}
        calls = {"quiet": 0}

        def flaky_quiet():
            calls["quiet"] += 1
            if calls["quiet"] == 1:
                raise RuntimeError("simulated anim quiet failure")
            return False

        app.quiet = flaky_quiet
        with mock.patch.object(app.stop_evt, "wait", lambda timeout=None: app.stop_evt.is_set()), \
                self.assertLogs(hb.log, level="ERROR") as logs:
            app.anim_loop()

        self.assertEqual(ticks, [1])
        self.assertTrue(any("simulated anim quiet failure" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
