@echo off
chcp 936 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title 电脑助手 · 一键安装

echo.
echo ============================================
echo    电脑助手 · 一键安装
echo ============================================
echo.

set "PY="

rem ---- 1. 先找现成的 Python ----
call :probe python
if defined PY goto run
call :probe py -3
if defined PY goto run

echo 没找到 Python，正在自动安装（需要联网，约 2-5 分钟）…
echo.
call :install_python

call :probe python
if defined PY goto run
call :probe py -3
if defined PY goto run

echo.
echo 自动安装没能成功完成。
echo.
echo 请手动装一次 Python 3.10 或更高版本：
echo   https://www.python.org/downloads/
echo 安装第一屏务必勾选 "Add python.exe to PATH"，
echo 装完重新双击「一键安装.bat」。
echo.
pause
exit /b 1

:run
echo 使用 Python：%PY%
echo.
%PY% install.py
if errorlevel 2 (
    echo.
    echo 上面提示 Python 版本太低，装好新版再双击本文件。
    pause
)
exit /b


rem ============================================
:probe
rem 用法：call :probe python   或   call :probe py -3
set "PY="
%~1 %2 --version >"%TEMP%\pyver.txt" 2>&1
if errorlevel 1 exit /b
findstr /c:"Python 3" "%TEMP%\pyver.txt" >nul 2>&1
if errorlevel 1 exit /b
rem 排除微软商店的占位程序（会弹商店窗口）
echo %~1 %2 | findstr /i "WindowsApps" >nul 2>&1
if not errorlevel 1 exit /b
where %~1 >nul 2>&1
if errorlevel 1 (
    rem py 启动器不需要在 PATH 里
    %~1 %2 -c "import sys" >nul 2>&1
    if errorlevel 1 exit /b
)
set "PY=%~1 %2"
exit /b


rem ============================================
:install_python
where winget >nul 2>&1
if not errorlevel 1 (
    echo 尝试用 winget 安装…
    winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
    if not errorlevel 1 (
        timeout /t 3 >nul
        exit /b
    )
    echo winget 没成功，改用官方安装包。
)

echo 下载官方安装包…
set "PYEXE=%TEMP%\python-setup-amd64.exe"
powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' -OutFile '%PYEXE%' -UseBasicParsing } catch { exit 1 }"
if not exist "%PYEXE%" (
    echo 下载失败，请检查网络。
    exit /b
)

echo 静默安装（几分钟，请别关窗口）…
"%PYEXE%" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_test=0
timeout /t 5 >nul

rem 安装完 PATH 可能还没刷新，直接找常见目录
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY exit /b
exit /b
