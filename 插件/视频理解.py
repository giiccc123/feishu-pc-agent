"""视频理解插件（MCP）：让模型能读长视频，而不是只看开头。

机制参考 Sense Now（https://github.com/canyueY/sense-now）的思路：
不做「全片抽帧塞上下文」，而是「全片建索引，按问题回查证据」。

    字幕优先 → 5 分钟分块 → 时间轴索引 → 命中才加载 → 带时间戳引用

依赖：FFmpeg（必需）、yt-dlp（仅网络视频）、faster-whisper（无字幕时才需要）。
缺什么会在返回值里写清楚，不会闷着不吭声。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import MCPServer

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "插件数据" / "视频索引"
CACHE = ROOT / "插件数据" / "视频缓存"

CHUNK_SEC = 300          # 5 分钟一个分块，这是处理单位，不是时长上限
FRAME_WIDTH = 480        # 单帧宽度，够看清画面又不浪费 token
MAX_QUERY_CHARS = 2600   # 单次检索返回的文本上限

app = MCPServer("video")


# ---------------------------------------------------------------- 基础工具

def _candidate_dirs() -> list:
    """FFmpeg 常见的落点。winget/scoop/choco 装完不一定立刻进 PATH。"""
    home = Path.home()
    local = os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))
    dirs = [
        os.environ.get("FFMPEG_HOME", ""),
        str(Path(__file__).resolve().parent.parent / "bin"),  # 程序目录下自带的
        os.path.join(local, "Microsoft", "WinGet", "Links"),
        str(home / "scoop" / "shims"),
        r"C:\ffmpeg\bin",
        r"C:\ProgramData\chocolatey\bin",
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "ffmpeg", "bin"),
    ]
    # winget 实际装在 Packages\Gyan.FFmpeg*\**\bin
    packages = Path(local) / "Microsoft" / "WinGet" / "Packages"
    if packages.is_dir():
        for item in packages.glob("*FFmpeg*"):
            dirs.extend(str(p.parent) for p in item.glob("*/bin/ffmpeg.exe"))
    return [d for d in dirs if d]


def _locate(name: str) -> str:
    explicit = os.environ.get(f"{name.upper()}_PATH", "")
    if explicit and Path(explicit).is_file():
        return explicit

    found = shutil.which(name)
    if found:
        return found

    for folder in _candidate_dirs():
        candidate = Path(folder) / f"{name}.exe"
        if candidate.is_file():
            return str(candidate)
    return ""


def _ffmpeg() -> str:
    return _locate("ffmpeg")


def _ffprobe() -> str:
    return _locate("ffprobe")


def _run(args: list, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _ts(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _parse_ts(text: str) -> float:
    """把 12:34 / 1:02:03 / 00:00:08,000 解析成秒。"""
    text = text.strip().replace(",", ".")
    parts = text.split(":")
    try:
        numbers = [float(p) for p in parts]
    except ValueError:
        return 0.0
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    return numbers[0] if numbers else 0.0


def _key(source: str) -> str:
    return "vid_" + hashlib.sha1(source.encode("utf-8")).hexdigest()[:10]


def _safe_name(text: str, limit: int = 40) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\n\r\t]', "_", text or "").strip("._ ")
    return (cleaned or "video")[:limit]


# ---------------------------------------------------------------- 字幕

def _parse_subs(text: str) -> list[dict]:
    """解析 SRT / VTT。返回 [{start, end, text}]。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", text)
    pattern = re.compile(
        r"(\d{1,2}:\d{2}:\d{2}[.,]\d{1,3}|\d{1,2}:\d{2}[.,]\d{1,3})"
        r"\s*-->\s*"
        r"(\d{1,2}:\d{2}:\d{2}[.,]\d{1,3}|\d{1,2}:\d{2}[.,]\d{1,3})"
    )
    items = []
    for block in blocks:
        lines = [ln for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        found = None
        for index, line in enumerate(lines):
            match = pattern.search(line)
            if match:
                found = (index, match)
                break
        if not found:
            continue
        index, match = found
        body = " ".join(lines[index + 1:]).strip()
        body = re.sub(r"<[^>]+>", "", body)
        body = re.sub(r"\s+", " ", body).strip()
        if not body:
            continue
        items.append(
            {
                "start": _parse_ts(match.group(1)),
                "end": _parse_ts(match.group(2)),
                "text": body,
            }
        )
    return items


def _embedded_subs(video: Path, workdir: Path) -> tuple[list[dict], str]:
    """抽媒体内嵌的文本字幕轨；位图字幕轨抽不出来，返回空。"""
    if not _ffprobe():
        return [], ""
    probe = _run(
        [
            _ffprobe(), "-v", "error",
            "-select_streams", "s",
            "-show_entries", "stream=index,codec_name",
            "-of", "json", str(video),
        ],
        timeout=60,
    )
    try:
        streams = json.loads(probe.stdout or "{}").get("streams") or []
    except json.JSONDecodeError:
        streams = []
    text_codecs = {"subrip", "ass", "ssa", "mov_text", "webvtt", "srt"}
    for stream in streams:
        if (stream.get("codec_name") or "").lower() not in text_codecs:
            continue
        target = workdir / "embedded.srt"
        result = _run(
            [
                _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(video),
                "-map", f"0:{stream['index']}",
                "-c:s", "srt", str(target),
            ],
            timeout=300,
        )
        if result.returncode == 0 and target.exists():
            items = _parse_subs(target.read_text(encoding="utf-8", errors="replace"))
            if items:
                return items, f"内嵌字幕轨（{stream.get('codec_name')}）"
    return [], ""


def _ensure_ytdlp() -> tuple[bool, str]:
    if shutil.which("yt-dlp"):
        return True, "yt-dlp"
    try:
        import yt_dlp  # noqa: F401

        return True, f"{sys.executable} -m yt_dlp"
    except Exception:
        pass
    print("[视频] 正在安装 yt-dlp…", file=sys.stderr)
    result = _run(
        [sys.executable, "-m", "pip", "install", "-q", "yt-dlp",
         "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"],
        timeout=600,
    )
    if result.returncode == 0:
        return True, f"{sys.executable} -m yt_dlp"
    return False, (result.stderr or "")[-300:]


def _fetch_online(url: str, workdir: Path) -> tuple[Path | None, str, list[dict], str]:
    """下载网络视频 + 字幕。返回 (视频路径, 标题, 字幕条目, 字幕来源说明)。"""
    ok, runner = _ensure_ytdlp()
    if not ok:
        return None, "", [], f"yt-dlp 不可用：{runner}"

    CACHE.mkdir(parents=True, exist_ok=True)
    out_tpl = str(workdir / "media.%(ext)s")
    cmd = ["yt-dlp"] if runner == "yt-dlp" else [sys.executable, "-m", "yt_dlp"]

    common = [
        "--no-playlist",
        "--no-warnings",
        "-o", out_tpl,
        "--write-subs", "--write-auto-subs",
        "--sub-langs", "zh-Hans,zh-CN,zh,ai-zh,en",
        "--sub-format", "srt/vtt/best",
        "--convert-subs", "srt",
        "--print", "%(title)s",
    ]
    cookies = ROOT / "插件数据" / "bilibili-cookies.txt"
    if cookies.exists():
        common += ["--cookies", str(cookies)]

    # 先只要字幕，快；失败再连视频一起下
    subs_cmd = cmd + common + ["--skip-download", url]
    sub_result = _run(subs_cmd, timeout=600)
    title = (sub_result.stdout or "").strip().splitlines()
    title = title[-1].strip() if title else ""

    items: list[dict] = []
    source = ""
    for sub in sorted(workdir.glob("media*.srt")) + sorted(workdir.glob("media*.vtt")):
        parsed = _parse_subs(sub.read_text(encoding="utf-8", errors="replace"))
        if parsed:
            items = parsed
            source = f"网络字幕（{sub.name}）"
            break

    max_height = os.getenv("VIDEO_MAX_HEIGHT", "720")
    download_cmd = cmd + common[:-2] + [
        "-f", f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b",
        "--merge-output-format", "mp4",
        url,
    ]
    result = _run(download_cmd, timeout=3600)
    videos = [
        p for p in sorted(workdir.glob("media.*"))
        if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".flv", ".m4a", ".mp3")
    ]
    if not videos:
        detail = (result.stderr or result.stdout or "")[-400:]
        return None, title, items, f"视频下载失败。{detail}"
    if not title:
        printed = (result.stdout or "").strip().splitlines()
        title = printed[-1].strip() if printed else ""
    return videos[0], title, items, source


