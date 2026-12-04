@echo off
cd /d "%~dp0"
python dashboard_collector.py --dry
pause
