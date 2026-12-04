"""The overlay window and tray icon.

The pill is a small always-on-top window, like picture-in-picture. It stays exactly
where you leave it: drag the middle to move it, drag a corner to resize it.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import json
import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QObject, Signal, QRectF, QPointF
from PySide6.QtGui import (QAction, QColor, QFont, QFontMetricsF, QIcon, QPainter,
                           QPainterPath, QPen, QPixmap, QGuiApplication)
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon, QToolTip, QWidget

from . import win32
from .core import (MAX_SCALE, MIN_SCALE, Settings, Usage, color_for, format_countdown,
                   format_percent, load_settings, parse_usage, save_settings, seconds_left,
                   usage_to_json)
from .fetch import FetchError, fetch_usage

APP_NAME = "ClaudeUsageHUD"
CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
SETTINGS_PATH = CONFIG_DIR / "settings.json"
CACHE_PATH = CONFIG_DIR / "last_usage.json"

TEXT = QColor(240, 240, 236)
MUTED = QColor(168, 168, 162)
RED_TEXT = "#F08A88"
DIVIDER = QColor(255, 255, 255, 30)
BG = QColor(24, 24, 23, 225)
BORDER = QColor(255, 255, 255, 24)
BORDER_HOVER = QColor(255, 255, 255, 60)
TRACK = QColor(255, 255, 255, 36)

GRIP = 12  # logical px from a corner that counts as "resize"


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
        self.next_poll = 0.0
        self.rate_hits = 0
        self.action = None      # ("move", ...) or ("resize", ...) while the mouse is held
        self.hover = False
        self.refreshing = False   # a manual refresh is in flight
        self.last_manual = 0.0
        self.load_cache()

        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)

        self.poller = Poller()
        self.poller.got.connect(self.on_usage)
        self.poller.failed.connect(self.on_error)

        self.tick = QTimer(self, timeout=self.on_tick)    # countdown + polling clock
        self.tick.start(500)
        self.topmost = QTimer(self, timeout=self.keep_on_top)
        self.topmost.start(2000)
        self.save_timer = QTimer(self, singleShot=True, interval=400,
                                 timeout=lambda: save_settings(SETTINGS_PATH, self.s))

        self.apply_style()
        self.show()
        self.hwnd = int(self.winId())
        win32.set_click_through(self.hwnd, False)
        self.place()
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
        self.relayout()

    # ------------------------------------------------------------ data
    def load_cache(self):
        try:
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            self.usage = parse_usage(data["usage"])
            self.updated_at = float(data["at"])
            if not (0 < self.updated_at <= time.time()):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            self.usage, self.updated_at = None, None

    def save_cache(self):
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            CACHE_PATH.write_text(json.dumps({"at": self.updated_at, "usage": usage_to_json(self.usage)}),
                                  encoding="utf-8")
        except OSError:
            pass

    def on_usage(self, usage: Usage):
        self.refreshing = False
        self.usage, self.error, self.updated_at = usage, None, time.time()
        self.rate_hits = 0
        self.next_poll = time.time() + self.s.refresh_seconds
        self.save_cache()
        self.relayout()
        self.tray_refresh()

    def on_error(self, err: FetchError):
        self.refreshing = False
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
        return self.updated_at is None or time.time() - self.updated_at > max(90, 3 * self.s.refresh_seconds)

    def on_tick(self):
        now = time.time()
        if now >= self.next_poll:
            self.next_poll = now + self.s.refresh_seconds
            self.poller.poll()
        # When the session timer runs out, ask again a moment later for the fresh window.
        if self.usage and self.usage.session.resets_at:
            if seconds_left(self.usage.session.resets_at) == 0 and self.next_poll - now > 3:
                self.next_poll = now + 3
        self.update()

    def refresh_now(self):
        """Manual refresh (double-click or menu). Works even during a backoff, but at most every 10 s."""
        now = time.time()
        if now - self.last_manual < 10:
            return
        self.last_manual = now
        self.refreshing = True
        self.next_poll = now + self.s.refresh_seconds
        self.poller.poll()
        self.update()

    # ------------------------------------------------------------ drawing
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
        if self.refreshing:
            sub = "Refreshing…"
        return dict(main=f"{format_percent(u.session.percent)} used", sub=sub,
                    week=format_percent(u.weekly.percent), pct=u.session.percent,
                    week_pct=u.weekly.percent, urgent=secs is not None and secs < 60)

    def segments(self):
        """Plain text of the pill, left to right (used by tests)."""
        v = self.view()
        return [t for t in (v["main"], v["sub"], ("Week " + v["week"]) if v["week"] else None) if t]

    def relayout(self):
        """Size depends only on scale (never on the numbers), so the pill never changes size by itself."""
        k = self.s.scale
        self.pad = 12 * k
        self.ring = 30 * k
        self.gap = 10 * k
        main = QFontMetricsF(self.font_main)
        sub = QFontMetricsF(self.font_sub)
        self.text_w = max(main.horizontalAdvance("100% used"), sub.horizontalAdvance("Resets in 4h 59m"),
                          sub.horizontalAdvance("Open Claude Code"))
        self.week_w = max(sub.horizontalAdvance("Week"), main.horizontalAdvance("100%")) + 2 * self.gap + 1
        width = self.pad + self.ring + self.gap + self.text_w + self.week_w + self.pad
        height = max(self.ring, main.height() + sub.height() + 1 * k) + 2 * 8 * k
        size = (int(width + 1), int(height + 1))
        if (self.width(), self.height()) != size or self.minimumWidth() != size[0]:
            self.setFixedSize(*size)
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
        p.setPen(QPen(BORDER_HOVER if self.hover or self.action else BORDER, 1))
        p.drawPath(path)

        dim = self.usage is not None and self.stale()

        def col(c):
            return QColor(c)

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
        top = cy - (main.height() + sub.height() + 1 * k) / 2
        p.setFont(self.font_main)
        p.setPen(col(TEXT))
        p.drawText(QPointF(x, top + main.ascent()), v["main"])
        p.setFont(self.font_sub)
        p.setPen(col(QColor(RED_TEXT) if v["urgent"] else MUTED))
        p.drawText(QPointF(x, top + main.height() + 1 * k + sub.ascent()), v["sub"])

        # Weekly column
        if v["week"]:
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

        # Old data (server busy or offline): a small yellow dot instead of fading the numbers.
        if dim:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#F2C531"))
            d = 5 * k
            p.drawEllipse(QRectF(r.right() - 7 * k - d / 2, r.top() + 7 * k - d / 2, d, d))

        # Corner grips, only while hovering
        if self.hover or self.action:
            p.setPen(QPen(QColor(255, 255, 255, 90), 1.4 * k))
            g = 5 * k
            for cx, cy2, sx, sy in ((r.left() + 4 * k, r.top() + 4 * k, 1, 1), (r.right() - 4 * k, r.top() + 4 * k, -1, 1),
                                    (r.left() + 4 * k, r.bottom() - 4 * k, 1, -1), (r.right() - 4 * k, r.bottom() - 4 * k, -1, -1)):
                p.drawLine(QPointF(cx, cy2), QPointF(cx + sx * g, cy2))
                p.drawLine(QPointF(cx, cy2), QPointF(cx, cy2 + sy * g))
        p.end()

    # ------------------------------------------------------------ position
    def size_px(self):
        dpr = self.devicePixelRatioF()
        return round(self.width() * dpr), round(self.height() * dpr)

    def place(self):
        wpx, hpx = self.size_px()
        if self.s.x < 0 or self.s.y < 0:
            l, t, r, b = win32.work_area_at(0, 0)
            self.s.x, self.s.y = r - wpx - 24, t + 72  # just under a maximised window's title bar
        self.s.x, self.s.y = self.clamp_to_screen(self.s.x, self.s.y)
        win32.move(self.hwnd, self.s.x, self.s.y)

    def clamp_to_screen(self, x, y):
        wpx, hpx = self.size_px()
        l, t, r, b = win32.work_area_at(x + wpx // 2, y + hpx // 2)
        return max(l, min(x, r - wpx)), max(t, min(y, b - hpx))

    def keep_on_top(self):
        # Some apps push themselves above "topmost" windows; reassert without moving.
        if self.action is None:
            win32.user32.SetWindowPos(self.hwnd, win32.HWND_TOPMOST, 0, 0, 0, 0,
                                      0x1 | 0x2 | win32.SWP_NOACTIVATE)  # NOSIZE | NOMOVE

    def reset_position(self):
        self.s.x = self.s.y = -1
        self.s.scale = 1.0
        self.apply_style()
        self.place()
        self.changed()

    # ------------------------------------------------------------ mouse
    def cursor(self):
        pt = w.POINT()
        win32.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def corner_at(self, pos):
        """Which corner the point is in: (sx, sy) with -1 = left/top, 1 = right/bottom, or None."""
        g = GRIP * min(1.0, self.s.scale)
        x, y = pos.x(), pos.y()
        sx = -1 if x <= g else 1 if x >= self.width() - g else 0
        sy = -1 if y <= g else 1 if y >= self.height() - g else 0
        return (sx, sy) if sx and sy else None

    def update_cursor(self, corner):
        if corner is None:
            self.setCursor(Qt.SizeAllCursor)
        elif corner[0] == corner[1]:
            self.setCursor(Qt.SizeFDiagCursor)
        else:
            self.setCursor(Qt.SizeBDiagCursor)

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            self.menu.popup(e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        QToolTip.hideText()
        cx, cy = self.cursor()
        l, t, r, b = win32.rect(self.hwnd)
        corner = self.corner_at(e.position())
        if corner:
            # The opposite corner stays put while resizing.
            anchor = (l if corner[0] > 0 else r, t if corner[1] > 0 else b)
            self.action = ("resize", corner, anchor, cx, r - l, self.s.scale)
        else:
            self.action = ("move", cx - l, cy - t)

    def mouseMoveEvent(self, e):
        if self.action is None:
            self.update_cursor(self.corner_at(e.position()))
            return
        cx, cy = self.cursor()
        if self.action[0] == "move":
            _, ox, oy = self.action
            win32.move(self.hwnd, cx - ox, cy - oy)
            return
        _, corner, anchor, start_x, start_w, start_scale = self.action
        new_w = start_w + (cx - start_x) * corner[0]
        scale = max(MIN_SCALE, min(MAX_SCALE, round(start_scale * new_w / max(1, start_w), 2)))
        if scale != self.s.scale:
            self.s.scale = scale
            self.apply_style()
        l, t, r, b = win32.rect(self.hwnd)   # real size after the resize, no rounding guesses
        wpx, hpx = r - l, b - t
        x = anchor[0] if corner[0] > 0 else anchor[0] - wpx
        y = anchor[1] if corner[1] > 0 else anchor[1] - hpx
        win32.move(self.hwnd, x, y)

    def mouseReleaseEvent(self, e):
        if self.action is None or e.button() != Qt.LeftButton:
            return
        self.action = None
        l, t, _, _ = win32.rect(self.hwnd)
        self.s.x, self.s.y = self.clamp_to_screen(l, t)
        win32.move(self.hwnd, self.s.x, self.s.y)
        self.changed()
        self.update()

    def mouseDoubleClickEvent(self, e):
        self.refresh_now()

    def enterEvent(self, e):
        self.hover = True
        self.update()

    def leaveEvent(self, e):
        self.hover = False
        self.unsetCursor()
        self.update()

    def event(self, e):
        if e.type() == e.Type.ToolTip and self.action is None:
            self.show_tip(e.globalPos())
            return True
        return super().event(e)

    def show_tip(self, pos):
        if self.usage is None:
            text = self.error.args[0] if self.error else "Fetching usage…"
        else:
            def line(name, win):
                pct = "unknown" if win.percent is None else f"{win.percent:.1f}%"
                when = win.resets_at.astimezone().strftime("%a %I:%M %p").replace(" 0", " ") if win.resets_at else "–"
                return f"{name}: {pct}, resets {when}"
            ago = int(time.time() - self.updated_at) if self.updated_at else 0
            text = "\n".join([line("Session (5h)", self.usage.session), line("Week", self.usage.weekly),
                              (f"Updated {ago // 60}m ago" if ago >= 120 else f"Updated {ago}s ago")
                              + (f" ({self.error.args[0]}, retrying)" if self.error else "")])
        QToolTip.showText(pos, text, self)

    # ------------------------------------------------------------ menu + tray
    def build_menu(self, tray: QSystemTrayIcon):
        self.tray = tray
        m = QMenu()
        m.addAction("Refresh now", self.refresh_now)
        m.addAction("Reset position and size", self.reset_position)
        self.act_startup = QAction("Start with Windows", m, checkable=True)
        self.act_startup.setChecked(startup_enabled())
        self.act_startup.triggered.connect(self.set_startup)
        m.addAction(self.act_startup)
        m.addSeparator()
        m.addAction("Quit", QApplication.instance().quit)
        self.menu = m
        tray.setContextMenu(m)

    def set_startup(self, on):
        set_startup(on)
        self.act_startup.setChecked(startup_enabled())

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
                                 f"{format_percent(self.usage.weekly.percent)} week")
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
