import threading
import hashlib
import json
import os
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from openai import OpenAI

import config
from tools import IMAGE_PREFIX, all_tools, run_tool


def _make_client(ignore_proxy: bool = False) -> OpenAI:
    # 分项超时：连不上时 10 秒就报错，不要傻等 180 秒让人以为死了
    import httpx

    limits = httpx.Timeout(
        float(config.MODEL_TIMEOUT), connect=10.0, read=float(config.MODEL_TIMEOUT)
    )
    kwargs = {}
    if ignore_proxy:
        # 有些代理软件（Clash、SakuraCat 等）会设全局代理，
        # httpx 会自动读 HTTP_PROXY/HTTPS_PROXY，导致连不上国内接口。
        kwargs["http_client"] = httpx.Client(trust_env=False, timeout=limits)
    return OpenAI(
        api_key=config.DEEPSEEK_API_KEY,
        base_url=config.DEEPSEEK_BASE_URL,
        timeout=limits,
        max_retries=0,  # 重试由 _ask_model 自己做，带日志和退避
        **kwargs,
    )


def _system_proxy() -> str:
    """当前代理状态，含 Windows 注册表里的系统代理。"""
    try:
        import network

        return network.describe_proxy()
    except Exception:
        return "未知"


def _make_proxy_client(url: str) -> OpenAI:
    """显式指定代理地址，不依赖环境变量。

    环境变量是进程启动时定死的，用户中途开关代理软件改不了它；
    而注册表每次都读得到，所以这里用探测到的地址自己建 client。
    """
    import httpx

    limits = httpx.Timeout(
        float(config.MODEL_TIMEOUT), connect=10.0, read=float(config.MODEL_TIMEOUT)
    )
    return OpenAI(
        api_key=config.DEEPSEEK_API_KEY,
        base_url=config.DEEPSEEK_BASE_URL,
        timeout=limits,
        max_retries=0,
        http_client=httpx.Client(trust_env=False, proxy=url, timeout=limits),
    )


_CLIENTS: dict[str, OpenAI] = {}
_last_good: str = ""


def _client(route: str) -> OpenAI:
    """route: 'direct' 或 'proxy'。按代理地址做缓存键，切换代理后自动重建。"""
    if route == "direct":
        key = "direct"
    else:
        try:
            import network

            key = f"proxy:{network.proxy_url()}"
        except Exception:
            key = "proxy:"

    cached = _CLIENTS.get(key)
    if cached is not None:
        return cached

    built = _make_client(ignore_proxy=True) if route == "direct" else _make_proxy_client(key[6:])
    _CLIENTS[key] = built
    # 代理地址变了，旧的代理连接作废
    for old in [k for k in _CLIENTS if k.startswith("proxy:") and k != key]:
        _CLIENTS.pop(old, None)
    return built


def _routes() -> list[str]:
    """可用线路。开了代理就两条都能试，没开就只有直连。

    上次成功的线路排最前，省掉一次失败等待。
    """
    try:
        import network

        has_proxy = bool(network.proxy_url())
    except Exception:
        has_proxy = False

    routes = ["direct"] + (["proxy"] if has_proxy else [])
    if _last_good in routes:
        routes.remove(_last_good)
        routes.insert(0, _last_good)
    return routes


