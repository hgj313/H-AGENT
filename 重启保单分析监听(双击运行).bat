@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d C:\insurance-automation
echo ============================================
echo  Restart policy_analysis watcher
echo ============================================
echo.
"C:\insurance-automation\H-AGENT\.venv\Scripts\python.exe" _start_watcher.py --restart
set RC=%errorlevel%
echo.
if not "%RC%"=="0" (
  echo [WARN] Restart failed with code %RC%.
  echo        If the old watcher still runs as SYSTEM, right-click this file
  echo        and choose "Run as administrator", then run it again.
  echo.
)
echo Window can be closed; the watcher keeps running.
pause
