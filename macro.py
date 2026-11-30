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
    if not SCRIPT_DIR.exists():
        return "还没有录制过任何脚本。发 /录制 名字 开始录。"
    names = sorted(p.stem for p in SCRIPT_DIR.glob("*.json"))
    if not names:
        return "还没有录制过任何脚本。发 /录制 名字 开始录。"
    return "已录制的脚本：" + "、".join(names)


def _load(name: str) -> dict | None:
    path = SCRIPT_DIR / f"{name}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def replay(name: str, verify: bool = True, speed: float = 1.0) -> str:
    data = _load(name)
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