def _has_audio(video: Path) -> bool:
    """视频里到底有没有音轨。没有音轨还去跑识别，只会得到一句莫名其妙的失败。"""
    if not _ffprobe():
        return True  # 没有 ffprobe 就不在这里拦，交给后面的步骤报错
    result = _run(
        [
            _ffprobe(), "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=index", "-of", "csv=p=0", str(video),
        ],
        timeout=60,
    )
    return bool((result.stdout or "").strip())


def _extract_audio(video: Path, workdir: Path) -> Path | None:
    """单独抽一条 16k 单声道音轨，识别更快也更稳。"""
    if not _ffmpeg():
        return None
    target = workdir / "audio.wav"
    result = _run(
        [
            _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(target),
        ],
        timeout=1800,
    )
    return target if result.returncode == 0 and target.exists() else None


def _run_asr(source: Path, model_size: str) -> tuple[list[dict], str]:
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device="auto", compute_type="int8")
    segments, info = model.transcribe(
        str(source), vad_filter=True, beam_size=1, language=None
    )
    items = [
        {"start": float(s.start), "end": float(s.end), "text": s.text.strip()}
        for s in segments
        if s.text.strip()
    ]
    lang = getattr(info, "language", "") or ""
    return items, f"本地语音识别（whisper-{model_size}，语言 {lang or '未知'}）"


