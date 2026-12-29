@echo off
cd /d "%~dp0"
python bot_status.py >> collector.log 2>&1
python dashboard_collector.py >> collector.log 2>&1
python bot_status.py --push >> collector.log 2>&1
