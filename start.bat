@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 墨卷 · 本地电子书阅读器
python app.py %*
if errorlevel 1 (
  echo.
  echo 启动失败：请确认已安装 Python 3.8+，并已勾选 Add Python to PATH。
  pause
)
