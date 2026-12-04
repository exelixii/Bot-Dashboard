@echo off
cd /d "%~dp0"
python dashboard_collector.py >> collector.log 2>&1
