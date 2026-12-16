@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist "%~dp0runtime\python\python.exe" (
  set "CONSOLE_PYTHON=%~dp0runtime\python\python.exe"
  goto run
)

where python >nul 2>nul
if errorlevel 1 (
  echo [!] 未检测到 Python，请先安装 Python 3.10 或更高版本，安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)
set "CONSOLE_PYTHON=python"

:run
echo [i] 正在启动本地网站...
echo [i] 启动后请用浏览器打开: http://127.0.0.1:8000
echo [i] 按 Ctrl+C 或关闭本窗口即可停止服务。
echo.
"%CONSOLE_PYTHON%" -X utf8 -u app.py --config config.json

echo.
pause
