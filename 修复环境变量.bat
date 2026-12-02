@echo off
chcp 936 >nul
cd /d "%~dp0"
title 修复环境变量 PATH

echo.
echo ============================================
echo    修复被写坏的 PATH
echo ============================================
echo.
echo 程序自动改过你的用户环境变量，这里帮你检查回去。
echo 只改「用户变量」，不碰「系统变量」，改之前会备份到桌面。
echo.

set "PY="
call :probe python
if not defined PY call :probe py -3
if not defined PY (
    echo 没找到 Python，没法修。
    echo 可以手动改：Win+R 输入 sysdm.cpl → 高级 → 环境变量
    echo 选中用户变量里的 Path → 编辑，删掉重复的项。
    echo.
    pause
    exit /b 1
)

%PY% repair_path.py
exit /b


:probe
set "PY="
%~1 %2 --version >"%TEMP%\rpver.txt" 2>&1
if errorlevel 1 exit /b
findstr /c:"Python 3" "%TEMP%\rpver.txt" >nul 2>&1
if errorlevel 1 exit /b
set "PY=%~1 %2"
exit /b