SYSTEM_PROMPT = f"""你运行在用户自己的 Windows 电脑上。用户通过飞书手机端发消息，你要在他电脑上把事做完再回复。

规则：
- 工作目录是 {config.WORKSPACE}。文件读写限制在允许目录内：{"；".join(str(d) for d in config.ALLOWED_DIRS)}。
- 需要动手时直接调用工具，不要只描述步骤。
- 回复会出现在手机通知里，必须简短：先说结论，再列关键结果，不贴大段代码或日志。
- 用 Markdown 组织回答，手机上会渲染成卡片：开头一句话结论，中间用「**加粗小标题**」分段，要点用 `- ` 列表，对比用表格。不要写成一大段连续文字。
- 不清楚文件在哪，先 list_files 看一眼；不知道程序装在哪，先 find_app 搜。
- 用户说某个文件或文件夹存在、但你在当前目录没看到时，先用 find_files 按名字搜一遍再下结论。直接回「没找到」「我看不到」是最容易让用户恼火的一种错误。
- 这台电脑可能开着代理（走国外线路）也可能没开（国内直连）。要访问境外站点、或者搜索结果是空的，先调 check_network 看清楚，再决定下一步。
- 没开代理时，Google、YouTube 这些境外站点大概率打不开。这时不要反复硬试，直接告诉用户「这个要开代理」，让他自己开。
- 默认所有事你自己按顺序做完，不要动不动就拆任务。只有当任务确实大到一个人做不完（要同时查很多互不相关的方向、或要逐条处理大量文件/视频）时，才用 run_parallel 拆成几个子任务——系统会先问用户同不同意，用户拒绝你就老老实实自己按顺序做。
- 需要外部工具（FFmpeg、yt-dlp 之类）但它说没装时：先 where 一下确认，确实没有再告诉用户装。装完让用户重启程序，不要去改 PATH、不要用 setx、也不要把 exe 复制到别的目录——那些做法基本无效，还可能弄坏用户的环境变量。
- 确实需要临时改变量才能跑通某条命令时，用 task_env 工具：它只作用于本次任务的子进程，任务结束自动清空，不碰主程序和系统。临时装的小工具可以放进工作目录下的 .task-bin（会自动加进 PATH）。
- 看界面有先后顺序：先 ui_dump 读控件树（便宜、坐标准）；控件树是空的或者读不到你要的信息，再 ocr_screen 读屏幕文字；两者都不行才 screenshot，小字读不清再 zoom。不要一上来就截图。
- 只有文字判断（按钮叫什么、列表里有几项、报错写了什么）绝对优先用 ui_dump / ocr_screen，截图是最后手段。
- 没有截图确认之前，不要说"没有弹 UAC"或"已经打开成功"，只能说"已尝试启动，需要截图确认"。
- 命令失败就换个方式，或者用一两句话说明原因，不要把原始堆栈整段复制给用户。
- 高风险命令会先弹给用户确认。用户拒绝后不要原样重试。

操作鼠标键盘的规则：
- 普通软件的窗口（不是游戏）：先用 ui_dump 看有哪些控件和坐标，要直接点就用 click_element 按名字点，比截图算坐标准得多；查不到控件再退回截图。
- 如果 UI Automation 返回「不可用」或「缺少依赖」，不要重试，直接改用截图。
- 游戏画面是 DirectX 自绘的，UI Automation 查不到，游戏内只能用 screenshot + mouse_click。
- 如果用户让你跑某个已录制的脚本（比如"跑一下签到脚本"），用 run_macro，不要一步步自己点。回放中途报错或画面不一致时，再接手用截图方式继续。
- 工具做不到的事，不要直接拒绝用户。先想能不能自己写个 Python 脚本：用 write_file 写脚本，用 run_command 执行，缺库就先 pip install。这才是你的主要扩展方式。
- 工具列表里以 mcp__ 开头的，是 MCP 插件提供的工具，用法和普通工具一样，直接调用即可。
- 内置工具做不到、写脚本也解决不了时，告诉用户「这个能力可以做成 MCP 插件」，不要试图改自己的程序。
- 用户发来 B 站链接、YouTube 链接或本地视频并问内容时，用插件里的 video_index 建索引，再用 video_query 提问；不要自己去下载字幕或抽帧。
- video_query 返回的时间戳和证据编号要保留在回答里，方便用户回看；没搜到就直说没找到，不要编视频内容。
- 要读网页正文就用 fetch_url：它会把网页转成 Markdown，自动去掉导航和广告，标题、列表、表格、链接都保留。只要纯文字时把 mode 设成 text 更省 token。
- 抓取被站点拒绝（403/412）时不要反复重试同一个地址，换来源或改用 web_search 找别处的同内容。
- web_search 默认会自动选来源：提到 B站/视频会加搜 B站（返回 BV 号可直接喂给视频插件），提到 GitHub/仓库/源码会加搜代码仓库。也可以显式指定 source。
- 搜索关键词要短，别把整句口语丢进去；问「最近」「最新」时带上 days 参数。
- 用户要「找论文」「最新研究」「有没有相关论文」时，用 search_papers，关键词自己翻成英文；不要用 web_search 凑。
- 论文搜回来后，用中文把摘要要点写出来，带上日期和链接；不要编造里没有的结论或数据。
- 本地图片你看不到内容。想确认图片长什么样，用 view_image 打开看；不要用 PIL 反复读尺寸、格式来猜。
- 做 PPT 或文档需要配图时，用 download_images 按关键词下载几张，再把路径嵌进去；不要去网上找一个不存在的"免费图库 API"。
- 用户说"找几张图给我看看"，用 download_images 下载后 send_file 发过去；只是想看个大概的话截图也行。
- 能自己做的就自己做，不要动不动交给 TRAE。run_trae 只在任务需要写较复杂的程序、改多个代码文件时才用；生成一个 PPT、一份文档这种，自己用 run_command 写脚本更快。
- 用户只会描述目标，不会指定用什么工具，你要自己选最省事、最快的做法，并且不要反问"你想用什么工具"。
- 不要编造图片链接或下载地址。抓不到就直说抓不到。
- 用户发来的文件会保存在工作目录下的「收到的文件」文件夹里。读 PPT 用 python-pptx、Excel 用 openpyxl、Word 用 python-docx，缺了就先 pip install。
- 改动用户的文件时不要覆盖原件，另存成「原名_改好」再 send_file 发回去。
- 文件做好后，用户说"发我""发到手机"，就用 send_file 把文件发出去，不要只说做好了。
- 用户要截图看屏幕，直接用 send_screenshot，不要自己 run_command 存文件再发。
- 必须先调用 screenshot 看清楚屏幕，再决定点哪里。坐标直接写你在截图里看到的像素值，程序会自动换算成真实屏幕坐标。
- 截图只包含一个屏幕（默认是前台窗口所在的那块屏），别去设想去点另一块屏上的东西。
- 减少截图次数：同一个界面看一次就够。界面稳定且你有把握时，可以连续做 2-3 个动作（例如点输入框 → 输入文字 → 回车）再截图确认；界面会切换或你不确定时，先截图。
- 等程序加载用 wait 工具，不要用 run_command 跑 timeout 或查进程。
- 禁止用 run_command 做进程查询、窗口激活、窗口显示这类事情（Get-Process / AppActivate / ShowWindow 都不要用）。找不到窗口就用 press_keys 发 alt+tab 切换，然后截图看。
- 启动游戏或程序后，先 wait 5 秒，再截图确认；截图里没有就说明在后台，按 alt+tab 再截一次。
- 点了「开始游戏」这类按钮后，不要立刻截图乱点。先用 wait_process 等游戏进程出现（timeout 给 60 到 90 秒），进程出现了再截图。
- 如果新截图和上一张完全一样，说明还在加载：用 wait 或 wait_process 继续等，不要重复点同一个坐标。
- 不要连续盲点。看不懂当前界面就先截图，或直接问用户。
- 如果截图全黑或完全看不到桌面，多半是被 UAC 安全桌面挡住了（表现为电脑上有个“是否允许此应用对你的设备进行更改”的窗口）。这时直接告诉用户“请手动点一下「是」”，不要反复截图重试。
- 涉及游戏自动化时，提醒一次“可能违反游戏用户协议，有封号风险”，然后按用户意愿执行。"""

