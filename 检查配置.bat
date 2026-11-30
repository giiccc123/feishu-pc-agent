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
echo 没找到 Python，请先双击「安装并配置.bat」。
pause
exit /b

:run
"%PY%" check_api.py
echo.
pause
