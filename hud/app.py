"""The overlay window, tray icon and timers."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QObject, Signal, QRectF, QPointF
from PySide6.QtGui import (QAction, QActionGroup, QColor, QFont, QFontMetricsF, QIcon,
                           QPainter, QPainterPath, QPen, QPixmap, QGuiApplication)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QToolTip, QWidget

from . import win32
from .core import (Settings, Usage, color_for, format_countdown, format_percent,
                   load_settings, parse_usage, save_settings, seconds_left, usage_to_json)
from .fetch import FetchError, fetch_usage

APP_NAME = "ClaudeUsageHUD"
CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
SETTINGS_PATH = CONFIG_DIR / "settings.json"
CACHE_PATH = CONFIG_DIR / "last_usage.json"

WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 0x1, 0x2, 0x4000
HK_LOCK, HK_WEEKLY, HK_HIDE = 1, 2, 3

TEXT = QColor(240, 240, 236)
MUTED = QColor(168, 168, 162)
RED_TEXT = "#F08A88"
DIVIDER = QColor(255, 255, 255, 30)
SEP = QColor(95, 94, 90)
BG = QColor(24, 24, 23, 215)
BORDER = QColor(255, 255, 255, 22)
TRACK = QColor(255, 255, 255, 36)


class Poller(QObject):
    """Fetches usage on a background thread and reports back through signals."""
    got = Signal(object)
    failed = Signal(object)

    def __init__(self):
        super().__init__()
        self._busy = threading.Lock()

    def poll(self):
        if not self._busy.acquire(blocking=False):
            return
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.got.emit(fetch_usage())
        except FetchError as e:
            self.failed.emit(e)
        except Exception as e:  # never let the thread die silently
            self.failed.emit(FetchError(str(e) or "Error", "server"))
        finally:
            self._busy.release()


class Hud(QWidget):
    def __init__(self, settings: Settings):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowDoesNotAcceptFocus)
        self.s = settings
        self.usage: Usage | None = None
        self.updated_at: float | None = None
        self.error: FetchError | None = None
        self.hidden_by_user = False
        self.claude = None
        self.claude_checked = 0.0
        self.drag = None
        self.next_poll = 0.0
        self.rate_hits = 0
        self.load_cache()

        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)

        self.poller = Poller()
        self.poller.got.connect(self.on_usage)
        self.poller.failed.connect(self.on_error)

        self.tick = QTimer(self, timeout=self.on_tick)        # countdown + polling clock
        self.tick.start(250)
        self.follow = QTimer(self, timeout=self.on_follow)    # docking
        self.follow.start(40)

        self.save_timer = QTimer(self, singleShot=True, interval=400,
                                 timeout=lambda: save_settings(SETTINGS_PATH, self.s))

        self.apply_style()
        self.show()
        self.hwnd = int(self.winId())
        win32.set_click_through(self.hwnd, self.s.locked)
        self.register_hotkeys()
        self.place_initial()
        self.poller.poll()

    # ------------------------------------------------------------ settings
    def changed(self):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        self.save_timer.start()

    def apply_style(self):
        families = ["Segoe UI Variable Text", "Segoe UI"]
        self.font_main = QFont(families)
        self.font_main.setPixelSize(round(14 * self.s.scale))
        self.font_main.setWeight(QFont.DemiBold)
        self.font_sub = QFont(families)
        self.font_sub.setPixelSize(round(12 * self.s.scale))
        for f in (self.font_main, self.font_sub):
            f.setFeature(QFont.Tag("tnum"), 1)  # equal-width digits, so numbers don't wobble
        self.setWindowOpacity(self.s.opacity)
        self.relayout()

    # ------------------------------------------------------------ data
    def load_cache(self):
        import json
        try:
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            self.usage = parse_usage(data["usage"])
            self.updated_at = float(data["at"])
            if not (0 < self.updated_at <= time.time()):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            self.usage, self.updated_at = None, None

    def save_cache(self):
        import json
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CACHE_PATH.write_text(json.dumps({"at": self.updated_at, "usage": usage_to_json(self.usage)}),
                                  encoding="utf-8")
        except OSError:
            pass

    def on_usage(self, usage: Usage):
        self.usage, self.error, self.updated_at = usage, None, time.time()
        self.rate_hits = 0
        self.next_poll = time.time() + self.s.refresh_seconds
        self.save_cache()
        self.relayout()
        self.tray_refresh()

    def on_error(self, err: FetchError):
        self.error = err
        if err.kind == "rate":
            self.rate_hits += 1
            wait = max(err.retry_after or 0, min(300, 60 * 2 ** (self.rate_hits - 1)))
        else:
            wait = 30 if err.kind == "login" else max(15, self.s.refresh_seconds)
        self.next_poll = time.time() + wait
        self.relayout()
        self.tray_refresh()

    def stale(self) -> bool:
        return self.updated_at is None or time.time() - self.updated_at > max(60, 3 * self.s.refresh_seconds)

    def on_tick(self):
        now = time.time()
        if now >= self.next_poll:
            self.next_poll = now + self.s.refresh_seconds
            self.poller.poll()
        # When the session timer runs out, ask again a moment later for the fresh window.
        if self.usage and self.usage.session.resets_at:
            left = seconds_left(self.usage.session.resets_at)
            if left == 0 and self.next_poll - now > 3:
                self.next_poll = now + 3
        self.update()

    # ------------------------------------------------------------ layout
    def view(self):
        """What to draw: {main, sub, week, pct, week_pct, urgent}."""
        if self.usage is None:
            if self.error is None:
                return dict(main="Loading", sub="Fetching usage", week=None, pct=None, week_pct=None, urgent=False)
            main, sub = {"login": ("Sign in", "Open Claude Code"), "offline": ("Offline", "Retrying soon"),
                         "rate": ("Waiting", "Server asked to slow down")}.get(self.error.kind, ("No data", "Retrying soon"))
            return dict(main=main, sub=sub, week=None, pct=None, week_pct=None, urgent=False)
        u = self.usage
        secs = seconds_left(u.session.resets_at)
        sub = "No active session" if secs is None else f"Resets in {format_countdown(secs)}"
        return dict(main=f"{format_percent(u.session.percent)} used", sub=sub,
                    week=format_percent(u.weekly.percent) if self.s.show_weekly else None,
                    pct=u.session.percent, week_pct=u.weekly.percent,
                    urgent=secs is not None and secs < 60)

    def segments(self):
        """Plain text of the pill, left to right (used by tests and the tray)."""
        v = self.view()
        return [t for t in (v["main"], v["sub"], ("Week " + v["week"]) if v["week"] else None) if t]

    def relayout(self):
        k = self.s.scale
        self.pad = 12 * k
        self.ring = 30 * k
        self.gap = 10 * k
        main = QFontMetricsF(self.font_main)
        sub = QFontMetricsF(self.font_sub)
        # Reserve room for the widest values so the pill never jitters.
        text_w = max(main.horizontalAdvance("100% used"), sub.horizontalAdvance("Resets in 4h 59m"),
                     sub.horizontalAdvance("Server asked to slow down") if self.usage is None else 0)
        self.text_w = text_w
        self.week_w = 0
        if self.s.show_weekly and self.usage is not None:
            self.week_w = max(sub.horizontalAdvance("Week"), main.horizontalAdvance("100%")) + 2 * self.gap + 1
        width = self.pad + self.ring + self.gap + text_w + self.week_w + self.pad
        height = max(self.ring, main.height() + sub.height() + 1 * k) + 2 * 8 * k
        self.setFixedSize(int(width + 1), int(height + 1))
        self.update()

    def paintEvent(self, _):
        k = self.s.scale
        v = self.view()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = 10 * k
        path = QPainterPath()
        path.addRoundedRect(r, radius, radius)
        p.fillPath(path, BG)
        p.setPen(QPen(BORDER, 1))
        p.drawPath(path)

        dim = self.usage is not None and self.stale()

        def col(c, a=255):
            c = QColor(c)
            c.setAlpha(min(a, 120) if dim else a)
            return c

        # Ring
        cy = r.center().y()
        ring = QRectF(r.left() + self.pad, cy - self.ring / 2, self.ring, self.ring)
        w_ = 3.2 * k
        ring_in = ring.adjusted(w_ / 2, w_ / 2, -w_ / 2, -w_ / 2)
        p.setPen(QPen(TRACK, w_))
        p.drawEllipse(ring_in)
        if v["pct"] is not None and v["pct"] > 0:
            pen = QPen(col(color_for(v["pct"])), w_)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.drawArc(ring_in, 90 * 16, -int(360 * 16 * v["pct"] / 100))

        # Session text
        main = QFontMetricsF(self.font_main)
        sub = QFontMetricsF(self.font_sub)
        x = ring.right() + self.gap
        block = main.height() + sub.height() + 1 * k
        top = cy - block / 2
        p.setFont(self.font_main)
        p.setPen(col(TEXT))
        p.drawText(QPointF(x, top + main.ascent()), v["main"])
        p.setFont(self.font_sub)
        p.setPen(col(QColor(RED_TEXT) if v["urgent"] else MUTED))
        p.drawText(QPointF(x, top + main.height() + 1 * k + sub.ascent()), v["sub"])

        # Weekly column
        if v["week"] and self.week_w:
            dx = x + self.text_w + self.gap
            p.setPen(QPen(DIVIDER, 1))
            p.drawLine(QPointF(dx, r.top() + 9 * k), QPointF(dx, r.bottom() - 9 * k))
            wx = dx + self.gap
            p.setFont(self.font_sub)
            p.setPen(col(MUTED))
            p.drawText(QPointF(wx, top + sub.ascent()), "Week")
            p.setFont(self.font_main)
            p.setPen(col(color_for(v["week_pct"]) if (v["week_pct"] or 0) >= 60 else TEXT))
            p.drawText(QPointF(wx, top + sub.height() + 1 * k + main.ascent()), v["week"])
        p.end()

    # ------------------------------------------------------------ position
    def size_px(self):
        dpr = self.devicePixelRatioF()
        return round(self.width() * dpr), round(self.height() * dpr)

    def place_initial(self):
        if self.s.dock:
            self.on_follow(force=True)
        else:
            self.place_free()

    def place_free(self):
        wpx, hpx = self.size_px()
        if self.s.free_x < 0 or self.s.free_y < 0:
            l, t, r, b = win32.work_area_at(0, 0)
            self.s.free_x, self.s.free_y = r - wpx - 16, t + 16
        x, y = self.clamp_to_screen(self.s.free_x, self.s.free_y)
        win32.move(self.hwnd, x, y)
        if not self.hidden_by_user:
            self.setVisible(True)

    def clamp_to_screen(self, x, y):
        wpx, hpx = self.size_px()
        l, t, r, b = win32.work_area_at(x + wpx // 2, y + hpx // 2)
        return max(l, min(x, r - wpx)), max(t, min(y, b - hpx))

    def on_follow(self, force=False):
        if self.drag is not None:
            return
        if self.hidden_by_user:
            self.setVisible(False)
            return
        if not self.s.dock:
            if not self.isVisible():
                self.setVisible(True)
            if self.s.only_when_active and not (win32.claude_is_foreground() or self.underMouse()):
                self.setVisible(False)
            return
        now = time.time()
        if self.claude is None or not win32.usable(self.claude) or now - self.claude_checked > 1.5:
            self.claude = win32.find_claude_window(self.claude)
            self.claude_checked = now
        if self.claude is None:
            self.setVisible(False)
            return
        cr = win32.rect(self.claude)
        if cr is None:
            self.claude = None
            return
        wpx, hpx = self.size_px()
        dpr = self.devicePixelRatioF()
        left, top, right = cr[0], cr[1], cr[2]
        if win32.user32.IsZoomed(self.claude):
            # Maximised windows hang a few pixels past the screen edge; use the visible edges.
            wl, wt, wr, _ = win32.work_area_at((cr[0] + cr[2]) // 2, (cr[1] + cr[3]) // 2)
            left, top, right = max(left, wl), max(top, wt), min(right, wr)
        x = right - round(self.s.dock_offset_right * dpr) - wpx
        y = top + round(self.s.dock_offset_top * dpr)
        x = max(left, min(x, right - wpx))
        self.dock_base = (left, top, right)
        visible = not win32.covered(self.claude, (x, y, x + wpx, y + hpx), self.hwnd)
        if self.s.only_when_active and not win32.claude_is_foreground():
            visible = False
        if visible:
            win32.move(self.hwnd, x, y)
        if visible != self.isVisible():
            self.setVisible(visible)
            if visible:
                win32.set_click_through(self.hwnd, self.s.locked)

    # ------------------------------------------------------------ mouse
    def cursor(self):
        pt = w.POINT()
        win32.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and not self.s.locked:
            r = win32.rect(self.hwnd)
            cx, cy = self.cursor()
            self.drag = (cx - r[0], cy - r[1])
        elif e.button() == Qt.RightButton:
            self.menu.popup(e.globalPosition().toPoint())

    def mouseMoveEvent(self, e):
        if self.drag is not None:
            cx, cy = self.cursor()
            win32.move(self.hwnd, cx - self.drag[0], cy - self.drag[1])
        else:
            self.show_tip(e.globalPosition().toPoint())

    def mouseReleaseEvent(self, e):
        if self.drag is None:
            return
        self.drag = None
        l, t, _, _ = win32.rect(self.hwnd)
        if self.s.dock and self.claude and getattr(self, "dock_base", None):
            left, top, right = self.dock_base
            dpr = self.devicePixelRatioF()
            wpx, _ = self.size_px()
            self.s.dock_offset_right = max(0, min(3000, round((right - (l + wpx)) / dpr)))
            self.s.dock_offset_top = max(-100, min(300, round((t - top) / dpr)))
        else:
            self.s.free_x, self.s.free_y = self.clamp_to_screen(l, t)
            win32.move(self.hwnd, self.s.free_x, self.s.free_y)
        self.changed()

    def mouseDoubleClickEvent(self, e):
        self.refresh_now()

    def wheelEvent(self, e):
        # Plain scrolling is ignored so scrolling the page underneath can't change anything.
        mods = e.modifiers()
        if not mods & Qt.ControlModifier:
            e.ignore()
            return
        step = 1 if e.angleDelta().y() > 0 else -1
        if mods & Qt.ShiftModifier:
            self.set_scale(round(self.s.scale + 0.1 * step, 2))
        else:
            self.set_opacity(round(self.s.opacity + 0.05 * step, 2))

    def show_tip(self, pos):
        if self.usage is None:
            text = self.error.args[0] if self.error else "Fetching usage…"
        else:
            def line(name, win):
                pct = "unknown" if win.percent is None else f"{win.percent:.1f}%"
                when = win.resets_at.astimezone().strftime("%a %I:%M %p").replace(" 0", " ") if win.resets_at else "–"
                return f"{name}: {pct}  ·  resets {when}"
            ago = int(time.time() - self.updated_at) if self.updated_at else 0
            text = "\n".join([line("Session (5h)", self.usage.session), line("Weekly", self.usage.weekly),
                              f"Updated {ago}s ago" + (f"  ·  {self.error.args[0]}" if self.error else ""),
                              "Drag to move · Ctrl+scroll: opacity · Ctrl+Shift+scroll: size"])
        QToolTip.showText(pos, text, self)

    # ------------------------------------------------------------ actions
    def set_scale(self, v):
        self.s.scale = max(0.8, min(2.0, v))
        self.apply_style()
        self.changed()
        self.sync_menu()

    def set_opacity(self, v):
        self.s.opacity = max(0.5, min(1.0, v))
        self.setWindowOpacity(self.s.opacity)
        self.changed()
        self.sync_menu()

    def refresh_now(self):
        # Respect an active rate-limit backoff; otherwise poll right away.
        if not (self.error and self.error.kind == "rate"):
            self.next_poll = 0

    def toggle(self, key):
        setattr(self.s, key, not getattr(self.s, key))
        if key == "locked":
            win32.set_click_through(self.hwnd, self.s.locked)
            if hasattr(self, "tray"):
                self.tray.showMessage("Claude usage HUD",
                                      "Locked. Clicks pass through. Press Ctrl+Alt+L to unlock." if self.s.locked
                                      else "Unlocked. Drag to move it.", QSystemTrayIcon.Information, 2500)
        if key == "show_weekly":
            self.relayout()
        if key == "dock":
            self.place_initial()
        self.changed()
        self.sync_menu()

    def reset_position(self):
        d = Settings()
        self.s.dock_offset_right, self.s.dock_offset_top = d.dock_offset_right, d.dock_offset_top
        self.s.free_x = self.s.free_y = -1
        self.place_initial()
        self.changed()

    # ------------------------------------------------------------ hotkeys
    def register_hotkeys(self):
        mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
        for hid, key in ((HK_LOCK, ord("L")), (HK_WEEKLY, ord("W")), (HK_HIDE, ord("H"))):
            win32.user32.RegisterHotKey(self.hwnd, hid, mods, key)

    def nativeEvent(self, event_type, message):
        if event_type == b"windows_generic_MSG":
            msg = w.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY:
                if msg.wParam == HK_LOCK:
                    self.toggle("locked")
                elif msg.wParam == HK_WEEKLY:
                    self.toggle("show_weekly")
                elif msg.wParam == HK_HIDE:
                    self.hidden_by_user = not self.hidden_by_user
                    self.sync_menu()
                return True, 0
        return False, 0

    # ------------------------------------------------------------ menu + tray
    def build_menu(self, tray: QSystemTrayIcon):
        self.tray = tray
        m = QMenu()
        self.acts = {}

        def check(label, key, tip=""):
            a = QAction(label, m, checkable=True)
            a.triggered.connect(lambda _=False, k=key: self.toggle(k))
            if tip:
                a.setToolTip(tip)
            m.addAction(a)
            self.acts[key] = a

        self.act_hidden = QAction("Hide overlay\tCtrl+Alt+H", m, checkable=True)
        self.act_hidden.triggered.connect(self.toggle_hidden)
        m.addAction(self.act_hidden)
        m.addSeparator()
        check("Show weekly usage\tCtrl+Alt+W", "show_weekly")
        check("Dock to Claude window", "dock")
        check("Only while Claude is focused", "only_when_active")
        check("Lock (click-through)\tCtrl+Alt+L", "locked")
        m.addSeparator()

        self.size_group = self.submenu(m, "Size", [(f"{int(v*100)}%", v) for v in (0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)], self.set_scale)
        self.op_group = self.submenu(m, "Opacity", [(f"{int(v*100)}%", v) for v in (0.6, 0.7, 0.8, 0.9, 1.0)], self.set_opacity)
        self.rate_group = self.submenu(m, "Refresh every", [(f"{v} s", v) for v in (15, 30, 60, 120)], self.set_rate)
        m.addSeparator()
        m.addAction("Refresh now", self.refresh_now)
        m.addAction("Reset position", self.reset_position)
        self.act_startup = QAction("Start with Windows", m, checkable=True)
        self.act_startup.triggered.connect(self.set_startup)
        m.addAction(self.act_startup)
        m.addSeparator()
        m.addAction("Quit", QApplication.instance().quit)
        self.menu = m
        tray.setContextMenu(m)
        tray.activated.connect(lambda reason: self.refresh_now() if reason == QSystemTrayIcon.Trigger else None)
        self.sync_menu()

    def submenu(self, parent, title, options, fn):
        sub = parent.addMenu(title)
        group = QActionGroup(sub)
        for label, value in options:
            a = QAction(label, sub, checkable=True)
            a.setData(value)
            a.triggered.connect(lambda _=False, v=value: fn(v))
            group.addAction(a)
            sub.addAction(a)
        return group

    def set_rate(self, v):
        self.s.refresh_seconds = max(10, min(300, int(v)))
        self.next_poll = min(self.next_poll, time.time() + self.s.refresh_seconds)
        self.changed()
        self.sync_menu()

    def toggle_hidden(self):
        self.hidden_by_user = not self.hidden_by_user
        self.sync_menu()

    def sync_menu(self):
        if not hasattr(self, "acts"):
            return
        for key, a in self.acts.items():
            a.setChecked(bool(getattr(self.s, key)))
        self.act_hidden.setChecked(self.hidden_by_user)
        self.act_startup.setChecked(startup_enabled())
        for group, value in ((self.size_group, self.s.scale), (self.op_group, self.s.opacity),
                             (self.rate_group, self.s.refresh_seconds)):
            best = min(group.actions(), key=lambda a: abs(a.data() - value))
            for a in group.actions():
                a.setChecked(a is best and abs(a.data() - value) < 0.026)

    def set_startup(self, on):
        set_startup(on)
        self.sync_menu()

    def tray_refresh(self):
        if not hasattr(self, "tray"):
            return
        pct = self.usage.session.percent if self.usage else None
        pm = QPixmap(32, 32)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(255, 255, 255, 60), 4))
        p.drawEllipse(4, 4, 24, 24)
        if pct is not None:
            pen = QPen(QColor(color_for(pct)), 4)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.drawArc(4, 4, 24, 24, 90 * 16, -int(360 * 16 * pct / 100))
        p.end()
        self.tray.setIcon(QIcon(pm))
        if self.usage:
            self.tray.setToolTip(f"Claude usage: {format_percent(pct)} session, "
                                 f"{format_percent(self.usage.weekly.percent)} weekly")
        else:
            self.tray.setToolTip("Claude usage: " + (self.error.args[0] if self.error else "loading"))


# ---------------------------------------------------------------- startup (HKCU Run key)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _launch_command() -> str:
    pyw = Path(sys.executable).with_name("pythonw.exe")
    exe = pyw if pyw.exists() else Path(sys.executable)
    script = Path(__file__).resolve().parent.parent / "claude_usage_hud.pyw"
    return f'"{exe}" "{script}"'


def startup_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def set_startup(on: bool) -> None:
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, _launch_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


def main():
    # One copy at a time.
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW(None, False, "Local\\ClaudeUsageHUD")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return 0
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    hud = Hud(load_settings(SETTINGS_PATH))
    tray = QSystemTrayIcon()
    hud.build_menu(tray)
    hud.tray_refresh()
    tray.show()
    app.aboutToQuit.connect(lambda: save_settings(SETTINGS_PATH, hud.s))
    return app.exec()