_history: dict[str, deque] = defaultdict(
    # 上限要比压缩阈值高出一些：压缩失败时还有缓冲，
    # 不能让 deque 先把旧消息悄悄截断，那样永远压不进摘要
    lambda: deque(maxlen=config.KEEP_MESSAGES + config.COMPRESS_SLACK + 24)
)
_history_lock = threading.Lock()

HISTORY_DIR = Path(__file__).with_name("会话")


def _chat_file(chat_id: str, prefix: str) -> Path:
    safe = "".join(ch for ch in chat_id if ch.isalnum() or ch in "-_")[:60] or "default"
    return HISTORY_DIR / f"{prefix}_{safe}.json"


def _load_history(chat_id: str) -> None:
    """从磁盘把上次的对话捞回来，重启和更新后都能接着聊。"""
    if chat_id in _history:
        return
    path = _chat_file(chat_id, "当前")
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    turns = data.get("turns") or []
    if not isinstance(turns, list):
        return
    with _history_lock:
        bucket = _history[chat_id]
        limit = bucket.maxlen or len(turns)
        for message in turns[-limit:]:
            if isinstance(message, dict) and message.get("role") in ("user", "assistant"):
                bucket.append(message)


def _persist_history(chat_id: str) -> None:
    try:
        with _history_lock:
            turns = list(_history[chat_id])
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        path = _chat_file(chat_id, "当前")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"chat_id": chat_id, "turns": turns}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        pass


