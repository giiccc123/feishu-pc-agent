@echo off
chcp 936 >nul
cd /d "%~dp0"
title 电脑助手 - 安装配置

set "PY=python"
python --version >nul 2>&1
if not errorlevel 1 goto step2

rem 没在 PATH 里，就去常见安装目录找
set "PY="
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto step2
for /d %%D in ("C:\Program Files\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto step2
for /d %%D in ("C:\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto step2
for /d %%D in ("D:\Python3*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if defined PY goto step2

echo.
echo 没找到 Python。
echo 如果之前装过，说明安装时没勾 Add python.exe to PATH。
echo 重新运行安装包选 Modify，把这一项勾上就行。
echo.
echo 现在帮你打开下载页，装完回来再双击本文件。
start https://www.python.org/downloads/
pause
exit /b

:step2
echo [1/3] 使用 Python: %PY%
"%PY%" --version
echo.
echo [2/3] 安装依赖，第一次要等一两分钟，有进度在走就是正常...
"%PY%" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 goto failed
echo.
echo [3/3] 填写配置，跟着提示粘贴就行
echo.
"%PY%" setup_env.py
echo.
echo ===========================================
echo  配置完成，以后双击 start.bat 启动
echo ===========================================
pause
exit /b

:failed
echo.
echo 依赖没装上。把上面报错的几行截图发给助手。
pause
exit /b
