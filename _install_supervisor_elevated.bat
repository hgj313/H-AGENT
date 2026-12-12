@echo off
rem ============================================================
rem  Install & start InsuranceSupervisor as a boot-time Windows service.
rem  Self-elevating via UAC. ASCII-only text (cmd OEM codepage).
rem  All output is tee'd to _install_supervisor.log for inspection.
rem ============================================================
cd /d C:\insurance-automation
set "LOG=C:\insurance-automation\_install_supervisor.log"
set "PY=C:\insurance-automation\H-AGENT\.venv\Scripts\python.exe"

echo [%date% %time%] === install supervisor === > "%LOG%"

rem ---- Elevation check: High-integrity token SID ----
whoami /groups | findstr /i "S-1-16-12288" >nul 2>&1
if %errorlevel% neq 0 (
    echo [Info] Administrator rights required. Requesting UAC... >> "%LOG%"
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo [Step] Installing InsuranceSupervisor service... >> "%LOG%"
"%PY%" insurance_supervisor_service.py install >> "%LOG%" 2>&1
if %errorlevel% neq 0 goto :fail

echo [Step] Starting service... >> "%LOG%"
"%PY%" insurance_supervisor_service.py start >> "%LOG%" 2>&1
if %errorlevel% neq 0 goto :fail

echo [Step] Status: >> "%LOG%"
"%PY%" insurance_supervisor_service.py status >> "%LOG%" 2>&1
echo [OK] Done. >> "%LOG%"
type "%LOG%"
pause
exit /b 0

:fail
echo [FAIL] See log: %LOG% >> "%LOG%"
type "%LOG%"
pause
exit /b 1
