@echo off
chcp 936 >nul
cd /d "%~dp0"

set "PY=python"
python --version >nul 2>&1
if not errorlevel 1 goto run

set "PY="
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto run
for /d %%D in ("C:\Program Files\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto run
for /d %%D in ("C:\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto run
echo 没找到 Python，请先双击「安装并配置.bat」。
pause
exit /b

:run
if not exist .env goto noenv
echo 正在启动，看到「正在连接飞书长连接...」就成功了，这个窗口不要关。
echo 手机上给机器人发消息即可。关闭本窗口 = 机器人下线。
echo.
"%PY%" main.py
if exist ".restart" (
    del ".restart" >nul 2>&1
    echo.
    echo 已应用新版本，正在重启...
    echo.
    goto run
)
echo.
echo 程序已退出。按任意键关闭窗口。
pause >nul
exit /b

:noenv
echo 还没有配置文件，请先双击「安装并配置.bat」完成配置。
pause
exit /b
