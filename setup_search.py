"""把本地 SearXNG 接进程序：先验证服务真的能返回 JSON，再写进 .env。

由「启动搜索服务.bat」在容器起来之后调用，也可以单独跑：
    python setup_search.py
"""

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"
URL = "http://127.0.0.1:8888"
KEY = "SEARXNG_URL"


def probe() -> tuple[bool, str]:
    """请求一次 JSON 接口。页面能开不代表程序能调，必须验 json。"""
    endpoint = f"{URL}/search?q=test&format=json"
    try:
        with urllib.request.urlopen(endpoint, timeout=10) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return False, f"接口返回 HTTP {exc.code}"
    except Exception as exc:
        return False, f"连不上（{type(exc).__name__}）"

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return False, "返回的不是 JSON（settings.yml 里的 search.formats 要包含 json）"

    if not isinstance(data, dict) or "results" not in data:
        return False, "返回的 JSON 里没有 results 字段"
    count = len(data.get("results") or [])
    return True, f"接口正常，测试查询返回 {count} 条结果"


def write_env() -> str:
    if not ENV.exists():
        return f"没有找到 .env，请先跑一次「一键安装.bat」。装好后再回来说一声，我在 .env 里加一行 {KEY}={URL}"

    lines = ENV.read_text(encoding="utf-8", errors="replace").splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith(f"{KEY}="):
            lines[index] = f"{KEY}={URL}"
            ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return f"已更新 .env 里的 {KEY}"

    lines.append(f"{KEY}={URL}")
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return f"已把 {KEY}={URL} 写入 .env"


def main() -> None:
    print("正在验证搜索服务…")
    ok, detail = probe()
    print(f"  {detail}")
    if not ok:
        print()
        print("先别急着改 .env。按这个顺序查：")
        print("  1. Docker Desktop 是否在运行（托盘图标是绿的）")
        print("  2. 命令行执行 docker ps，看有没有 searxng 容器在跑")
        print("  3. 浏览器打开 http://127.0.0.1:8888 能不能搜出东西")
        print("  4. 还不能就执行 docker logs searxng 看日志")
        print()
        input("按回车关闭…")
        return

    print(write_env())
    print()
    print("最后一步：关掉程序的黑窗口，重新双击 start.bat。")
    print("重启后搜索会优先用本地 SearXNG，结果显示【SearXNG】。")
    print()
    input("按回车关闭…")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
