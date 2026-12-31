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

    def test_disconnected_summary_uses_real_reading_and_has_no_forecast(self):
        h = self._history_with_cycles()
        key = "ninjutso-v3"
        last = h.devices[key]["seen"]
        h.record(key, 93, False, False, last + 600)
        entry, = stats.summarize_devices(h)
        self.assertEqual(entry["seen"], last)
        self.assertEqual(entry["level"], 93)
        self.assertEqual(entry["time_left_text"], "")
        self.assertIn("Last reading", stats.format_device_summary(entry))

    def test_zero_length_plug_cycle_preserved_but_not_counted(self):
        h = history.History()
        h.record("m", 100, False, True, 1000)
        h.record("m", 100, True, True, 1010)
        entry, = stats.summarize_devices(h)
        self.assertEqual(len(h.devices["m"]["cycles"]), 1)
        self.assertEqual(entry["cycle_count"], 0)
        self.assertEqual(entry["cycles"], [])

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


class InAppUpdaterUpgradeTests(unittest.TestCase):
    """Tests for v1.18.3: resilient download (retry/resume/cancel), acrylic updater UI, and instant wake."""

    def _make_zip(self, files):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, data in files.items():
                z.writestr("HaloBattery/" + name, data)
        return buf.getvalue()

    def test_download_retries_and_resumes_with_http_206(self):
        import hashlib
        import io
        import tempfile
        import shutil
        from halo import updates

        payload = self._make_zip({"HaloBattery.exe": b"A" * 2048, "_internal/mod.pyd": b"B" * 4096})
        sha = hashlib.sha256(payload).hexdigest()
        rel = updates.Release("1.18.3", "https://example.invalid/rel",
                              zip_url="https://example.invalid/HaloBattery-1.18.3-personal.zip",
                              zip_size=len(payload), sha256=sha)
        split = len(payload) // 2
        seen_ranges = []
        phases = []
        details = []

        class FlakyResp:
            def __init__(self, data, status, fail_after=None):
                self._buf = io.BytesIO(data)
                self.status = status
                self.headers = {"Content-Length": str(len(data))}
                self._fail_after = fail_after
                self._read = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                if self._fail_after is not None and self._read >= self._fail_after:
                    raise ConnectionResetError("connection reset mid-stream")
                chunk = self._buf.read(min(n, 512))
                self._read += len(chunk)
                return chunk

        def fake_opener(req, timeout=30):
            rng = req.get_header("Range")
            seen_ranges.append(rng)
            if rng is None:
                return FlakyResp(payload, 200, fail_after=split)
            start = int(rng.split("=")[1].rstrip("-"))
            return FlakyResp(payload[start:], 206)

        tmp = tempfile.mkdtemp()
        try:
            app_dir = updates.download(
                rel, os.path.join(tmp, "stage"), "1.18.2",
                opener=fake_opener, on_phase=phases.append,
                on_detail=lambda d, t, s: details.append((d, t)),
                sleep=lambda s: None,
            )
            self.assertTrue(os.path.isfile(os.path.join(app_dir, "HaloBattery.exe")))
            self.assertEqual(len(seen_ranges), 2)
            self.assertIsNone(seen_ranges[0])
            self.assertTrue(seen_ranges[1].startswith("bytes="))
            self.assertIn("retrying", phases)
            self.assertIn("verifying", phases)
            self.assertIn("unpacking", phases)
            self.assertEqual(details[-1][0], len(payload))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_download_cancel_aborts_and_cleans_staging(self):
        import io
        import shutil
        import tempfile
        from halo import updates

        payload = self._make_zip({"HaloBattery.exe": b"X" * 4096})
        rel = updates.Release("1.18.3", "https://example.invalid/rel",
                              zip_url="https://example.invalid/HaloBattery-1.18.3-personal.zip",
                              zip_size=len(payload))
        cancel = threading.Event()

        class CancelResp:
            status = 200
            headers = {"Content-Length": str(len(payload))}

            def __init__(self):
                self._buf = io.BytesIO(payload)
                self._calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                self._calls += 1
                if self._calls == 2:
                    cancel.set()
                return self._buf.read(256)

        tmp = tempfile.mkdtemp()
        stage = os.path.join(tmp, "stage")
        try:
            with self.assertRaises(updates.DownloadCancelled):
                updates.download(rel, stage, "1.18.2", opener=lambda req, timeout=30: CancelResp(),
                                 cancel=cancel, sleep=lambda s: None)
            self.assertFalse(os.path.exists(stage))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_updater_ui_fits_all_resolutions_states_and_renders_progress_bars(self):
        from halo import updater_ui
        envs = [
            ((0, 0, 1280, 680), 1.0),
            ((0, 0, 1366, 718), 1.25),
            ((0, 0, 1920, 996), 1.75),
            ((0, 0, 3840, 2016), 3.0),
            ((0, 0, 1080, 1812), 2.25),
        ]
        for work, scale in envs:
            for st in ("checking", "up_to_date", "available", "downloading", "retrying", "verifying", "error"):
                w, h, nh = updater_ui.fit_dialog_size(work, scale, st, has_notes=(st == "available"))
                self.assertLessEqual(w, work[2] - work[0], f"{work}@{scale}/{st}")
                self.assertLessEqual(h, work[3] - work[1], f"{work}@{scale}/{st}")
                if st == "available":
                    self.assertGreater(nh, 0)
        for light in (False, True):
            det = updater_ui.render_progress_bar(320, 12, 0.64, light, shimmer_phase=0.4, dpi_scale=1.5)
            ind = updater_ui.render_progress_bar(320, 12, None, light, indeterminate_phase=0.3, dpi_scale=2.0)
            self.assertEqual(det.size, (320, 12))
            self.assertEqual(ind.size, (320, 12))
            pal = updater_ui._palette(light, accent_override=(0, 120, 212))
            bg = pal["base_rgb"]
            for key in ("text", "muted", "ok", "err"):
                fg = updater_ui._hex_rgb(pal[key])
                # Relative luminance contrast must pass WCAG AA (>= 4.5:1)
                def _lum(rgb):
                    vals = [(c / 255.0) / 12.92 if (c / 255.0) <= 0.03928 else (((c / 255.0) + 0.055) / 1.055) ** 2.4 for c in rgb]
                    return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
                l1, l2 = _lum(fg), _lum(bg)
                cr = (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)
                self.assertGreaterEqual(cr, 4.5, f"light={light} key={key} cr={cr:.2f}")

    def test_update_loop_wakes_immediately_on_manual_check(self):
        app = make_app({"update_check": False})
        app.stop_evt = threading.Event()
        app.update_wake = threading.Event()
        app.update_manual = False
        app.after_update = lambda: None
        checked = []

        def fake_check(manual=False):
            checked.append(manual)
            app.stop_evt.set()
            app.update_wake.set()

        app.check_update = fake_check
        t = threading.Thread(target=app.update_loop, daemon=True)
        t.start()
        app.check_update_now()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "update_loop must not block 30s on manual check")
        self.assertEqual(checked, [True])

    def test_main_flyout_has_check_updates_entry_and_hides_when_offer_shown(self):
        app = make_app({"language": "zh-CN"})
        menu = app.build_menu(None)
        rows = flyout.build_rows(menu)
        texts = [r.text for r in rows if r.kind == "item"]
        self.assertIn("检查更新…", texts)

        from halo import updates
        app.update = updates.Release("99.0.0", "https://example.invalid")
        rows2 = flyout.build_rows(app.build_menu(None))
        texts2 = [r.text for r in rows2 if r.kind == "item"]
        self.assertNotIn("检查更新…", texts2)
        self.assertTrue(any("99.0.0" in t for t in texts2))

    def test_install_update_shows_error_in_open_dialog_without_hijacking_browser(self):
        from halo import updates
        app = make_app()
        app.update_progress = 0
        app.update_lock = threading.Lock()
        app.install_ok = True
        app.update = updates.Release("99.0.0", "https://example.invalid", zip_url="https://example.invalid/z.zip")
        app.opened = []
        app.open_update = lambda: app.opened.append(True)
        app.refresh_menus = lambda: None
        app.notify_any = lambda *a, **k: None

        events = []

        class FakeDlg:
            is_open = True

            def update(self, **kw):
                events.append(kw)

        app.update_dialog = FakeDlg()
        with mock.patch.object(hb, "save_config", lambda cfg: None), \
                mock.patch.object(hb.updates, "download", side_effect=OSError("timed out")):
            app.install_update()
        self.assertEqual(app.opened, [])
        self.assertTrue(any(e.get("state") == "error" and "timed out" in e.get("error", "") for e in events))

    def test_reopening_updater_does_not_clear_new_controller_on_old_close(self):
        app = make_app()
        ctrl1 = object()
        ctrl2 = object()
        app.update_dialog = ctrl2
        app._on_ui_closed = lambda: None
        # Stale close callback from ctrl1 must NOT wipe out ctrl2
        app._on_updater_closed(ctrl1)
        self.assertIs(app.update_dialog, ctrl2)
        app._on_updater_closed(ctrl2)
        self.assertIsNone(app.update_dialog)

    def test_background_check_update_does_not_overwrite_active_download_dialog(self):
        from halo import updates
        app = make_app()
        app.update_progress = 42
        app.install_ok = True
        app.refresh_menus = lambda: None
        app.notify_any = lambda *a, **k: None
        events = []

        class FakeDlg:
            is_open = True

            def update(self, **kw):
                events.append(kw)

        app.update_dialog = FakeDlg()
        rel = updates.Release("99.0.0", "https://example.invalid")
        with mock.patch.object(hb, "save_config", lambda cfg: None), \
                mock.patch.object(hb.updates, "fetch_latest", lambda cur: rel):
            app.check_update(manual=False)
        self.assertEqual(events, [])

    def test_download_recovers_from_http_416_range_error(self):
        import hashlib
        import io
        import shutil
        import tempfile
        import urllib.error
        from halo import updates

        payload = self._make_zip({"HaloBattery.exe": b"Z" * 2048})
        sha = hashlib.sha256(payload).hexdigest()
        rel = updates.Release("1.18.4", "https://example.invalid/rel",
                              zip_url="https://example.invalid/HaloBattery-1.18.4-personal.zip",
                              zip_size=len(payload), sha256=sha)
        calls = {"n": 0}

        class PartResp:
            def __init__(self, data, fail_after=None):
                self._buf = io.BytesIO(data)
                self.status = 200
                self.headers = {"Content-Length": str(len(data))}
                self._fail_after = fail_after
                self._read = 0

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                if self._fail_after is not None and self._read >= self._fail_after:
                    raise ConnectionResetError("drop")
                chunk = self._buf.read(min(n, 256))
                self._read += len(chunk)
                return chunk

        def fake_opener(req, timeout=30):
            calls["n"] += 1
            if calls["n"] == 1:
                return PartResp(payload, fail_after=512)
            if calls["n"] == 2:
                raise urllib.error.HTTPError(req.full_url, 416, "Range Not Satisfiable", {}, None)
            self.assertIsNone(req.get_header("Range"))
            return PartResp(payload)

        tmp = tempfile.mkdtemp()
        try:
            app_dir = updates.download(rel, os.path.join(tmp, "stage"), "1.18.3",
                                       opener=fake_opener, retries=3, sleep=lambda s: None)
            self.assertTrue(os.path.isfile(os.path.join(app_dir, "HaloBattery.exe")))
            self.assertEqual(calls["n"], 3)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_updater_progress_does_not_snap_to_zero_on_resume_or_reopen(self):
        from halo import updater_ui
        host = flyout.FlyoutHost()
        res = {}
        done = threading.Event()

        def _check():
            try:
                dlg = updater_ui._UpdaterDialog(host, current_version="1.18.3", install_ok=True, language="en")
                dlg.win.withdraw()
                dlg.catcher.withdraw()
                # Reopen mid-download at 64%
                dlg.apply_state(state="downloading", progress=64, done_bytes=100, total_bytes=156)
                res["reopen"] = dlg.display_pct
                # Transition to retrying then back to downloading
                dlg.apply_state(state="retrying")
                dlg.apply_state(state="downloading")
                res["resume"] = dlg.display_pct
                dlg.close()
            finally:
                done.set()

        self.assertTrue(host.call(_check))
        self.assertTrue(done.wait(10))
        host.stop()
        self.assertEqual(res["reopen"], 64.0)
        self.assertEqual(res["resume"], 64.0)


if __name__ == "__main__":
    unittest.main()
