@echo off
chcp 936 >nul
cd /d "%~dp0"

echo 这个操作会把 tools.py 和 agent.py 还原到最近一次升级之前。
echo 用在程序起不来、或者手机上发不了消息的时候。
echo.
set "PY=python"
python --version >nul 2>&1
if errorlevel 1 (
    echo 没找到 Python，没法回滚。
    pause
    exit /b
)

"%PY%" upgrade.py rollback
echo.
echo 上面显示「已回滚」就成功了，接下来启动程序。
timeout /t 2 >nul
start "" "%~dp0start.bat"
exit /b
