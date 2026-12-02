@echo off
chcp 936 >nul
cd /d "%~dp0"
title 本地搜索服务 SearXNG

where docker >nul 2>&1
if errorlevel 1 (
    echo 没找到 Docker。
    echo.
    echo 需要先装 Docker Desktop：https://www.docker.com/products/docker-desktop/
    echo 装完启动它，等右下角托盘图标变绿，再双击本文件。
    echo.
    echo 不想装 Docker 也可以：不配这个，程序照样用必应搜索。
    pause
    exit /b
)

docker info >nul 2>&1
if errorlevel 1 (
    echo Docker 还没运行起来，请先打开 Docker Desktop 等它就绪。
    pause
    exit /b
)

if not exist "searxng\settings.yml" (
    if not exist "searxng" mkdir "searxng"
    copy "searxng\settings.example.yml" "searxng\settings.yml" >nul
    echo 已生成 searxng\settings.yml
    powershell -NoProfile -Command "$p='searxng\settings.yml'; $s=Get-Content $p -Raw -Encoding UTF8; $g=[guid]::NewGuid().ToString('N'); $s=$s.Replace('change-me-to-a-random-string',$g); [IO.File]::WriteAllText((Resolve-Path $p), $s, (New-Object Text.UTF8Encoding $false))"
    echo 已自动生成随机密钥。
    echo.
)

docker ps -a --format "{{.Names}}" | findstr /x "searxng" >nul
if errorlevel 1 (
    echo 首次创建容器，需要下载镜像，可能要几分钟...
    docker run -d --name searxng --restart unless-stopped -p 8888:8080 -v "%CD%\searxng:/etc/searxng" searxng/searxng
) else (
    docker start searxng >nul
    echo 已启动已有容器。
)

echo 等待服务就绪...
timeout /t 10 >nul
start "" http://127.0.0.1:8888

echo.
echo 正在把搜索结果接进程序（会先验证接口，再写 .env）...
echo.
where python >nul 2>&1
if errorlevel 1 (
    echo 没找到 python 命令，无法自动接线。
    echo 手动在 .env 里加这一行，然后重启程序：
    echo     SEARXNG_URL=http://127.0.0.1:8888
    pause
    exit /b
)
python setup_search.py
echo.
echo 停止服务：docker stop searxng
echo 开机自启：脚本已设置 --restart unless-stopped，Docker 一启动它就起来
echo.
pause
