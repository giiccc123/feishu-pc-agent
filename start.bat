@echo off
setlocal
chcp 936 >nul
cd /d "%~dp0"
title 电脑助手

set "PY="
python --version >nul 2>&1
if not errorlevel 1 set "PY=python"

if not defined PY (
  py -3 --version >nul 2>&1
  if not errorlevel 1 set "PY=py -3"
)
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if not defined PY for /d %%D in ("%USERPROFILE%\AppData\Local\Programs\Python\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if not defined PY for /d %%D in ("C:\Program Files\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if not defined PY for /d %%D in ("C:\Program Files (x86)\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if not defined PY for /d %%D in ("C:\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"

if not defined PY goto nopython
if not exist ".env" goto noenv

echo 正在启动，看到「正在连接飞书长连接」就成功了，这个窗口不要关。
echo 手机上给机器人发消息即可。关闭本窗口 = 机器人下线。
echo.
%PY% main.py
set "CODE=%errorlevel%"
echo.
if not "%CODE%"=="0" echo 程序异常退出，退出码 %CODE%，把上面几行报错发出来。
if "%CODE%"=="0" echo 程序已退出。
pause >nul
exit /b

:nopython
echo.
echo 没找到 Python。
echo 双击「一键安装.bat」，它会自动装好 Python 和依赖。
echo.
pause
exit /b 1

:noenv
echo.
echo 这个文件夹里没有配置文件 .env。
echo 请双击「一键安装.bat」，按提示填 3 个值就好。
echo.
pause
exit /b 1
