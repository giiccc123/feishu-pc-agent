import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"

KEYS = ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "DEEPSEEK_API_KEY", "WORKSPACE_DIR"]


def read_existing() -> dict:
    values = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def ask(label: str, default: str = "", secret: bool = False) -> str:
    if default:
        hint = "（直接回车保留原值）" if secret else f"（直接回车保留 {default}）"
    else:
        hint = ""
    while True:
        raw = input(f"{label}{hint}：\n> ").strip().strip('"').strip("'")
        value = raw or default
        if value:
            return value
        print("   这一项不能空着，再试一次。\n")


def main() -> None:
    existing = read_existing()

    print("=" * 46)
    print(" 电脑助手 · 配置向导")
    print("=" * 46)
    print("需要填 4 项。App ID / App Secret 在飞书开发者后台")
    print("「凭证与基础信息」里；DeepSeek Key 在 platform.deepseek.com。")
    print("直接粘贴后回车即可，前后的空格和引号会自动去掉。\n")

    app_id = ask("1/4 飞书 App ID（cli_ 开头）", existing.get("FEISHU_APP_ID", ""))
    if not app_id.startswith("cli_"):
        print("   提示：飞书的 App ID 一般以 cli_ 开头，继续但请确认没复制错。\n")

    app_secret = ask("2/4 飞书 App Secret", existing.get("FEISHU_APP_SECRET", ""), secret=True)
    api_key = ask(
        "3/4 DeepSeek API Key（sk- 开头）", existing.get("DEEPSEEK_API_KEY", ""), secret=True
    )
    if not api_key.startswith("sk-"):
        print("   提示：DeepSeek 的 Key 一般以 sk- 开头，继续但请确认没复制错。\n")

    print("4/4 工作目录：Agent 读写文件都在这里。")
    print("    建议放在移动固态上，比如 E:\\agent-workspace")
    print("    盘符在「此电脑」里看，不一定叫 E。")
    workspace = ask("   工作目录", existing.get("WORKSPACE_DIR", "E:\\agent-workspace"))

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
SCREENSHOT_MAX_SIDE={existing.get("SCREENSHOT_MAX_SIDE", "1024")}
SCREENSHOT_MONITOR={existing.get("SCREENSHOT_MONITOR", "focus")}
SEARXNG_URL={existing.get("SEARXNG_URL", "")}
MAX_STEPS={existing.get("MAX_STEPS", "300")}
MAX_RUN_SECONDS={existing.get("MAX_RUN_SECONDS", "3600")}
COMMAND_TIMEOUT={existing.get("COMMAND_TIMEOUT", "120")}
APPROVAL_TIMEOUT={existing.get("APPROVAL_TIMEOUT", "180")}
"""
    ENV_PATH.write_text(content, encoding="utf-8")

    print("\n配置已写入 .env")
    if not os.path.exists(workspace):
        print(f"注意：目录 {workspace} 现在还不存在，程序第一次启动时会自动创建。")
    print("\n下一步：双击 start.bat 启动。")


if __name__ == "__main__":
    main()
