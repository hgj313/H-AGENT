@echo off
chcp 65001 >nul
setlocal
rem ============================================================
rem  Restart the "policy_analysis" watcher (old instance runs as SYSTEM).
rem  Double-click this file, or right-click -> Run as administrator.
rem  Why needed: policy_analysis_watchdog.py does NOT hot-reload code,
rem  so any change under policy_analysis/ requires a restart.
rem ============================================================
cd /d C:\insurance-automation

rem ---- Elevation check (S-1-16-12288 == High integrity) ----
whoami /groups | findstr /i "S-1-16-12288" >nul 2>&1
if %errorlevel% neq 0 goto NEEDADMIN
goto RUN

:NEEDADMIN
echo ============================================================
echo  [INFO] This window is NOT elevated (Medium integrity).
echo         The old watcher runs as SYSTEM, so elevation is required.
echo         Requesting administrator privileges (UAC)...
echo ============================================================
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" 2>nul
if errorlevel 1 echo [WARN] Elevation request returned an error - UAC was likely denied.
echo.
echo  If NO new window appeared and NO UAC prompt showed up, automatic
echo  elevation is blocked on this machine. Do it manually:
echo   1^) Right-click this .bat  -^>  "Run as administrator"
echo   2^) or open an admin CMD/PowerShell and run:
echo      "C:\insurance-automation\H-AGENT\.venv\Scripts\python.exe" "C:\insurance-automation\_sys_stage2.py"
echo.
echo ============================================================
echo  This window stays open so the message is readable.
echo ============================================================
pause
exit /b

:RUN
echo [Step 1/3] Stopping old watcher (whole process tree)...
"C:\insurance-automation\H-AGENT\.venv\Scripts\python.exe" "C:\insurance-automation\_sys_stage2.py"
echo.
echo [Step 2/3] Result:
type "C:\insurance-automation\_sys_stage2_result.json" 2>nul
echo.
echo [Step 3/3] Lock file (new watchdog PID):
type "C:\insurance-automation\.policy_analysis_watchdog.lock" 2>nul
echo.
echo ============================================================
echo Done. Verify: policy_analysis_watchdog.log should show a new
echo "watchdog started" line, then a fresh poll in policy_analysis.log
echo ============================================================
pause
