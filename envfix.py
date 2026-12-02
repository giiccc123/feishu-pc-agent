"""把注册表里最新的 PATH 并进当前进程。

为什么需要：进程的环境变量在启动那一刻就固定了。
用户装完 FFmpeg、程序没重启，或者从旧终端启动，
子进程（MCP 插件）就看不到新装的工具。
"""

import os
import sys


def _read_registry_path():
    if sys.platform != "win32":
        return [], []
    import winreg

    pairs = []
    targets = [
        (winreg.HKEY_CURRENT_USER, r"Environment", "用户"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
            "系统",
        ),
    ]
    for hive, sub_key, label in targets:
        try:
            with winreg.OpenKey(hive, sub_key, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
                pairs.append((label, value))
        except Exception:
            continue
    return [p[1] for p in pairs], [p[0] for p in pairs]


def refresh_path() -> str:
    """返回一句可以打进日志的说明。非 Windows 上什么也不做。"""
    if sys.platform != "win32":
        return ""

    raw_values, labels = _read_registry_path()
    if not raw_values:
        return ""

    current = os.environ.get("PATH", "")
    seen = {
        item.strip().rstrip("\\").lower()
        for item in current.split(os.pathsep)
        if item.strip()
    }

    added = []
    for raw in raw_values:
        expanded = os.path.expandvars(raw)
        for item in expanded.split(os.pathsep):
            part = item.strip().strip('"')
            if not part:
                continue
            key = part.rstrip("\\").lower()
            if key in seen:
                continue
            seen.add(key)
            added.append(part)

    if not added:
        return "PATH 已是最新"

    os.environ["PATH"] = current + os.pathsep + os.pathsep.join(added)
    preview = "、".join(added[:3])
    more = f" 等 {len(added)} 项" if len(added) > 3 else ""
    return f"已从注册表补入 PATH：{preview}{more}"


if __name__ == "__main__":
    print(refresh_path() or "非 Windows 环境，跳过")
