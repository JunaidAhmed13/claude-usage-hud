"""Renders the pill in a few states to docs/states.png (used in the README)."""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ["APPDATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtGui import QColor, QPainter, QPixmap, QFont
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt

from hud import app as hudapp
from hud.core import Settings, Usage, Window

app = QApplication(sys.argv)
now = datetime.now(timezone.utc)
states = [
    (Settings(dock=False, scale=1.5), Usage(Window(31, now + timedelta(seconds=4800)), Window(61, now)), True),
    (Settings(dock=False, scale=1.5), Usage(Window(72, now + timedelta(seconds=1500)), Window(80, now)), True),
    (Settings(dock=False, scale=1.5, show_weekly=False), Usage(Window(91, now + timedelta(seconds=37)), Window(95, now)), True),
    (Settings(dock=False, scale=1.5), Usage(Window(8, now + timedelta(seconds=17000)), Window(94, now)), True),
]
shots = []
for s, u, _ in states:
    with mock.patch.object(hudapp.Poller, "poll"):
        h = hudapp.Hud(s)
    h.usage, h.updated_at = u, __import__("time").time()
    h.relayout()
    shots.append(h.grab())
    h.hide()

pad = 36
W = max(p.width() for p in shots) + 2 * pad
H = sum(p.height() for p in shots) + pad * (len(shots) + 1)
out = QPixmap(W, H)
out.fill(QColor("#1b1b1a"))
p = QPainter(out)
y = pad
for shot in shots:
    p.drawPixmap(pad, y, shot)
    y += shot.height() + pad
p.end()
out.save(str(Path(__file__).with_name("states.png")))
print("saved", W, H)
