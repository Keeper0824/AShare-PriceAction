@echo off
chcp 65001 >nul
title PA Rule Engine - 单股分析
cd /d "%~dp0"
set /p PA_SYMBOL=请输入6位股票代码：
set /p PA_TIMEFRAME=请输入周期（5m/15m/30m/60m/1d，直接回车默认15m）：
if "%PA_TIMEFRAME%"=="" set PA_TIMEFRAME=15m
"%USERPROFILE%\.conda\envs\pa-agent\python.exe" run.py analyze %PA_SYMBOL% --timeframe %PA_TIMEFRAME%
echo.
pause

