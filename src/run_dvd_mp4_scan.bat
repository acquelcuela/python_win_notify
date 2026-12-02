@echo off
rem DVD -> MP4: list every DVD's titles (no conversion), run by hand.
rem The nightly conversion starts at 23:30 through run.bat / config.json batch_schedule.
setlocal
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -X utf8 -m modules.dvd_mp4_convert --scan
pause
