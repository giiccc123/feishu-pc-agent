"""一键安装：装依赖 → 填配置 → 自检 → 告诉你怎么启动。

由「一键安装.bat」调用，不依赖任何第三方库。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"
REQUIRED = [
    "lark-oapi>=1.4.0",
    "openai>=1.40.0",
    "python-dotenv>=1.0.0",
    "pyautogui>=0.9.54",
    "pyperclip>=1.8.2",
    "pywinauto>=0.6.8",
    "pynput>=1.7.6",
    "mcp>=1.2.0",
    "trafilatura>=1.8.0",
]
MIRRORS = [
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "",  # 官方源兜底
]


def line(char="-", width=52):
    print(char * width)


def title(text):
    print()
    line("=")
    print(f"  {text}")
    line("=")
    print()


def ask(prompt, default="", optional=False):
    hint = f"（回车用 {default}）" if default else ("（可留空）" if optional else "")
    while True:
        try:
            raw = input(f"{prompt}{hint}\n> ").strip().strip('"').strip("'")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            sys.exit(1)
        value = raw or default
        if value or optional:
            return value
        print("   这一项不能空着，再填一次。\n")


def read_env():
    data = {}
    if not ENV.exists():
        return data
    for raw in ENV.read_text(encoding="utf-8", errors="replace").splitlines():
        text = raw.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        data[key.strip()] = value.strip()
    return data


def mask(value):
    if not value:
        return "（空）"
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:6] + "***" + value[-2:]


def step(number, total, text):
    print(f"[{number}/{total}] {text}")


def check_python():
    major, minor = sys.version_info[:2]
    print(f"当前 Python：{sys.version.split()[0]}（{sys.executable}）")
    if (major, minor) < (3, 10):
        print()
        print("版本太旧，需要 3.10 或更高。")
        print("装完 Python 后重新双击「一键安装.bat」即可，会自动跳过已装的依赖。")
        print("下载地址：https://www.python.org/downloads/")
        print("安装第一屏务必勾选 Add python.exe to PATH。")
        input("\n按回车退出…")
        sys.exit(2)
    if major < 3 or (major == 3 and minor < 10):
        sys.exit(2)


def install_deps():
    for index, mirror in enumerate(MIRRORS):
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet"] + REQUIRED
        if mirror:
            cmd += ["-i", mirror]
        label = mirror or "官方源"
        print(f"  正在安装依赖（{label}），第一次会慢几分钟…")
        result = subprocess.run(cmd, capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
        if result.returncode == 0:
            print("  依赖安装完成。")
            return True
        print(f"  这个源失败了，换下一个。")
        tail = (result.stderr or result.stdout or "").strip().splitlines()
        if tail:
            print("  " + tail[-1][:160])
    print("  所有源都失败。可以手动执行：")
    print("  " + sys.executable + " -m pip install -r requirements.txt")
    return False


def verify_deps():
    import importlib

    ok = True
    for module in ("lark_oapi", "openai", "dotenv", "PIL", "mcp"):
        try:
            importlib.import_module(module)
        except Exception:
            print(f"  缺少 {module}")
            ok = False
    return ok


def wizard(existing):
    print("需要填 3 项。App ID / App Secret 在飞书开发者后台「凭证与基础信息」里，")
    print("DeepSeek Key 在 platform.deepseek.com 生成。粘贴后回车即可。")
    print()

    app_id = ask("1/3 飞书 App ID（cli_ 开头）", existing.get("FEISHU_APP_ID", ""))
    if not app_id.startswith("cli_"):
        print("   提醒：App ID 一般以 cli_ 开头，确认没复制错。\n")

    app_secret = ask("2/3 飞书 App Secret", existing.get("FEISHU_APP_SECRET", ""))

    api_key = ask("3/3 DeepSeek API Key（sk- 开头）", existing.get("DEEPSEEK_API_KEY", ""))
    if not api_key.startswith("sk-"):
        print("   提醒：DeepSeek Key 一般以 sk- 开头，确认没复制错。\n")

    print("工作目录：AI 读写文件都在这里。直接回车用默认。")
    workspace = ask("   工作目录", existing.get("WORKSPACE_DIR") or str(Path.home() / "agent-workspace"))

    print()
    print("可选的本地搜索（SearXNG）。没装就留空，程序会用必应搜索。")
    searxng = ask("   SearXNG 地址", existing.get("SEARXNG_URL", ""), optional=True)

    content = f"""FEISHU_APP_ID={app_id}
