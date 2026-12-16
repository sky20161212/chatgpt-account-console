#!/usr/bin/env sh
# macOS / Linux 启动脚本
cd "$(dirname "$0")" || exit 1

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  echo "[!] 未检测到 Python，请先安装 Python 3.9 或更高版本。"
  exit 1
fi

echo "[i] 启动后请用浏览器打开: http://127.0.0.1:8000"
exec "$PY" -u app.py --config config.json
