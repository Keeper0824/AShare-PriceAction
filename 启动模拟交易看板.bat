@echo off
chcp 65001 >nul
title PA Rule Engine - 模拟交易看板
cd /d "%~dp0"
"%USERPROFILE%\.conda\envs\pa-agent\python.exe" run.py dashboard --host 127.0.0.1 --port 8669
if errorlevel 1 pause
