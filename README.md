# claude-usage-hud

A small transparent counter for your Claude plan limits, shown the way games show FPS. It sits in the title bar of the Claude desktop app, just left of the window buttons, and shows your current 5-hour session use and how long until it resets.

![The overlay in three states](docs/states.png)

- The ring and the big number show how much of the 5-hour session you've used. Green under 60%, yellow under 85%, red after that.
- "Resets in 1h 20m" counts down to the next session. In the last minute it switches to seconds and turns red.
- "Week" on the right is your weekly limit. You can hide it.

## Where the numbers come from

They come from the same place as the usage page in Claude's settings. The HUD reads the login token that Claude Code saves in `~/.claude/.credentials.json` and calls `https://api.anthropic.com/api/oauth/usage`. Nothing else is read, and nothing is sent anywhere except to Anthropic.

Two things to know:

1. That endpoint is not a documented public API. It works today, and if Anthropic changes it, the HUD will show `no data` until it's updated.
2. The endpoint rate-limits frequent callers. The HUD asks every 30 seconds by default and backs off (1, 2, then 5 minutes) when told to slow down. The countdown runs locally every second, so a slower refresh doesn't make the timer less precise.

If the token has expired, the HUD says `sign in`. Open Claude Code once and it will refresh the token. The HUD never refreshes tokens itself, so it can't log you out of anything.

## Install

You need Windows 10 or 11, Python 3.10 or newer, and Claude Code signed in with a Pro or Max account.

```powershell
git clone https://github.com/JunaidAhmed13/claude-usage-hud.git
cd claude-usage-hud
pip install -r requirements.txt
pythonw claude_usage_hud.pyw
```

Or double-click `start.bat`. A ring icon shows up in the tray, and the pill appears on the Claude window.

To close it, right-click the tray icon (or the pill) and pick **Quit**, or double-click `stop.bat`. `Ctrl+Alt+H` only hides it; Quit stops it.

It uses about 35 MB of its own memory and close to no CPU.

To have it start when you log in, right-click the tray icon and tick **Start with Windows**.

## Using it

| Do this | To |
|---|---|
| Drag the pill | Move it. While docked, the spot is saved relative to the Claude window, so it follows the window around. |
| Ctrl + scroll | Change opacity (50% to 100%) |
| Ctrl + Shift + scroll | Change size (80% to 200%) |
| Double-click | Refresh now |
| Hover | See exact percentages and reset times |
| Right-click, or the tray icon | All the settings below |
| `Ctrl+Alt+L` | Lock it. Clicks pass straight through to the app underneath. |
| `Ctrl+Alt+W` | Show or hide the weekly number |
| `Ctrl+Alt+H` | Hide or show the whole thing |

When locked, the pill ignores the mouse, so unlock it from the tray or with the hotkey.

Menu options:

- **Dock to Claude window.** On by default. Turn it off to park the pill anywhere on screen, like a normal FPS counter.
- **Only while Claude is focused.** Hides the pill when you switch to another app.
- **Size, Opacity, Refresh every.** Choose from presets. Scrolling gives finer steps.
- **Reset position.** Puts it back next to the window buttons.

In dock mode the pill hides when Claude is minimised or when another window is on top of that spot.

Settings live in `%APPDATA%\ClaudeUsageHUD\settings.json`. If the file is damaged or holds odd values, they're clamped or replaced with defaults. The app won't crash over it.

## Tests

```powershell
python -m unittest -v
```

There are 32 tests. They cover parsing (missing fields, nulls, NaN, strings where numbers should be), countdown formatting at every boundary, colour thresholds, settings validation, and the credentials file. They also drive the real window: wheel limits, click-through lock, hotkeys, rate-limit backoff, a damaged cache, and dragging while docked. The UI tests need a Windows desktop session.

## Layout

```
claude_usage_hud.pyw   entry point
hud/core.py            parsing, formatting, settings (no UI, fully tested)
hud/fetch.py           token + usage request
hud/win32.py           finding and following the Claude window
hud/app.py             the overlay, tray menu, hotkeys
```

## Not affiliated

This is a personal project. It isn't made or endorsed by Anthropic. "Claude" is Anthropic's trademark and appears here only to say what the tool works with.

## License

MIT
