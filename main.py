import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

import config
import update
from agent import handle_message, reset_history, set_parallel_asker
from macro import Recorder, list_macros, replay
from scheduler import Scheduler
from mcp_bridge import McpManager
from tools import all_tools, init_mcp, run_tool, set_file_sender
mcp = McpManager()

client = lark.Client.builder().app_id(config.FEISHU_APP_ID).app_secret(config.FEISHU_APP_SECRET).build()

_executor = ThreadPoolExecutor(max_workers=4)
_task_lock = threading.Lock()  # 同一时间只跑一个任务，避免命令互相干扰
_seen_ids: set[str] = set()

RESET_WORDS = {"/new", "/reset", "新对话", "清空上下文"}
TAKEOVER_ON_WORDS = {"/接管", "接管", "/operate"}
TAKEOVER_OFF_WORDS = {"/释放", "/停止接管", "释放", "停止操作"}

# 已开启鼠标键盘接管的会话（仅本次运行有效，重启程序后需重新发送 /接管）
_takeover: set[str] = set()

# 正在录制的脚本
_recorder: Optional[Recorder] = None
_TOKEN_HINT_SHOWN = False
APPROVE_WORDS = {"1", "y", "yes", "ok", "好", "可以", "行", "允许", "同意", "确认", "执行"}
DENY_WORDS = {"2", "n", "no", "不", "不行", "不要", "拒绝", "取消", "算了", "停"}

# chat_id -> {"event": threading.Event, "allowed": bool}
_pending: dict[str, dict] = {}
_pending_lock = threading.Lock()


CARD_LIMIT = 3500


def _to_lark_md(text: str) -> str:
    """飞书 lark_md 只认粗体/斜体/删除线/链接，把其余 Markdown 摊平。"""
    lines = []
    for line in text.split("\n"):
        if line.startswith("```"):
            continue  # 代码围栏去掉，内容保留
        heading = re.match(r"^(#{1,6})\s*(.+)$", line)
        if heading:
            lines.append(f"**{heading.group(2).strip()}**")
            continue
        bullet = re.match(r"^(\s*)[-*+]\s+(.+)$", line)
        if bullet:
            lines.append(f"{bullet.group(1)}• {bullet.group(2)}")
            continue
        if re.match(r"^\s*\|?[\s:|-]{6,}\|?\s*$", line):
            continue  # 表格分隔线
        if line.strip().startswith("|") and line.strip().endswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            lines.append("　".join(c for c in cells if c))
            continue
        lines.append(line)
    merged = "\n".join(lines)
    merged = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", merged)  # 图片语法去掉
    return merged.strip()


def _split_markdown(text: str, limit: int = CARD_LIMIT) -> list[str]:
    """按段落切分，单段过长时按行拆，避免把一句话从中间劈开。"""
    if len(text) <= limit:
        return [text]

    units: list[str] = []
    for block in text.split("\n\n"):
        if len(block) <= limit:
            units.append(block)
            continue
        buffer = ""
        for line in block.split("\n"):
            while len(line) > limit:
                if buffer:
                    units.append(buffer)
                    buffer = ""
                units.append(line[:limit])
                line = line[limit:]
            if len(buffer) + len(line) + 1 > limit:
                units.append(buffer)
                buffer = line
            else:
                buffer = f"{buffer}\n{line}" if buffer else line
        if buffer:
            units.append(buffer)

    chunks, current = [], ""
    for unit in units:
        if len(current) + len(unit) + 2 > limit:
            if current:
                chunks.append(current)
            current = unit
        else:
            current = f"{current}\n\n{unit}" if current else unit
    if current:
        chunks.append(current)
    return chunks


def _card_v2(markdown: str) -> dict:
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {"elements": [{"tag": "markdown", "content": markdown}]},
    }


def _card_v1(markdown: str) -> dict:
    return {
        "config": {"wide_screen_mode": True},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": _to_lark_md(markdown)}}
        ],
    }


def _send_card_once(chat_id: str, markdown: str) -> bool:
    """优先用卡片 2.0（完整 Markdown），失败退到卡片 1.0，再失败退纯文本。"""
    for builder in (_card_v2, _card_v1):
        try:
            error = _send_message(chat_id, "interactive", builder(markdown))
        except Exception as exc:
            print(f"[卡片] 发送异常：{exc}")
            continue
        if not error:
            return True
        print(f"[卡片] {builder.__name__} 失败：{error[:120]}")
    _send_message(chat_id, "text", {"text": _to_lark_md(markdown)})
    return True