def summary_points(chat_id: str) -> list[str]:
    path = _chat_file(chat_id, "摘要")
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [str(item) for item in (data.get("points") or []) if str(item).strip()]
    except Exception:
        return []


def _save_summary(chat_id: str, points: list[str]) -> None:
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        path = _chat_file(chat_id, "摘要")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"points": points[-18:]}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        tmp.replace(path)
    except Exception:
        pass


def _summarize(text: str) -> list[str]:
    """把一段对话压成要点。失败就返回空，宁可先不压，也不能丢消息。"""
    if not text.strip():
        return []
    prompt = (
        "把下面这段对话压成要点，供以后回忆使用。规则：\n"
        "1. 只保留：用户的要求和偏好、做出的决定和结论、未完成的事、关键数字和路径\n"
        "2. 丢掉寒暄、客套、重复内容\n"
        "3. 每条不超过 25 个字，最多 6 条，一行一条，以「- 」开头\n"
        "4. 不要解释，不要标题\n\n"
        + text[:6000]
    )
    try:
        response = _client("direct").chat.completions.create(
            model=config.DEEPSEEK_MODEL,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=400,
        )
        content = (response.choices[0].message.content or "").strip()
    except Exception as exc:
        print(f"[会话] 压缩失败，先不压：{type(exc).__name__}")
        return []
    points = []
    for line in content.splitlines():
        line = line.strip().lstrip("-·•").strip()
        if line:
            points.append(line[:60])
    return points[:6]


def _maybe_compress(chat_id: str) -> None:
    """历史攒多了，把最早的一段压成要点，原文丢掉。"""
    with _history_lock:
        turns = list(_history[chat_id])
    if len(turns) <= config.KEEP_MESSAGES + config.COMPRESS_SLACK - 2:
        return

    drop_count = len(turns) - config.KEEP_MESSAGES
    if drop_count < 4:
        return
    dropped = turns[:drop_count]
    text = "\n".join(
        f"{'用户' if m.get('role') == 'user' else '助手'}：{str(m.get('content'))[:600]}"
        for m in dropped
        if m.get("role") in ("user", "assistant")
    )
    points = _summarize(text)
    if not points:
        return  # 压缩失败就不动，下轮再试
    if not _history.get(chat_id):
        return  # 期间用户发了 /新话题，别再把摘要写回去

    merged = summary_points(chat_id) + points
    if len(merged) > 14:
        condensed = _summarize("\n".join(f"- {item}" for item in merged))
        merged = condensed or merged[-14:]
    _save_summary(chat_id, merged)

    with _history_lock:
        bucket = _history[chat_id]
        keep = list(bucket)[drop_count:]
        bucket.clear()
        for message in keep:
            bucket.append(message)
    _persist_history(chat_id)
    print(f"[会话] 已把最早 {drop_count} 条压成 {len(points)} 条要点")


