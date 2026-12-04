"""Reads the Claude Code login token and asks Anthropic for current usage.

The token is re-read on every poll, so when Claude Code refreshes it the HUD
picks up the new one. The HUD never refreshes tokens itself.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from .core import Usage, parse_usage

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


class FetchError(Exception):
    def __init__(self, message: str, kind: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind              # "login", "offline", "rate", "server"
        self.retry_after = retry_after


def credentials_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return Path(base) / ".credentials.json"


def read_token(path: Path | None = None) -> str:
    path = path or credentials_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FetchError("Sign in to Claude Code first", "login")
    except (OSError, ValueError):
        raise FetchError("Can't read Claude Code credentials", "login")
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    if not isinstance(token, str) or not token:
        raise FetchError("Sign in to Claude Code first", "login")
    expires = oauth.get("expiresAt")
    if isinstance(expires, (int, float)) and expires / 1000 < time.time():
        raise FetchError("Login expired. Open Claude Code to refresh it.", "login")
    return token


def fetch_usage(timeout: float = 8.0) -> Usage:
    token = read_token()
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-usage-hud/1.0",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise FetchError("Login rejected. Open Claude Code to refresh it.", "login")
        if e.code == 429:
            ra = e.headers.get("retry-after") if e.headers else None
            try:
                wait = max(10.0, min(600.0, float(ra)))
            except (TypeError, ValueError):
                wait = 60.0
            raise FetchError("Rate limited", "rate", wait)
        raise FetchError(f"Server error {e.code}", "server")
    except (urllib.error.URLError, TimeoutError, OSError):
        raise FetchError("Offline", "offline")
    try:
        return parse_usage(json.loads(body.decode("utf-8")))
    except ValueError:
        raise FetchError("Unexpected response", "server")
