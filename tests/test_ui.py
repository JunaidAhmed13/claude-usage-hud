"""Drives the real overlay window with fake data (needs a Windows desktop session)."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["APPDATA"] = tempfile.mkdtemp()  # keep the user's real settings untouched

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication

from hud import app as hudapp, win32
from hud.core import Settings, Usage, Window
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
            self.h = hudapp.Hud(Settings(dock=False))
        self.h.poller.poll = lambda: None
        from PySide6.QtWidgets import QSystemTrayIcon
        self.h.build_menu(QSystemTrayIcon())

    def tearDown(self):
        for hid in (1, 2, 3):
            win32.user32.UnregisterHotKey(self.h.hwnd, hid)
        self.h.close()
        self.h.deleteLater()
        APP.processEvents()

    def texts(self):
        return " | ".join(self.h.segments())

    def test_layout_text(self):
        self.h.on_usage(usage(27.8, 4800, 92.6))
        self.assertEqual(self.texts(), "28% used | Resets in 1h 20m | Week 93%")
        self.h.toggle("show_weekly")
        self.assertEqual(self.texts(), "28% used | Resets in 1h 20m")

    def test_last_minute_seconds_red(self):
        self.h.on_usage(usage(50, 42))
        self.assertEqual(self.h.segments()[1], "Resets in 42s")
        self.assertTrue(self.h.view()["urgent"])

    def test_weekly_toggle_resizes_and_keeps_width_stable(self):
        self.h.on_usage(usage(5, 30000))
        wide = self.h.width()
        self.h.on_usage(usage(100, 59))
        self.assertEqual(self.h.width(), wide)     # no jitter between values
        self.h.toggle("show_weekly")
        self.assertLess(self.h.width(), wide)

    def test_error_states(self):
        self.h.usage = None
        for kind, word in (("login", "Sign in"), ("offline", "Offline"), ("rate", "Waiting"), ("server", "No data")):
            self.h.on_error(FetchError("x", kind))
            self.assertIn(word, self.texts())

    def test_rate_backoff_keeps_old_numbers(self):
        self.h.on_usage(usage(33))
        import time
        t0 = time.time()
        self.h.on_error(FetchError("r", "rate"))
        self.assertGreaterEqual(self.h.next_poll - t0, 59)
        self.h.on_error(FetchError("r", "rate"))
        self.assertGreaterEqual(self.h.next_poll - t0, 119)
        for _ in range(6):
            self.h.on_error(FetchError("r", "rate"))
        self.assertLessEqual(self.h.next_poll - t0, 301)
        self.assertIn("33%", self.texts())
        self.h.refresh_now()
        self.assertGreater(self.h.next_poll, t0)   # refresh_now doesn't break backoff

    def test_wheel_and_clamps(self):
        def wheel(dy, mods=Qt.NoModifier):
            ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, dy), Qt.NoButton, mods,
                             Qt.NoScrollPhase, False)
            self.h.wheelEvent(ev)
        before = (self.h.s.opacity, self.h.s.scale)
        for _ in range(30):
            wheel(-120)                        # plain scroll must change nothing
        self.assertEqual((self.h.s.opacity, self.h.s.scale), before)
        for _ in range(30):
            wheel(120, Qt.ControlModifier)
        self.assertEqual(self.h.s.opacity, 1.0)
        for _ in range(30):
            wheel(-120, Qt.ControlModifier)
        self.assertEqual(self.h.s.opacity, 0.5)
        both = Qt.ControlModifier | Qt.ShiftModifier
        for _ in range(30):
            wheel(120, both)
        self.assertEqual(self.h.s.scale, 2.0)
        big = self.h.height()
        for _ in range(30):
            wheel(-120, both)
        self.assertEqual(self.h.s.scale, 0.8)
        self.assertLess(self.h.height(), big)

    def test_claude_window_choice_is_sticky(self):
        first = win32.find_claude_window()
        if first is None:
            self.skipTest("Claude desktop window not open")
        for _ in range(50):
            self.assertEqual(win32.find_claude_window(first), first)

    def test_lock_sets_click_through(self):
        self.h.toggle("locked")
        ex = win32.user32.GetWindowLongPtrW(self.h.hwnd, win32.GWL_EXSTYLE)
        self.assertTrue(ex & win32.WS_EX_TRANSPARENT)
        self.h.toggle("locked")
        ex = win32.user32.GetWindowLongPtrW(self.h.hwnd, win32.GWL_EXSTYLE)
        self.assertFalse(ex & win32.WS_EX_TRANSPARENT)

    def test_hotkey_message(self):
        import ctypes.wintypes as w, ctypes
        msg = w.MSG()
        msg.message = hudapp.WM_HOTKEY
        before = self.h.s.show_weekly
        msg.wParam = hudapp.HK_WEEKLY
        self.h.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))
        self.assertNotEqual(self.h.s.show_weekly, before)
        msg.wParam = hudapp.HK_HIDE
        self.h.nativeEvent(b"windows_generic_MSG", ctypes.addressof(msg))
        self.assertTrue(self.h.hidden_by_user)
        self.assertTrue(self.h.act_hidden.isChecked())

    def test_free_position_clamped_on_screen(self):
        self.h.s.free_x, self.h.s.free_y = 19000, 19000
        self.h.place_free()
        l, t, r, b = win32.rect(self.h.hwnd)
        wl, wt, wr, wb = win32.work_area_at(l, t)
        self.assertLessEqual(r, wr)
        self.assertLessEqual(b, wb)

    def test_corrupt_cache_ignored(self):
        hudapp.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        for junk in ("{", '{"at": "x", "usage": {}}', '{"at": 99999999999, "usage": {}}', '[]'):
            hudapp.CACHE_PATH.write_text(junk, encoding="utf-8")
            self.h.load_cache()
            self.assertIsNone(self.h.usage, junk)

    def test_menu_matches_settings(self):
        self.h.set_scale(1.25)
        checked = [a.text() for a in self.h.size_group.actions() if a.isChecked()]
        self.assertEqual(checked, ["125%"])
        self.h.set_rate(7)
        self.assertEqual(self.h.s.refresh_seconds, 10)


    @unittest.skipUnless(win32.find_claude_window(), "Claude desktop window not open")
    @mock.patch.object(win32, "covered", lambda *a: False)
    def test_dock_drag_saves_offset(self):
        from PySide6.QtGui import QMouseEvent
        self.h.s.dock = True
        self.h.claude_checked = 0
        self.h.on_follow()
        if not self.h.isVisible():
            self.skipTest("dock spot is covered by another window")
        l0, t0, _, _ = win32.rect(self.h.hwnd)
        pos = [l0 + 5, t0 + 5]
        def ev(kind, btn):
            return QMouseEvent(kind, QPointF(5, 5), QPointF(*pos), btn, btn, Qt.NoModifier)
        with mock.patch.object(self.h, "cursor", lambda: tuple(pos)):
            self.h.mousePressEvent(ev(QMouseEvent.MouseButtonPress, Qt.LeftButton))
            pos[0] -= 100
            pos[1] += 4
            self.h.mouseMoveEvent(ev(QMouseEvent.MouseMove, Qt.LeftButton))
            self.h.mouseReleaseEvent(ev(QMouseEvent.MouseButtonRelease, Qt.LeftButton))
        dpr = self.h.devicePixelRatioF()
        self.assertAlmostEqual(self.h.s.dock_offset_right, Settings().dock_offset_right + round(100 / dpr), delta=1)
        self.assertAlmostEqual(self.h.s.dock_offset_top, Settings().dock_offset_top + round(4 / dpr), delta=1)
        self.h.on_follow()  # following again must keep the dragged spot
        l1, t1, _, _ = win32.rect(self.h.hwnd)
        self.assertAlmostEqual(l1, l0 - 100, delta=2)


if __name__ == "__main__":
    unittest.main()
