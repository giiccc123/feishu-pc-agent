import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path.home()

# 这些文件属于用户自己的配置和数据，更新时永远不覆盖
PRESERVE = {
    ".env",
    "mcp.json",
    "VERSION.local",
    "定时任务.json",
    "定时状态.json",
    "运行日志.txt",
}
PRESERVE_REL = {
    "searxng/settings.yml",
}


def _current_version() -> str:
    try:
        return (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return "未知"


def _find_source(tmp: Path) -> Path | None:
    """压缩包里可能套了一层文件夹，按内容找 main.py 所在目录。"""
    direct = tmp / "feishu-pc-agent"
    if (direct / "main.py").exists():
        return direct
    if (tmp / "main.py").exists():
        return tmp
    for item in tmp.iterdir():
        if item.is_dir() and (item / "main.py").exists():
            return item
    return None


def package_info(archive: Path) -> dict | None:
    """判断一个 zip 是不是本程序的更新包。不是就返回 None。"""
    archive = Path(archive)
    if archive.suffix.lower() != ".zip" or not archive.is_file():
        return None
    try:
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            if not any(name.endswith("main.py") for name in names):
                return None
            if not any(name.endswith(("agent.py", "tools.py")) for name in names):
                return None
            version = ""
            for name in names:
                if name.endswith("VERSION"):
                    try:
                        version = zf.read(name).decode("utf-8", "replace").strip()
                    except Exception:
                        version = ""
                    break
        return {"version": version or "未标注", "files": len(names)}
    except zipfile.BadZipFile:
        return None


def _safe_extract(zf: zipfile.ZipFile, target: Path) -> None:
    """防止压缩包里的路径穿越，把文件写到程序目录之外。"""
    base = target.resolve()
    for member in zf.infolist():
        name = member.filename
        if name.startswith(("/", "\\")) or ".." in Path(name).parts:
            raise RuntimeError(f"压缩包里有可疑路径：{name}")
        destination = (target / name).resolve()
        if not str(destination).startswith(str(base)):
            raise RuntimeError(f"压缩包里有越界路径：{name}")
    zf.extractall(target)


def _compile_ok() -> tuple[bool, str]:
    """更新后先编译一遍，语法不过就地回滚，不把程序搞挂。"""
    bad = []
    for path in ROOT.rglob("*.py"):
        if "__pycache__" in path.parts or ".backup" in path.parts:
            continue
        result = subprocess.run(
            [sys.executable, "-m", "py_compile", str(path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            bad.append(path.name)
    if bad:
        return False, "、".join(bad[:5])
    return True, ""


def _import_ok() -> tuple[bool, str]:
    """编译过了不代表能跑，真导入一次才算数。

    新版本可能加了依赖，缺库时自动装一次再试，装不上才回滚。
    """
    def run() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", "import agent, tools, main"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=300,
        )

    result = run()
    if result.returncode == 0:
        return True, ""

    error = (result.stderr or "").strip()
    if "No module named" not in error:
        tail = error.splitlines()
        return False, (tail[-1] if tail else "导入失败")[:160]

    print("[更新] 缺依赖，正在安装 requirements.txt 里的库…")
    install = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt",
         "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=1800,
    )
    result = run()
    if result.returncode == 0:
        return True, ""
    tail = (result.stderr or "").strip().splitlines()
    detail = tail[-1] if tail else "导入失败"
    if install.returncode != 0:
        detail = "依赖没装上：" + (install.stderr or "").strip().splitlines()[-1][:120]
    return False, detail[:160]


def _prune_backups(keep: int = 3) -> None:
    """备份只保留最近几次，不然每次更新都多占一份程序体积。"""
    root = ROOT / ".backup"
    if not root.is_dir():
        return
    folders = sorted(
        (item for item in root.iterdir() if item.is_dir()),
        key=lambda item: item.name,
        reverse=True,
    )
    for old in folders[keep:]:
        shutil.rmtree(old, ignore_errors=True)


def _rollback(backup: Path) -> None:
    if not backup.is_dir():
        return
    for item in backup.rglob("*"):
        if item.is_dir():
            continue
        target = ROOT / item.relative_to(backup)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(item, target)
        except Exception:
            pass


def apply_package(archive: Path, log=print) -> tuple[bool, str]:
    """把压缩包里的程序文件替换过来。返回 (成功, 给人看的说明)。"""
    archive = Path(archive)
    info = package_info(archive)
    if info is None:
        return False, "这个压缩包不像本程序的更新包（里面没有 main.py / agent.py）。"

    old_version = _current_version()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = ROOT / ".backup" / stamp

    with tempfile.TemporaryDirectory() as tmp:
        try:
            with zipfile.ZipFile(archive) as zf:
                _safe_extract(zf, Path(tmp))
        except Exception as exc:
            return False, f"解压失败：{exc}"

        source = _find_source(Path(tmp))
        if source is None:
            return False, "压缩包结构不对，没找到 main.py。"

        replaced = 0
        backed = 0
        for item in source.rglob("*"):
            if item.is_dir():
                continue
            rel = item.relative_to(source)
            if any(part in ("__pycache__", ".backup") for part in rel.parts):
                continue
            if rel.name in PRESERVE or rel.as_posix() in PRESERVE_REL:
                log(f"[更新] 跳过用户配置：{rel.as_posix()}")
                continue

            target = ROOT / rel
            try:
                if target.exists():
                    keep = backup / rel
                    keep.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, keep)
                    backed += 1
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, target)
                replaced += 1
            except Exception as exc:
                return False, f"替换 {rel.as_posix()} 失败：{exc}"

    ok, bad = _compile_ok()
    if not ok:
        _rollback(backup)
        return False, f"新代码编译不通过（{bad}），已自动回滚到原来的版本。"

    ok, detail = _import_ok()
    if not ok:
        _rollback(backup)
        return False, f"新代码跑不起来（{detail}），已自动回滚到原来的版本。"

    new_version = _current_version()
    _prune_backups()
    try:
        import memory

        memory.add_event("update", ok=True, version=new_version, files=replaced)
    except Exception:
        pass
    lines = [
        f"已更新 {replaced} 个文件（备份 {backed} 个到 .backup/{stamp}）",
        f"版本：{old_version} → {new_version}",
        "配置 .env、mcp.json、定时任务都保留着，没有动。",
    ]
    return True, "\n".join(lines)


def find_zip() -> Path | None:
    found = []
    for folder in (HOME / "Downloads", HOME / "Desktop", ROOT):
        if folder.is_dir():
            found += list(folder.glob("*.zip"))
    found = [item for item in found if package_info(item)]
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime)


def main() -> None:
    archive = find_zip()
    if archive is None:
        print("没有在「下载」「桌面」里找到本程序的更新包。")
        print("请先把新的压缩包下载下来（不用改名），再双击本文件。")
        return

    print(f"使用压缩包：{archive}")
    ok, message = apply_package(archive)
    print(message)
    if ok:
        print()
        print("下一步：关闭正在运行的黑窗口，重新双击 start.bat。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"更新失败：{exc}")
    sys.exit(0)
