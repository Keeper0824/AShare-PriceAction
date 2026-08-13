@echo off
chcp 65001 >nul
title PA Rule Engine
cd /d "%~dp0"
"%USERPROFILE%\.conda\envs\pa-agent\python.exe" run.py monitor
if errorlevel 1 pause

