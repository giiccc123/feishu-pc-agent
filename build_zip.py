"""打包脚本：把源码打成两个 zip，批处理转成 GBK + CRLF。

之前用 sed 转行尾，写错一个字符就会静默失效，
打出来的 .bat 是纯 LF，Windows 上 start.bat 直接跑不起来。
这里显式校验，不合格就不出包。
"""

import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT.parent
STAGE = Path("/tmp/build")

COPY = [
    "*.py", "VERSION", "requirements.txt", ".env.example",
    "mcp.json", "mcp.json.example", "预置记忆.json",
    "README.md", "0-开始使用.txt", "新手指引.html", "新手指引.pdf",
    "插件", "searxng",
]
SKIP_PARTS = {"__pycache__", ".backup"}
SKIP_FILES = {"searxng/settings.yml"}
# 打包脚本自己不需要发给用户
SKIP_NAMES = {"build_zip.py"}
TARGETS = {"电脑助手": "电脑助手-完整安装包.zip", "feishu-pc-agent": "feishu-pc-agent.zip"}


def bat_bytes(path: Path) -> bytes:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    crlf = text.replace("\n", "\r\n")
    try:
        data = crlf.encode("gbk")
    except UnicodeEncodeError as exc:
        raise SystemExit(f"{path.name} 里有 GBK 编不了的字符：{exc}")
    if b"\r\n" not in data or data.count(b"\r\n") != crlf.count("\r\n"):
        raise SystemExit(f"{path.name} 转 CRLF 失败")
    bare = data.count(b"\n") - data.count(b"\r\n")
    if bare:
        raise SystemExit(f"{path.name} 仍有 {bare} 处裸 LF")
    return data


def stage_into(target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for pattern in COPY:
        for src in ROOT.glob(pattern):
            if src.name in SKIP_NAMES:
                continue
            dst = target / src.name
            if src.is_dir():
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(src, dst)

    for skip in SKIP_FILES:
        path = target / skip
        if path.exists():
            path.unlink()

    for bat in ROOT.glob("*.bat"):
        (target / bat.name).write_bytes(bat_bytes(bat))


def verify(zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path) as zf:
        bad = zf.testzip()
        if bad:
            raise SystemExit(f"{zip_path.name} 里 {bad} 损坏")
        names = zf.namelist()
        if any("__pycache__" in n for n in names):
            raise SystemExit(f"{zip_path.name} 混进了 __pycache__")
        if any(n.endswith("/.env") or n == ".env" for n in names):
            raise SystemExit(f"{zip_path.name} 混进了 .env（密钥泄露）")
        bats = [n for n in names if n.lower().endswith(".bat")]
        if len(bats) < 8:
            raise SystemExit(f"{zip_path.name} 只有 {len(bats)} 个 bat，少了")
        for name in bats:
            data = zf.read(name)
            bare = data.count(b"\n") - data.count(b"\r\n")
            if bare:
                raise SystemExit(f"{zip_path.name} 里的 {name} 有 {bare} 处裸 LF")
            data.decode("gbk")  # 能解码说明编码一致
        if not any(n.endswith("main.py") for n in names):
            raise SystemExit(f"{zip_path.name} 缺少 main.py")


def build() -> None:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir(parents=True)
    for folder, zip_name in TARGETS.items():
        target = STAGE / folder
        stage_into(target)
        archive = OUT / zip_name
        if archive.exists():
            archive.unlink()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(target.rglob("*")):
                if item.is_file():
                    zf.write(item, item.relative_to(STAGE).as_posix())
        verify(archive)
        print(f"{zip_name:28} {archive.stat().st_size // 1024:5} KB  OK")


if __name__ == "__main__":
    build()
    print("打包完成，所有 .bat 均为 GBK + CRLF")
    sys.exit(0)
