"""跨重启的记忆：事件流水 + 稳定事实。

只记「发生了什么」和「用户明确说过的事实」，
不记聊天全文，也不让模型把自己猜的东西写进来。

文件都在程序目录的 memory/ 下，更新程序时不会被覆盖。
"""

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MEM_DIR = ROOT / "memory"
EVENT_FILE = MEM_DIR / "事件.jsonl"
FACT_FILE = MEM_DIR / "事实.json"
ARCHIVE_FILE = MEM_DIR / "归档.jsonl"

MAX_EVENTS = 400          # 文件里最多留这么多条
KEEP_AFTER_TRIM = 250     # 超过上限后保留最近这么多条
MAX_ARCHIVE = 2000        # 归档保留的天数上限（一天一条，够五年）
MAX_FACTS = 200           # 事实条目上限
PROMPT_EVENTS = 5         # 注入提示词的事件条数
PROMPT_FACTS = 8         # 注入提示词的事实条数

# 用可重入锁：apply_seed 持锁期间会调用 add_event，普通 Lock 会自锁死
_LOCK = threading.RLock()

# 写进记忆前先抹掉这些，避免密钥、Cookie 落盘
_SECRETS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{8,}"), "sk-***"),
    (re.compile(r"cli_[A-Za-z0-9]{8,}"), "cli_***"),
    (re.compile(r"(?i)(secret|token|cookie|password)\s*[:=]\s*\S+"), r"\1=***"),
    (re.compile(r"\b\d{17}[\dXx]\b"), "***"),
]


def _scrub(text: str) -> str:
    value = str(text or "")
    for pattern, repl in _SECRETS:
        value = pattern.sub(repl, value)
    return value.strip()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_dir() -> None:
    MEM_DIR.mkdir(parents=True, exist_ok=True)


def _write_json(path: Path, data) -> None:
    _ensure_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def read_events(limit: int = 50) -> list[dict]:
    if not EVENT_FILE.exists():
        return []
    items = []
    try:
        for line in EVENT_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception:
        return []
    return items[-limit:]


