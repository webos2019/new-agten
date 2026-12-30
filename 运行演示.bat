@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM 自动定位 Python：项目 .venv -> WorkBuddy 内置环境 -> PATH 上可用的 Python
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY if exist "%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe" set "PY=%USERPROFILE%\.workbuddy\binaries\python\envs\default\Scripts\python.exe"
if not defined PY (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PY (
            "%%I" -c "import fastapi" >nul 2>&1
            if not errorlevel 1 set "PY=%%I"
        )
    )
)

if not defined PY (
    echo [错误] 未找到可用的 Python，请先安装 Python 并加入 PATH
    echo        或先执行: pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

echo 使用解释器: %PY%
echo.
"%PY%" demo_run.py --start %*
echo.
pause