def _send_markdown(chat_id: str, text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    for chunk in _split_markdown(text):
        _send_card_once(chat_id, chunk)


def _reply(message_id: str, text: str) -> None:
    """回复一条消息。优先渲染成卡片，让手机上的排版好看。"""
    chat_id = _get_chat_id(message_id)
    text = (text or "").strip()
    if not text:
        return
    if chat_id:
        _send_markdown(chat_id, text)
        return
    # 拿不到 chat_id 时退回纯文本引用回复
    body = (
        ReplyMessageRequestBody.builder()
        .content(json.dumps({"text": _to_lark_md(text)}, ensure_ascii=False))
        .msg_type("text")
        .build()
    )
    request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
    try:
        response = client.im.v1.message.reply(request)
    except Exception:
        traceback.print_exc()
        return
    if not response.success():
        print(f"[回复失败] code={response.code} msg={response.msg}")


_CHAT_OF: dict[str, str] = {}


def _remember_chat(message_id: str, chat_id: str) -> None:
    _CHAT_OF[message_id] = chat_id
    if len(_CHAT_OF) > 500:
        for key in list(_CHAT_OF)[:200]:
            _CHAT_OF.pop(key, None)


def _get_chat_id(message_id: str) -> str:
    return _CHAT_OF.get(message_id, "")


def _self_check() -> str:
    """把「模型接口到底哪一步断了」拆开检查，用户截图就能看懂。"""
    import socket
    import ssl
    import urllib.error
    import urllib.request
    from urllib.parse import urlparse

    import config

    base = config.DEEPSEEK_BASE_URL.rstrip("/")
    host = urlparse(base).hostname or "api.deepseek.com"
    lines = [
        f"接口：{base}",
        f"模型：{config.DEEPSEEK_MODEL}",
    ]

    proxies = {
        key: value
        for key, value in os.environ.items()
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy")
    }
    lines.append(f"代理变量：{proxies if proxies else '无'}")
    try:
        import network

        lines.append(
            "线路：当前代理 "
            f"{network.proxy_url() or '关'}；上次走通 {network.preferred_route() or '未记录'}"
        )
    except Exception:
        pass

    started = time.time()
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        ips = sorted({info[4][0] for info in infos})
        lines.append(f"DNS：{'、'.join(ips[:3])}（{int((time.time() - started) * 1000)} ms）")
    except Exception as exc:
        lines.append(f"DNS 解析失败：{type(exc).__name__} {exc}")
        return "\n".join(lines)

    started = time.time()
    tcp_ok = True
    try:
        with socket.create_connection((host, 443), timeout=6):
            pass
        lines.append(f"直连 TCP 443：通（{int((time.time() - started) * 1000)} ms）")
    except Exception as exc:
        tcp_ok = False
        lines.append(f"直连 TCP 443：连不上（{type(exc).__name__}）")

    if tcp_ok:
        started = time.time()
        try:
            context = ssl.create_default_context()
            with socket.create_connection((host, 443), timeout=6) as sock:
                with context.wrap_socket(sock, server_hostname=host):
                    pass
            lines.append(f"TLS 握手：正常（{int((time.time() - started) * 1000)} ms）")
        except Exception as exc:
            lines.append(f"TLS 握手失败：{type(exc).__name__}")
            lines.append("  多半是代理软件在做证书拦截")

    def probe(opener, label: str) -> int:
        started = time.time()
        try:
            resp = opener.open(urllib.request.Request(base + "/", method="GET"), timeout=10)
            code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        except Exception as exc:
            lines.append(f"{label}：失败（{type(exc).__name__}）")
            return 0
        lines.append(f"{label}：HTTP {code}（{int((time.time() - started) * 1000)} ms）")
        return code

    direct_code = probe(
        urllib.request.build_opener(urllib.request.ProxyHandler({})), "直连 HTTPS"
    )
    proxy_code = 0
    if proxies:
        proxy_code = probe(urllib.request.build_opener(), "走代理 HTTPS")

    good = (200, 401, 403, 404)
    lines.append("")
    if direct_code in good:
        lines.append("结论：直连是通的。还报错就是调用那一刻断网，或模型名被拒。")
    elif proxy_code in good:
        lines.append("结论：必须走代理才通。把 .env 里 LLM_NO_PROXY 留空，然后重启程序。")
    else:
        lines.append("结论：两条路都不通。先确认这台机器能不能上外网。")

    lines.append("")
    lines.append(_live_model_probe())
    return "\n".join(lines)


def _live_model_probe() -> str:
    """真发一次最小请求。前面的检查都通、但就是没回复时，这一步才说明问题。"""
    started = time.time()
    try:
        from openai import OpenAI

        import config

        client = OpenAI(
            api_key=config.DEEPSEEK_API_KEY,
            base_url=config.DEEPSEEK_BASE_URL,
            timeout=20.0,
            max_retries=0,
        )
        response = client.chat.completions.create(
            model=config.DEEPSEEK_MODEL,
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1,
        )
        used = getattr(getattr(response, "usage", None), "total_tokens", 0)
        return f"真实请求：成功（{time.time() - started:.1f}s，消耗 {used} token）"
    except Exception as exc:
        name = type(exc).__name__
        detail = str(exc)[:120]
        hint = ""
        if "Timeout" in name or "timeout" in detail.lower():
            hint = "\n  请求超时：网络到不了 DeepSeek。关掉代理软件再试，或换个网络。"
        elif "Authentication" in name or "401" in detail:
            hint = "\n  Key 被拒：回 DeepSeek 后台重新复制，注意前后别有空格。"
        elif "Connection" in name or "Connect" in name:
            hint = "\n  连不上：DNS 或防火墙问题。可以在 .env 里把 DEEPSEEK_BASE_URL 改成 https://api.deepseek.com 再试。"
        elif "Insufficient" in name or "402" in detail or "余额" in detail:
            hint = "\n  余额不足：去 DeepSeek 后台充值。"
        return f"真实请求：失败（{name}，{time.time() - started:.1f}s）\n  {detail}{hint}"


def _extract_text(content: str) -> str:
    try:
        raw = json.loads(content).get("text", "")
    except json.JSONDecodeError:
        return ""
    return re.sub(r"@_user_\d+", "", raw).strip()


def _send(chat_id: str, text: str) -> None:
    """主动推送（定时任务等），同样走卡片渲染。"""
    _send_markdown(chat_id, text)


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _scope_hint(response) -> str:
    detail = f"{response.msg}（code={response.code}）"
    if "scope" in (response.msg or "").lower() or response.code == 99991672:
        return (
            "发不出去：飞书机器人缺少上传权限。\n"
            "去飞书开放平台 → 你的应用 → 权限管理，搜索并开通：\n"
            "1) im:resource:upload（上传图片或文件）\n"
            "2) im:resource（获取与上传图片或文件资源）\n"
            "然后到「版本管理与发布」创建版本并发布，等状态变成已发布后重启程序。\n"
            f"原始报错：{detail}"
        )
    return f"发送失败：{detail}"


def _send_message(chat_id: str, msg_type: str, content: dict) -> str:
    body = (
        CreateMessageRequestBody.builder()
        .receive_id(chat_id)
        .msg_type(msg_type)
        .content(json.dumps(content, ensure_ascii=False))
        .build()
    )
    try:
        sent = client.im.v1.message.create(
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(body)
            .build()
        )
    except Exception as exc:
        code = getattr(getattr(exc, "code", None), "value", None) or getattr(exc, "code", "")
        text = str(exc)
        if "21001" in text or str(code) == "21001":
            _token_denied_hint()
            return "21001"
        raise
    if not sent.success():
        return _scope_hint(sent)
    return ""


def _token_denied_hint() -> None:
    """21001 只在控制台提示一次，避免每发一条消息就刷屏。"""
    global _TOKEN_HINT_SHOWN
    if _TOKEN_HINT_SHOWN:
        return
    _TOKEN_HINT_SHOWN = True
    print()
    print("=" * 58)
    print(" 飞书拒绝了这个应用的访问（错误码 21001）")
    print("=" * 58)
    print("现象：长连接是通的、消息也收到了，但「发消息」被平台策略拦住。")
    print("说明 App ID / Secret 没填错，问题出在应用本身的状态或账号主体。")
    print()
    print("按这个顺序查，多数在第一条就解决：")
    print("  1. 应用有没有真正「发布上线」")
    print("     开发者后台 → 版本管理与发布 → 状态必须是「已发布」")
    print("     只创建不发布，长连接能收消息，但调用接口会被拒。")
    print("  2. 应用是不是「已停用」")
    print("     开发者后台首页 → 应用卡片右上角，停用就点启用。")
    print("  3. 四个权限是否开通后重新发布过")
    print("     im:message / im:message:send_as_bot / im:resource / im:resource:upload")
    print("     权限改完必须重新发布一个新版本，旧版本不生效。")
    print("  4. 账号主体或企业管控")
    print("     飞书「个人版」对自建应用有平台策略限制，典型表现就是 21001；")
    print("     企业管理员也可能限制了自建应用的可调用范围。")
    print()
    print("想看机器判断：双击程序目录里的「检查配置.bat」，把输出发出来。")
    print("=" * 58)
    print()


def _upload_file(chat_id: str, path: str) -> str:
    target = Path(path)
    try:
        if target.suffix.lower() in IMAGE_SUFFIXES:
            with target.open("rb") as fp:
                body = (
                    CreateImageRequestBody.builder()
                    .image_type("message")
                    .image(fp)
                    .build()
                )
                upload = client.im.v1.image.create(
                    CreateImageRequest.builder().request_body(body).build()
                )
            if not upload.success():
                return _scope_hint(upload)
            error = _send_message(
                chat_id, "image", {"image_key": upload.data.image_key}
            )
            return error or f"已把图片 {target.name} 发到飞书。"

        with target.open("rb") as fp:
            body = (
                CreateFileRequestBody.builder()
                .file_type("stream")
                .file_name(target.name)
                .file(fp)
                .build()
            )
            upload = client.im.v1.file.create(
                CreateFileRequest.builder().request_body(body).build()
            )
        if not upload.success():
            return _scope_hint(upload)
        error = _send_message(chat_id, "file", {"file_key": upload.data.file_key})
        return error or f"已把 {target.name} 发到飞书。"
    except Exception as exc:
        traceback.print_exc()
        return f"发送文件出错：{exc}"


CHAT_FILE = Path(__file__).with_name("会话.json")


def _save_chat(chat_id: str) -> None:
    try:
        CHAT_FILE.write_text(json.dumps({"chat_id": chat_id}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _known_chat() -> str:
    try:
        return str(json.loads(CHAT_FILE.read_text(encoding="utf-8")).get("chat_id", ""))
    except Exception:
        return ""


def _deny_all(command: str, reason: str) -> bool:
    return False


def _run_scheduled(task: dict) -> None:
    chat_id = _known_chat()
    if not chat_id:
        print("[定时] 还没有已知会话，先手动在飞书里发一条消息")
        return

    # 定时任务同样会动鼠标键盘，必须和聊天任务排队，
    # 否则两边同时截图点击，结果一定是乱的。
    if not _task_lock.acquire(timeout=120):
        print("[定时] 等了 2 分钟还有任务在跑，这次先跳过")
        return
    try:
        _run_scheduled_inner(chat_id, task)
    finally:
        try:
            _task_lock.release()
        except RuntimeError:
            pass


def _run_scheduled_inner(chat_id: str, task: dict) -> None:
    command = str(task.get("command") or "").strip()
    macro = str(task.get("macro") or "").strip()

    if macro:
        _send(chat_id, f"⏰ 定时脚本「{macro}」开始执行")
        result = replay(macro, True)
        _send(chat_id, f"⏰ 定时脚本：{result}")
        return

    if command:
        result = run_tool("run_command", json.dumps({"command": command}), approve=_deny_all)
        _send(chat_id, f"⏰ 定时任务\n{result[:800]}")
        return

    prompt = str(task.get("prompt") or "").strip()
    if not prompt:
        return

    takeover = bool(task.get("takeover"))
    print(f"[定时] 交给 AI：{prompt[:40]}")
    set_file_sender(lambda path: _upload_file(chat_id, path))
    try:
        answer = handle_message(chat_id, prompt, _deny_all, takeover)
    except Exception as exc:
        traceback.print_exc()
        answer = f"定时任务出错：{exc}"
    finally:
        set_file_sender(None)
    _send(chat_id, f"⏰ 定时任务\n{answer}")


def _ask_approval(chat_id: str, message_id: str):
    """返回一个 approve(命令, 原因) -> bool 的回调，危险命令执行前会停下来问用户。"""

    def approve(command: str, reason: str) -> bool:
        entry = {"event": threading.Event(), "allowed": False}
        with _pending_lock:
            if chat_id in _pending:
                return False
            _pending[chat_id] = entry

        _reply(
            message_id,
            f"⚠️ 这条命令有风险，需要你确认\n\n"
            f"原因：{reason}\n"
            f"命令：{command}\n\n"
            f"回复 1 允许执行，回复 2 取消（{config.APPROVAL_TIMEOUT} 秒内有效）",
        )

        finished = entry["event"].wait(config.APPROVAL_TIMEOUT)
        with _pending_lock:
            _pending.pop(chat_id, None)

        if not finished:
            _reply(message_id, "等太久了，这条命令已自动取消。")
            return False
        return bool(entry["allowed"])

    return approve


def _ask_parallel(chat_id: str, message_id: str, count: int) -> bool:
    """问用户要不要开并行。复用危险命令那套待确认槽位。"""
    entry = {"event": threading.Event(), "allowed": False}
    with _pending_lock:
        if chat_id in _pending:
            return False
        _pending[chat_id] = entry

    _reply(
        message_id,
        f"这个任务我建议拆成 **{count} 个子任务**并行处理。\n\n"
        f"并行会多花约 {count} 倍 token，换来更快出结果；"
        f"子代理只负责查资料，动手操作还是我自己来。\n\n"
        f"回复 1 允许并行，回复 2 我自己按顺序做完（{config.APPROVAL_TIMEOUT} 秒内有效）",
    )

    finished = entry["event"].wait(config.APPROVAL_TIMEOUT)
    with _pending_lock:
        _pending.pop(chat_id, None)

    if not finished:
        _reply(message_id, "没等到答复，我按顺序自己做了。")
        return False
    return bool(entry["allowed"])


def _memory_start_note() -> str:
    """启动时顺手记一句环境情况，方便以后回溯。"""
    try:
        import network

        return f"网络：{network.describe_proxy()}"
    except Exception:
        return ""


def _current_version() -> str:
    try:
        return (Path(__file__).with_name("VERSION")).read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _friendly_error(exc: Exception) -> str:
    """把模型接口的异常翻译成用户能自己处理的一句话。"""
    name = type(exc).__name__
    text = str(exc)
    low = text.lower()
    if "402" in text or "insufficient" in low or "余额" in text:
        return "DeepSeek 余额不足，去 platform.deepseek.com 充点钱再试。"
    if "401" in text or "authentication" in low or "invalid api key" in low:
        return "DeepSeek 的 Key 无效。回后台重新复制一次，注意前后不要带空格。"
    if "timeout" in name.lower() or "timed out" in low:
        return (
            "等模型回话超时了：这台机器连不上 api.deepseek.com。\n"
            "如果你正开着梯子，多半是它把这条连接搅乱了：\n"
            "  · 把梯子切成「全局」模式再试，或\n"
            "  · 在规则里把 api.deepseek.com 设成「直连」，或\n"
            "  · 先关掉梯子，DeepSeek 在国内不需要梯子\n"
            "还是不行就发 /自检 看详细结果。"
        )
    if "connection" in name.lower() or "connect" in low:
        return (
            "连不上 DeepSeek 的服务器。\n"
            "多为网络或 DNS 问题：关掉代理软件、换个网络，再发 /自检 看是哪一环断的。"
        )
    if "429" in text or "rate limit" in low:
        return "请求太频繁被限流了，等十几秒再发。"
    return f"执行出错：{name}: {text[:150]}"


def _run_task(chat_id: str, message_id: str, text: str) -> None:
    approve = _ask_approval(chat_id, message_id)
    print(f"[执行] {text[:50]}")
    # 同一时间只跑一个任务：鼠标键盘是全局资源，两个任务交叉操作必然乱。
    # 等锁超过 1 秒说明前面有长任务（比如插件在转写视频），得告诉用户在排队。
    if not _task_lock.acquire(timeout=1.0):
        print("[排队] 前一个任务还没结束")
        _reply(message_id, "前面还有任务在跑（可能在处理视频或执行长命令），我排着队，完了立刻接着做。")
        _task_lock.acquire()
    failed = False
    try:
        set_file_sender(lambda path: _upload_file(chat_id, path))
        set_parallel_asker(lambda count: _ask_parallel(chat_id, message_id, count))
        try:
            answer = handle_message(
                chat_id, text, approve, takeover=chat_id in _takeover
            )
        except Exception as exc:
            traceback.print_exc()
            answer = _friendly_error(exc)
            failed = True
        finally:
            set_file_sender(None)
            set_parallel_asker(None)
    finally:
        _task_lock.release()
    try:
        import memory

        memory.add_task(text, answer, ok=not failed)
    except Exception:
        pass
    print(f"[回复] {answer[:80]}")
    _reply(message_id, answer)


def _run_update_task(chat_id: str, message_id: str, path: str) -> None:
    """手机上发来更新包：先问一句，得到同意后替换文件并自动重启。"""
    info = update.package_info(Path(path))
    if not info:
        _reply(message_id, "这个压缩包不像是本程序的更新包。")
        return

    if not _task_lock.acquire(timeout=5):
        _reply(message_id, "手上还有任务在跑，更新先等一下，稍后我再问你要不要更新。")
        return

    try:
        entry = {"event": threading.Event(), "allowed": False}
        with _pending_lock:
            _pending[chat_id] = entry

        _reply(
            message_id,
            f"收到更新包（版本 {info['version']}，{info['files']} 个文件）。\n\n"
            f"更新会替换程序文件，你的 .env、mcp.json、定时任务都会保留，"
            f"改坏了会自动回滚。\n\n"
            f"回复 1 立即更新，回复 2 取消（{config.APPROVAL_TIMEOUT} 秒内有效）",
        )

        finished = entry["event"].wait(config.APPROVAL_TIMEOUT)
        with _pending_lock:
            _pending.pop(chat_id, None)

        if not finished:
            _reply(message_id, "等太久了，更新已取消。")
            return
        if not entry["allowed"]:
            _reply(message_id, "好的，没有更新。")
            return

        _reply(message_id, "开始更新，通常十几秒；需要补依赖时会久一点…")
        ok, message = update.apply_package(Path(path))
        if not ok:
            _reply(message_id, f"更新失败：{message}")
            return

        _reply(
            message_id,
            f"{message}\n\n程序马上自动重启，重启后发 /自检 确认一下就好。",
        )
        _restart_self()
    finally:
        try:
            _task_lock.release()
        except RuntimeError:
            pass


def _restart_self() -> None:
    """重启自己：起一个延迟批处理，等消息发完再拉起 start.bat。"""
    if os.name != "nt":
        print("[更新] 非 Windows，跳过自动重启")
        return

    root = Path(__file__).resolve().parent
    starter = root / "start.bat"
    if not starter.exists():
        print("[更新] 没找到 start.bat，跳过自动重启")
        return

    # 留个记号：新进程起来后会据此回一条「更新完成」
    try:
        (root / ".restart_pending").write_text(
            (root / "VERSION").read_text(encoding="utf-8").strip(), encoding="utf-8"
        )
    except Exception:
        pass

    bat = root / "_restart.bat"
    bat.write_text(
        "@echo off\r\n"
        "timeout /t 3 >nul\r\n"
        'start "" "%~dp0start.bat"\r\n'
        'del "%~f0"\r\n',
        encoding="gbk",
    )
    try:
        subprocess.Popen(
            ["cmd", "/c", "start", "", str(bat)],
            cwd=str(root),
            creationflags=0x00000010,  # CREATE_NEW_CONSOLE
        )
    except Exception as exc:
        print(f"[更新] 自动重启失败，请手动重新双击 start.bat：{exc}")
        return
    print("[更新] 已安排重启")
    time.sleep(1)
    os._exit(0)


def _notify_restarted() -> None:
    """重启后主动告诉用户一声，否则人不在电脑前不知道成没成。"""
    marker = Path(__file__).with_name(".restart_pending")
    if not marker.exists():
        return
    try:
        version = marker.read_text(encoding="utf-8").strip()
    except Exception:
        version = ""
    try:
        marker.unlink()
    except Exception:
        pass

    chat_id = _known_chat()
    if not chat_id:
        return
    text = f"更新完成，程序已重启（版本 {version or '未知'}）。"
    try:
        _send(chat_id, text)
        print(f"[更新] 已通知会话：{text}")
    except Exception as exc:
        print(f"[更新] 通知失败：{exc}")


def _handle_pending(chat_id: str, message_id: str, text: str) -> bool:
    """如果这个会话正在等确认，就把这条消息当作答复处理。"""
    with _pending_lock:
        entry = _pending.get(chat_id)
    if entry is None:
        return False

    word = text.strip().lower()
    if word in APPROVE_WORDS:
        entry["allowed"] = True
        entry["event"].set()
        _reply(message_id, "已允许，继续。")
    elif word in DENY_WORDS:
        entry["allowed"] = False
        entry["event"].set()
        _reply(message_id, "已取消。")
    else:
        _reply(message_id, "还在等你确认：回复 1 允许，回复 2 取消。")
    return True


def on_message(data: P2ImMessageReceiveV1) -> None:
    try:
        _handle_event(data)
    except Exception:
        traceback.print_exc()


def _sender_open_id(data: P2ImMessageReceiveV1) -> str:
    try:
        return data.event.sender.sender_id.open_id or ""
    except Exception:
        return ""


def _allowed(open_id: str) -> bool:
    if not config.ALLOWED_USERS:
        return True
    allowed = {item.strip() for item in config.ALLOWED_USERS.split(",") if item.strip()}
    return open_id in allowed


INBOX = config.WORKSPACE / "收到的文件"
_last_file: dict[str, tuple[str, float]] = {}


def _download_resource(
    message_id: str, file_key: str, kind: str, name: str
) -> tuple[str, str]:
    """把用户发来的文件/图片下载到工作目录，返回 (路径, 错误)。"""
    if not file_key:
        return "", "消息里没有文件标识"
    request = (
        GetMessageResourceRequest.builder()
        .message_id(message_id)
        .file_key(file_key)
        .type(kind)
        .build()
    )
    try:
        response = client.im.v1.message_resource.get(request)
    except Exception as exc:
        return "", str(exc)
    if not response.success():
        return "", f"code={response.code} {response.msg}"

    INBOX.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|]', "_", (name or "文件").strip())[:80] or "文件"
    path = INBOX / safe
    index = 1
    while path.exists():
        path = INBOX / f"{Path(safe).stem}_{index}{Path(safe).suffix}"
        index += 1
    try:
        with path.open("wb") as handle:
            handle.write(response.file.read())
    except Exception as exc:
        return "", f"写入失败：{exc}"

    if kind == "image":
        # 飞书发来的图片扩展名不可靠，按真实格式改名，免得后面嵌 PPT 时出错
        try:
            from PIL import Image

            with Image.open(path) as image:
                suffix = {
                    "JPEG": ".jpg",
                    "PNG": ".png",
                    "GIF": ".gif",
                    "WEBP": ".webp",
                    "BMP": ".bmp",
                }.get((image.format or "").upper())
            if suffix and path.suffix.lower() != suffix:
                renamed = path.with_suffix(suffix)
                if not renamed.exists():
                    path.rename(renamed)
                    path = renamed
        except Exception as exc:
            print(f"[图片] 格式识别失败：{exc}")
    return str(path), ""


def _handle_event(data: P2ImMessageReceiveV1) -> None:
    global _recorder
    event = data.event
    message = event.message

    if message.message_id in _seen_ids:
        return
    if len(_seen_ids) > 1000:
        _seen_ids.clear()
    _seen_ids.add(message.message_id)

    message_type = message.message_type
    if message_type == "text":
        text = _extract_text(message.content)
        recent = _last_file.get(event.message.chat_id)
        if recent and time.time() - recent[1] < 1800:
            text += f"\n（用户刚才发来的文件在：{recent[0]}）"
    elif message_type == "file":
        info = json.loads(message.content or "{}")
        path, error = _download_resource(
            message.message_id,
            info.get("file_key", ""),
            "file",
            info.get("file_name", "文件"),
        )
        if not path:
            _reply(message.message_id, f"这个文件我没能下载下来：{error}")
            return

        # 发来的是本程序的更新包：不问 AI，直接走自更新流程
        if update.package_info(Path(path)):
            if not _allowed(_sender_open_id(data)):
                _reply(
                    message.message_id,
                    "更新程序需要管理员权限。把你的 ID 发给管理员开通：\n"
                    + _sender_open_id(data),
                )
                return
            _executor.submit(_run_update_task, event.message.chat_id, message.message_id, path)
            return

        _last_file[event.message.chat_id] = (path, time.time())
        text = (
            f"[用户发来一个文件] 已保存到：{path}\n"
            "先判断他想拿这个文件做什么；没说清就先简短问一句，不要自己乱改。"
        )
    elif message_type == "image":
        info = json.loads(message.content or "{}")
        path, error = _download_resource(
            message.message_id, info.get("image_key", ""), "image", "用户图片.png"
        )
        if not path:
            _reply(message.message_id, f"这张图片我没能下载下来：{error}")
            return
        text = (
            f"[用户发来一张图片] 已保存到：{path}\n"
            "可以用 view_image 看内容，再回答用户。"
        )
    else:
        _reply(message.message_id, "目前支持文字、图片和文件。")
        return

    if not text:
        return

    open_id = _sender_open_id(data)
    _remember_chat(message.message_id, event.message.chat_id)
    print(f"[收到消息] chat={event.message.chat_id} uid={open_id} 内容={text[:50]}")

    if text in {"/我是谁", "/id", "/whoami"}:
        _reply(message.message_id, f"你的 open_id：{open_id}")
        return

    if text in {"/自检", "/检查", "/selfcheck"}:
        print("[自检] 开始检查模型接口")
        _reply(message.message_id, "**模型接口自检**\n\n" + _self_check())
        return

    if not _allowed(open_id):
        _reply(
            message.message_id,
            f"你还没有使用权限。把这行 ID 发给管理员开通：\n{open_id}",
        )
        return

    _save_chat(event.message.chat_id)

    if _handle_pending(event.message.chat_id, message.message_id, text):
        return

    if text in RESET_WORDS or text in {"/新话题"}:
        reset_history(event.message.chat_id)
        _reply(message.message_id, "上下文和会话摘要都清空了，可以重新开一个话题。")
        return

    if text in {"/摘要"}:
        from agent import summary_points

        points = summary_points(event.message.chat_id)
        if not points:
            _reply(message.message_id, "还没有压缩过摘要。聊够 10 轮以上才会自动压缩。")
            return
        body = "\n".join(f"- {item}" for item in points[-12:])
        _reply(message.message_id, f"**更早的对话压成了这些要点**\n\n{body}")
        return

    if text in {"/网络", "/线路"} or text.startswith("/网络 ") or text.startswith("/线路 "):
        from tools import _network_route

        parts = text.replace("/线路", "/网络").split(maxsplit=1)
        action = parts[1].strip().lower() if len(parts) > 1 else "status"
        _reply(message.message_id, _network_route(action))
        return

    if text in {"/记忆"}:
        import memory

        _reply(message.message_id, f"**记忆库**\n\n{memory.stats()}")
        return

    if text.startswith("/录制") or text.startswith("/录"):
        name = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not name:
            _reply(message.message_id, "用法：/录制 崩坏3签到")
            return
        if _recorder and _recorder.recording:
            _reply(message.message_id, "已经在录制了，先发 /停止 结束上一条。")
            return
        _recorder = Recorder(name)
        _reply(message.message_id, _recorder.start())
        return

    if text in {"/停止", "/停止录制"}:
        if _recorder and _recorder.recording:
            result = _recorder.stop()
            _recorder = None
            _reply(message.message_id, result)
        else:
            _reply(message.message_id, "现在没有在录制。发 /录制 脚本名 开始。")
        return

    if text in {"/脚本", "/脚本列表"}:
        _reply(message.message_id, list_macros())
        return

    if text in {"/插件", "/插件列表"}:
        _reply(message.message_id, mcp.summary())
        return

    if text in {"/插件重载", "/重载插件"}:
        _reply(message.message_id, "正在重载插件…")
        result = mcp.restart()
        _reply(
            message.message_id,
            (result or "没有找到 mcp.json，插件未加载。")
            + f"\n当前 {len(tools.all_tools())} 个工具可用。",
        )
        return

    if text in TAKEOVER_ON_WORDS:
        _takeover.add(event.message.chat_id)
        _reply(
            message.message_id,
            "已开启接管：我现在可以看屏幕、动鼠标键盘了。\n"
            "本次运行期间一直有效，重启程序后需要重新发 /接管。\n"
            "发 /释放 随时收回；鼠标甩到屏幕左上角也会强制中止。",
        )
        return

    if text in TAKEOVER_OFF_WORDS:
        _takeover.discard(event.message.chat_id)
        _reply(message.message_id, "已释放鼠标键盘，我现在只能操作文件和执行命令。")
        return

    _reply(message.message_id, "收到，我在电脑上处理…")
    _executor.submit(_run_task, event.message.chat_id, message.message_id, text)


def _is_admin() -> bool:
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class _Tee:
    """同时把输出写到控制台和日志文件，方便把日志整个发出去。

    注意：必须实现 fileno() 等文件接口，否则 MCP 插件启动时
    anyio 拿 sys.stderr 去开子进程会报 '_Tee' object has no attribute 'fileno'。
    """

    def __init__(self, stream, fp):
        self._stream = stream
        self._fp = fp

    def write(self, data):
        if self._stream is not None:
            self._stream.write(data)
        self._fp.write(data)

    def flush(self):
        if self._stream is not None:
            self._stream.flush()
        self._fp.flush()

    def isatty(self):
        return False

    def writable(self):
        return True

    def readable(self):
        return False

    def seekable(self):
        return False

    def fileno(self):
        if self._stream is not None and hasattr(self._stream, "fileno"):
            return self._stream.fileno()
        raise OSError("日志流没有可用的文件描述符")

    @property
    def encoding(self):
        return getattr(self._stream, "encoding", None) or "utf-8"

    @property
    def errors(self):
        return getattr(self._stream, "errors", None) or "replace"

    @property
    def buffer(self):
        return getattr(self._stream, "buffer", None)

    def __getattr__(self, name):
        # 其余属性原样转给真正的流（closed、name、mode 之类）
        return getattr(self._stream, name)


def _warmup_network() -> None:
    """启动时探一次线路，顺手把域名解析掉，第一条消息就不用等。"""
    import socket
    from urllib.parse import urlparse

    try:
        import config
        import network

        network.prefer_ipv4()
        host = urlparse(config.DEEPSEEK_BASE_URL).hostname
        if host:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except Exception:
        pass
    try:
        import agent

        agent.probe_routes()
    except Exception:
        pass


def _setup_log_file() -> None:
    path = Path(__file__).with_name("运行日志.txt")
    try:
        # 日志只追加不清，跑几个月能到几个 G，超过 5MB 就换一份旧档
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            old = path.with_name("运行日志.1.txt")
            try:
                if old.exists():
                    old.unlink()
                path.replace(old)
            except Exception:
                pass
        fp = path.open("a", encoding="utf-8")
    except Exception:
        return
    sys.stdout = _Tee(sys.stdout, fp)
    sys.stderr = _Tee(sys.stderr, fp)


def _ensure_deps() -> None:
    """启动时检查 GUI 依赖，缺了就自动装，避免手动覆盖文件后功能不可用。"""
    import importlib
    import subprocess

    missing = []
    for module in ("pyautogui", "pyperclip", "pywinauto", "pynput", "mcp", "trafilatura"):
        try:
            importlib.import_module(module)
        except Exception:
            missing.append(module)
    if not missing:
        return

    print(f"[依赖] 缺少 {', '.join(missing)}，正在自动安装，请稍等…")
    try:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "-q",
                *missing,
                "-i",
                "https://pypi.tuna.tsinghua.edu.cn/simple",
            ],
            timeout=300,
        )
        print("[依赖] 安装完成")
    except Exception as exc:
        print(f"[依赖] 自动安装失败：{exc}")
        print("[依赖] 请手动运行：python -m pip install -r requirements.txt")


