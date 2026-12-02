import base64
import io
import json
import threading
import time
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).with_name("脚本")

PATCH_W = 200
PATCH_H = 120
# 画面平均像素差超过这个值，就认为界面和录制时不一样
DIFF_THRESHOLD = 12.0


def script_dirs() -> list[Path]:
    """录制脚本可能落在程序目录，也可能被用户放进了工作目录。"""
    import config

    dirs = [SCRIPT_DIR]
    extra = Path(config.WORKSPACE) / "脚本"
    if extra != SCRIPT_DIR:
        dirs.append(extra)
    return dirs


def find_script(name: str) -> Path | None:
    """按名字找脚本，也接受直接给完整路径（带或不带 .json 都行）。"""
    raw = (name or "").strip().strip('"')
    if not raw:
        return None
    direct = Path(raw)
    if direct.suffix.lower() == ".json" and direct.is_file():
        return direct
    if direct.is_file() and direct.suffix == "":
        return direct
    stem = direct.stem if direct.suffix else direct.name
    for folder in script_dirs():
        candidate = folder / f"{stem}.json"
        if candidate.is_file():
            return candidate
    return None


def _grab(box=None):
    from PIL import ImageGrab

    return ImageGrab.grab(bbox=box, all_screens=True)


def _box(x: int, y: int):
    return (x - PATCH_W // 2, y - PATCH_H // 2, x + PATCH_W // 2, y + PATCH_H // 2)


def _encode(image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def _diff_with_record(current, patch_b64: str) -> float:
    from PIL import Image, ImageChops, ImageStat

    ref = Image.open(io.BytesIO(base64.b64decode(patch_b64))).convert("RGB")
    cur = current.convert("RGB").resize(ref.size)
    stat = ImageStat.Stat(ImageChops.difference(cur, ref))
    return sum(stat.mean) / 3


class Recorder:
    """监听全局鼠标键盘，把操作序列连同点击位置的画面一起存下来。"""

    def __init__(self, name: str):
        self.name = name
        self.events: list[dict] = []
        self._t0 = 0.0
        self._listeners: list = []
        self._lock = threading.Lock()
        self.recording = False

    def start(self) -> str:
        try:
            from pynput import keyboard, mouse
        except ImportError:
            return "缺少依赖，请运行：pip install pynput"

        self._t0 = time.time()
        self.recording = True

        def on_click(x, y, button, pressed):
            if not pressed or not self.recording:
                return
            self._add(
                {
                    "type": "click",
                    "x": int(x),
                    "y": int(y),
                    "button": str(button).split(".")[-1],
                }
            )

        def on_scroll(x, y, dx, dy):
            if not self.recording:
                return
            self._add({"type": "scroll", "x": int(x), "y": int(y), "dy": int(dy)})

        def on_press(key):
            if not self.recording:
                return
            try:
                name = key.char
            except AttributeError:
                name = str(key).split(".")[-1]
            if name:
                self._add({"type": "key", "key": name})

        mouse_listener = mouse.Listener(on_click=on_click, on_scroll=on_scroll)
        key_listener = keyboard.Listener(on_press=on_press)
        mouse_listener.start()
        key_listener.start()
        self._listeners = [mouse_listener, key_listener]
        return f"开始录制「{self.name}」，现在你去手动操作，做完发 /停止"

    def _add(self, event: dict) -> None:
        event["t"] = round(time.time() - self._t0, 3)
        if event["type"] == "click":
            try:
                event["patch"] = _encode(_grab(_box(event["x"], event["y"])))
            except Exception:
                pass
        with self._lock:
            self.events.append(event)

    def stop(self) -> str:
        self.recording = False
        for listener in self._listeners:
            try:
                listener.stop()
            except Exception:
                pass
        self._listeners = []

        if not self.events:
            return "没录到任何操作，已取消。"

        SCRIPT_DIR.mkdir(exist_ok=True)
        path = SCRIPT_DIR / f"{self.name}.json"
        payload = {
            "name": self.name,
            "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "events": self.events,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return f"录制结束，共 {len(self.events)} 步，已存为 脚本/{self.name}.json"


def list_macros() -> str:
    rows = []
    for folder in script_dirs():
        if not folder.exists():
            continue
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                steps = len(data.get("events") or [])
            except Exception:
                steps = -1
            rows.append(f"{path.stem}（{steps} 步，{path.parent}）")
    if not rows:
        return "还没有录制过任何脚本。发 /录制 名字 开始录。"
    return "已录制的脚本：\n" + "\n".join(f"- {row}" for row in rows)


def describe(name: str) -> str:
    """给模型看的脚本摘要：总步数 + 开头结尾几步，不返回几百 KB 的截图数据。"""
    path = find_script(name)
    if not path:
        tried = "、".join(str(d) for d in script_dirs())
        return f"没找到脚本「{name}」。找过：{tried}。当前已有：\n{list_macros()}"

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return f"脚本文件读不出来（{exc}）：{path}"

    events = data.get("events") or []
    if not events:
        return f"脚本「{path.stem}」是空的（0 步）。文件：{path}"

    def render(index: int, event: dict) -> str:
        kind = event.get("type")
        stamp = event.get("t", 0)
        if kind == "click":
            return f"{index}. 点击 ({event.get('x')},{event.get('y')}) 时间 {stamp}s"
        if kind == "scroll":
            return f"{index}. 滚动 {event.get('dy')} 时间 {stamp}s"
        if kind == "key":
            return f"{index}. 按键 {event.get('key')} 时间 {stamp}s"
        return f"{index}. {kind} 时间 {stamp}s"

    head = [render(i, e) for i, e in enumerate(events[:12], 1)]
    lines = [
        f"脚本：{path.stem}",
        f"文件：{path}",
        f"创建时间：{data.get('created', '未知')}",
        f"总步数：**{len(events)} 步**",
        f"时长：约 {events[-1].get('t', 0)} 秒",
        "",
        "开头 12 步：",
    ]
    lines += head
    if len(events) > 12:
        lines.append("")
        lines.append(f"结尾 5 步（第 {len(events) - 4} - {len(events)} 步）：")
        lines += [render(len(events) - 5 + i, e) for i, e in enumerate(events[-5:], 1)]
    return "\n".join(lines)


def replay(name: str, verify: bool = True, speed: float = 1.0) -> str:
    data = None
    path = find_script(name)
    if path:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if not data:
        return f"找不到脚本「{name}」。{list_macros()}"

    import pyautogui

    events = data.get("events") or []
    if not events:
        return f"脚本「{name}」是空的。"

    speed = speed if speed > 0 else 1.0
    previous = 0.0
    for index, event in enumerate(events, 1):
        delay = (event.get("t", previous) - previous) / speed
        if delay > 0:
            time.sleep(min(delay, 5))
        previous = event.get("t", previous)

        kind = event.get("type")
        if kind == "click":
            if verify and event.get("patch"):
                try:
                    if _diff_with_record(_grab(_box(event["x"], event["y"])), event["patch"]) > DIFF_THRESHOLD:
                        return (
                            f"回放到第 {index} 步就停了：点击位置 ({event['x']},{event['y']}) "
                            f"周围的画面和录制时不一样，应该是界面变了。需要我接手用截图方式做吗？"
                        )
                except Exception:
                    pass
            pyautogui.click(event["x"], event["y"])
        elif kind == "scroll":
            pyautogui.scroll(event.get("dy", 0))
        elif kind == "key":
            key = event.get("key", "")
            if len(key) == 1:
                pyautogui.write(key)
            else:
                pyautogui.press(key)

    return f"脚本「{name}」回放完成，共 {len(events)} 步。"
