@echo off
chcp 936 >nul
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
  echo 需要管理员权限，正在申请，请在弹窗里点「是」...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

echo 正在清理旧的开机启动方式...
if exist "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\feishu-pc-agent.lnk" (
  del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\feishu-pc-agent.lnk"
)

echo 正在创建管理员权限的计划任务...
schtasks /Create /TN "feishu-pc-agent" /TR "\"%~dp0start.bat\"" /SC ONLOGON /RL HIGHEST /F
if errorlevel 1 goto failed

echo.
echo 设置成功。
echo 以后登录 Windows 会自动以管理员身份启动，启动游戏时不再弹 UAC。
pause
exit /b

:failed
echo.
echo 创建失败，把这段窗口截图发给助手。
pause
exit /b