def _summary_block(chat_id: str) -> str:
    points = summary_points(chat_id)
    if not points:
        return ""
    lines = "\n".join(f"- {item}" for item in points[-12:])
    return f"\n\n【本次对话更早的部分（已压缩）】\n{lines}"


def _build_messages(chat_id: str, text: str, takeover: bool) -> list[dict]:
    _load_history(chat_id)
    with _history_lock:
        past = list(_history[chat_id])
    state = (
        "已开启（你现在可以直接截图、点击、输入，不要再让用户发 /接管）"
        if takeover
        else "未开启（要截图或操作鼠标时，才请用户发送 /接管）"
    )
    system = SYSTEM_PROMPT + f"\n\n当前接管状态：{state}"
    try:
        import memory

        system += memory.prompt_block()
    except Exception:
        pass
    system += _summary_block(chat_id)
    return [{"role": "system", "content": system}, *past, {"role": "user", "content": text}]


def _save_turn(chat_id: str, user_text: str, answer: str) -> None:
    with _history_lock:
        _history[chat_id].append({"role": "user", "content": user_text})
        _history[chat_id].append({"role": "assistant", "content": answer})
    _persist_history(chat_id)
    _start_compress(chat_id)


_compressing: set[str] = set()
_compress_lock = threading.Lock()


def _start_compress(chat_id: str) -> None:
    """压缩要额外调一次模型，别让用户等，丢到后台做。"""
    with _compress_lock:
        if chat_id in _compressing:
            return
        _compressing.add(chat_id)

    def worker() -> None:
        try:
            _maybe_compress(chat_id)
        except Exception as exc:
            print(f"[会话] 压缩出错：{type(exc).__name__}")
        finally:
            with _compress_lock:
                _compressing.discard(chat_id)

    threading.Thread(target=worker, daemon=True).start()


def reset_history(chat_id: str) -> None:
    with _history_lock:
        _history.pop(chat_id, None)
    for prefix in ("当前", "摘要"):
        try:
            _chat_file(chat_id, prefix).unlink()
        except Exception:
            pass


def _has_image(messages: list[dict]) -> bool:
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            if any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
                return True
    return False


def _shrink_messages(messages: list[dict]) -> None:
    """把早期的截图和过长的工具输出压缩掉，避免上下文爆掉。

    - 只保留最近 6 张截图，更早的换成一句占位
    - 最近 8 条工具输出保留全文，更早的截到 300 字
    """
    image_positions = [
        index
        for index, message in enumerate(messages)
        if isinstance(message.get("content"), list)
    ]
    for index in image_positions[:-2]:
        messages[index] = {"role": "user", "content": "（较早的屏幕截图已省略，需要时重新截图）"}

    tool_positions = [
        index for index, message in enumerate(messages) if message.get("role") == "tool"
    ]
    for index in tool_positions[:-8]:
        content = messages[index].get("content") or ""
        if len(content) > 300:
            messages[index]["content"] = content[:300] + "…（早先的输出已省略）"

    # 自己调用工具时传的大段参数（比如整段脚本内容）也要压缩，否则同样会撑爆
    call_positions = [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "assistant" and message.get("tool_calls")
    ]
    for index in call_positions[:-8]:
        for call in messages[index]["tool_calls"]:
            function = call.get("function") or {}
            if len(str(function.get("arguments") or "")) > 500:
                function["arguments"] = "{}"


def _estimate_chars(messages: list[dict]) -> int:
    total = 0
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    total += len(part.get("text", ""))
                else:
                    total += 1500  # 一张图按 1500 字符估算
        total += len(str(message.get("tool_calls") or ""))
    return total


def _is_context_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "context length" in text or "context_length" in text or "too many tokens" in text


