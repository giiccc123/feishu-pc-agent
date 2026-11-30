@echo off
chcp 936 >nul
cd /d "%~dp0"

echo 正在把「电脑助手」加入开机启动...

powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\feishu-pc-agent.lnk');$s.TargetPath='%~dp0start.bat';$s.WorkingDirectory='%~dp0';$s.WindowStyle=7;$s.Description='feishu-pc-agent';$s.Save()"

if errorlevel 1 goto failed

echo.
echo 设置成功。
echo 以后开机并登录后，会自己启动一个最小化的窗口，不用再双击 start.bat。
echo 想取消就双击「取消开机自启.bat」。
pause
exit /b

:failed
echo.
echo 设置失败，把这段窗口截图发给助手。
pause
exit /b