def _transcribe(video: Path, workdir: Path) -> tuple[list[dict], str]:
    """没有字幕时的兜底：本地 ASR。"""
    if not _has_audio(video):
        return [], (
            "这个视频里没有音轨，所以听不到说话。\n"
            "常见原因：下载时缺少 FFmpeg，只取到了画面、没合进声音。\n"
            "处理办法：确认 FFmpeg 已装好并重启程序后重试；"
            "或者让用户提供字幕文件（srt/vtt），那样不用识别。"
        )

    try:
        import faster_whisper  # noqa: F401
    except Exception:
        print("[视频] 没有可用字幕，正在安装 faster-whisper…", file=sys.stderr)
        result = _run(
            [sys.executable, "-m", "pip", "install", "-q", "faster-whisper",
             "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"],
            timeout=1800,
        )
        if result.returncode != 0:
            return [], "ASR 组件安装失败：" + (result.stderr or "")[-200:]

    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    model_size = os.getenv("VIDEO_ASR_MODEL", "small")
    source = _extract_audio(video, workdir) or video

    try:
        items, note = _run_asr(source, model_size)
    except Exception as first:
        # 大模型下载不下来时退回 tiny（约 75MB），成功率更高
        if model_size != "tiny":
            try:
                items, note = _run_asr(source, "tiny")
                return items, note + "（原定模型不可用，已退回 tiny，准确率略低）"
            except Exception:
                pass
        return [], (
            f"语音识别失败：{type(first).__name__}: {str(first)[:160]}\n"
            "常见原因：模型要从 hf-mirror.com 下载，被网络挡住了；或者 CPU 不支持加速指令集。\n"
            "处理办法：开代理后重试；或让用户直接提供字幕文件；"
            "也可以先只做画面分析（不用语音）。"
        )

    if not items:
        return [], "识别跑完了但没有人声（可能是纯音乐、环境音，或说话太轻）"
    return items, note


