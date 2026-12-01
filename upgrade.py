"""自我升级：AI 写补丁 -> 人工确认 -> 应用 / 回滚。

只允许改 tools.py 和 agent.py。所有修改先落在「待升级」目录，
校验通过且用户发 /应用升级 之后才覆盖正式文件，覆盖前自动备份。
"""

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PENDING = ROOT / "待升级"
BACKUP = ROOT / "备份"
RESTART_FLAG = ROOT / ".restart"

# 允许自我修改的文件：加工具、改提示词
ALLOWED = ("tools.py", "agent.py")


def _stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _syntax_error(path: Path) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "py_compile", str(path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode == 0:
        return ""
    return (result.stderr or result.stdout).strip()[-800:]


def _import_error() -> str:
    """在真实环境里导入一次，能抓到语法检查抓不到的运行期错误。"""
    result = subprocess.run(
        [sys.executable, "-c", "import tools, agent"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode == 0:
        return ""
    return (result.stderr or result.stdout).strip()[-800:]


def pending_files() -> list[Path]:
    if not PENDING.is_dir():
        return []
    return sorted(PENDING.glob("*.py"))


def propose(name: str, content: str) -> str:
    name = Path(name).name
    if name not in ALLOWED:
        return f"只能升级 {' 或 '.join(ALLOWED)}，不能改 {name}。"
    if not content.strip():
        return "文件内容是空的，没有写入。"

    PENDING.mkdir(exist_ok=True)
    target = PENDING / name
    target.write_text(content, encoding="utf-8")

    error = _syntax_error(target)
    if error:
        target.unlink(missing_ok=True)
        return f"{name} 语法检查没过，已丢弃，原文件没动。\n{error}"

    return (
        f"{name} 已放进「待升级」，语法检查通过（{len(content)} 字符）。\n"
        "发 /应用升级 生效，或发 /放弃升级 丢弃。"
    )


def _latest_backup(name: str) -> Path | None:
    if not BACKUP.is_dir():
        return None
    items = sorted(BACKUP.glob(f"{name}.*.bak"))
    return items[-1] if items else None


def _restore_latest() -> list[str]:
    restored = []
    for name in ALLOWED:
        backup = _latest_backup(name)
        original = ROOT / name
        if backup and original.exists():
            shutil.copy2(backup, original)
            restored.append(name)
    return restored


def apply() -> str:
    files = pending_files()
    if not files:
        return "没有待升级的文件。"

    RESTART_FLAG.unlink(missing_ok=True)
    stamp = _stamp()
    BACKUP.mkdir(exist_ok=True)
    for item in files:
        original = ROOT / item.name
        if original.exists():
            shutil.copy2(original, BACKUP / f"{item.name}.{stamp}.bak")

    for item in files:
        shutil.copy2(item, ROOT / item.name)

    error = _import_error()
    if error:
        restored = _restore_latest()
        return (
            "新代码导入失败，已经自动回滚"
            f"（{'、'.join(restored) or '无需还原'}），原文件完好。\n{error}"
        )

    for item in files:
        item.unlink(missing_ok=True)
    RESTART_FLAG.write_text(stamp, encoding="utf-8")
    names = "、".join(item.name for item in files)
    return f"已升级 {names}，正在重启生效…"


def rollback() -> str:
    RESTART_FLAG.unlink(missing_ok=True)
    restored = _restore_latest()
    if not restored:
        return "没有可用的备份，没法回滚。"
    RESTART_FLAG.write_text(_stamp(), encoding="utf-8")
    return "已回滚到上一版（" + "、".join(restored) + "），正在重启…"


def drop() -> str:
    files = pending_files()
    for item in files:
        item.unlink(missing_ok=True)
    return f"已丢弃 {len(files)} 个待升级文件。" if files else "没有待升级的文件。"


def history() -> str:
    items = sorted(BACKUP.glob("*.bak")) if BACKUP.is_dir() else []
    pending = pending_files()
    lines = []
    if pending:
        lines.append("待升级：" + "、".join(p.name for p in pending))
    if items:
        lines.append("最近备份（新→旧）：")
        lines.extend(item.name for item in reversed(items[-8:]))
    if not lines:
        return "还没有升级记录。"
    return "\n".join(lines)


def take_restart_flag() -> bool:
    """start.bat 循环重启用：有标记就删掉并返回 True。"""
    if RESTART_FLAG.exists():
        RESTART_FLAG.unlink(missing_ok=True)
        return True
    return False


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    actions = {
        "apply": apply,
        "rollback": rollback,
        "drop": drop,
        "history": history,
    }
    handler = actions.get(action)
    print(handler() if handler else "用法：python upgrade.py [apply|rollback|drop|history]")