def main() -> None:
    _setup_log_file()
    _ensure_deps()
    config.validate()
    print(f"App ID: {config.FEISHU_APP_ID}")
    version = _current_version()
    if version:
        print(f"版本: {version}")
    try:
        import memory

        seeded = memory.apply_seed()
        if seeded:
            print(f"[记忆] 已合并预置记忆 {seeded} 条")
        memory.startup(version or "未知", extras=_memory_start_note())
    except Exception as exc:
        print(f"[记忆] 启动记录失败：{exc}")
    print(f"管理员权限: {'是' if _is_admin() else '否（启动需要提权的游戏时会弹 UAC）'}")
    print(f"接管状态: {'已开启' if _takeover else '未开启（发送 /接管 开启，本次运行有效）'}")
    steps = config.MAX_STEPS if config.MAX_STEPS else "不限"
    print(f"步数上限: {steps}（超时 {config.MAX_RUN_SECONDS // 60} 分钟后自动停）")
    print(f"工作目录: {config.WORKSPACE}")
    print(f"危险命令确认等待: {config.APPROVAL_TIMEOUT}s")
    try:
        import envfix

        note = envfix.refresh_path()
        if note:
            print(f"环境变量: {note}")
    except Exception:
        pass
    try:
        import network

        print(f"网络线路: {network.describe_proxy()}")
    except Exception:
        pass
    summary = mcp.start()
    init_mcp(mcp)
    if summary:
        print(summary)
    else:
        print(f"内置工具: {len(all_tools())} 个（没有找到 mcp.json，未加载插件）")
    Scheduler(_run_scheduled).start()
    print("正在连接飞书长连接…")
    threading.Thread(target=_warmup_network, daemon=True).start()

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(on_message)
        .build()
    )
    ws_client = lark.ws.Client(
        config.FEISHU_APP_ID,
        config.FEISHU_APP_SECRET,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )
    _notify_restarted()
    ws_client.start()


if __name__ == "__main__":
    main()
