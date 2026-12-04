@echo off
rem Closes Claude Usage HUD.
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe'\" | Where-Object CommandLine -like '*claude_usage_hud*' | ForEach-Object { Stop-Process -Id $_.ProcessId }"
