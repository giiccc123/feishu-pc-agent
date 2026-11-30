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
echo [1/2] 同步依赖（可能需要十几秒）...
"%PY%" -m pip install -q -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 echo 依赖同步失败，但继续更新代码。

echo.
echo [2/2] 覆盖程序文件...
"%PY%" update.py
echo.
pause