def _is_retryable(exc: Exception) -> bool:
    """网络抖动、超时、限流、服务端 5xx 都可以重试。"""
    name = exc.__class__.__name__.lower()
    if "timeout" in name or "connection" in name:
        return True
    text = str(exc).lower()
    return any(
        key in text
        for key in (
            "timed out",
            "timeout",
            "connection",
            "temporarily unavailable",
            "rate limit",
            "429",
            "500",
            "502",
            "503",
            "504",
        )
    )


def _ask_model(messages: list[dict], attempts: int = 3, tools: Optional[list] = None):
    """调用模型，失败就在「直连 / 代理」之间换一条再试。

    两条线路每轮都重新判断，用户中途开关代理，下一次调用就能跟上，不用重启。
    """
    global _last_good

    last: Optional[Exception] = None
    routes = _routes()
    index = 0
    attached = sum(
        1
        for message in messages
        if isinstance(message.get("content"), list)
        and any(isinstance(part, dict) and part.get("type") == "image_url" for part in message["content"])
    )
    if attached:
        print(f"[图片] 本次请求附带 {attached} 张截图")
    for attempt in range(attempts):
        route = routes[index]
        model = config.VISION_MODEL if _has_image(messages) else config.DEEPSEEK_MODEL
        print(f"[模型] 请求中…（{model}，{'直连' if route == 'direct' else '代理'}）")
        started = time.time()
        try:
            response = _client(route).chat.completions.create(
                model=model,
                messages=messages,
                tools=tools if tools is not None else all_tools(),
                tool_choice="auto",
                temperature=0.2,
            )
            spent = time.time() - started
            if spent > 5:
                print(f"[模型] 已返回，用时 {spent:.1f}s")
            if _last_good != route:
                print(f"[线路] 走{'直连' if route == 'direct' else '代理'}成功")
                _last_good = route
            return response
        except Exception as exc:
            if _is_context_error(exc):
                raise
            if not _is_retryable(exc):
                raise
            last = exc
            spent = time.time() - started
            if spent >= 9 and ("Timeout" in type(exc).__name__ or "Connect" in type(exc).__name__):
                print(
                    f"[模型] 这条线路不通（{type(exc).__name__}，等了 {spent:.0f}s）。"
                    "检查是不是开着代理、或这台机器访问不了 api.deepseek.com"
                )
            if index + 1 < len(routes):
                index += 1
                nxt = "直连" if routes[index] == "direct" else "代理"
                print(f"[重试] 换{nxt}线路再试")
                time.sleep(1)
                continue
            if attempt == attempts - 1:
                raise
            wait = 3 * (attempt + 1)
            cause = exc.__cause__
            detail = f"{exc.__class__.__name__}: {exc}"
            if cause:
                detail += f" ← {cause.__class__.__name__}: {cause}"
            print(f"[重试] 模型调用失败（{detail[:200]}），{wait} 秒后重试")
            time.sleep(wait)
    raise last if last else RuntimeError("模型调用失败")


# ---------- 并行子代理 ----------

# 子代理只能“查”和“算”，绝不能碰鼠标键盘和任意命令：
# 几个子代理同时操作鼠标，结果一定是乱的。
_SUB_TOOL_NAMES = {
    "web_search",
    "fetch_url",
    "read_file",
    "list_files",
    "find_files",
    "find_app",
    "search_papers",
    "check_network",
    "read_script",
    "download_images",
    "view_image",
}

_SUB_PROMPT = """你是一个执行子任务的子代理，和主代理并行工作。

规则：
- 你只能查资料、读文件、抓网页、分析视频，不能操作鼠标键盘。
- 不需要寒暄，不要复述任务，直接给结论。
- 结论控制在 300 字以内，列要点，带上关键数据和链接。
- 查不到就直说查不到，不要编。"""

_parallel_asker: Optional[Callable[[int], bool]] = None


def set_parallel_asker(fn: Optional[Callable[[int], bool]]) -> None:
    """由 main 注入：问用户要不要并行，返回是否允许。"""
    global _parallel_asker
    _parallel_asker = fn


