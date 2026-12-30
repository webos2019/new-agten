@echo off
chcp 936 >nul 2>&1
setlocal
cd /d "%~dp0"
title AI 助手 - localhost:8000

echo ============================================================
echo   AI 助手 启动脚本
echo   项目目录: %cd%
echo ============================================================
echo.

REM ---------- 环境自检 ----------
set "PYEXE=python"
if exist ".venv\Scripts\python.exe" (
    set "PYEXE=.venv\Scripts\python.exe"
) else (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [错误] 未找到 python，请先安装 Python 并加入 PATH
        echo.
        pause
        exit /b 1
    )
)
echo       解释器: %PYEXE%

if not exist ".env" (
    echo [警告] 未找到 .env，请先复制 .env.example 为 .env 并填入 DEEPSEEK_API_KEY
    echo.
)

REM ---------- 1. 释放 8000 端口 ----------
echo [1/3] 检查 8000 端口...
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /r /c:":8000 .*LISTENING"') do (
    echo       结束占用端口的旧进程 PID %%P
    taskkill /f /pid %%P >nul 2>&1
)
echo       端口就绪
echo.

REM ---------- 2. 前端构建（如需要） ----------
if /i "%~1"=="build" goto build
if not exist "static\dist\index.html" goto build
echo [2/3] 前端产物已存在，跳过构建（需要重新构建请运行 start.bat build）
echo.
goto run

:build
echo [2/3] 构建前端...
if not exist "frontend\node_modules" (
    echo       首次运行，正在安装前端依赖...
    pushd frontend
    call npm install
    popd
)
pushd frontend
call npm run build
popd
if not exist "static\dist\index.html" (
    echo [警告] 前端构建未产出 index.html，将使用现有静态文件
)
echo.

REM ---------- 3. 启动服务 ----------
:run
echo [3/3] 启动服务: http://localhost:8000   （按 Ctrl+C 停止）
echo       并行启动独立 Worker 进程（后台长任务：白板视频渲染 / Harness 任务）
echo       浏览器将在几秒后自动打开
echo.
REM 独立 Worker：与 API 进程隔离，API 重启/热重载不会中断正在执行的长任务
start "后台 Worker" /min "%PYEXE%" worker.py
start "" cmd /c "timeout /t 4 >nul & start http://localhost:8000"

:serve
%PYEXE% app.py
set "EXITCODE=%errorlevel%"
echo.
echo [守护] 服务已退出 (代码 %EXITCODE%) 3 秒后自动重启...
echo        要彻底停止：直接关闭本窗口，或连按两次 Ctrl+C
timeout /t 3 /nobreak >nul
goto serve
