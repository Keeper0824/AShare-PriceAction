@echo off
chcp 65001 >nul
title PA Rule Engine - 扫描自选池
cd /d "%~dp0"
"%USERPROFILE%\.conda\envs\pa-agent\python.exe" run.py scan --details
echo.
pause

