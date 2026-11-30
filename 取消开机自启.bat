@echo off
chcp 936 >nul

powershell -NoProfile -ExecutionPolicy Bypass -Command "$p=[Environment]::GetFolderPath('Startup')+'\feishu-pc-agent.lnk';if(Test-Path $p){Remove-Item $p;Write-Host '已删除启动文件夹里的快捷方式'}else{Write-Host '启动文件夹里没有快捷方式'}"

net session >nul 2>&1
if errorlevel 1 (
  echo 删除计划任务需要管理员权限，正在申请...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

schtasks /Delete /TN "feishu-pc-agent" /F >nul 2>&1
if errorlevel 1 (
  echo 没有找到计划任务 feishu-pc-agent
) else (
  echo 已删除计划任务 feishu-pc-agent
)

echo.
pause