FEISHU_APP_SECRET={app_secret}
DEEPSEEK_API_KEY={api_key}
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
VISION_MODEL={existing.get("VISION_MODEL", "deepseek-flash")}
WORKSPACE_DIR={workspace}
ALLOWED_DIRS={existing.get("ALLOWED_DIRS", "")}
ALLOWED_APPS={existing.get("ALLOWED_APPS", "")}
ALLOWED_USERS={existing.get("ALLOWED_USERS", "")}
SCREENSHOT_MAX_SIDE={existing.get("SCREENSHOT_MAX_SIDE", "1280")}
SCREENSHOT_MONITOR={existing.get("SCREENSHOT_MONITOR", "focus")}
SCREENSHOT_CROP_WINDOW={existing.get("SCREENSHOT_CROP_WINDOW", "1")}
SEARXNG_URL={searxng}
MODEL_TIMEOUT={existing.get("MODEL_TIMEOUT", "180")}
LLM_NO_PROXY={existing.get("LLM_NO_PROXY", "")}
MAX_STEPS={existing.get("MAX_STEPS", "300")}
MAX_RUN_SECONDS={existing.get("MAX_RUN_SECONDS", "3600")}
COMMAND_TIMEOUT={existing.get("COMMAND_TIMEOUT", "120")}
APPROVAL_TIMEOUT={existing.get("APPROVAL_TIMEOUT", "180")}
"""
    ENV.write_text(content, encoding="utf-8")
    return workspace


def _ffmpeg_dirs():
    """FFmpeg 可能待的地方，和视频插件的查找逻辑保持一致。"""
    home = Path.home()
    local = os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))
    dirs = [
        ROOT / "bin",
        Path(local) / "Microsoft" / "WinGet" / "Links",
        home / "scoop" / "shims",
        Path(r"C:\ffmpeg\bin"),
        Path(r"C:\ProgramData\chocolatey\bin"),
    ]
    packages = Path(local) / "Microsoft" / "WinGet" / "Packages"
    if packages.is_dir():
        for item in packages.glob("*FFmpeg*"):
            dirs.extend(path.parent for path in item.glob("*/bin/ffmpeg.exe"))
    return dirs


def find_ffmpeg() -> str:
    import shutil

    found = shutil.which("ffmpeg")
    if found:
        return found
    for folder in _ffmpeg_dirs():
        candidate = Path(folder) / "ffmpeg.exe"
        if candidate.is_file():
            return str(candidate)
    return ""


def _run_quiet(cmd, timeout=900):
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout,
        )
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except Exception as exc:
        return 1, str(exc)


def _winget_ffmpeg() -> bool:
    import shutil

    if not shutil.which("winget"):
        return False
    print("  正在通过 winget 安装 FFmpeg（首次约 100MB，慢一点…）")
    code, output = _run_quiet([
        "winget", "install", "--id", "Gyan.FFmpeg", "-e",
        "--accept-package-agreements", "--accept-source-agreements",
        "--disable-interactivity",
    ])
    if code != 0:
        tail = (output or "").strip().splitlines()
        print("  winget 没装成功" + (f"：{tail[-1][:120]}" if tail else ""))
    return bool(find_ffmpeg())


def _download_ffmpeg() -> bool:
    """winget 用不了时，直接下一个免安装版解压到程序目录的 bin。"""
    import urllib.request
    import zipfile

    mirrors = [
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
        "ffmpeg-master-latest-win64-gpl.zip",
    ]
    target = ROOT / "bin"
    for url in mirrors:
        print(f"  直接下载免安装版：{url.split('/')[2]}")
        tmp = ROOT / "_ffmpeg.zip"
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                step = max(1, total // 10) if total else 5 * 1024 * 1024
                with open(tmp, "wb") as handle:
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        done += len(chunk)
                        if total and done // step != (done - len(chunk)) // step:
                            print(f"    {done * 100 // total}%")
            with zipfile.ZipFile(tmp) as zf:
                wanted = [
                    name for name in zf.namelist()
                    if name.endswith(("bin/ffmpeg.exe", "bin/ffprobe.exe"))
                ]
                if not wanted:
                    print("  压缩包里没有 ffmpeg.exe")
                    continue
                target.mkdir(parents=True, exist_ok=True)
                for name in wanted:
                    with zf.open(name) as src, open(target / Path(name).name, "wb") as dst:
                        dst.write(src.read())
            print(f"  已解压到 {target}")
            return bool(find_ffmpeg())
        except Exception as exc:
            print(f"  下载失败：{type(exc).__name__} {exc}")
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass
    return False


def install_ffmpeg() -> bool:
    if find_ffmpeg():
        print("  已经有 FFmpeg，跳过。")
        return True

    print("  这一步让机器人能读视频（不装也能用，只是看不了视频内容）。")
    try:
        choice = input("  现在装吗？直接回车装，输入 n 跳过：").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if choice == "n":
        print("  已跳过。以后想装：双击「检查配置.bat」，或手动执行 winget install Gyan.FFmpeg")
        return False

    if _winget_ffmpeg() or _download_ffmpeg():
        print(f"  FFmpeg 就绪：{find_ffmpeg()}")
        return True

    print("  自动安装没成功。可以稍后手动执行：winget install Gyan.FFmpeg")
    return False


def check_extras():
    notes = []
    if not find_ffmpeg():
        notes.append("没装 FFmpeg：视频理解插件用不了（其他功能正常）。")
        notes.append("  装法：重新跑一次「一键安装.bat」，或命令行执行 winget install Gyan.FFmpeg")
    if not find_docker():
        notes.append("没装 Docker：本地 SearXNG 搜索用不了（会自动用必应）。")
    return notes


def find_docker() -> str:
    import shutil

    return shutil.which("docker") or ""


def main():
    title("电脑助手 · 一键安装")

    total = 5
    step(1, total, "检查 Python")
    check_python()

    step(2, total, "安装依赖")
    if not install_deps():
        input("\n按回车退出…")
        sys.exit(3)
    if not verify_deps():
        print("  依赖导入失败，先别启动，把上面的报错发出来。")
        input("\n按回车退出…")
        sys.exit(4)

    step(3, total, "安装 FFmpeg（读视频用，可选）")
    install_ffmpeg()

    step(4, total, "填写配置")
    existing = read_env()
    if existing.get("FEISHU_APP_ID") and existing.get("DEEPSEEK_API_KEY"):
        print("  检测到已有配置：")
        print(f"    App ID      {mask(existing.get('FEISHU_APP_ID'))}")
        print(f"    App Secret  {mask(existing.get('FEISHU_APP_SECRET'))}")
        print(f"    DeepSeek    {mask(existing.get('DEEPSEEK_API_KEY'))}")
        print(f"    工作目录    {existing.get('WORKSPACE_DIR')}")
        choice = input("\n  重新填一遍吗？直接回车保留原配置，输入 y 重新填：").strip().lower()
        workspace = existing.get("WORKSPACE_DIR")
        if choice == "y":
            workspace = wizard(existing)
    else:
        workspace = wizard(existing)

    if workspace:
        try:
            Path(workspace).mkdir(parents=True, exist_ok=True)
            print(f"  工作目录就绪：{workspace}")
        except Exception as exc:
            print(f"  工作目录创建失败：{exc}")

    step(5, total, "自检")
    notes = check_extras()
    if notes:
        for note in notes:
            print(f"  · {note}")
    else:
        print("  可选组件齐全。")

    print()
    line("=")
    print("  安装完成")
    line("=")
    print()
    print("  下一步：")
    print("    1. 双击「start.bat」启动")
    print("    2. 窗口出现「已连接飞书长连接」就成功了")
    print("    3. 到飞书里搜你的机器人名字，发一句「你好」")
    print()
    print("  想开机自启：双击「设置开机自启.bat」")
    print("  详细的飞书应用配置见「新手指引.pdf」")
    print()
    input("按回车关闭本窗口…")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消。")
    except Exception as exc:
        print(f"\n安装过程出错：{exc}")
        import traceback

        traceback.print_exc()
        input("\n把上面的报错发出来，按回车退出…")
