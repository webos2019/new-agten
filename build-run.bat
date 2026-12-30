@echo off
chcp 936 >nul 2>&1
setlocal
cd /d "%~dp0"
title AI 助手 - 构建并启动

echo ============================================================
echo   AI 助手 一键构建 + 启动
echo   项目目录: %cd%
echo ============================================================
echo.

REM ---------- 0. 环境自检 ----------
echo [0/4] 检查运行环境...

if not exist ".env" (
    echo       [警告] 未找到 .env，请复制 .env.example 为 .env 并填入 DEEPSEEK_API_KEY
)

where npm >nul 2>&1
if errorlevel 1 (
    echo.
    echo [错误] 未找到 npm，请安装 Node.js 并加入 PATH
    pause
    exit /b 1
)

REM 挑选一个真正装了 fastapi 的 Python：
REM 优先级 1) 环境变量 AI_AGENT_PYTHON  2) 项目内 .venv  3) PATH 上第一个能 import fastapi 的
set "PY="
if defined AI_AGENT_PYTHON (
    if exist "%AI_AGENT_PYTHON%" set "PY=%AI_AGENT_PYTHON%"
)
if not defined PY (
    if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
)
if not defined PY (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined PY (
            "%%I" -c "import fastapi" >nul 2>&1
            if not errorlevel 1 set "PY=%%I"
        )
    )
)

if not defined PY (
    echo.
    echo [错误] 找不到已安装依赖的 Python 解释器
    echo        请先安装依赖:  pip install -r requirements.txt
    echo        或用环境变量指定:  set AI_AGENT_PYTHON=D:\path\to\python.exe
    pause
    exit /b 1
)

set "PYVER="
"%PY%" -c "import sys,fastapi;print('Python '+sys.version.split()[0]+' / fastapi '+fastapi.__version__)" > "%TEMP%\ai_agent_pyver.txt" 2>nul
if exist "%TEMP%\ai_agent_pyver.txt" set /p PYVER=<"%TEMP%\ai_agent_pyver.txt"
if exist "%TEMP%\ai_agent_pyver.txt" del "%TEMP%\ai_agent_pyver.txt" >nul 2>&1
echo       解释器: %PY%
echo       版本: %PYVER%
echo.

REM ---------- 1. 释放 8000 端口 ----------
echo [1/4] 检查 8000 端口...
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /r /c:":8000 .*LISTENING"') do (
    echo       结束占用端口的旧进程 PID %%P
    taskkill /f /pid %%P >nul 2>&1
)
echo       端口就绪
echo.

REM ---------- 2. 前端依赖 ----------
echo [2/4] 检查前端依赖...
if not exist "frontend\node_modules" goto do_install
echo       依赖已存在，跳过安装（需要重装请删除 frontend\node_modules）
goto after_install

:do_install
echo       未找到 node_modules，执行 npm install（首次较慢）...
pushd frontend
chcp 65001 >nul
call npm install
set "INSTALL_ERR=%errorlevel%"
chcp 936 >nul
popd
if not "%INSTALL_ERR%"=="0" (
    echo.
    echo [错误] npm install 失败，请检查网络或 npm 源
    pause
    exit /b 1
)
echo       依赖安装完成

:after_install
echo.

REM ---------- 3. 构建前端 ----------
echo [3/4] 构建前端...
pushd frontend
chcp 65001 >nul
call npm run build
set "BUILD_ERR=%errorlevel%"
chcp 936 >nul
popd

if not "%BUILD_ERR%"=="0" (
    echo.
    echo [错误] 前端构建失败，退出码 %BUILD_ERR%，请查看上方报错
    pause
    exit /b 1
)

if not exist "static\dist\index.html" (
    echo.
    echo [错误] 构建未产出 static\dist\index.html
    pause
    exit /b 1
)

for %%F in ("static\dist\assets\*.js") do set "BUNDLE=%%~nxF"
echo       构建完成，产物: %BUNDLE%
echo.

REM ---------- 4. 启动服务 + 独立后台 Worker ----------
echo [4/4] 启动服务: http://localhost:8000   （按 Ctrl+C 停止）
echo       并行启动独立 Worker 进程（后台长任务：白板视频渲染 / Harness 任务）
echo       浏览器将在 4 秒后自动打开
echo.
REM 独立 Worker：与 API 进程隔离，API 重启/热重载不会中断正在执行的长任务
start "后台 Worker" /min "%PY%" worker.py
start "" cmd /c "timeout /t 4 >nul & start http://localhost:8000"
"%PY%" app.py

echo.
echo 服务已停止。
pause