def add_event(kind: str, when: str = "", **fields) -> None:
    with _LOCK:
        _ensure_dir()
        record = {"t": when or _now(), "type": kind}
        for key, value in fields.items():
            if value is None or value == "":
                continue
            record[key] = _scrub(value) if isinstance(value, str) else value
        try:
            with open(EVENT_FILE, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            return
        _trim_events()


def _digest(events: list[dict]) -> list[dict]:
    """把一批要丢掉的事件按天压成一句话，长期留档。"""
    days: dict[str, list[dict]] = {}
    for event in events:
        day = str(event.get("t", ""))[:10] or "未知日期"
        days.setdefault(day, []).append(event)

    out = []
    for day in sorted(days):
        items = days[day]
        kinds = {}
        for event in items:
            kind = event.get("type", "")
            kinds[kind] = kinds.get(kind, 0) + 1

        parts = []
        if kinds.get("task"):
            parts.append(f"任务 {kinds['task']} 个")
        if kinds.get("update"):
            parts.append(f"更新 {kinds['update']} 次")
        if kinds.get("start"):
            parts.append(f"重启 {kinds['start']} 次")
        if kinds.get("error"):
            parts.append(f"出错 {kinds['error']} 次")

        failed = [
            e.get("ask", "")[:18]
            for e in items
            if e.get("type") == "task" and not e.get("ok", True)
        ]
        asks = [e.get("ask", "")[:18] for e in items if e.get("type") == "task"]

        text = "；".join(parts) or "无重要事件"
        if asks:
            text += "；做过：" + "、".join(asks[:4])
        if failed:
            text += "；失败：" + "、".join(failed[:3])
        out.append({"t": day, "type": "digest", "what": text[:200]})
    return out


def _archive(events: list[dict]) -> None:
    """旧事件不是扔掉，是先压成日记再归档，这样一年后还查得到。"""
    digests = _digest(events)
    if not digests:
        return
    try:
        _ensure_dir()
        with open(ARCHIVE_FILE, "a", encoding="utf-8") as handle:
            for item in digests:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        lines = ARCHIVE_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_ARCHIVE:
            ARCHIVE_FILE.write_text(
                "\n".join([line for line in lines if line.strip()][-MAX_ARCHIVE:]) + "\n",
                encoding="utf-8",
            )
    except Exception:
        pass


def read_archive(limit: int = 200) -> list[dict]:
    if not ARCHIVE_FILE.exists():
        return []
    items = []
    try:
        for line in ARCHIVE_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception:
        return []
    return items[-limit:]


def _trim_events() -> None:
    try:
        lines = [line for line in EVENT_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    except Exception:
        return
    if len(lines) <= MAX_EVENTS:
        return

    keep = lines[-KEEP_AFTER_TRIM:]
    dropped_lines = lines[: len(lines) - KEEP_AFTER_TRIM]

    dropped = []
    for line in dropped_lines:
        try:
            dropped.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    _archive(dropped)

    try:
        EVENT_FILE.write_text("\n".join(keep) + "\n", encoding="utf-8")
    except Exception:
        pass


def load_facts() -> dict:
    if not FACT_FILE.exists():
        return {}
    try:
        data = json.loads(FACT_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def set_fact(key: str, value: str) -> str:
    key = _scrub(key)[:40]
    if not key:
        return "记东西得给个名字，比如「我的工作目录」。"
    value = _scrub(value)[:300]
    if not value:
        return "内容不能是空的。"

    with _LOCK:
        facts = load_facts()
        if key not in facts and len(facts) >= MAX_FACTS:
            return f"记忆条数到上限（{MAX_FACTS} 条）了，先让我忘掉几条不用的。"
        old = (facts.get(key) or {}).get("v", "")
        facts[key] = {"v": value, "t": _now()}
        try:
            _write_json(FACT_FILE, facts)
        except Exception as exc:
            return f"写入失败：{exc}"
    if old and old != value:
        return f"记住了：{key} = {value}（原来记的是「{old}」，已更新）"
    return f"记住了：{key} = {value}"


def forget(key: str) -> str:
    key = _scrub(key)
    with _LOCK:
        facts = load_facts()
        if key not in facts:
            matched = [k for k in facts if key and key in k]
            if len(matched) == 1:
                key = matched[0]
            elif matched:
                return "有好几条都匹配，说具体点：\n" + "\n".join(f"· {k}" for k in matched[:8])
            else:
                return f"没记过「{key}」这条。"
        facts.pop(key, None)
        try:
            _write_json(FACT_FILE, facts)
        except Exception as exc:
            return f"删除失败：{exc}"
    return f"已经忘掉「{key}」。"


def recall(query: str = "", limit: int = 8) -> str:
    """在事实、事件、归档里找相关的几条。不做语义检索，纯关键词匹配。"""
    query = (query or "").strip()
    facts = load_facts()
    events = read_events(MAX_EVENTS)
    archive = read_archive(MAX_ARCHIVE)

    def hit(text: str) -> bool:
        return not query or query.lower() in str(text).lower()

    fact_hits = [(k, v) for k, v in facts.items() if hit(k) or hit(v.get("v", ""))]
    event_hits = [
        e for e in reversed(events)
        if hit(json.dumps(e, ensure_ascii=False))
    ]
    archive_hits = [
        e for e in reversed(archive)
        if hit(json.dumps(e, ensure_ascii=False))
    ]

    if not fact_hits and not event_hits and not archive_hits:
        return "记忆里没有和这个相关的。你可以直接告诉我「记住……」，我就存下来。"

    lines = []
    if fact_hits:
        lines.append("记住的事：")
        for key, item in fact_hits[:limit]:
            lines.append(f"  {key}：{item.get('v','')}（{item.get('t','')}）")
    if event_hits:
        lines.append("发生过的事：")
        for event in event_hits[:limit]:
            lines.append("  " + _event_line(event))
    if archive_hits:
        lines.append("更早的归档：")
        for event in archive_hits[:limit]:
            lines.append(f"  {event.get('t','')} {event.get('what','')}")
    return "\n".join(lines)


def _event_line(event: dict) -> str:
    kind = event.get("type", "")
    when = event.get("t", "")
    if kind == "start":
        detail = f"程序启动，版本 {event.get('version','?')}"
        if event.get("from"):
            detail += f"（从 {event['from']} 更新而来）"
        return f"{when} {detail}"
    if kind == "update":
        flag = "成功" if event.get("ok") else "失败"
        detail = f" 版本 {event['version']}" if event.get("version") else ""
        if event.get("files"):
            detail += f"，{event['files']} 个文件"
        return f"{when} 更新程序：{flag}{detail}"
    if kind == "task":
        flag = "完成" if event.get("ok", True) else "失败"
        return f"{when} 做了「{event.get('ask','?')}」→ {flag}：{event.get('result','')}"
    if kind == "error":
        return f"{when} 出错：{event.get('what','')}"
    if kind == "note":
        return f"{when} {event.get('what','')}"
    return f"{when} {kind}"


SEED_FILE = ROOT / "预置记忆.json"
SEED_MARK = MEM_DIR / ".seed_version"


def apply_seed(path: Path = None) -> int:
    """把随程序附带的「预置记忆」合并进来。

    只增不改：同名事实只在预置的更新时才覆盖，事件按时间去重。
    这样用户自己的记忆不会被安装包冲掉。
    """
    source = Path(path) if path else SEED_FILE
    if not source.exists():
        return 0
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except Exception:
        return 0

    try:
        version = int(data.get("seed_version") or 1)
    except Exception:
        version = 1

    try:
        applied = int(SEED_MARK.read_text(encoding="utf-8").strip() or 0)
    except Exception:
        applied = 0
    if applied >= version:
        return 0

    added = 0
    with _LOCK:
        facts = load_facts()
        for key, item in (data.get("facts") or {}).items():
            value = (item or {}).get("v", "")
            if not key or not value:
                continue
            if key in facts:
                continue  # 用户已经有的，一律不覆盖
            facts[key] = {"v": _scrub(value)[:300], "t": (item or {}).get("t", _now())}
            added += 1
        try:
            _write_json(FACT_FILE, facts)
        except Exception:
            pass

        existing = {
            (event.get("t"), event.get("type"), event.get("what") or event.get("ask"))
            for event in read_events(MAX_EVENTS)
        }
        for event in data.get("events") or []:
            key = (event.get("t"), event.get("type"), event.get("what") or event.get("ask"))
            if key in existing:
                continue
            add_event(
                event.get("type", "note"),
                when=str(event.get("t") or ""),
                **{k: v for k, v in event.items() if k not in ("t", "type")},
            )
            added += 1

        try:
            _ensure_dir()
            SEED_MARK.write_text(str(version), encoding="utf-8")
        except Exception:
            pass
    return added


def stats() -> str:
    """记忆库的体检信息：存了多少、覆盖到多久以前。"""
    events = read_events(MAX_EVENTS)
    archive = read_archive(MAX_ARCHIVE)
    facts = load_facts()

    lines = []
    if events:
        lines.append(
            f"事件：{len(events)} 条，{str(events[0].get('t','?'))[:10]} ~ {str(events[-1].get('t','?'))[:10]}"
        )
    else:
        lines.append("事件：还没有")

    if archive:
        lines.append(
            f"归档：{len(archive)} 天，{archive[0].get('t','?')} ~ {archive[-1].get('t','?')}"
        )
    else:
        lines.append("归档：还没有（事件攒满 400 条后才开始归档）")

    lines.append(f"事实：{len(facts)} 条（上限 {MAX_FACTS}）")
    return "\n".join(lines)


def startup(version: str, extras: str = "") -> None:
    """记录一次启动，并判断这次是不是刚更新过。"""
    events = read_events(50)
    last_version = ""
    for event in reversed(events):
        if event.get("type") == "start":
            last_version = event.get("version", "")
            break

    previous = last_version if last_version and last_version != version else ""
    add_event("start", version=version, **{"from": previous})
    if extras:
        add_event("note", what=extras)


def add_task(ask: str, result: str, ok: bool = True) -> None:
    add_event(
        "task",
        ask=(ask or "")[:60],
        result=(result or "")[:160],
        ok=bool(ok),
    )


def prompt_block() -> str:
    """拼进系统提示的一小段长期记忆，控制在几百字以内。"""
    facts = load_facts()
    events = read_events(MAX_EVENTS)

    lines = []
    starts = [e for e in events if e.get("type") == "start"]
    if starts:
        latest = starts[-1]
        line = f"当前版本 {latest.get('version','?')}，本次启动于 {latest.get('t','?')}"
        if latest.get("from"):
            line += f"；那次是从 {latest['from']} 更新过来的"
        lines.append(line)

    if facts:
        # 按更新时间倒序：刚改过的事实必须排前面，否则永远进不了提示词
        ordered = sorted(
            facts.items(),
            key=lambda item: (item[1] or {}).get("t", ""),
            reverse=True,
        )
        lines.append("记住的事实：")
        for key, item in ordered[:PROMPT_FACTS]:
            lines.append(f"  {key}：{item.get('v','')}")

    recent = [e for e in events if e.get("type") in ("task", "update", "error", "note")][-PROMPT_EVENTS:]
    if recent:
        lines.append("最近发生：")
        for event in recent:
            lines.append("  " + _event_line(event))

    if not lines:
        return ""
    return (
        "\n\n【长期记忆】以下是你重启后仍然记得的信息，可以直接用，不要假装不知道：\n"
        + "\n".join(lines)
        + "\n（想查更早的事用 recall，想记住新的事用 remember）"
    )
