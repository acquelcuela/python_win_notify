@echo off
rem FLAC -> AAC mirror: dry run (no conversion / deletion), mails the plan. Run by hand.
rem The nightly run at 02:00 goes through run.bat / config.json batch_schedule.
setlocal
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -X utf8 -m modules.flac_aac_mirror --dry-run
pause