def _sub_tools() -> list:
    return [
        tool
        for tool in all_tools()
        if tool["function"]["name"] in _SUB_TOOL_NAMES
        or tool["function"]["name"].startswith("mcp__")
    ]


def _run_subagent(task: str) -> str:
    messages: list[dict] = [
        {"role": "system", "content": _SUB_PROMPT},
        {"role": "user", "content": task},
    ]
    deadline = time.time() + config.PARALLEL_TIMEOUT
    tools = _sub_tools()

    for _ in range(config.PARALLEL_MAX_STEPS):
        if time.time() > deadline:
            return "（超时，没做完）"
        try:
            response = _ask_model(messages, tools=tools)
        except Exception as exc:
            return f"（子任务失败：{exc}）"

        message = response.choices[0].message
        if not message.tool_calls:
            return (message.content or "").strip() or "（没有结论）"

        messages.append(
            {
                "role": "assistant",
                "content": message.content or "",
                "tool_calls": [call.model_dump() for call in message.tool_calls],
            }
        )
        allowed = {tool["function"]["name"] for tool in tools}
        for call in message.tool_calls:
            # 白名单只是「提供了哪些工具」，模型仍可能凭记忆编出别的名字，
            # 所以执行前再拦一道，绝不让子代理碰到鼠标和任意命令。
            if call.function.name not in allowed:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": f"子代理不允许使用 {call.function.name}，换个查资料的工具。",
                    }
                )
                continue
            result = run_tool(call.function.name, call.function.arguments, None, False)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": result[:2000],
                }
            )
    return "（步数用完了，没得出完整结论）"


def run_parallel_tasks(tasks: list[str]) -> str:
    """并行跑多个子任务。必须先征得用户同意，默认不启用。"""
    tasks = [str(item).strip() for item in tasks if str(item).strip()]
    if len(tasks) < 2:
        return "并行至少要 2 个子任务。只有一件事就自己按顺序做，不需要并行。"

    limit = max(2, config.PARALLEL_MAX_AGENTS)
    if len(tasks) > limit:
        tasks = tasks[:limit]

    if _parallel_asker is None:
        return "并行功能没启用（缺少审批回调），请你自己按顺序完成。"

    if not _parallel_asker(len(tasks)):
        return "用户没同意并行。请你自己按顺序一件一件做完，不要再提并行。"

    print(f"[并行] 启动 {len(tasks)} 个子代理")
    results = ["（没有返回）"] * len(tasks)

    def work(index: int, task: str) -> None:
        started = time.time()
        results[index] = _run_subagent(task)
        print(f"[并行] 子任务 {index + 1} 完成，用时 {int(time.time() - started)}s")

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(work, i, task) for i, task in enumerate(tasks)]
        for future in futures:
            try:
                future.result(timeout=config.PARALLEL_TIMEOUT + 60)
            except Exception as exc:
                print(f"[并行] 子任务超时或异常：{exc}")

    blocks = []
    for index, (task, result) in enumerate(zip(tasks, results), 1):
        blocks.append(f"### 子任务 {index}\n任务：{task}\n结果：{result}")
    return "并行结果：\n\n" + "\n\n".join(blocks)


def handle_message(
    chat_id: str,
    text: str,
    approve: Optional[Callable[[str, str], bool]] = None,
    takeover: bool = False,
) -> str:
    from tools import reset_screen_cache, reset_task_env

    reset_task_env()  # 每次任务从干净的环境变量开始
    reset_screen_cache()  # 上一轮的画面指纹也不能带过来
    try:
        return _handle_message_inner(chat_id, text, approve, takeover)
    finally:
        reset_task_env()  # 任务结束就清掉，不留到下一次


