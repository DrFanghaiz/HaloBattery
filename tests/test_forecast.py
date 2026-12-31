"""Discharge replay, evidence gates and calendar estimates without hardware."""
import unittest
from datetime import datetime, timedelta

from halo import forecast


def discharge(start=100, end=20, *, uniform=False, speed=1):
    """Synthetic battery with slower discharge at high levels."""
    samples = [[0, start]]
    for level in range(start, end, -1):
        seconds = 1200 if uniform or level > 80 else (600 if level > 40 else 300)
        samples.append([samples[-1][0] + seconds / speed, level - 1])
    return {"samples": samples, "use": samples[-1][0]}


def current(cycles):
    return dict(discharge(end=80), cycles=cycles)


class TestForecast(unittest.TestCase):
    def test_requires_multiple_completed_discharges_and_a_real_advantage(self):
        self.assertIsNone(forecast.analyze({}, None).seconds)
        sparse = forecast.analyze(current([discharge(), discharge()]), 80)
        self.assertEqual((sparse.cycles, sparse.tested), (2, 1))
        self.assertIsNone(sparse.seconds)
        linear = forecast.analyze(current([discharge(uniform=True) for _ in range(4)]), 80)
        self.assertAlmostEqual(linear.linear_mae_hours, 0)
        self.assertIsNone(linear.seconds)

    def test_predicts_only_to_alert_and_accounts_for_time_already_held(self):
        entry = current([discharge(end=17) for _ in range(3)])
        entry["use"] += 60
        f = forecast.analyze(entry, 80)
        self.assertEqual((f.cycles, f.tested), (3, 2))
        self.assertEqual(f.mae_hours, 0)
        self.assertGreater(f.linear_mae_hours, 0)
        self.assertEqual(f.seconds, 40 * 600 + 20 * 300 - 60)
        self.assertIsNone(f.eta)
        self.assertEqual(forecast.analyze(entry, 80, 30).seconds, f.seconds - 3000)
        self.assertEqual(forecast.analyze(entry, 80, 10).cycles, 0)
        for level, low in [(None, 20), (80, 0), (20, 20), (81, 20)]:
            self.assertIsNone(forecast.analyze(entry, level, low).seconds)

    def test_replays_each_round_without_peeking_at_its_future(self):
        # The second discharge is twice as fast. Using the current cycle as
        # training data would incorrectly halve this out-of-sample error.
        f = forecast.analyze(current([discharge(), discharge(speed=2)]), 80)
        expected = (42000 + 30000 + 24000 + 18000 + 12000 + 6000 + 3000) / 7 / 2
        self.assertAlmostEqual(f.mae_hours, expected / 3600)

    def test_skipped_percentages_interpolate_but_an_alert_requires_an_actual_reading(self):
        entry = current([discharge(end=18) for _ in range(3)])
        for cycle in entry["cycles"]:
            cycle["samples"] = [s for s in cycle["samples"] if s[1] not in (80, 20)]
        # Midway between 81 and 79, plus the time to reach 19 (first level <= 20).
        self.assertEqual(forecast.analyze(entry, 80).seconds, 30000 + 300 + 300)

    def test_ignores_plug_bounce_partial_recharges_mixed_and_broken_traces(self):
        mixed = discharge()
        mixed["points"] = [[1, 100, 0, 1, None], [301, 80, 1, 1, None]]
        gap = discharge()
        del gap["samples"][10:20]
        frozen = discharge()
        frozen["samples"][5][0] = frozen["samples"][4][0]
        clean = discharge()
        clean["points"] = [[1, 7, 1, 1, None], [301, 99, 0, 1, None]]
        entry = current([discharge(end=100), discharge(start=65), discharge(end=67),
                         mixed, gap, frozen, clean])
        f = forecast.analyze(entry, 80)
        self.assertEqual((f.cycles, f.tested), (1, 0))
        self.assertIsNone(f.mae_hours)
        self.assertIsNone(f.seconds)

    def test_no_extrapolation_above_the_training_data(self):
        entry = current([discharge(start=95) for _ in range(3)])
        self.assertIsNotNone(forecast.analyze(entry, 80).seconds)
        entry.update(discharge(end=99))
        self.assertIsNone(forecast.analyze(entry, 99).seconds)

    def test_habits_exclude_sleep_charging_and_gaps_but_include_system_idle(self):
        start = datetime(2026, 6, 1)
        entry = current([discharge() for _ in range(3)])
        points = entry["points"] = []
        for day in (0, 1, 3):
            t = (start + timedelta(days=day)).timestamp()
            points.extend([[t + 300 * i, 80, 0, 1, 700 if i % 2 else 0] for i in range(13)])
            points.extend([[t + 3900, 80, 0, 0, 400], [t + 4200, 80, 1, 1, 0],
                           [t + 4500, 80, 0, 1, 300], [t + 8000, 80, 0, 1, None]])
        now = (start + timedelta(days=4)).timestamp()
        f = forecast.analyze(entry, 80, now=now)
        self.assertAlmostEqual(f.daily_hours, 3 / 4)
        self.assertAlmostEqual(f.idle_fraction, .5)
        self.assertEqual(f.eta, now + f.seconds * 24 / .75)
        # The last day is not yet complete.
        self.assertIsNone(forecast.analyze(entry, 80, now=now - 1).daily_hours)
        self.assertIsNone(forecast.analyze(entry, 80, now=now + 20 * 86400).eta)


class ForecastIntegration(unittest.TestCase):
    def test_personal_forecast_is_per_device_and_respects_settings_and_state(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from test_hide_rename import make_app
        from providers.base import DeviceStatus
        app = make_app({"low": 20, "lows": {"m": 30}, "language": "zh-CN"})
        mouse = DeviceStatus("m", "Sora", 80, False, True, "ninjutso")
        app.icons["m"] = SimpleNamespace(status=mouse)
        app.history.devices["m"] = current([discharge() for _ in range(3)])
        app.history.devices["other"] = current([])
        entries = app._stats_snapshot("zh-CN")
        ready, offline = entries
        self.assertTrue(ready["forecast"].validated)
        self.assertEqual(ready["forecast"].seconds, 27000)
        self.assertEqual(ready["time_left_text"], app.time_left_text(mouse))
        self.assertIn("30%", ready["time_left_text"])
        self.assertEqual(ready["forecast"].last_80[1], 7.5)
        self.assertIsNone(offline["forecast"].seconds)
        for inactive in (replace(mouse, online=False), replace(mouse, charging=True),
                         replace(mouse, charging_known=False), replace(mouse, polling_paused=True)):
            app.icons["m"].status = inactive
            self.assertIsNone(app._stats_snapshot("zh-CN")[0]["forecast"].seconds)
            self.assertEqual(app.time_left_text(inactive), "")
        app.icons["m"].status = mouse
        app.cfg["time_left"] = False
        self.assertEqual(app.time_left_text(mouse), "")
        self.assertIsNone(app._stats_snapshot("zh-CN")[0]["forecast"].seconds)
