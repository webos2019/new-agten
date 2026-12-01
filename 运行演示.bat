@echo off
chcp 65001 >nul
cd /d "%~dp0"
"C:\Users\huawei\.workbuddy\binaries\python\envs\default\Scripts\python.exe" demo_run.py --start %*
echo.
pause
