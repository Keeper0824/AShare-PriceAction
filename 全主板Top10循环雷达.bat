@echo off
chcp 65001 >nul
cd /d "%~dp0"
"%USERPROFILE%\.conda\envs\pa-agent\python.exe" run.py market-monitor
echo.
pause
