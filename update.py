import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path.home()


def find_zip() -> Path | None:
    found = []
    for folder in (HOME / "Downloads", HOME / "Desktop", ROOT):
        if folder.is_dir():
            found += list(folder.glob("feishu-pc-agent*.zip"))
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime)


def main() -> None:
    archive = find_zip()
    if archive is None:
        print("没有在「下载」「桌面」里找到 feishu-pc-agent*.zip")
        print("请先把新的压缩包下载下来（文件名保持不变），再双击本文件。")
        return

    print(f"使用压缩包：{archive}")
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(tmp)

        # 压缩包里的顶层文件夹可能叫 feishu-pc-agent，也可能被改名成「电脑助手」，
        # 这里按内容找：谁下面有 main.py，谁就是程序目录。
        source = Path(tmp) / "feishu-pc-agent"
        if not source.is_dir():
            candidates = [
                item
                for item in Path(tmp).iterdir()
                if item.is_dir() and (item / "main.py").exists()
            ]
            if not candidates:
                print("压缩包结构不对，里面没找到 main.py。")
                return
            source = candidates[0]

        count = 0
        for item in source.rglob("*"):
            if item.is_dir():
                continue
            rel = item.relative_to(source)
            if rel.name in (".env", "mcp.json"):
                continue  # 配置和密钥永远不覆盖
            target = ROOT / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            count += 1

    print(f"更新完成，共替换 {count} 个文件。配置 .env 未覆盖。")

    env_path = ROOT / ".env"
    if env_path.exists():
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
            changed = False
            for i, line in enumerate(lines):
                key = line.strip()
                if not key.startswith("MAX_STEPS="):
                    continue
                value = key.split("=", 1)[1].strip()
                if value.isdigit() and 0 < int(value) < 300:
                    lines[i] = "MAX_STEPS=300"
                    changed = True
            if changed:
                env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                print("已把 .env 里的 MAX_STEPS 调整为 300。")
        except Exception as exc:
            print(f"调整 .env 失败（不影响使用）：{exc}")

    print()
    print("下一步：关闭正在运行的黑窗口，重新双击 start.bat。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"更新失败：{exc}")
    sys.exit(0)
