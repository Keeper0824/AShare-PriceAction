@echo off
setlocal EnableExtensions
chcp 65001 >nul
title PA Rule Engine - 模拟交易看板
cd /d "%~dp0"

set "PA_DATA=%~dp0data"
if not exist "%PA_DATA%\tmp\" mkdir "%PA_DATA%\tmp"
if not exist "%PA_DATA%\tmp\" (
    echo [错误] 无法在项目 data 中创建临时目录。
    exit /b 1
)
set "TEMP=%PA_DATA%\tmp"
set "TMP=%TEMP%"
set "TMPDIR=%TEMP%"
set "SQLITE_TMPDIR=%TEMP%"
set "PYTHONDONTWRITEBYTECODE=1"

set "PYTHON_EXE="
set "USE_LOCAL_DEPS=0"

if exist "%USERPROFILE%\.conda\envs\pa-agent\python.exe" (
    set "PYTHON_EXE=%USERPROFILE%\.conda\envs\pa-agent\python.exe"
) else if exist "%~dp0.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
) else (
    where python >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON_EXE=python"
        set "USE_LOCAL_DEPS=1"
    )
)

if "%PYTHON_EXE%"=="" (
    echo [错误] 未找到可用的 Python 环境，请检查 pa-agent 环境或 .venv。
    pause
    exit /b 1
)

if "%USE_LOCAL_DEPS%"=="1" (
    if exist "%~dp0.deps" (
        set "PYTHONPATH=%~dp0.deps;%~dp0"
    )
)

echo PA Rule Engine - 8669
"%PYTHON_EXE%" "%~dp0tools\launch_dashboard_background.py" --interactive %*
if errorlevel 1 (
    echo [提示] 程序异常退出，按任意键关闭窗口...
    pause
    exit /b 1
)
endlocal
