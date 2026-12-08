@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d C:\insurance-automation
echo ============================================
echo  启动 保单分析监听
echo ============================================
echo.
"C:\insurance-automation\H-AGENT\.venv\Scripts\python.exe" _start_watcher.py
echo.
echo 窗口可关闭，不影响监听运行。
pause
