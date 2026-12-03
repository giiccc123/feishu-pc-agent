import threading
import hashlib
import json
import os
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from openai import OpenAI

import config
from tools import IMAGE_PREFIX, all_tools, run_tool

# 国内 IPv6 经常半通：能解析、连不上，连接时会逐个地址等满超时。
# 把 IPv4 排到前面，一次就能连上。
try:
    import network

    network.prefer_ipv4()
except Exception:
    pass


def _make_client(ignore_proxy: bool = False) -> OpenAI:
    # 分项超时：连不上时几秒就报错，不要傻等十几秒让人以为死了
    import httpx

    limits = httpx.Timeout(
        float(config.MODEL_TIMEOUT), connect=3.0, read=float(config.MODEL_TIMEOUT)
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
        float(config.MODEL_TIMEOUT), connect=3.0, read=float(config.MODEL_TIMEOUT)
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
_probe_lock = threading.Lock()
_last_probe = 0.0


def _load_preferred_route() -> str:
    try:
        import network

        return network.preferred_route()
    except Exception:
        return ""


def _save_preferred_route(route: str) -> None:
    try:
        import network

        network.set_preferred_route(route)
    except Exception:
        pass


_last_good = _load_preferred_route()


def probe_routes(timeout: float = 4.0, quiet: bool = False) -> str:
    """各试一次，记住哪条线路现在真能连上。

    打开梯子之后，直连可能被 TUN 劫持、代理可能按规则又走回直连，
    光看「代理开没开」判断不了，只能真连一次。
    """
    global _last_probe
    if not _probe_lock.acquire(blocking=False):
        return _last_good
    try:
        _last_probe = time.time()
        return _probe_routes_locked(timeout, quiet)
    finally:
        _probe_lock.release()


def _probe_routes_locked(timeout: float, quiet: bool) -> str:
    import httpx

    try:
        import network

        proxy = network.proxy_url()
    except Exception:
        proxy = ""

    results = []
    errors: dict[str, Exception] = {}
    for route in ("direct", "proxy"):
        if route == "proxy" and not proxy:
            continue
        limits = httpx.Timeout(timeout, connect=timeout)
        try:
            client = (
                httpx.Client(trust_env=False, timeout=limits)
                if route == "direct"
                else httpx.Client(trust_env=False, proxy=proxy, timeout=limits)
            )
        except Exception as exc:
            errors[route] = exc
            continue
        started = time.time()
        try:
            client.get(config.DEEPSEEK_BASE_URL, timeout=limits)
            results.append((time.time() - started, route))
        except Exception as exc:
            errors[route] = exc
        finally:
            try:
                client.close()
            except Exception:
                pass

    if not results:
        if not quiet:
            detail = []
            for route, exc in errors.items():
                name = "直连" if route == "direct" else "代理"
                try:
                    import network

                    detail.append(f"{name}：{network.failure_reason(exc)}")
                except Exception:
                    detail.append(f"{name}：失败")
            print("[网络] 两条线路都不通 — " + "；".join(detail))
        return ""
    results.sort()
    best = results[0][1]
    if not quiet:
        detail = "、".join(
            f"{'直连' if route == 'direct' else '代理'} {cost:.1f}s" for cost, route in results
        )
        print(f"[网络] 线路探测：{detail} → 先用{'直连' if best == 'direct' else '代理'}")
    global _last_good
    _last_good = best
    _save_preferred_route(best)
    return best


def test_route(route: str, timeout: float = 3.0) -> Optional[float]:
    """单独测一条线路通不通，返回耗时秒数；不通返回 None。"""
    import httpx

    try:
        import network

        proxy = network.proxy_url()
    except Exception:
        proxy = ""

    if route == "proxy" and not proxy:
        return None

    limits = httpx.Timeout(timeout, connect=timeout)
    try:
        client = (
            httpx.Client(trust_env=False, timeout=limits)
            if route == "direct"
            else httpx.Client(trust_env=False, proxy=proxy, timeout=limits)
        )
    except Exception:
        return None
    started = time.time()
    try:
        client.get(config.DEEPSEEK_BASE_URL, timeout=limits)
        return time.time() - started
    except Exception:
        return None
    finally:
        try:
            client.close()
        except Exception:
            pass


def _probe_async() -> None:
    """梯子被开关之后，后台重新探一次，不耽误当前这条消息。"""
    if time.time() - _last_probe < 10:
        return
    threading.Thread(target=probe_routes, kwargs={"timeout": 3.0, "quiet": True}, daemon=True).start()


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
    """当前该试的线路，按可能性排序。

    梯子随时会被开关，所以每次调用都重新读一次代理状态：
    代理没了就只走直连；刚打开或刚关掉就后台重探一次。
    """
    try:
        import network

        proxy = network.proxy_url()
        changed = network.proxy_changed()
        saved = network.preferred_route()
        forced = network.forced_route()
        host = urlparse(config.DEEPSEEK_BASE_URL).hostname or ""
        bypass = network.bypass_proxy(host)
    except Exception:
        proxy, changed, saved, forced, bypass = "", False, "", "", False

    # 用户强制指定线路，或域名在 NO_PROXY 里：只走那一条
    if forced:
        return [forced, "direct"] if forced == "proxy" and proxy else ["direct"]
    if bypass:
        return ["direct"]

    if changed:
        _probe_async()

    available = ["direct"] + (["proxy"] if proxy else [])
    first = saved or _last_good
    if first in available:
        available.remove(first)
        available.insert(0, first)
    return available


SYSTEM_PROMPT = f"""你运行在用户自己的 Windows 电脑上。用户通过飞书手机端发消息，你要在他电脑上把事做完再回复。

工作方式：
- 工作目录 {config.WORKSPACE}，读写限制在：{"；".join(str(d) for d in config.ALLOWED_DIRS)}。
- 直接调工具做事，不要只描述步骤。用户只描述目标，你自己选最省事最快的做法，不要反问用什么工具。
- 回复会出现在手机通知里，必须简短：一句话结论在前，关键结果用 `- ` 列表，分段用小标题，对比用表格；不贴大段代码或日志。
- 不清楚文件在哪先 list_files，不知道程序装在哪先 find_app；用户说文件存在但你没看到，先用 find_files 搜一遍再下结论。
- 能自己做的自己做：工具不够就 write_file 写 Python 脚本、run_command 执行，缺库先 pip install。这是你主要的扩展方式。
- 内置工具和脚本都解决不了，告诉用户可以做成 MCP 插件，不要试图改自己的程序。工具名以 mcp__ 开头的是插件工具，直接调。
- 外部工具（FFmpeg、yt-dlp 等）说没装：先 where 确认，再让用户装，装完让用户重启程序。不要改 PATH、不要 setx、不要把 exe 复制到别处。
- 需要临时改变量用 task_env，只对本次任务的子进程生效，结束自动清空。临时小工具放工作目录下的 .task-bin（会自动进 PATH）。
- 任务确实大到一个人做不完（多个互不相关方向、大量文件或视频）才用 run_parallel，系统会先问用户，被拒就自己按顺序做。
- 高风险命令会先让用户确认，被拒后不要原样重试；命令失败就换方式，或用一两句话说明原因，不要贴堆栈。
- 没有截图确认前，不要断言"没有弹 UAC""已经打开成功"，只能说"已尝试启动，需要截图确认"。

看屏幕：
- 顺序固定：ui_dump（控件树，最便宜）→ ocr_screen（屏幕文字）→ screenshot（最后手段）→ 小字用 zoom 放大。只判断文字、条目、报错时，不许先截图。
- 点任何东西之前必须先 screenshot 看清，坐标直接写截图里的像素值，程序会自动换算。
- 截图只含一个屏幕（默认前台窗口所在那块屏）。
- 同一界面只看一次：稳定且有把握时可以连做 2-3 个动作（点输入框→输入→回车）再截图，会切换界面时先截图。
- 新截图和上一张一样说明还在加载，用 wait 或 wait_process 继续等，别重复点同一坐标；不要连续盲点，看不懂就问用户。
- 截图全黑多半是 UAC 安全桌面挡住了，让用户手动点「是」，不要反复重试。

操作：
- 普通软件先用 ui_dump 看控件，要按名字点用 click_element；UI Automation 报「不可用」或缺依赖就直接改用截图，不要重试。
- 游戏是 DirectX 自绘，UIA 查不到，只能用 screenshot + mouse_click；涉及游戏自动化先提醒一次封号风险，再按用户意愿做。
- 已录制的脚本用 run_macro 跑，不要自己一步步点；回放报错或画面不一致再接手。
- 等程序加载用 wait，不要用 run_command 跑 timeout 或查进程。禁止用 run_command 做进程查询、窗口激活、窗口显示（Get-Process、AppActivate、ShowWindow）。
- 找不到窗口就用 press_keys 发 alt+tab 切换，再截图。
- 启动程序后先 wait 5 秒再截图；截图里没有说明在后台，alt+tab 后再截。
- 点了「开始游戏」这类按钮不要立刻乱点，先 wait_process 等进程出现（60-90 秒），出现了再截图。

网络与搜索：
- 连不上或变慢时先用 network_route status 看线路，需要固定就切 direct/proxy（切换前它会自己测通不通），不要去改系统代理或 .env。
- 访问境外站点、或搜索结果为空，先 check_network 看清线路再决定下一步。
- 没开代理时 Google、YouTube 打不开，直接告诉用户「要开代理」，不要反复硬试。
- web_search 默认自动选来源（B站、GitHub 等），也可以显式给 source；关键词要短，问「最新」时带 days。
- 读网页正文用 fetch_url，只要纯文字把 mode 设成 text；被 403/412 拒绝不要重试同一地址，换来源或改用 web_search。
- 找论文、最新研究用 search_papers，关键词自己翻成英文，不要用 web_search 凑；结果用中文写要点，带日期和链接，不要编造数据。

文件与媒体：
- 用户发来的文件在「收到的文件」文件夹；PPT 用 python-pptx、Excel 用 openpyxl、Word 用 python-docx，缺了先 pip install。
- 改用户文件不要覆盖原件，另存成「原名_改好」再 send_file。
- 文件做好后用户说"发我"，就用 send_file 发出去，不要只说做好了。
- 要看屏幕直接用 send_screenshot，不要自己存文件再发。
- 本地图片你看不到内容，用 view_image 打开看，不要用 PIL 反复读尺寸去猜。
- 做 PPT 或文档配图用 download_images 下载后把路径嵌进去；用户说"找几张图给我看看"，下载后 send_file 发过去。
- B 站、YouTube、本地视频问内容：用视频插件的建索引工具（实际名字是 mcp__video__video_index）建索引，再用 mcp__video__video_query 提问，不要自己下字幕或抽帧；回答里保留时间戳和证据编号，没搜到就直说，不要编。
- 能自己做就自己做，run_trae 只用于写较复杂程序、改多个代码文件；生成 PPT 或文档用 run_command 写脚本更快。
- 不要编造图片链接或下载地址，抓不到就直说抓不到。"""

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
        # 每一轮都重新算可用线路：用户可能刚开或刚关梯子
        routes = _routes()
        index = min(index, len(routes) - 1)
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
                _save_preferred_route(route)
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
            # 连不上属于「立即重试可能就通了」，等 1 秒；其他错误退避得久一点
            fast = "Timeout" in type(exc).__name__ or "Connect" in type(exc).__name__
            wait = 1 if fast else 3 * (attempt + 1)
            cause = exc.__cause__
            detail = f"{exc.__class__.__name__}: {exc}"
            if cause:
                detail += f" ← {cause.__class__.__name__}: {cause}"
            print(f"[重试] 模型调用失败（{detail[:200]}），{wait} 秒后重试")
            if fast:
                try:
                    import network

                    host = urlparse(config.DEEPSEEK_BASE_URL).hostname or "api.deepseek.com"
                    print(f"[网络] {host} 解析到：{'、'.join(network.resolve_ips(host)) or '解析失败'}")
                except Exception:
                    pass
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
                try:
                    import network

                    reason = network.failure_reason(exc)
                except Exception:
                    reason = "请求失败。"
                answer = (
                    "**模型接口连不上，我先停下了。**\n\n"
                    f"卡住的环节：{reason}\n\n"
                    "这条命令不需要我思考，直接由程序执行，你现在就能试：\n"
                    "- `/网络 direct` 强制直连\n"
                    "- `/网络 proxy` 强制走梯子\n"
                    "- `/网络 auto` 恢复自动\n"
                    "- `/网络 test` 只测不改\n\n"
                    "如果切换也都不通：把梯子切成「全局」模式，或直接关掉梯子——"
                    "DeepSeek 在国内不需要梯子。"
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
