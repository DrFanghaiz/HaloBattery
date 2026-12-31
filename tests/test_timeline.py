import csv
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from halo import timeline


class TimelineTests(unittest.TestCase):
    def test_archive_indices_and_time_windows(self):
        now = 1_800_000_000
        device = {
            "cycles": [{"points": [[now - 30 * 86400, 73, 0, 1]]}, {},
                       {"points": [[now - 7 * 86400, 62, 0, 1]]}],
            "points": [[now, 90, 0, 1], [now - 86400, 94, 1, 1]],
        }
        raw = timeline.points(device)
        self.assertEqual([p.cycle for p in raw], [0, 2, 3, 3])
        self.assertEqual([len(timeline.select(raw, d, now=now)) for d in (1, 7, 30, None)],
                         [2, 3, 4, 4])
        self.assertEqual(timeline.select(raw, cycle=0), raw[:1])
        self.assertEqual(timeline.select(raw, 1, now=now + 86401), [])

    def test_downsampling_keeps_short_charge_and_only_true_break(self):
        data = [[i * 300 + (7200 if i >= 600 else 0), 50, int(i == 379), 1]
                for i in range(1000)]
        raw = timeline.points({"points": data})
        sample = timeline.downsample(raw, 16)
        self.assertEqual(len(sample), 16)
        for index in (0, 378, 379, 380, 599, 600, 999):
            self.assertIn(raw[index], sample)
        self.assertEqual([p for p in sample if p.gap], [raw[600]])

    def test_hourly_rate_splits_at_local_hour_and_includes_plateaus(self):
        t = datetime(2026, 1, 14, 10, 58).timestamp()
        raw = timeline.points({"points": [[t, 80, 0, 1], [t + 360, 78, 0, 1],
                                           [t + 720, 78, 0, 1]]})
        rates = timeline.hourly_drain(raw)
        self.assertAlmostEqual(rates[10], 20)
        self.assertAlmostEqual(rates[11], 8)
        self.assertIsNone(rates[12])

    def test_drain_excludes_offline_gaps_charging_and_cycle_changes(self):
        raw = timeline.points({"cycles": [{"points": [[0, 95, 0, 1]]}],
                               "points": [[300, 78, 0, 1], [600, 70, 0, 0],
                                          [900, 66, 0, 1], [1800, 50, 0, 1],
                                          [2100, 53, 1, 1], [2400, 49, 0, 1]]})
        self.assertEqual(timeline.hourly_drain(raw), [None] * 24)

    def test_fractional_interval_ending_on_the_hour_stays_in_previous_bin(self):
        t = datetime(2026, 1, 14, 10).timestamp()
        raw = timeline.points({"points": [[t - 319.9, 95, 0, 1], [t, 94, 0, 1]]})
        rates = timeline.hourly_drain(raw)
        self.assertGreater(rates[9], 0)
        self.assertIsNone(rates[10])

    def test_a_small_rebound_does_not_invent_drain(self):
        t = datetime(2026, 1, 14, 8).timestamp()
        raw = timeline.points({"points": [[t, 55, 0, 1], [t + 300, 56, 0, 1],
                                           [t + 600, 55, 0, 1]]})
        self.assertEqual(timeline.hourly_drain(raw)[8], 0)

    def test_charging_records_report_only_observed_levels_and_duration(self):
        raw = timeline.points({"points": [[0, 7, 1, 1], [300, 7, 1, 1], [600, 100, 0, 1],
                                          [900, 80, 1, 1], [1200, 80, 1, 0],
                                          [1500, 85, 1, 1], [3000, 99, 1, 1]]})
        self.assertEqual(timeline.charges(raw), [(3000, 3000, 0, 99, 99),
                                                (1500, 1500, 0, 85, 85),
                                                (900, 900, 0, 80, 80),
                                                (0, 300, 300, 7, 7)])

    def test_csv_includes_original_cycles_and_neutralizes_formula_names(self):
        raw = timeline.points({"cycles": [{"points": [[1_700_000_000, 20, 0, 0, None]]}],
                               "points": [[1_700_000_300, 32, 1, 1, 2.5]]})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "data.csv")
            timeline.export_csv(path, raw, '  =1+1,鼠标')
            self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
            with path.open(encoding="utf-8-sig", newline="") as source:
                a, b = csv.DictReader(source)
        self.assertEqual(a["device"], "'  =1+1,鼠标")
        self.assertEqual((a["cycle"], a["online"], a["idle_seconds"]), ("1", "0", ""))
        self.assertEqual((b["cycle"], b["charging"], b["idle_seconds"]), ("2", "1", "2.5"))

    def test_runtime_only_compares_measured_80_to_20_windows(self):
        full = {"end": 300, "samples": [(360 * i, 90-i) for i in range(75)]}
        short = {"end": 600, "samples": full["samples"][:50]}
        gap = {"end": 900, "samples": [(0, 100), (5, 80), (400, 20)]}
        skipped = {"end": 1400, "samples": [(t, l) for t, l in full["samples"] if l not in (80, 20)]}
        outside = {"end": 500, "samples": [(0, 100)] + full["samples"][10:]}
        self.assertEqual(timeline.runtime_series([skipped, gap, short, outside, full]), [(300, 6), (500, 6)])

    def test_old_zero_time_drop_not_charged_to_online_hours(self):
        from halo import stats
        from halo.history import History
        h = History()
        h.devices["mouse"] = {"use": 3600, "samples": [[0, 74], [0, 59], [3600, 56]]}
        e, = stats.summarize_devices(h)
        self.assertEqual(e["cycles"][0]["rate_per_hour"], 3.0)
        self.assertEqual(h.devices["mouse"]["samples"][0][1], 74)
