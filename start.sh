#!/usr/bin/env bash
# 墨卷 · 本地电子书阅读器 启动脚本
cd "$(dirname "$0")" || exit 1
exec python3 app.py "$@"