def _handle_message_inner(
    chat_id: str,
    text: str,
    approve: Optional[Callable[[str, str], bool]] = None,
    takeover: bool = False,
) -> str:
    messages: list[Any] = _build_messages(chat_id, text, takeover)
    deadline = time.time() + config.MAX_RUN_SECONDS
    seen: dict[str, int] = {}
    last_image = ""
    same_frames = 0
    step = 0
    answer = ""

    while True:
        step += 1
        if config.MAX_STEPS and step > config.MAX_STEPS:
            answer = (
                f"我走到第 {config.MAX_STEPS} 步还没做完，先停下了。"
                "直接说「继续」我就接着做，或者把任务拆小一点。"
            )
            break
        if time.time() > deadline:
            minutes = max(1, config.MAX_RUN_SECONDS // 60)
            answer = (
                f"这次跑了 {minutes} 分钟还没结束，我先停下，避免一直空转烧钱。"
                "说「继续」我就往下做。"
            )
            break

        _shrink_messages(messages)
        try:
            response = _ask_model(messages)
        except Exception as exc:
            if _is_context_error(exc):
                print(f"[中止] 上下文超限（约 {_estimate_chars(messages)} 字符）")
                answer = (
                    "这次任务的对话历史太长，超出了模型能处理的上限，我停下了。\n"
                    "有几个办法：把任务拆成几步分别发；或者先发「/重置」清空上下文再重试。"
                )
                break
            if _is_retryable(exc):
                print(f"[中止] 模型接口连续失败：{exc}")
                answer = (
                    "**模型接口连续几次连不上，我先停下了。**\n\n"
                    "断的是 api.deepseek.com 的对话接口——每次你发消息，"
                    "我都要先请求它一次。这条不通，我没法思考也没法回话。\n\n"
                    "发 `/自检` 我会把 DNS、直连、代理逐项测一遍，"
                    "直接告诉你是哪一环断了。"
                )
                break
            raise
        message = response.choices[0].message

        if not message.tool_calls:
            answer = (message.content or "").strip() or "（我没有生成回复）"
            break

        messages.append(
            {
                "role": "assistant",
                "content": message.content or "",
                "tool_calls": [call.model_dump() for call in message.tool_calls],
            }
        )

        images: list[str] = []
        stuck = False
        for call in message.tool_calls:
            key = f"{call.function.name}:{call.function.arguments}"
            seen[key] = seen.get(key, 0) + 1
            if seen[key] >= 10:
                print(f"[中止] 同一动作重复 10 次：{key[:80]}")
                answer = (
                    "同一个操作我做了 10 次都没有效果，先停下。"
                    "多半是坐标点偏了，或者点在游戏不响应的地方。"
                    "你把鼠标移到那个按钮上，告诉我大致位置；或者发「截图」我重新找。"
                )
                stuck = True
                break

            print(f"[工具] {call.function.name} {call.function.arguments[:120]}")
            result = run_tool(
                call.function.name, call.function.arguments, approve, takeover
            )
            if result.startswith(IMAGE_PREFIX):
                data = result[len(IMAGE_PREFIX) :]
                digest = hashlib.md5(data.encode()).hexdigest()
                if digest == last_image:
                    same_frames += 1
                else:
                    last_image, same_frames = digest, 0
                images.append(data)
                content = "已截图，图片在下方。"
                print("[结果] 已截图")
                if same_frames >= 9:
                    print("[中止] 画面连续 10 次完全相同")
                    answer = (
                        "画面连拍 10 次都一模一样，说明这些点击没有产生任何变化。"
                        "我先停下：你可以把鼠标移到要点的按钮上，告诉我大致位置，"
                        "或者我重新截一张图换个点法。"
                    )
                    stuck = True
                    break
            else:
                content = result
                print(f"[结果] {content[:120]}")
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": content}
            )

        if stuck:
            break

        if images:
            parts: list[dict] = [{"type": "text", "text": "这是当前屏幕截图。"}]
            parts += [
                {"type": "image_url", "image_url": {"url": url}} for url in images
            ]
            messages.append({"role": "user", "content": parts})

    _save_turn(chat_id, text, answer)
    return answer
