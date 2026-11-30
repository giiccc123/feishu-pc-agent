import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Callable

TASK_FILE = Path(__file__).with_name("定时任务.json")
STATE_FILE = Path(__file__).with_name("定时状态.json")

DEFAULT_TASKS = {
    "tasks": [
        {
            "time": "08:00",
            "prompt": "打开崩坏3并完成每日签到，完成后简短告诉我结果",
            "takeover": True,
            "days": [1, 2, 3, 4, 5, 6, 7],
        }
    ]
}


def _load_tasks() -> list[dict]:
    if not TASK_FILE.exists():
        TASK_FILE.write_text(
            json.dumps(DEFAULT_TASKS, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return list(DEFAULT_TASKS["tasks"])
    try:
        data = json.loads(TASK_FILE.read_text(encoding="utf-8"))
        tasks = data.get("tasks") if isinstance(data, dict) else data
        return [t for t in tasks or [] if isinstance(t, dict)]
    except Exception as exc:
        print(f"[定时] 读取 定时任务.json 失败：{exc}")
        return []


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


class Scheduler:
    """每分钟检查一次 定时任务.json，到点就把任务交给回调执行。"""

    def __init__(self, runner: Callable[[dict], None]):
        self._runner = runner
        self._pool = ThreadPoolExecutor(max_workers=1)
        self._state = _load_state()
        self._state_lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="scheduler").start()
        print(f"[定时] 调度器已启动，任务文件：{TASK_FILE.name}")

    def _loop(self) -> None:
        while True:
            try:
                self._tick()
            except Exception as exc:
                print(f"[定时] 调度出错：{exc}")
            time.sleep(20)

    def _tick(self) -> None:
        now = datetime.now()
        current = now.strftime("%H:%M")
        today = now.date().isoformat()
        weekday = now.isoweekday()

        for index, task in enumerate(_load_tasks()):
            if str(task.get("time", "")).strip() != current:
                continue
            days = task.get("days")
            if isinstance(days, list) and days and weekday not in days:
                continue

            body = str(task.get("prompt") or task.get("command") or "")
            key = f"{index}:{current}:{body[:24]}"
            with self._state_lock:
                if self._state.get(key) == today:
                    continue
                self._state[key] = today
                _save_state(self._state)

            print(f"[定时] 触发 {current} -> {body[:40]}")
            self._pool.submit(self._run, task)

    def _run(self, task: dict) -> None:
        try:
            self._runner(task)
        except Exception as exc:
            print(f"[定时] 任务执行失败：{exc}")