# ---------------------------------------------------------------- 建索引

def _probe(video: Path) -> dict:
    if not _ffprobe():
        return {}
    result = _run(
        [
            _ffprobe(), "-v", "error",
            "-show_entries", "format=duration",
            "-show_entries", "stream=codec_type,width,height",
            "-of", "json", str(video),
        ],
        timeout=60,
    )
    try:
        return json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def _sample_frames(video: Path, chunk_dir: Path, start: float, end: float) -> list[dict]:
    """在一个分块内定时抽帧，返回 [{t, path}]。"""
    length = max(1.0, end - start)
    interval = 30.0 if length <= 600 else 60.0
    count = max(1, min(12, int(length // interval) or 1))
    frames = []
    chunk_dir.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        moment = start + length * (index + 0.5) / count
        target = chunk_dir / f"f{index:02d}.jpg"
        result = _run(
            [
                _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{moment:.3f}", "-i", str(video),
                "-frames:v", "1",
                "-vf", f"scale={FRAME_WIDTH}:-2",
                str(target),
            ],
            timeout=180,
        )
        if result.returncode == 0 and target.exists():
            frames.append({"t": round(moment, 1), "path": str(target)})
    return frames


def _storyboard(frames: list[dict], target: Path) -> str:
    """把分块内的帧拼成一张九宫格，方便一次看完一段。"""
    if not frames:
        return ""
    try:
        from PIL import Image
    except Exception:
        return ""
    picks = frames[:9]
    cells = []
    for item in picks:
        try:
            with Image.open(item["path"]) as image:
                cells.append(image.convert("RGB").copy())
        except Exception:
            continue
    if not cells:
        return ""
    cell_w = max(c.width for c in cells)
    cell_h = max(c.height for c in cells)
    cols = 3
    rows = (len(cells) + cols - 1) // cols
    sheet = Image.new("RGB", (cell_w * cols, cell_h * rows), (24, 24, 24))
    for index, cell in enumerate(cells):
        x = (index % cols) * cell_w
        y = (index // cols) * cell_h
        sheet.paste(cell, (x, y))
    target.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(target, format="JPEG", quality=72)
    return str(target)


@app.tool()
def video_index(source: str, subtitles: str = "") -> str:
    """给一个视频建索引（本地文件路径，或 B 站/YouTube 链接）。

    建好后可以反复提问，不用重新处理。长视频第一次会慢一些。
    subtitles 可选：本地 srt/vtt 字幕文件路径，优先于视频自带的字幕。
    """
    if not _ffmpeg():
        looked = "、".join(_candidate_dirs()[:4])
        return (
            "这台电脑上没有 FFmpeg，读不了视频。\n"
            "让用户装一下：winget install Gyan.FFmpeg\n"
            f"（已经找过这些位置：{looked}）\n"
            "装完一定要关掉黑窗口、重新双击 start.bat —— 插件是新进程，"
            "不重启就读不到新的 PATH。搬 ffmpeg.exe 到别的目录没用。"
        )

    source = (source or "").strip().strip('"').strip("'")
    if not source:
        return "需要一个视频路径或链接。"

    is_url = bool(re.match(r"^https?://", source, re.I))
    key = _key(source)
    workdir = DATA / key
    workdir.mkdir(parents=True, exist_ok=True)

    video: Path | None = None
    title = ""
    items: list[dict] = []
    source_note = ""

    if is_url:
        cached = sorted((workdir).glob("media.*"))
        cached = [p for p in cached if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".flv")]
        if cached:
            video = cached[0]
            title = source
            source_note = "复用已下载的缓存"
        else:
            video, title, items, source_note = _fetch_online(source, workdir)
            if video is None:
                return f"拿不到这个视频：{source_note}"
    else:
        video = Path(source).expanduser()
        if not video.exists():
            return f"找不到文件：{source}"
        title = video.stem

    # 字幕优先级：外部字幕 → 网络字幕 → 内嵌字幕 → ASR
    if subtitles:
        sub_path = Path(subtitles).expanduser()
        if sub_path.exists():
            items = _parse_subs(sub_path.read_text(encoding="utf-8", errors="replace"))
            if items:
                source_note = f"外部字幕（{sub_path.name}）"
    if not items:
        embedded, note = _embedded_subs(video, workdir)
        if embedded:
            items, source_note = embedded, note
    if not items:
        items, source_note = _transcribe(video, workdir)

    info = _probe(video)
    try:
        duration = float((info.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        duration = max([s["end"] for s in items], default=0.0) or 60.0

    # 分块
    chunk_total = max(1, int((duration + CHUNK_SEC - 1) // CHUNK_SEC))
    chunks = []
    for index in range(chunk_total):
        start = index * CHUNK_SEC
        end = min(duration, start + CHUNK_SEC)
        chunks.append({"id": f"c{index:03d}", "start": start, "end": end, "segments": []})

    for position, item in enumerate(items):
        midpoint = (item["start"] + item["end"]) / 2
        target = min(int(midpoint // CHUNK_SEC), chunk_total - 1)
        chunks[target]["segments"].append(
            {
                "start": round(item["start"], 2),
                "end": round(item["end"], 2),
                "text": item["text"],
                "eid": f"ev_{position:04d}",
            }
        )

    frame_total = 0
    for chunk in chunks:
        chunk_dir = workdir / "chunks" / chunk["id"]
        frames = _sample_frames(video, chunk_dir, chunk["start"], chunk["end"])
        sheet = _storyboard(frames, chunk_dir / "storyboard.jpg")
        chunk["frames"] = frames
        chunk["storyboard"] = sheet
        frame_total += len(frames)

    payload = {
        "key": key,
        "source": source,
        "title": title or source,
        "duration": round(duration, 1),
        "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "transcript_source": source_note,
        "segments": len(items),
        "video_path": str(video),
        "chunks": chunks,
    }
    (workdir / "index.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    covered = sum(c["end"] - c["start"] for c in chunks)
    empty = sum(1 for c in chunks if not c["segments"])
    try:
        size_mb = video.stat().st_size / 1024 / 1024
    except OSError:
        size_mb = 0.0
    lines = [
        f"已建好索引：{payload['title']}",
        f"时长 {_ts(duration)}，切成 {chunk_total} 段（每段约 5 分钟）",
        f"文字来源：{source_note or '无'}，共 {len(items)} 条，覆盖 {_ts(covered)}",
        f"抽帧 {frame_total} 张，每段配一张九宫格概览",
        f"索引标识：{key}",
    ]
    if size_mb:
        lines.insert(3, f"视频文件 {size_mb:.0f}MB，留在 {video.parent}，删了就只能按文字回答")
    if not items:
        lines.append(
            "注意：没拿到任何字幕或语音文字，只能按画面回答。"
            "可以给一个 srt 字幕文件重新建，或开启本地语音识别。"
        )
    if empty:
        lines.append(f"有 {empty} 段完全没有文字（可能是纯画面或音乐）。")
    lines.append("现在可以直接问这个视频的内容，用 video_query。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 检索

def _tokens(text: str) -> list[str]:
    text = (text or "").lower()
    latin = re.findall(r"[a-z0-9]{2,}", text)
    cjk = re.findall(r"[\u4e00-\u9fff]+", text)
    grams = []
    for run in cjk:
        grams.extend(run[i:i + 2] for i in range(max(1, len(run) - 1)))
        if len(run) == 1:
            grams.append(run)
    return latin + grams


def _load(key: str) -> dict | None:
    path = DATA / key / "index.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _time_hint(question: str, duration: float) -> tuple[float, float] | None:
    match = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", question)
    if match:
        if match.group(3):
            start = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
        else:
            start = int(match.group(1)) * 60 + int(match.group(2))
        return max(0.0, start - 30), min(duration, start + 90)
    match = re.search(r"第\s*(\d{1,3})\s*分钟", question)
    if match:
        start = int(match.group(1)) * 60
        return max(0.0, start - 30), min(duration, start + 90)
    if re.search(r"开头|开始|第一部分", question):
        return 0.0, min(duration, 180)
    if re.search(r"结尾|最后|收尾|总结", question):
        return max(0.0, duration - 180), duration
    return None


BROAD = re.compile(r"讲(了)?(什么|啥)|总结|概述|主要内容|大纲|脉络|整体|全部内容|讲了哪些")
VISUAL = re.compile(r"画面|显示|屏幕|界面|长什么样|写了什么|图表|演示|操作")


@app.tool()
def video_query(video_key: str, question: str, with_frames: bool = False) -> str:
    """向已建索引的视频提问。返回带时间戳的原文片段和证据编号。

    问「讲了什么」这类概括问题，会按时间覆盖取样，不会只看开头。
    问画面相关的问题、或把 with_frames 设为 true，会附带截图路径。
    """
    payload = _load(video_key)
    if payload is None:
        available = [f"{p.name}" for p in DATA.glob("*/index.json")] if DATA.exists() else []
        hint = "先用 video_index 建索引。" if not available else "可用的索引：\n" + "\n".join(available[:10])
        return f"没有找到索引 {video_key}。{hint}"

    chunks = payload.get("chunks") or []
    duration = float(payload.get("duration") or 0)
    question = (question or "").strip() or "这个视频讲了什么"
    terms = _tokens(question)

    # 文档频率，用于轻量打分
    df: dict[str, int] = {}
    for chunk in chunks:
        seen = set()
        for segment in chunk["segments"]:
            for token in _tokens(segment["text"]):
                if token not in seen:
                    seen.add(token)
                    df[token] = df.get(token, 0) + 1

    def score(text: str) -> float:
        tokens = _tokens(text)
        if not tokens:
            return 0.0
        total = 0.0
        for term in set(terms):
            hits = tokens.count(term)
            if not hits:
                continue
            idf = 1.0 + (len(chunks) / (1 + df.get(term, 0)))
            total += (1 + (hits - 1) * 0.5) * idf
        return total

    window = _time_hint(question, duration)
    picked: list[tuple[dict, dict, float]] = []

    if window:
        start, end = window
        for chunk in chunks:
            if chunk["end"] < start or chunk["start"] > end:
                continue
            for segment in chunk["segments"]:
                if segment["end"] < start or segment["start"] > end:
                    continue
                picked.append((chunk, segment, 999.0))
    elif BROAD.search(question) and not terms:
        for chunk in chunks:
            if chunk["segments"]:
                picked.append((chunk, chunk["segments"][0], 1.0))
    elif BROAD.search(question):
        # 概括题：每块取最能代表的几条，保证覆盖全片而不是只看开头
        per_chunk = 2 if len(chunks) <= 6 else 1
        for chunk in chunks:
            scored = [(score(s["text"]), s) for s in chunk["segments"]]
            scored = [(v, s) for v, s in scored if v > 0]
            scored.sort(key=lambda pair: pair[0], reverse=True)
            for value, segment in scored[:per_chunk]:
                picked.append((chunk, segment, value))
            if not scored and chunk["segments"]:
                picked.append((chunk, chunk["segments"][0], 0.1))
    else:
        flat = []
        for chunk in chunks:
            for segment in chunk["segments"]:
                value = score(segment["text"])
                if value > 0:
                    flat.append((chunk, segment, value))
        flat.sort(key=lambda item: item[2], reverse=True)
        picked = flat[:8]
        if not picked:
            for chunk in chunks[: min(4, len(chunks))]:
                if chunk["segments"]:
                    picked.append((chunk, chunk["segments"][0], 0.0))

    if not picked:
        return (
            f"这个索引里没有和「{question}」相关的内容。\n"
            f"视频共 {_ts(duration)}，{len(chunks)} 段，文字来源：{payload.get('transcript_source')}"
        )

    picked.sort(key=lambda item: item[1]["start"])

    lines = [
        f"《{payload['title']}》 {_ts(duration)} · 共 {len(chunks)} 段",
        f"问题：{question}",
        "",
    ]
    used = sum(len(line) for line in lines)
    frames: list[dict] = []
    want_frames = with_frames or bool(VISUAL.search(question))

    for chunk, segment, _ in picked:
        line = (
            f"[{_ts(segment['start'])}–{_ts(segment['end'])}] "
            f"{segment['text']} ({segment['eid']})"
        )
        if used + len(line) > MAX_QUERY_CHARS:
            lines.append("…（命中较多，已截断）")
            break
        lines.append(line)
        used += len(line) + 1
        if want_frames and chunk.get("frames"):
            near = min(chunk["frames"], key=lambda f: abs(f["t"] - segment["start"]))
            frames.append({"t": near["t"], "path": near["path"], "eid": segment["eid"]})

    chunks_touched = {chunk["id"] for chunk, _, _ in picked}
    lines.append("")
    lines.append(f"命中 {len(picked)} 条，覆盖 {len(chunks_touched)}/{len(chunks)} 段。")

    if want_frames and frames:
        lines.append("")
        lines.append("相关画面（可以用 view_image 打开看）：")
        for item in frames[:4]:
            lines.append(f"  {_ts(item['t'])} {item['path']}")
    elif want_frames:
        lines.append("这段没有抽到画面，可以用 video_frames 指定时间补看。")

    return "\n".join(lines)


@app.tool()
def video_frames(video_key: str, start: str = "", end: str = "", count: int = 4) -> str:
    """在指定时间段补抽画面，用于确认「屏幕上到底显示什么」。

    start / end 用 mm:ss 或 h:mm:ss，例如「05:30」「1:12:00」。
    不填就按整片均匀抽。
    """
    payload = _load(video_key)
    if payload is None:
        return f"没有找到索引 {video_key}，先 video_index。"
    video_path = Path(payload.get("video_path") or "")
    if not video_path.exists():
        return f"原视频不在了：{video_path}"

    duration = float(payload.get("duration") or 0)
    first = _parse_ts(start) if start else 0.0
    last = _parse_ts(end) if end else duration
    if last <= first:
        last = min(duration, first + 60)
    count = max(1, min(8, int(count or 4)))

    workdir = DATA / video_key / "zoom"
    workdir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    results = []
    for index in range(count):
        moment = first + (last - first) * (index + 0.5) / count
        target = workdir / f"z{stamp}_{index:02d}.jpg"
        result = _run(
            [
                _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{moment:.3f}", "-i", str(video_path),
                "-frames:v", "1",
                "-vf", "scale=640:-2",
                str(target),
            ],
            timeout=120,
        )
        if result.returncode == 0 and target.exists():
            results.append((moment, target))

    if not results:
        return "这个时间段抽帧失败，可能超出了视频长度。"
    lines = [f"{_ts(first)}–{_ts(last)} 之间的 {len(results)} 张画面："]
    for moment, path in results:
        lines.append(f"  {_ts(moment)} {path}")
    return "\n".join(lines)


@app.tool()
def video_list() -> str:
    """列出已经建过索引的视频。"""
    if not DATA.exists():
        return "还没有建过任何视频索引。"
    lines = []
    for folder in sorted(DATA.iterdir()):
        index = folder / "index.json"
        if not index.exists():
            continue
        try:
            payload = json.loads(index.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        lines.append(
            f"{payload.get('key')}　{_ts(float(payload.get('duration') or 0))}　"
            f"{payload.get('title')}　[{payload.get('transcript_source') or '无文字'}]"
        )
    return "\n".join(lines[:20]) if lines else "还没有建过任何视频索引。"


if __name__ == "__main__":
    app.run()
