"""Pure logic: parsing the usage response, formatting, colours and settings.

Nothing in here touches the screen or the network, so it is all unit-tested.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Optional

GREEN = "#5DCAA5"
AMBER = "#EF9F27"
RED = "#E8615F"


@dataclass
class Window:
    percent: Optional[float]          # 0..100, None when unknown
    resets_at: Optional[datetime]     # aware UTC datetime, None when unknown


@dataclass
class Usage:
    session: Window
    weekly: Window


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_percent(block: dict) -> Optional[float]:
    for key in ("utilization_precise", "utilization"):
        v = block.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if math.isnan(v) or math.isinf(v):
            continue
        return max(0.0, min(100.0, float(v)))
    return None


def _parse_window(block: Any) -> Window:
    if not isinstance(block, dict):
        return Window(None, None)
    return Window(_parse_percent(block), _parse_time(block.get("resets_at")))


def parse_usage(payload: Any) -> Usage:
    """Turn the JSON from /api/oauth/usage into a Usage. Never raises on odd input."""
    if not isinstance(payload, dict):
        raise ValueError("usage response is not a JSON object")
    return Usage(_parse_window(payload.get("five_hour")),
                 _parse_window(payload.get("seven_day")))


def seconds_left(resets_at: Optional[datetime], now: Optional[datetime] = None) -> Optional[int]:
    if resets_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0, math.ceil((resets_at - now).total_seconds()))


def format_countdown(secs: Optional[int]) -> str:
    """2h 13m for an hour or more, 45m under an hour, 37s in the last minute."""
    if secs is None:
        return "–"
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs}s"
    # Round minutes up so "0m" never shows while time is left.
    mins = math.ceil(secs / 60)
    if mins < 60:
        return f"{mins}m"
    return f"{mins // 60}h {mins % 60:02d}m"


def format_percent(p: Optional[float]) -> str:
    return "––%" if p is None else f"{round(p)}%"


def color_for(p: Optional[float]) -> str:
    if p is None:
        return "#8A8A85"
    if p < 60:
        return GREEN
    if p < 85:
        return AMBER
    return RED


# ---------------------------------------------------------------- settings

@dataclass
class Settings:
    show_weekly: bool = True
    dock: bool = True                 # follow the Claude window
    only_when_active: bool = False    # hide unless Claude is the foreground app
    locked: bool = False              # click-through, cannot be dragged
    opacity: float = 0.92             # 0.3 .. 1.0
    scale: float = 1.0                # 0.8 .. 2.0
    refresh_seconds: int = 30         # 10 .. 300
    dock_offset_right: int = 150      # gap between pill's right edge and Claude window's right edge (logical px)
    dock_offset_top: int = 7          # pill top below Claude window's top edge (logical px)
    free_x: int = -1                  # free position, -1 = not set yet
    free_y: int = -1
    extra: dict = field(default_factory=dict)


_LIMITS = {
    "opacity": (0.3, 1.0),
    "scale": (0.8, 2.0),
    "refresh_seconds": (10, 300),
    "dock_offset_right": (0, 3000),
    "dock_offset_top": (-100, 300),
    "free_x": (-1, 20000),
    "free_y": (-1, 20000),
}


def _num(value: Any, default, lo, hi, as_int):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return default
    value = max(lo, min(hi, value))
    return int(round(value)) if as_int else float(value)


def validate_settings(raw: Any) -> Settings:
    """Build Settings from anything. Unknown keys are dropped, bad values fall back."""
    s = Settings()
    if not isinstance(raw, dict):
        return s
    for key in ("show_weekly", "dock", "only_when_active", "locked"):
        if isinstance(raw.get(key), bool):
            setattr(s, key, raw[key])
    for key, (lo, hi) in _LIMITS.items():
        default = getattr(s, key)
        setattr(s, key, _num(raw.get(key), default, lo, hi, isinstance(default, int)))
    return s


def load_settings(path) -> Settings:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return validate_settings(json.load(f))
    except (OSError, ValueError):
        return Settings()


def save_settings(path, s: Settings) -> None:
    data = asdict(s)
    data.pop("extra", None)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    import os
    os.replace(tmp, path)


# ---------------------------------------------------------------- cache of the last good reading

def usage_to_json(u: Usage) -> dict:
    def win(x: Window):
        return {"utilization": x.percent, "resets_at": x.resets_at.isoformat() if x.resets_at else None}
    return {"five_hour": win(u.session), "seven_day": win(u.weekly)}
