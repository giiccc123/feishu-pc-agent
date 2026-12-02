"""检查和修复被 setx 写坏的用户环境变量 PATH。

背景：setx 会把值截断到 1024 字符，并且用「系统+用户合并后的 PATH」
覆盖掉原本精简的用户 PATH，结果可能丢掉条目、混入重复项。

这个脚本只动 HKCU\\Environment\\Path（用户级），不碰系统级。
运行前会自动备份成桌面上的 .reg 文件。
"""

import os
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_ENTRY = r"%USERPROFILE%\AppData\Local\Microsoft\WindowsApps"
SYSTEM_PREFIXES = ("c:\\windows", "%systemroot%", "%windir%")


def split_path(raw: str) -> list[str]:
    return [item.strip().strip('"') for item in (raw or "").split(";") if item.strip()]


def analyze(raw: str) -> dict:
    """只看字符串，不碰注册表，方便单独测试。"""
    items = split_path(raw)
    seen: set[str] = set()
    duplicates: list[str] = []
    system_like: list[str] = []
    cleaned: list[str] = []

    for item in items:
        key = item.rstrip("\\").lower()
        if key in seen:
            duplicates.append(item)
            continue
        seen.add(key)
        if key.startswith(SYSTEM_PREFIXES):
            system_like.append(item)
            continue
        cleaned.append(item)

    return {
        "raw": raw,
        "total": len(items),
        "duplicates": duplicates,
        "system_like": system_like,
        "cleaned": cleaned,
        "length": len(raw or ""),
    }


def needs_fix(info: dict) -> bool:
    return bool(info["duplicates"] or info["system_like"] or info["length"] > 900)


def _backup(raw: str) -> Path:
    desktop = Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"
    if not desktop.is_dir():
        desktop = Path.home()
    path = desktop / f"环境变量PATH备份_{datetime.now():%Y%m%d_%H%M%S}.reg"
    content = (
        "Windows Registry Editor Version 5.00\r\n\r\n"
        "[HKEY_CURRENT_USER\\Environment]\r\n"
        f'"Path"="{raw.replace(chr(92), chr(92) * 2)}"\r\n'
    )
    path.write_text(content, encoding="utf-16")  # .reg 需要 UTF-16 LE
    return path


def main() -> None:
    if sys.platform != "win32":
        print("这个脚本只能在 Windows 上运行。")
        return

    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            raw, _ = winreg.QueryValueEx(key, "Path")
    except FileNotFoundError:
        print("用户变量里没有 Path，说明没被改过，不用修复。")
        input("按回车退出…")
        return
    except Exception as exc:
        print(f"读取失败：{exc}")
        input("按回车退出…")
        return

    info = analyze(raw)
    print(f"当前用户 PATH：{info['total']} 项，共 {info['length']} 字符")
    if info["duplicates"]:
        print(f"  重复 {len(info['duplicates'])} 项")
    if info["system_like"]:
        print(f"  混进了系统目录 {len(info['system_like'])} 项（这些本该在系统变量里）")
    if info["length"] > 900:
        print("  长度接近 setx 的 1024 上限，可能已经被截断")

    if not needs_fix(info):
        print()
        print("看起来是正常的，不用改。")
        input("按回车退出…")
        return

    print()
    print("修复后会变成：")
    for item in info["cleaned"] or [DEFAULT_ENTRY]:
        print(f"  {item}")
    print()
    print("只改用户变量，不动系统变量；改之前会先备份到桌面。")
    answer = input("要修复吗？输入 y 回车，直接回车跳过：").strip().lower()
    if answer != "y":
        print("已跳过，什么都没改。")
        input("按回车退出…")
        return

    backup = _backup(raw)
    new_value = ";".join(info["cleaned"] or [DEFAULT_ENTRY])

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "Path", 0, winreg.REG_EXPAND_SZ, new_value)

    print()
    print("已修复。备份文件：")
    print(f"  {backup}")
    print()
    print("要关掉所有已打开的命令行窗口，新开的才生效。")
    print("程序也要重新双击 start.bat。")
    input("按回车退出…")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
