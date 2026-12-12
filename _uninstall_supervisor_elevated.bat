@echo off
rem ============================================================
rem  Uninstall InsuranceSupervisor Windows service.
rem  Self-elevating via UAC. ASCII-only text.
rem ============================================================
cd /d C:\insurance-automation
set "LOG=C:\insurance-automation\_uninstall_supervisor.log"
set "PY=C:\insurance-automation\H-AGENT\.venv\Scripts\python.exe"

echo [%date% %time%] === uninstall supervisor === > "%LOG%"

whoami /groups | findstr /i "S-1-16-12288" >nul 2>&1
if %errorlevel% neq 0 (
    echo [Info] Requesting UAC... >> "%LOG%"
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo [Step] Stopping & uninstalling service... >> "%LOG%"
"%PY%" insurance_supervisor_service.py uninstall >> "%LOG%" 2>&1
echo [OK] Done. >> "%LOG%"
type "%LOG%"
pause
exit /b 0
