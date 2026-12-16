@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [!] 未检测到 Python，请先安装 Python 3.9 或更高版本，安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)

echo [i] 正在启动本地网站...
echo [i] 启动后请用浏览器打开: http://127.0.0.1:8000
echo [i] 按 Ctrl+C 或关闭本窗口即可停止服务。
echo.
python -u app.py --config config.json

echo.
pause
