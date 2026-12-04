import json
import math
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from hud.core import (AMBER, GREEN, RED, Settings, color_for, format_countdown, format_percent,
                      load_settings, parse_usage, save_settings, seconds_left, usage_to_json, validate_settings)

SAMPLE = {
    "five_hour": {"utilization": 28.0, "utilization_precise": 27.8, "resets_at": "2026-12-04T23:50:00.894908+00:00"},
    "seven_day": {"utilization": 93.0, "resets_at": "2026-12-04T22:00:00+00:00"},
    "limits": [],
}


class ParseUsage(unittest.TestCase):
    def test_real_shape(self):
        u = parse_usage(SAMPLE)
        self.assertEqual(u.session.percent, 27.8)
        self.assertEqual(u.weekly.percent, 93.0)
        self.assertEqual(u.session.resets_at, datetime(2026, 12, 4, 23, 50, 0, 894908, tzinfo=timezone.utc))

    def test_missing_blocks(self):
        u = parse_usage({})
        self.assertIsNone(u.session.percent)
        self.assertIsNone(u.weekly.resets_at)

    def test_null_and_junk_values(self):
        for bad in (None, "x", [], 5, {"utilization": "50"}, {"utilization": True},
                    {"utilization": float("nan")}, {"utilization": float("inf")}, {"resets_at": 12},
                    {"resets_at": "not a date"}, {"resets_at": ""}):
            u = parse_usage({"five_hour": bad, "seven_day": bad})
            self.assertIsNone(u.session.percent, bad)
            self.assertIsNone(u.session.resets_at, bad)

    def test_clamps_percent(self):
        self.assertEqual(parse_usage({"five_hour": {"utilization": 140}}).session.percent, 100.0)
        self.assertEqual(parse_usage({"five_hour": {"utilization": -3}}).session.percent, 0.0)

    def test_falls_back_to_rounded(self):
        u = parse_usage({"five_hour": {"utilization_precise": None, "utilization": 41}})
        self.assertEqual(u.session.percent, 41.0)

    def test_naive_and_z_times(self):
        self.assertEqual(parse_usage({"five_hour": {"resets_at": "2026-01-01T00:00:00Z"}}).session.resets_at.tzinfo,
                         timezone.utc)
        self.assertEqual(parse_usage({"five_hour": {"resets_at": "2026-01-01T00:00:00"}}).session.resets_at.tzinfo,
                         timezone.utc)

    def test_not_an_object(self):
        for bad in (None, [], "x", 3):
            with self.assertRaises(ValueError):
                parse_usage(bad)


class Countdown(unittest.TestCase):
    def test_formats(self):
        cases = {None: "–", -5: "0s", 0: "0s", 1: "1s", 59: "59s", 60: "1m", 61: "2m",
                 119: "2m", 120: "2m", 3540: "59m", 3541: "1h 00m", 3600: "1h 00m", 4800: "1h 20m",
                 4801: "1h 21m", 18000: "5h 00m", 36000: "10h 00m"}
        for secs, want in cases.items():
            self.assertEqual(format_countdown(secs), want, secs)

    def test_never_shows_zero_minutes_above_a_minute(self):
        for s in range(60, 7200):
            self.assertNotEqual(format_countdown(s), "0m", s)

    def test_seconds_left(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(seconds_left(now + timedelta(seconds=10.2), now), 11)
        self.assertEqual(seconds_left(now - timedelta(hours=1), now), 0)
        self.assertIsNone(seconds_left(None, now))


class Colours(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(color_for(0), GREEN)
        self.assertEqual(color_for(59.9), GREEN)
        self.assertEqual(color_for(60), AMBER)
        self.assertEqual(color_for(84.9), AMBER)
        self.assertEqual(color_for(85), RED)
        self.assertEqual(color_for(100), RED)
        self.assertNotIn(color_for(None), (GREEN, AMBER, RED))

    def test_percent_text(self):
        self.assertEqual(format_percent(None), "––%")
        self.assertEqual(format_percent(27.8), "28%")
        self.assertEqual(format_percent(0), "0%")
        self.assertEqual(format_percent(100), "100%")


class SettingsValidation(unittest.TestCase):
    def test_defaults_from_junk(self):
        for bad in (None, [], "x", 3, True):
            self.assertEqual(validate_settings(bad), Settings())

    def test_clamps_and_types(self):
        s = validate_settings({"opacity": 5, "scale": 0.1, "refresh_seconds": 1, "dock_offset_right": -50,
                               "free_x": 99999, "show_weekly": "yes", "locked": 1, "dock": False})
        self.assertEqual(s.opacity, 1.0)
        self.assertEqual(s.scale, 0.8)
        self.assertEqual(s.refresh_seconds, 10)
        self.assertEqual(s.dock_offset_right, 0)
        self.assertEqual(s.free_x, 20000)
        self.assertTrue(s.show_weekly)       # "yes" ignored, default kept
        self.assertFalse(s.locked)           # 1 is not a bool
        self.assertFalse(s.dock)

    def test_rejects_bool_nan_inf_strings_as_numbers(self):
        for bad in (True, float("nan"), float("inf"), "10", None, [1]):
            s = validate_settings({"refresh_seconds": bad, "opacity": bad})
            self.assertEqual(s.refresh_seconds, Settings().refresh_seconds)
            self.assertEqual(s.opacity, Settings().opacity)

    def test_int_fields_stay_int(self):
        s = validate_settings({"refresh_seconds": 12.7, "dock_offset_top": 3.4})
        self.assertEqual(s.refresh_seconds, 13)
        self.assertIsInstance(s.dock_offset_top, int)

    def test_round_trip_and_bad_files(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            self.assertEqual(load_settings(p), Settings())          # missing
            p.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_settings(p), Settings())          # corrupt
            p.write_bytes(b"\xff\xfe\x00")
            self.assertEqual(load_settings(p), Settings())          # bad encoding
            s = Settings(show_weekly=False, scale=1.5, free_x=40)
            save_settings(p, s)
            self.assertEqual(load_settings(p), s)
            self.assertNotIn("extra", json.loads(p.read_text()))

    def test_usage_cache_round_trip(self):
        u = parse_usage(SAMPLE)
        self.assertEqual(parse_usage(usage_to_json(u)), u)


if __name__ == "__main__":
    unittest.main()
