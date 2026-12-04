"""Drives the real overlay window with fake data (needs a Windows desktop session)."""
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["APPDATA"] = tempfile.mkdtemp()  # keep the user's real settings untouched

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from hud import app as hudapp, win32
from hud.core import MAX_SCALE, MIN_SCALE, Settings, Usage, Window
from hud.fetch import FetchError

APP = QApplication.instance() or QApplication(sys.argv)


def usage(pct=40.0, secs=4800, weekly=70.0):
    now = datetime.now(timezone.utc)
    return Usage(Window(pct, now + timedelta(seconds=secs)), Window(weekly, now + timedelta(days=2)))


class UiTest(unittest.TestCase):
    def setUp(self):
        hudapp.CONFIG_DIR = Path(os.environ["APPDATA"]) / "hud"
        hudapp.SETTINGS_PATH = hudapp.CONFIG_DIR / "settings.json"
        hudapp.CACHE_PATH = hudapp.CONFIG_DIR / "last_usage.json"
        with mock.patch.object(hudapp.Poller, "poll"):
            self.h = hudapp.Hud(Settings())
        self.h.poller.poll = lambda: None
        self.h.build_menu(QSystemTrayIcon())

    def tearDown(self):
        self.h.close()
        self.h.deleteLater()
        APP.processEvents()

    def texts(self):
        return " | ".join(self.h.segments())

    # --- mouse helpers: press at a point inside the pill, drag by (dx, dy) physical px
    def drag(self, local, dx, dy):
        l, t, _, _ = win32.rect(self.h.hwnd)
        dpr = self.h.devicePixelRatioF()
        pos = [l + round(local[0] * dpr), t + round(local[1] * dpr)]

        def ev(kind):
            return QMouseEvent(kind, QPointF(*local), QPointF(*pos), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)

        with mock.patch.object(self.h, "cursor", lambda: tuple(pos)):
            self.h.mousePressEvent(ev(QMouseEvent.MouseButtonPress))
            pos[0] += dx
            pos[1] += dy
            self.h.mouseMoveEvent(ev(QMouseEvent.MouseMove))
            self.h.mouseReleaseEvent(ev(QMouseEvent.MouseButtonRelease))

    def test_layout_text(self):
        self.h.on_usage(usage(27.8, 4800, 92.6))
        self.assertEqual(self.texts(), "28% used | Resets in 1h 20m | Week 93%")

    def test_last_minute_seconds_red(self):
        self.h.on_usage(usage(50, 42))
        self.assertEqual(self.h.segments()[1], "Resets in 42s")
        self.assertTrue(self.h.view()["urgent"])

    def test_size_never_changes_with_data(self):
        sizes = set()
        for state in (None, usage(0, 30000, 0), usage(100, 59, 100), usage(7, 3000, 45)):
            if state is None:
                self.h.usage = None
                self.h.on_error(FetchError("x", "login"))
            else:
                self.h.on_usage(state)
            sizes.add((self.h.width(), self.h.height()))
        self.assertEqual(len(sizes), 1, sizes)

    def test_never_moves_by_itself(self):
        APP.processEvents()
        before = win32.rect(self.h.hwnd)
        for _ in range(20):
            self.h.on_usage(usage(33, 4000))
            self.h.on_tick()
            self.h.keep_on_top()
            APP.processEvents()
        self.assertEqual(win32.rect(self.h.hwnd), before)

    def test_error_states(self):
        self.h.usage = None
        for kind, word in (("login", "Sign in"), ("offline", "Offline"), ("rate", "Waiting"), ("server", "No data")):
            self.h.on_error(FetchError("x", kind))
            self.assertIn(word, self.texts())

    def test_rate_backoff_keeps_old_numbers(self):
        self.h.on_usage(usage(33))
        t0 = time.time()
        self.h.on_error(FetchError("r", "rate"))
        self.assertGreaterEqual(self.h.next_poll - t0, 59)
        self.h.on_error(FetchError("r", "rate"))
        self.assertGreaterEqual(self.h.next_poll - t0, 119)
        for _ in range(6):
            self.h.on_error(FetchError("r", "rate"))
        self.assertLessEqual(self.h.next_poll - t0, 301)
        self.assertIn("33%", self.texts())

    def test_double_click_refreshes_even_during_backoff(self):
        calls = []
        self.h.poller.poll = lambda: calls.append(1)
        self.h.on_usage(usage(33))
        self.h.on_error(FetchError("r", "rate"))
        self.h.mouseDoubleClickEvent(None)
        self.assertEqual(len(calls), 1)
        self.assertIn("Refreshing", self.texts())
        self.h.mouseDoubleClickEvent(None)          # spam is ignored for 10 s
        self.assertEqual(len(calls), 1)
        self.h.on_usage(usage(34))
        self.assertNotIn("Refreshing", self.texts())
        self.assertIn("34%", self.texts())

    def test_move_by_dragging_middle(self):
        l0, t0, _, _ = win32.rect(self.h.hwnd)
        self.drag((self.h.width() / 2, self.h.height() / 2), -120, 40)
        l1, t1, _, _ = win32.rect(self.h.hwnd)
        wa = win32.work_area_at(l0, t0)
        self.assertEqual((l1, t1), (max(wa[0], l0 - 120), min(t0 + 40, wa[3] - (t1 - t1))))
        self.assertEqual((self.h.s.x, self.h.s.y), (l1, t1))
        self.assertEqual(self.h.s.scale, 1.0)

    def test_resize_from_bottom_right_keeps_top_left(self):
        self.drag((self.h.width() / 2, self.h.height() / 2), -300, 200)  # room to grow
        l0, t0, r0, _ = win32.rect(self.h.hwnd)
        self.drag((self.h.width() - 2, self.h.height() - 2), 80, 0)
        l1, t1, r1, _ = win32.rect(self.h.hwnd)
        self.assertGreater(self.h.s.scale, 1.0)
        self.assertEqual((l1, t1), (l0, t0))
        self.assertGreater(r1 - l1, r0 - l0)

    def test_resize_from_top_left_keeps_bottom_right(self):
        self.drag((self.h.width() / 2, self.h.height() / 2), -300, 200)
        _, _, r0, b0 = win32.rect(self.h.hwnd)
        self.drag((2, 2), 60, 0)      # drag the left edge right = smaller
        _, _, r1, b1 = win32.rect(self.h.hwnd)
        self.assertLess(self.h.s.scale, 1.0)
        self.assertEqual((r1, b1), (r0, b0))

    def test_resize_limits(self):
        self.drag((self.h.width() / 2, self.h.height() / 2), -600, 300)
        self.drag((self.h.width() - 2, self.h.height() - 2), 5000, 0)
        self.assertEqual(self.h.s.scale, MAX_SCALE)
        self.drag((self.h.width() - 2, self.h.height() - 2), -5000, 0)
        self.assertEqual(self.h.s.scale, MIN_SCALE)

    def test_stays_on_screen(self):
        self.h.s.x, self.h.s.y = 19000, 19000
        self.h.place()
        l, t, r, b = win32.rect(self.h.hwnd)
        wl, wt, wr, wb = win32.work_area_at(l, t)
        self.assertLessEqual(r, wr)
        self.assertLessEqual(b, wb)
        self.drag((self.h.width() / 2, self.h.height() / 2), 9000, 9000)
        l, t, r, b = win32.rect(self.h.hwnd)
        self.assertLessEqual(r, wr)
        self.assertLessEqual(b, wb)

    def test_reset(self):
        self.drag((self.h.width() - 2, self.h.height() - 2), -60, 0)
        self.h.reset_position()
        self.assertEqual(self.h.s.scale, 1.0)

    def test_corrupt_cache_ignored(self):
        hudapp.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        for junk in ("{", '{"at": "x", "usage": {}}', '{"at": 99999999999, "usage": {}}', '[]'):
            hudapp.CACHE_PATH.write_text(junk, encoding="utf-8")
            self.h.load_cache()
            self.assertIsNone(self.h.usage, junk)

    def test_menu_is_short(self):
        labels = [a.text() for a in self.h.menu.actions() if a.text()]
        self.assertEqual(labels, ["Refresh now", "Reset position and size", "Start with Windows", "Quit"])


if __name__ == "__main__":
    unittest.main()
