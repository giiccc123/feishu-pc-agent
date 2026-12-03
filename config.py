import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

FEISHU_APP_ID = os.getenv("FEISHU_APP_ID", "").strip()
FEISHU_APP_SECRET = os.getenv("FEISHU_APP_SECRET", "").strip()

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
# 多模态模型：需要看图时用它（DeepSeek 当前为 deepseek-flash）
VISION_MODEL = os.getenv("VISION_MODEL", "deepseek-flash").strip()

WORKSPACE = Path(
    os.getenv("WORKSPACE_DIR") or Path.home() / "agent-workspace"
).expanduser().resolve()
WORKSPACE.mkdir(parents=True, exist_ok=True)


def _split_paths(raw: str) -> list[Path]:
    return [Path(p.strip()).expanduser().resolve() for p in raw.split(";") if p.strip()]


# 允许读写的目录，分号分隔；不填就只有 WORKSPACE
ALLOWED_DIRS = _split_paths(os.getenv("ALLOWED_DIRS", "")) or [WORKSPACE]

# 允许免确认启动的程序路径，分号分隔（.exe 或 .lnk 的完整路径）
ALLOWED_APPS = [p.strip() for p in os.getenv("ALLOWED_APPS", "").split(";") if p.strip()]

# 允许使用的用户 open_id，逗号分隔；留空表示应用可用范围内的所有人都能用
ALLOWED_USERS = os.environ.get("ALLOWED_USERS", "").strip()

# 整屏截图的最长边像素。清不清小字靠 zoom 局部放大，不靠拉高整屏分辨率
SCREENSHOT_MAX_SIDE = int(os.getenv("SCREENSHOT_MAX_SIDE", "1280"))

# 截图哪个屏幕：focus=当前前台窗口所在屏（推荐）、primary=主屏、all=所有屏拼接
SCREENSHOT_MONITOR = os.getenv("SCREENSHOT_MONITOR", "focus").strip().lower()

# 前台窗口明显小于屏幕时只截窗口，省像素也更聚焦。设 0 关掉
SCREENSHOT_CROP_WINDOW = os.getenv("SCREENSHOT_CROP_WINDOW", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# 名字里包含这些关键字的程序，一律用计划任务静默提权启动（避免 UAC）
ELEVATED_APPS = [
    k.strip().lower()
    for k in os.getenv(
        "ELEVATED_APPS", "崩坏;米哈游;mihoyo;原神;星穹铁道;启动器"
    ).split(";")
    if k.strip()
]

_raw_steps = int(os.getenv("MAX_STEPS", "300"))
# 0 表示不限步数；小于等于 200 的都是旧版本留下的默认值，一律按 300 算
if _raw_steps == 0:
    MAX_STEPS = 0
else:
    MAX_STEPS = max(300, _raw_steps)

# 单次调用模型的最长等待秒数，超时会自动重试
MODEL_TIMEOUT = int(os.getenv("MODEL_TIMEOUT", "180"))

# 设为 1 表示调模型时强制直连，不看系统代理
LLM_NO_PROXY = os.getenv("LLM_NO_PROXY", "").strip().lower() in ("1", "true", "yes", "on")

# 并行子代理：默认上限 3 个，每个最多 16 步、5 分钟。
# 只有用户明确同意才会真的并行，平时仍然是一个 Agent 从头做到尾。
PARALLEL_MAX_AGENTS = int(os.getenv("PARALLEL_MAX_AGENTS", "3"))
PARALLEL_MAX_STEPS = int(os.getenv("PARALLEL_MAX_STEPS", "16"))
PARALLEL_TIMEOUT = int(os.getenv("PARALLEL_TIMEOUT", "300"))

# 单次任务最长运行时间（秒），防止原地空转一直烧 token
MAX_RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", "3600"))
COMMAND_TIMEOUT = int(os.getenv("COMMAND_TIMEOUT", "120"))
APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT", "180"))
MAX_OUTPUT = 4000

# 自建 SearXNG 地址，填了就用它当主力搜索源，聚合十几个引擎
SEARXNG_URL = os.getenv("SEARXNG_URL", "").strip().rstrip("/")
# 线路偏好：留空=自动探测；direct=强制直连；proxy=强制走代理
FORCE_ROUTE = os.getenv("FORCE_ROUTE", "").strip().lower()
# 这些域名永远直连，逗号分隔，支持后缀匹配，例如 api.deepseek.com,*.cn
NO_PROXY = os.getenv("NO_PROXY", os.getenv("no_proxy", "")).strip()
# 会话历史：保留最近多少条消息原文（20 条 = 10 轮），再多就压成要点
KEEP_MESSAGES = int(os.getenv("KEEP_MESSAGES", "20"))
COMPRESS_SLACK = int(os.getenv("COMPRESS_SLACK", "8"))


def validate() -> None:
    missing = [
        name
        for name, value in (
            ("FEISHU_APP_ID", FEISHU_APP_ID),
            ("FEISHU_APP_SECRET", FEISHU_APP_SECRET),
            ("DEEPSEEK_API_KEY", DEEPSEEK_API_KEY),
        )
        if not value
    ]
    if missing:
        raise SystemExit(f"缺少环境变量: {', '.join(missing)}（复制 .env.example 为 .env 后填写）")
