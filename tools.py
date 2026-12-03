import base64
import ctypes
import hashlib
import http.cookiejar
import io
import json
import locale
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import config

IMAGE_PREFIX = "__IMAGE__"


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
    ]

# Windows 高 DPI：让截图坐标和点击坐标一致
if sys.platform == "win32":
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

# (风险说明, 匹配规则)；命中任意一条就需要用户二次确认
RISK_RULES = [
    ("会删除文件或目录", r"(?i)\b(del|erase|rd|rmdir|remove-item|rm|rmtree)\s"),
    ("会格式化磁盘或改分区", r"(?i)\b(format|diskpart|mkfs|fdisk|bcdedit|bootrec)\b"),
    ("会关机、重启或注销", r"(?i)\b(shutdown|logoff|restart-computer|stop-computer)\b"),
    ("会修改注册表", r"(?i)\breg(\.exe)?\s+(add|delete|import|restore)\b"),
    ("会改写环境变量，可能导致其他软件找不到命令", r"(?i)\bsetx\b|\bset\s+path\s*=|setenvironmentvariable"),
    ("会改动系统服务", r"(?i)\bsc(\.exe)?\s+(delete|stop|config|create)\b"),
    ("会修改文件权限或所有者", r"(?i)\b(takeown|icacls|cacls|attrib)\b"),
    ("会修改系统用户或用户组", r"(?i)\bnet(\.exe)?\s+(user|localgroup|group)\b"),
    ("会动态执行代码", r"(?i)(-enc(odedcommand)?\b|invoke-expression|\biex\b|set-executionpolicy|start-process)"),
    ("会结束其他进程", r"(?i)\b(taskkill|tskill)\b"),
    ("会触碰系统目录", r"(?i)(%systemroot%|%windir%|c:\\windows|system32)"),
    ("路径跳出了允许目录", r"(^|[\\/\s])\.\.([\\/\s]|$)"),
    ("会写入其他磁盘或系统位置", r"(?i)>\s*[a-z]:"),
    ("会访问网络共享路径", r"\\\\[^\\\s]"),
]

Approve = Callable[[str, str], bool]  # (命令, 风险说明) -> 是否允许

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "find_files",
            "description": "按名字找文件或文件夹。用户说某个文件/文件夹存在但你没看到时，先用这个全盘找一遍，不要直接回答没有。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "文件名或文件夹名的一部分，支持中文"},
                    "root": {"type": "string", "description": "从哪个目录开始找，默认搜工作目录、桌面、下载、文档"},
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_script",
            "description": "查看录制脚本的摘要：总步数、时长、开头和结尾各自做了什么。用户问脚本有多长、里面有什么步骤时用它，不要去 read_file 读原始 json（那里面有截图数据，会被截断导致数错步数）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "脚本名称，例如 崩坏3签到；也可以给完整路径"}
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_network",
            "description": "查看当前是直连还是走代理，以及 DeepSeek、Google 能不能访问。用户说搜不到、打不开、要访问境外站点时，先查这个再决定要不要让他开代理。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_parallel",
            "description": "把一件大任务拆成几个互不依赖的子任务，同时交给多个子代理去查。只有单个流程确实做不完时才用（比如要同时调研五六个互不相关的方向、或要逐条分析大量文件）。子代理只能查资料、读文件、看视频，不能操作鼠标。调用后系统会先问用户是否允许，用户拒绝就自己按顺序做。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "子任务列表，每条独立完整、互不依赖，写清楚要什么结论",
                    },
                    "why": {
                        "type": "string",
                        "description": "一句话说明为什么要并行，会展示给用户看",
                    },
                },
                "required": ["tasks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出某个文件夹里的文件和子目录。可以传相对工作目录的路径，也可以传允许目录内的绝对路径。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径，默认工作目录根路径"}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取允许目录内某个文本文件的内容",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "文件路径"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "把内容写入允许目录内的文件，不存在会自动创建，父目录也会自动建好",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {"type": "string", "description": "完整文本内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "把用户明确说过、以后还用得上的事实记下来（常用目录、偏好、账号习惯）。只记用户说的，不要把你自己的猜测当事实写进去。重启后依然记得。",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "简短名字，比如「我的工作目录」「用户偏好」"},
                    "value": {"type": "string", "description": "要记住的内容，一句话"},
                },
                "required": ["key", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall",
            "description": "在长期记忆里查以前发生过什么、记过什么。用户问「上次那个事弄完了吗」「我之前说过什么」时用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "关键词，比如「更新」「工作目录」；留空则列出最近的"},
                    "limit": {"type": "integer", "description": "最多返回几条，默认 8"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget",
            "description": "删掉一条长期记忆。用户说「忘了这个」「别记着这个」时用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "要删掉的名字，可以只写一部分"},
                },
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "task_env",
            "description": "管理本次任务专用的临时环境变量。只影响这次任务里 run_command 启动的命令，任务结束自动清空；不会写进主程序、不会改系统变量、不需要管理员权限。需要临时给某条命令加 PATH、PYTHONPATH、FFMPEG_PATH 之类时用它，绝对不要用 setx。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["set", "prepend", "append", "unset", "list"],
                        "description": "set 直接设值；prepend/append 在原有值前后拼接（改 PATH 用这个）；unset 移除；list 查看",
                    },
                    "name": {"type": "string", "description": "变量名，比如 PATH"},
                    "value": {"type": "string", "description": "变量值；unset/list 时可以留空"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "在当前电脑上执行一条 shell 命令，返回输出。工作目录固定为工作目录根路径。",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "要执行的命令"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_app",
            "description": "在桌面和开始菜单里按关键字搜索程序，返回候选路径。用户说“打开某某”但不知道路径时先用它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "程序名关键字，如 崩坏 或 Trae"}
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "打开一个程序或快捷方式。参数可以是 find_app 返回的完整路径，也可以是程序名关键字。打开游戏或游戏启动器时，把 elevated 设为 true，用 Windows 计划任务静默提权，避免弹 UAC。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "完整路径或程序名"},
                    "elevated": {
                        "type": "boolean",
                        "description": "是否用管理员权限静默启动（游戏启动器建议 true）",
                    },
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screenshot",
            "description": "截取当前屏幕。截图看不清小字时，用 zoom 把那一块放大再读，不要反复截全屏。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zoom",
            "description": "把截图上的一块区域原尺寸裁出来放大，专门用来读小字、看清按钮文字。坐标沿用最近一次截图；放大之后可以直接按这张放大图的坐标点击，程序会自动换算。需要先开启接管模式。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "区域左上角横坐标（最近截图里的像素）"},
                    "y": {"type": "integer", "description": "区域左上角纵坐标"},
                    "w": {"type": "integer", "description": "区域宽度，建议 300-800"},
                    "h": {"type": "integer", "description": "区域高度，建议 200-500"},
                    "scale": {"type": "number", "description": "放大倍数，默认 2，最多 4"},
                },
                "required": ["x", "y", "w", "h"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mouse_click",
            "description": "在屏幕坐标 (x, y) 处点击鼠标。坐标用最近一次截图里看到的像素坐标即可，截图会被缩放，程序会自动换算成真实屏幕坐标。需要先开启接管模式。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "横坐标"},
                    "y": {"type": "integer", "description": "纵坐标"},
                    "double": {"type": "boolean", "description": "是否双击，默认否"},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "在当前焦点处输入文字（支持中文，走剪贴板粘贴）。需要先开启接管模式。",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "要输入的文字"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "press_keys",
            "description": "按组合键，例如 enter、esc、ctrl+s、alt+tab、win。需要先开启接管模式。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keys": {"type": "string", "description": "用加号连接的按键，如 ctrl+shift+esc"}
                },
                "required": ["keys"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "滚动鼠标滚轮，正数向上、负数向下，例如 -5。需要先开启接管模式。",
            "parameters": {
                "type": "object",
                "properties": {"amount": {"type": "integer", "description": "滚动格数"}},
                "required": ["amount"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_dump",
            "description": "列出窗口里的按钮、输入框、菜单等可点元素，带精确坐标（坐标可直接给 mouse_click 用）。比截图便宜好几倍，坐标还不会错。看界面时先用它；返回说控件树是空的（Electron、Qt、游戏），再改用 screenshot。",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_keyword": {
                        "type": "string",
                        "description": "窗口标题的一部分，留空就是当前前台窗口",
                    },
                    "limit": {"type": "integer", "description": "最多列多少个，默认 60"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ocr_screen",
            "description": "识别屏幕上的文字并给出坐标（坐标可直接给 mouse_click 用）。用于控件树读不到、但画面上有字的情况（Electron 应用、网页、弹窗、视频字幕）。比直接发截图省 token。第一次调用会自动装 OCR 组件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "左上角横坐标，留空则整屏"},
                    "y": {"type": "integer", "description": "左上角纵坐标"},
                    "w": {"type": "integer", "description": "区域宽度"},
                    "h": {"type": "integer", "description": "区域高度"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_element",
            "description": "用 Windows UI Automation 在界面里按控件名称查找按钮、菜单、输入框，返回它们的类型和屏幕中心坐标。比截图更准更快。注意：游戏画面（DirectX 自绘）查不到，游戏要用截图。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "控件名称或其中一部分，如 签到、开始游戏"},
                    "control_type": {
                        "type": "string",
                        "description": "可选，限定控件类型，如 Button、Edit、MenuItem",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": "按控件名称找到按钮并点击它的中心，比截图算坐标更可靠。游戏内按钮查不到，游戏请用 screenshot + mouse_click。需要先开启接管模式。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "控件名称或其中一部分"},
                    "control_type": {
                        "type": "string",
                        "description": "可选，限定控件类型，如 Button、Edit",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_macro",
            "description": "回放之前录制好的操作脚本（例如每日签到流程）。回放时会逐步核对画面，界面一变就停下。只在用户明确要求跑某个脚本时使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "脚本名称，例如 崩坏3签到；也可以给完整路径"},
                    "verify": {
                        "type": "boolean",
                        "description": "是否核对画面，默认 true，不要关",
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_screenshot",
            "description": "截取当前屏幕并直接发到用户的飞书。用户说「截图发我」「截个屏给我看」时用这个，不要自己存文件再发。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "view_image",
            "description": "查看本地图片文件的内容（截图、下载的图、生成的图表）。想看图片长什么样就用它，不要用 PIL 反复读尺寸。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "图片路径，可以是相对工作目录的路径",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "download_images",
            "description": "按关键词上网搜图并下载到本地，返回图片路径。做 PPT、文档需要配图时用。不需要高清，够看即可。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "图片关键词，例如 赛博朋克城市"},
                    "count": {"type": "integer", "description": "下载几张，默认 3，最多 8"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_papers",
            "description": "检索最新学术论文（arXiv），按投稿时间倒序返回标题、作者、日期、摘要、链接。用户要「找论文」「最新研究」时用它，比 web_search 准得多。关键词用英文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "英文关键词，例如 decryption mechanism、large language model",
                    },
                    "count": {
                        "type": "integer",
                        "description": "返回几篇，默认 5，最多 20",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "联网搜索，返回标题、网址、摘要。默认搜网页；提到 B站/视频会加搜B站，提到 GitHub/仓库/源码会加搜代码仓库。查资料、找教程、找视频都先用它，再用 fetch_url 打开具体页面。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "count": {
                        "type": "integer",
                        "description": "每个来源返回几条，默认 5",
                    },
                    "source": {
                        "type": "string",
                        "enum": [
                            "auto",
                            "searxng",
                            "web",
                            "bilibili",
                            "github",
                            "wiki",
                            "stack",
                        ],
                        "description": "搜索来源，默认 auto 自动判断",
                    },
                    "days": {
                        "type": "integer",
                        "description": "只看最近几天的结果，0 表示不限",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "抓取网页并转成干净的 Markdown（自动去掉导航、广告、页脚）。查资料、读文档、看文章用它。B站链接走官方接口拿标题和简介，GitHub 仓库直接取原始 README。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "完整网址，以 http:// 或 https:// 开头"},
                    "max_chars": {
                        "type": "integer",
                        "description": "最多返回多少字，默认 4000",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["markdown", "text"],
                        "description": "markdown 保留标题列表链接（默认），text 只要纯文字更省 token",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_trae",
            "description": "调用电脑上的 TRAE CLI（traecli）执行一个任务，例如生成 PPT、写代码、整理文档。它会自己写代码并运行，把文件存到工作目录。适合比较复杂、需要多步编码的产出。",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "交给 TRAE 的完整需求，要写清楚产物路径和格式",
                    },
                    "workdir": {
                        "type": "string",
                        "description": "工作目录，默认就是配置里的工作目录",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "最多等多少秒，默认 600，最大 1800",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_file",
            "description": "把电脑上的文件发送到用户的飞书。用户说「发我」「发到手机」时用这个。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径，可以是相对工作目录的路径",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_process",
            "description": "等待某个程序进程出现，用于点完开始游戏后确认游戏真的起来了。最多 120 秒。返回是否出现，以及等待期间新冒出来的进程名。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "进程名关键字，如 BH3、崩坏；留空则只报告新出现的进程",
                    },
                    "timeout": {"type": "integer", "description": "最多等多少秒，默认 60"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "等待若干秒，用于等程序启动或界面加载。最多 30 秒。",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer", "description": "秒数，1 到 30"}
                },
                "required": ["seconds"],
            },
        },
    },
]


def _resolve(path: str) -> Path:
    raw = Path(path) if path else Path(".")
    target = (config.WORKSPACE / raw if not raw.is_absolute() else raw).resolve()
    for root in config.ALLOWED_DIRS:
        if target.is_relative_to(root):
            return target
    allowed = "；".join(str(r) for r in config.ALLOWED_DIRS)
    raise ValueError(f"路径越界，只允许操作这些目录：{allowed}")


def is_risky(command: str) -> Optional[str]:
    """命中高风险规则时返回风险说明，否则返回 None。"""
    for reason, pattern in RISK_RULES:
        if re.search(pattern, command):
            return reason

    for match in re.finditer(r"(?i)[a-z]:\\[^\s\"']*", command):
        try:
            target = Path(match.group(0))
        except (ValueError, OSError):
            continue
        if not any(target.is_relative_to(root) for root in config.ALLOWED_DIRS):
            return "会访问允许目录之外的磁盘路径"

    return None


def _clip(text: str) -> str:
    if len(text) <= config.MAX_OUTPUT:
        return text
    return text[: config.MAX_OUTPUT] + f"\n...(输出过长，已截断，共 {len(text)} 字符)"


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", locale.getpreferredencoding(False)):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _find_files(keyword: str, root: str = "") -> str:
    """按名字搜文件/文件夹。用户说东西在、模型却看不到时用它兜底。"""
    keyword = (keyword or "").strip().lower()
    if not keyword:
        return "要给个关键词，比如「脚本」"

    if root:
        roots = [Path(root)]
    else:
        roots = [config.WORKSPACE]
        roots += [Path(d) for d in config.ALLOWED_DIRS]
        roots += [Path(__file__).resolve().parent]  # 程序自己所在的目录
        home = Path.home()
        roots += [home / "Desktop", home / "Downloads", home / "Documents"]

    skip = {"node_modules", ".git", "__pycache__", "venv", ".venv", "AppData",
            "Windows", "$Recycle.Bin", "ProgramData"}

    hits: list[str] = []
    for base in roots:
        if not base.exists() or not base.is_dir():
            continue
        stack = [(base, 0)]
        while stack and len(hits) < 40:
            current, depth = stack.pop()
            if depth > 4:
                continue
            try:
                for item in current.iterdir():
                    if item.name in skip:
                        continue
                    if keyword in item.name.lower():
                        hits.append(f"{'[目录]' if item.is_dir() else '[文件]'} {item}")
                        if len(hits) >= 40:
                            break
                    if item.is_dir():
                        stack.append((item, depth + 1))
            except (PermissionError, OSError):
                continue

    if not hits:
        searched = "、".join(str(r) for r in roots if r.exists())
        return f"在 {searched} 这几处（最多翻 4 层）没找到名字里带「{keyword}」的。可以给我完整路径，我用 list_files 直接看。"

    header = f"找到 {len(hits)} 个："
    if len(hits) >= 40:
        header = "找到很多，只列前 40 个："
    return header + "\n" + "\n".join(hits)


def _list_files(path: str) -> str:
    target = _resolve(path)
    if not target.is_dir():
        return f"不是文件夹: {target}"
    entries = []
    for item in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
        entries.append(f"{'[目录]' if item.is_dir() else '[文件]'} {item.name}")
    return "\n".join(entries) or "（空目录）"


def _read_file(path: str) -> str:
    target = _resolve(path)
    if not target.is_file():
        return f"文件不存在: {target}"

    raw = target.read_bytes()
    # 录制脚本每一步都存了截图 base64，直接截断会让模型误判总步数
    if target.suffix.lower() == ".json":
        try:
            payload = json.loads(_decode(raw))
        except Exception:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("events"), list):
            import macro

            return macro.describe(str(target))
    return _clip(_decode(raw))


def _write_file(path: str, content: str) -> str:
    target = _resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"已写入 {target}（{len(content)} 字符）"


# ---------- 任务级临时环境变量 ----------
# 只作用于本次任务里 run_command 起的子进程，任务结束就清空。
# 绝不写进 os.environ，也绝不碰系统变量，所以不会影响主程序和别的软件。
_TASK_ENV: dict[str, str] = {}
TASK_BIN = config.WORKSPACE / ".task-bin"


def reset_task_env() -> None:
    _TASK_ENV.clear()


def task_env_snapshot() -> dict[str, str]:
    return dict(_TASK_ENV)


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    if TASK_BIN.is_dir():
        env["PATH"] = str(TASK_BIN) + os.pathsep + env.get("PATH", "")
    env.update(_TASK_ENV)
    return env


def _task_env_tool(action: str, name: str, value: str, mode: str) -> str:
    action = (action or "list").strip().lower()
    name = (name or "").strip()

    if action in ("list", ""):
        preview = "\n".join(f"  {k}={v}" for k, v in _TASK_ENV.items()) or "  （空）"
        return (
            "本次任务的临时环境变量：\n"
            f"{preview}\n"
            f"临时工具目录：{TASK_BIN}\n"
            "（只影响本次任务里跑的命令，任务结束清空，不影响主程序和系统）"
        )

    if not name:
        return "要指定变量名，比如 PATH / PYTHONPATH / FFMPEG_PATH"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return f"变量名不合法：{name}（只能是字母、数字、下划线，且不能以数字开头）"

    if action in ("unset", "remove", "delete"):
        _TASK_ENV.pop(name, None)
        return f"已在本次任务里移除 {name}"

    if action not in ("set", "prepend", "append"):
        return f"不认识的动作：{action}（可用 set / prepend / append / unset / list）"

    if mode in ("prepend", "append") or action in ("prepend", "append"):
        how = mode if mode in ("prepend", "append") else action
        current = _TASK_ENV.get(name) or os.environ.get(name, "")
        sep = os.pathsep
        if how == "prepend":
            _TASK_ENV[name] = f"{value}{sep}{current}" if current else value
        else:
            _TASK_ENV[name] = f"{current}{sep}{value}" if current else value
        return f"本次任务内 {name} {how} 完成"

    _TASK_ENV[name] = value
    shown = value if name.upper() not in ("TOKEN", "PASSWORD", "SECRET", "KEY") else "***"
    return f"本次任务内已设置 {name}={shown}"


def _run_command(command: str, approve: Optional[Approve]) -> str:
    reason = is_risky(command)
    if reason and approve is not None:
        if not approve(command, reason):
            return (
                f"用户拒绝执行这条命令（风险：{reason}）。不要原样重试，"
                f"改用更安全的做法，或把需要手动执行的命令告诉用户。"
            )

    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=str(config.WORKSPACE),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_child_env(),
        )
        try:
            stdout, stderr = proc.communicate(timeout=config.COMMAND_TIMEOUT)
        except subprocess.TimeoutExpired:
            # 只杀 shell 不够：子进程会变成孤儿继续跑。
            # 用 taskkill 连整棵进程树一起结束，Windows 上才干净。
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=20,
                )
            else:
                proc.kill()
            try:
                proc.communicate(timeout=10)
            except Exception:
                pass
            return f"命令超时（>{config.COMMAND_TIMEOUT}s），已连同子进程一起结束：{command}"
    except FileNotFoundError:
        return f"命令不存在：{command}"
    returncode = proc.returncode
    output = _decode(stdout) + _decode(stderr)
    output = output.strip() or "（无输出）"
    return _clip(f"退出码 {returncode}\n{output}")


def _app_dirs() -> list[Path]:
    home = Path.home()
    dirs = [
        Path(r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs"),
        home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        home / "Desktop",
        home / "OneDrive" / "Desktop",
        Path(r"C:\Users\Public\Desktop"),
    ]
    return [d for d in dirs if d.is_dir()]


def _find_app(keyword: str) -> str:
    keyword = keyword.lower().strip()
    if not keyword:
        return "关键字不能为空"
    hits: list[str] = []
    for directory in _app_dirs():
        for item in directory.rglob("*"):
            if item.suffix.lower() not in (".lnk", ".exe", ".url"):
                continue
            if keyword in item.stem.lower():
                hits.append(str(item))
                if len(hits) >= 15:
                    break
        if len(hits) >= 15:
            break
    if not hits:
        return f"没找到包含「{keyword}」的程序，可以让用户提供完整路径"
    return "\n".join(hits)


def _open_app(target: str, elevated: bool = False) -> str:
    target = target.strip().strip('"')
    candidate = Path(target)

    if candidate.is_file():
        path = candidate
    else:
        found = _find_app(target).splitlines()
        if not found or found[0].startswith("没找到"):
            return f"没找到程序「{target}」。先用 find_app 搜索，或让用户提供完整路径。"
        path = Path(found[0])

    if not path.exists():
        return f"路径不存在: {path}"

    if elevated or any(
        key in str(path).lower() or key in path.name.lower() for key in config.ELEVATED_APPS
    ):
        if os.name == "nt":
            return _open_via_task(path)
        elevated = False

    if hasattr(os, "startfile"):
        os.startfile(str(path))
        note = "" if _is_admin() else "（注意：当前程序不是管理员权限，这个程序可能会弹 UAC 确认）"
        return f"已打开 {path.name}{note}"
    return f"当前系统不支持自动打开程序（{path.name}）"


def _resolve_lnk(path: Path) -> tuple[Path, str]:
    """解析快捷方式，返回 (真实程序路径, 启动参数)。"""
    if path.suffix.lower() != ".lnk":
        return path, ""
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{path}');"
                " $s.TargetPath + '|' + $s.Arguments",
            ],
            capture_output=True,
            timeout=15,
        )
        out = _decode(proc.stdout).strip()
        if "|" in out:
            target, args = out.split("|", 1)
            if target and Path(target).exists():
                return Path(target), args.strip()
    except Exception:
        pass
    return path, ""


def _uac_active() -> bool:
    """系统里只要有 consent.exe 在跑，说明屏幕上正挂着 UAC 确认框。"""
    if os.name != "nt":
        return False
    try:
        proc = subprocess.run(
            'tasklist /FI "IMAGENAME eq consent.exe" /NH',
            shell=True,
            capture_output=True,
            timeout=15,
        )
        return "consent.exe" in _decode(proc.stdout).lower()
    except Exception:
        return False


def _open_via_task(path: Path) -> str:
    """用计划任务以最高权限启动，绕过 UAC 弹窗。需要本程序自身是管理员。"""
    if not _is_admin():
        return "当前程序不是管理员权限，无法创建高权限计划任务。请先用「以管理员身份运行」启动。"

    real, args = _resolve_lnk(path)
    token = hashlib.md5(str(real).encode("utf-8")).hexdigest()[:8]
    name = f"fpa-open-{token}"
    tr = f'\\"{real}\\"' + (f" {args}" if args else "")
    create = (
        f'schtasks /Create /TN "{name}" /TR "{tr}" '
        f"/SC ONCE /SD 2030/01/01 /ST 00:00 /RL HIGHEST /IT /F"
    )
    proc = subprocess.run(create, shell=True, capture_output=True, timeout=30)
    if proc.returncode != 0:
        detail = (_decode(proc.stdout) + _decode(proc.stderr)).strip()
        return f"计划任务创建失败（退出码 {proc.returncode}）：{detail[:300]}"

    run = subprocess.run(
        f'schtasks /Run /TN "{name}"', shell=True, capture_output=True, timeout=30
    )
    if run.returncode != 0:
        detail = (_decode(run.stdout) + _decode(run.stderr)).strip()
        return f"计划任务启动失败（退出码 {run.returncode}）：{detail[:300]}"

    time.sleep(2)
    if _uac_active():
        return (
            f"已用管理员权限启动 {real.name}，但检测到系统中仍有 UAC 确认框（consent.exe），"
            f"说明还被权限弹窗挡着。请让用户手动点一下「是」，点完再截图。"
        )
    return f"已用管理员权限启动 {real.name}，系统里没有检测到 UAC 弹窗。"


def _is_admin() -> bool:
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _pyautogui():
    try:
        import pyautogui
    except ImportError as exc:
        raise RuntimeError("缺少依赖，请运行：pip install pyautogui pyperclip") from exc
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.2
    return pyautogui


# 最近一次截图的原点与缩放比，用于把模型给的坐标换算回真实屏幕坐标
_CAPTURE = {"origin": (0, 0), "scale": 1.0}
_LAST_SENT = ""  # 上一张发给模型的图片指纹，用来避免重复上传
_SAME_STREAK = 0
_OCR_ENGINE = None
_LAST_SHOT = Path(tempfile.gettempdir()) / "fpa_last_screen.png"


def _get_metric(index: int) -> int:
    try:
        return int(ctypes.windll.user32.GetSystemMetrics(index))
    except Exception:
        return 0


def _monitor_rect(mode: str) -> tuple[int, int, int, int] | None:
    if mode == "primary":
        return (0, 0, _get_metric(0), _get_metric(1))
    if mode != "focus":
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        hmon = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            return (r.left, r.top, r.right, r.bottom)
    except Exception:
        pass
    return None


def _grab_screen():
    """按配置抓当前的显示器，返回 (原图, 原点坐标)，不做任何缩放。"""
    from PIL import ImageGrab

    if config.SCREENSHOT_MONITOR == "all":
        return ImageGrab.grab(all_screens=True), (_get_metric(76), _get_metric(77))

    rect = _monitor_rect(config.SCREENSHOT_MONITOR)
    if rect:
        return ImageGrab.grab(bbox=rect, all_screens=True), (rect[0], rect[1])
    return ImageGrab.grab(), (0, 0)


def _encode_best(image) -> str:
    """两种编码各试一次，取体积更小的那个。

    界面截图色块多 → 调色板 PNG 又小又清晰；
    游戏画面有渐变和照片 → JPEG 更小，还不会出现色带。
    """
    from PIL import Image

    rgb = image.convert("RGB")

    png_buffer = io.BytesIO()
    rgb.quantize(colors=128, method=Image.MEDIANCUT).save(
        png_buffer, format="PNG", optimize=True
    )
    png_data = png_buffer.getvalue()

    jpg_buffer = io.BytesIO()
    rgb.save(jpg_buffer, format="JPEG", quality=85)
    jpg_data = jpg_buffer.getvalue()

    if len(png_data) <= len(jpg_data):
        return f"data:image/png;base64,{base64.b64encode(png_data).decode()}"
    return f"data:image/jpeg;base64,{base64.b64encode(jpg_data).decode()}"


def _encode_png(image, colors: int = 128) -> str:
    """PNG + 调色板量化：字边缘无损，体积比原 PNG 小一大半。"""
    from PIL import Image

    quantized = image.convert("RGB").quantize(colors=colors, method=Image.MEDIANCUT)
    buffer = io.BytesIO()
    quantized.save(buffer, format="PNG", optimize=True)
    return base64.b64encode(buffer.getvalue()).decode()


def reset_screen_cache() -> None:
    """每次新任务开始时清掉上一轮的画面指纹。

    否则新任务的第一张截图如果恰好和上个任务最后一张一样，
    就会被当成「重复画面」扣下来不发，模型啥也看不到。
    """
    global _LAST_SENT, _SAME_STREAK
    _LAST_SENT = ""
    _SAME_STREAK = 0
    # 坐标基准也要重置：新任务没截图就点击时，不能沿用上一轮的裁剪原点
    _CAPTURE["origin"] = (0, 0)
    _CAPTURE["scale"] = 1.0


def _screenshot() -> str:
    """截屏并交给模型。

    两个省钱的细节：
    1. 前台窗口明显小于屏幕时，只截窗口（像素少一半以上，还更聚焦）
    2. 画面和上一张一模一样时不再重复上传图片，只回一句提示
    """
    from PIL import Image, ImageStat

    image, origin = _grab_screen()
    image, origin = _crop_to_window(image, origin)

    real_width = image.width
    limit = config.SCREENSHOT_MAX_SIDE
    if max(image.size) > limit:
        ratio = limit / max(image.size)
        image = image.resize(
            (int(image.width * ratio), int(image.height * ratio)), Image.LANCZOS
        )

    _CAPTURE["origin"] = origin
    _CAPTURE["scale"] = real_width / image.width

    try:
        stat = ImageStat.Stat(image.convert("L"))
        if stat.mean[0] < 3 and stat.stddev[0] < 2:
            return (
                "截图是全黑的。游戏用了「全屏独占」模式，这种模式下系统抓不到画面。"
                "请让用户先把游戏切成「无边框窗口」或「窗口化」（也可以试按 alt+enter 切换），再截图。"
            )
    except Exception:
        pass

    try:
        image.save(_LAST_SHOT, format="PNG")
    except Exception:
        pass

    payload = _encode_best(image)
    digest = hashlib.md5(payload.encode()).hexdigest()
    global _LAST_SENT, _SAME_STREAK
    if digest == _LAST_SENT:
        _SAME_STREAK += 1
        if _SAME_STREAK >= 5:
            return (
                f"画面连续 {_SAME_STREAK} 次完全没有变化，图就不再重复发给你了。"
                "说明之前的操作没有生效，别再点同样位置，换个思路或者问用户。"
            )
        return (
            f"画面和上一张截图完全相同（第 {_SAME_STREAK} 次），图片没有重复上传。"
            "可以据此判断上一个操作没起作用。"
        )
    _LAST_SENT, _SAME_STREAK = digest, 0
    return f"{IMAGE_PREFIX}{payload}"


def _crop_to_window(image, origin):
    """前台窗口明显小于整块屏幕时，裁到窗口范围，省一大截像素。

    返回值必须带上新的原点：裁剪之后坐标基准变了，否则点击会整体偏移。
    """
    if not config.SCREENSHOT_CROP_WINDOW or config.SCREENSHOT_MONITOR != "focus":
        return image, origin
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        user32 = ctypes.windll.user32
        # 64 位下窗口句柄是 8 字节，不声明类型会被截断成 32 位
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL

        hwnd = user32.GetForegroundWindow()
        if not hwnd or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return image, origin

        left, top = rect.left, rect.top
        width = rect.right - rect.left
        height = rect.bottom - rect.top
        if width < 400 or height < 300:
            return image, origin
        if width * height > image.width * image.height * 0.75:
            return image, origin  # 接近全屏就没必要裁

        margin = 24
        box = (
            max(0, left - origin[0] - margin),
            max(0, top - origin[1] - margin),
            min(image.width, left - origin[0] + width + margin),
            min(image.height, top - origin[1] + height + margin),
        )
        if box[2] - box[0] < 200 or box[3] - box[1] < 150:
            return image, origin
        return image.crop(box), (origin[0] + box[0], origin[1] + box[1])
    except Exception:
        return image, origin


def _zoom(x: int, y: int, w: int, h: int, scale: float = 2.0) -> str:
    """把某个区域原尺寸裁出来放大，专门用来读小字。

    坐标是「上一张截图」里的坐标；放大之后，模型可以直接按这张放大图的坐标点击，
    因为这里会把映射关系同步更新掉。
    """
    from PIL import Image

    image, origin = _grab_screen()
    cap_scale = _CAPTURE.get("scale", 1.0) or 1.0
    ox, oy = _CAPTURE.get("origin", origin)

    left = int((ox - origin[0]) + x * cap_scale)
    top = int((oy - origin[1]) + y * cap_scale)
    width = max(60, int(w * cap_scale))
    height = max(40, int(h * cap_scale))

    box = (
        max(0, left),
        max(0, top),
        min(image.width, left + width),
        min(image.height, top + height),
    )
    crop = image.crop(box)
    if crop.width < 20 or crop.height < 20:
        return "这块区域太小了，给大一点的宽高再试，或者直接重新截图。"

    factor = min(4.0, max(1.0, float(scale or 2.0)))
    # 放大后长边控制在 900 左右：既能看清字，又不会比整屏截图还贵
    budget = 900
    if max(crop.size) * factor > budget:
        factor = max(1.0, min(factor, budget / max(crop.size)))
    if factor > 1.01:
        crop = crop.resize(
            (int(crop.width * factor), int(crop.height * factor)), Image.LANCZOS
        )

    limit = config.SCREENSHOT_MAX_SIDE
    if max(crop.size) > limit:
        ratio = limit / max(crop.size)
        crop = crop.resize(
            (int(crop.width * ratio), int(crop.height * ratio)), Image.LANCZOS
        )

    _CAPTURE["origin"] = (origin[0] + box[0], origin[1] + box[1])
    _CAPTURE["scale"] = (box[2] - box[0]) / crop.width
    return f"{IMAGE_PREFIX}data:image/png;base64,{_encode_png(crop, 256)}"


def _to_screen(x: int, y: int) -> tuple[int, int]:
    scale = _CAPTURE["scale"]
    ox, oy = _CAPTURE["origin"]
    return int(ox + x * scale), int(oy + y * scale)


def _to_shot(real_x: float, real_y: float) -> tuple[int, int]:
    """真实屏幕坐标 → 上一张截图里的坐标。

    mouse_click 吃的是截图坐标，而 UI Automation 和 OCR 给的
    都是真实屏幕坐标，不换算就会点偏（缩放 1.5 倍时能偏出几十像素）。
    """
    scale = _CAPTURE["scale"] or 1.0
    ox, oy = _CAPTURE["origin"]
    return int((real_x - ox) / scale), int((real_y - oy) / scale)


def _mouse_click(x: int, y: int, double: bool = False) -> str:
    sx, sy = _to_screen(int(x), int(y))
    _pyautogui().click(sx, sy, clicks=2 if double else 1)
    return f"已{'双击' if double else '点击'} 截图坐标({x},{y}) → 屏幕({sx},{sy})"


def _type_text(text: str) -> str:
    import pyperclip

    pag = _pyautogui()
    pyperclip.copy(text)
    pag.hotkey("ctrl", "v")
    return f"已输入 {len(text)} 个字符"


def _press_keys(keys: str) -> str:
    pag = _pyautogui()
    parts = [k.strip().lower() for k in keys.split("+") if k.strip()]
    if not parts:
        return "按键不能为空"
    if len(parts) == 1:
        pag.press(parts[0])
    else:
        pag.hotkey(*parts)
    return f"已按下 {keys}"


def _scroll(amount: int) -> str:
    pag = _pyautogui()
    pag.scroll(int(amount))
    return f"已滚动 {amount}"


def _wait(seconds: int) -> str:
    seconds = max(1, min(30, int(seconds)))
    time.sleep(seconds)
    return f"已等待 {seconds} 秒"


def _process_names() -> set[str]:
    if os.name != "nt":
        return set()
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-Process | Select-Object -ExpandProperty ProcessName -Unique",
            ],
            capture_output=True,
            timeout=20,
        )
        return {line.strip().lower() for line in _decode(proc.stdout).splitlines() if line.strip()}
    except Exception:
        return set()


def _wait_process(keyword: str, timeout: int = 60) -> str:
    if os.name != "nt":
        return "只支持 Windows"
    timeout = max(5, min(120, int(timeout or 60)))
    base = _process_names()
    if not base:
        return "读取进程列表失败，改用 wait 加截图判断。"
    keyword = (keyword or "").strip().lower()
    deadline = time.time() + timeout

    while time.time() < deadline:
        time.sleep(2)
        current = _process_names()
        if keyword and any(keyword in name for name in current):
            return f"已检测到名称含「{keyword}」的进程，程序已启动。"

    current = _process_names()
    new = sorted(current - base)
    if keyword:
        return (
            f"{timeout} 秒内没等到含「{keyword}」的进程。"
            f"期间新出现的进程：{', '.join(new[:15]) or '无'}"
        )
    return f"{timeout} 秒内新出现的进程：{', '.join(new[:15]) or '无'}"


_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# 共用 cookie，B 站这类站点先访问首页拿到 buvid 才不返回 412
_COOKIE_JAR = http.cookiejar.CookieJar()
_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_COOKIE_JAR))
_BILI_WARMED = False


def _http_get(url: str, timeout: int = 25, referer: str = "") -> str:
    import gzip
    import zlib
    from urllib.request import Request, urlopen

    headers = {
        "User-Agent": _UA,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "application/json;q=0.8,*/*;q=0.7"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
    }
    if referer:
        headers["Referer"] = referer

    request = Request(url, headers=headers)
    with _OPENER.open(request, timeout=timeout) as response:
        raw = response.read(6_000_000)
        encoding = (response.headers.get("Content-Encoding") or "").lower()
        charset = response.headers.get_content_charset() or ""

    if "gzip" in encoding:
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    elif "deflate" in encoding:
        try:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
        except Exception:
            pass

    if not charset:
        head = raw[:4096].decode("ascii", errors="ignore")
        found = re.search(r'charset\s*=\s*["\']?([\w-]+)', head, re.I)
        charset = found.group(1) if found else "utf-8"

    try:
        text = raw.decode(charset, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")

    # 有些中文站声明 utf-8 实际是 gbk，乱码比例高就换一种解一次
    if text.count("\ufffd") > 20 and charset.lower() not in ("gbk", "gb18030", "gb2312"):
        try:
            alt = raw.decode("gb18030", errors="replace")
            if alt.count("\ufffd") < text.count("\ufffd"):
                text = alt
        except Exception:
            pass
    return text


def _strip_tags(text: str) -> str:
    import html as html_lib

    text = re.sub(r"(?s)<[^>]+>", "", text)
    return html_lib.unescape(re.sub(r"\s+", " ", text)).strip()


def _parse_bing(page: str) -> list[tuple[str, str, str]]:
    items = []
    for block in re.findall(r'<li class="b_algo".*?</li>', page, re.S):
        link = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not link:
            continue
        snippet = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        items.append(
            (
                _strip_tags(link.group(2)),
                link.group(1),
                _strip_tags(snippet.group(1)) if snippet else "",
            )
        )
    return items


def _parse_generic(page: str) -> list[tuple[str, str, str]]:
    """必应改版时的兜底：直接抓所有 h2 里的链接。"""
    items = []
    for match in re.finditer(
        r'<h2[^>]*>\s*<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', page, re.S
    ):
        title = _strip_tags(match.group(2))
        if title and len(title) > 4:
            items.append((title, match.group(1), ""))
    return items


_FILLER = re.compile(
    r"^(?:请|麻烦)?(?:帮我|给我|替我)?"
    r"(?:找一下|找一找|找几个|找些|搜一下|搜搜|搜索一下|查一下|查查|看看|了解一下|推荐一下)?"
    r"(?:一些|几个|一些个|相关的|有关的)?"
)


_SITE_WORDS = re.compile(
    r"^(?:在|去|到)?(?:b\s*站|bilibili|哔哩哔哩|you\s*tube|油管|知乎|微博|小红书|"
    r"github|git\s*hub|维基百科|wiki)(?:上|里|中|上面)?的?\s*",
    re.I,
)


def _clean_query(query: str) -> str:
    """把口语化的整句收拾成关键词，别把「帮我找几个」也丢给搜索引擎。"""
    text = (query or "").strip()
    quoted = re.search(r"[「\"'“]([^」\"'”]{2,40})[」\"'”]", text)
    if quoted:
        text = quoted.group(1).strip()
    if len(text) <= 12:
        return _SITE_WORDS.sub("", text).strip() or text
    cleaned = _FILLER.sub("", text).strip("　 ，,。.！!？?")
    cleaned = _SITE_WORDS.sub("", cleaned).strip()
    cleaned = re.sub(r"^(?:搜索|搜|查找|找|查)(?=[A-Za-z0-9])", "", cleaned).strip()
    cleaned = re.sub(r"^(?:的|了|吧|呢|啊)", "", cleaned).strip()
    cleaned = re.sub(r"(?:吧|呢|啊|呀)$", "", cleaned).strip()
    cleaned = re.sub(r"(?:上的|里的|中的)$", "", cleaned).strip()
    return cleaned or text


def _web_search(query: str, count: int = 5, source: str = "auto", days: int = 0) -> str:
    """多源搜索：网页 / B站视频 / GitHub 仓库 / 维基百科 / StackOverflow。"""
    from urllib.parse import quote, unquote

    limit = max(1, min(10, int(count or 5)))
    query = _clean_query(query)
    if not query:
        return "搜索关键词不能为空。"

    def search_bing() -> list[tuple[str, str, str]]:
        urls = [f"https://cn.bing.com/search?q={quote(query)}"]
        if days:
            urls[0] += f"&qft=%2Bfilterui%3Aage-lt{max(1, int(days)) * 1440}"
        urls.append(f"https://www.bing.com/search?q={quote(query)}")
        for url in urls:
            try:
                page = _http_get(url)
            except Exception as exc:
                print(f"[搜索] 必应失败：{exc}")
                continue
            items = _parse_bing(page) or _parse_generic(page)
            if items:
                return items
            print("[搜索] 必应没解析到结果")
        return []

    def search_searxng() -> list[tuple[str, str, str]]:
        base = getattr(config, "SEARXNG_URL", "") or ""
        if not base:
            return []
        params = f"q={quote(query)}&format=json&language=zh-CN&safesearch=0"
        if days:
            window = "day" if days <= 1 else "week" if days <= 7 else "month" if days <= 31 else "year"
            params += f"&time_range={window}"
        try:
            raw = _http_get(f"{base}/search?{params}", timeout=40)
            payload = json.loads(raw)
        except json.JSONDecodeError:
            print("[搜索] SearXNG 返回的不是 JSON，检查 settings.yml 里 formats 是否包含 json")
            return []
        except Exception as exc:
            print(f"[搜索] SearXNG 失败：{exc}")
            return []

        items = []
        overseas = False
        for hit in payload.get("results") or []:
            url = hit.get("url") or ""
            title = (hit.get("title") or "").strip()
            if not url or not title:
                continue
            engines = hit.get("engines") or [hit.get("engine") or ""]
            engine_text = "/".join(e for e in engines if e)
            if any(e in ("google", "duckduckgo", "brave", "wikipedia") for e in engines):
                overseas = True
            snippet = (hit.get("content") or "").strip()
            if engine_text:
                snippet = f"[{engine_text}] {snippet}"
            items.append((title, url, snippet))

        if items and not overseas:
            try:
                import network

                if not network.proxy_on():
                    notes["searxng"] = "（未开代理，只有国内引擎返回，Google/DDG 为空属正常）"
            except Exception:
                pass
        return items

    def search_bilibili() -> list[tuple[str, str, str]]:
        global _BILI_WARMED
        if not _BILI_WARMED:
            try:
                _http_get("https://www.bilibili.com/", timeout=15)
            except Exception as exc:
                print(f"[搜索] B站预热失败：{exc}")
            _BILI_WARMED = True
        url = (
            "https://api.bilibili.com/x/web-interface/search/type"
            f"?search_type=video&keyword={quote(query)}&page=1"
        )
        payload = {}
        for attempt in range(2):
            try:
                payload = json.loads(
                    _http_get(url, referer="https://www.bilibili.com/")
                )
                break
            except Exception as exc:
                print(f"[搜索] B站失败（第 {attempt + 1} 次）：{exc}")
                time.sleep(1.5)
        if payload.get("code") != 0:
            print(f"[搜索] B站返回 {payload.get('code')}")
            return []
        items = []
        for video in (payload.get("data") or {}).get("result") or []:
            title = _strip_tags(str(video.get("title", "")))
            bvid = video.get("bvid", "")
            if not title or not bvid:
                continue
            play = video.get("play") or 0
            detail = (
                f"UP主 {video.get('author', '')} | 时长 {video.get('duration', '')} "
                f"| 播放 {play}"
            )
            items.append((title, f"https://www.bilibili.com/video/{bvid}", detail))
        return items

    def search_github() -> list[tuple[str, str, str]]:
        # GitHub 仓库搜索是全词 AND，词太多会直接 0 条，所以逐步放宽
        def variants() -> list[str]:
            base = re.sub(r"\b(19|20)\d{2}\b", " ", query)
            words = [w for w in base.split() if w]
            if not words:
                return [query]
            generic = {
                "open", "source", "app", "apps", "tool", "tools", "software",
                "best", "good", "free", "the", "a", "for", "and", "star", "stars",
            }
            core = [w for w in words if w.lower() not in generic]
            ordered = [" ".join(words)]
            for cut in (1, 2, 3):
                if len(words) > cut + 1:
                    ordered.append(" ".join(words[:-cut]))
            if core and core != words:
                ordered.append(" ".join(core))
                for cut in (1, 2):
                    if len(core) > cut + 1:
                        ordered.append(" ".join(core[:-cut]))
            seen = set()
            return [x for x in ordered if x and not (x in seen or seen.add(x))]

        for attempt in variants():
            url = (
                "https://api.github.com/search/repositories"
                f"?q={quote(attempt)}&sort=stars&order=desc&per_page={limit}"
            )
            try:
                payload = json.loads(_http_get(url, referer="https://github.com/"))
            except Exception as exc:
                print(f"[搜索] GitHub 失败（{attempt}）：{exc}")
                continue
            repos = payload.get("items") or []
            if not repos:
                print(f"[搜索] GitHub 无结果，放宽为：「{attempt}」之外的下一个写法")
                continue
            items = []
            for repo in repos:
                name = repo.get("full_name", "")
                if not name:
                    continue
                detail = (
                    f"★{repo.get('stargazers_count', 0)} | "
                    f"{(repo.get('description') or '无简介')[:100]}"
                )
                items.append((name, repo.get("html_url", ""), detail))
            if attempt != query:
                print(f"[搜索] GitHub 放宽关键词命中：「{attempt}」")
            return items
        return []

    def search_wiki() -> list[tuple[str, str, str]]:
        url = (
            "https://zh.wikipedia.org/w/api.php?action=query&list=search"
            f"&srsearch={quote(query)}&format=json&utf8=1&srlimit={limit}"
        )
        try:
            payload = json.loads(_http_get(url))
        except Exception as exc:
            print(f"[搜索] 维基失败：{exc}")
            return []
        items = []
        for hit in (payload.get("query") or {}).get("search") or []:
            title = hit.get("title", "")
            if not title:
                continue
            items.append(
                (
                    title,
                    f"https://zh.wikipedia.org/wiki/{quote(title)}",
                    _strip_tags(hit.get("snippet", ""))[:120],
                )
            )
        return items

    def search_stack() -> list[tuple[str, str, str]]:
        url = (
            "https://api.stackexchange.com/2.3/search/advanced"
            f"?order=desc&sort=relevance&q={quote(query)}"
            f"&site=stackoverflow&pagesize={limit}"
        )
        try:
            payload = json.loads(_http_get(url))
        except Exception as exc:
            print(f"[搜索] StackOverflow 失败：{exc}")
            return []
        items = []
        for hit in payload.get("items") or []:
            title = hit.get("title", "")
            if not title:
                continue
            detail = (
                f"★{hit.get('score', 0)} | 回答 {hit.get('answer_count', 0)} | "
                f"{'已解决' if hit.get('is_answered') else '未解决'}"
            )
            items.append((title, hit.get("link", ""), detail))
        return items

    engines = {
        "searxng": ("SearXNG", search_searxng),
        "web": ("网页", search_bing),
        "bilibili": ("B站视频", search_bilibili),
        "github": ("GitHub 仓库", search_github),
        "wiki": ("维基百科", search_wiki),
        "stack": ("StackOverflow", search_stack),
    }

    has_searxng = bool(getattr(config, "SEARXNG_URL", ""))

    chosen = []
    if source and source not in ("auto", ""):
        if source not in engines:
            return "source 只能是 auto / searxng / web / bilibili / github / wiki / stack。"
        chosen = [source]
    else:
        # 配了 SearXNG 就用它当主力（它自己会聚合多个引擎），否则退回必应
        chosen = ["searxng"] if has_searxng else ["web"]
        if re.search(r"b\s*站|bilibili|视频|教程|up主|vlog|直播", query, re.I):
            chosen.append("bilibili")
        if re.search(r"github|仓库|开源|repo|源码|项目地址", query, re.I):
            chosen.append("github")
        if re.search(r"维基|wiki|百科", query, re.I):
            chosen.append("wiki")

    blocks = []
    seen = set()
    produced: dict[str, bool] = {}
    notes: dict[str, str] = {}

    def collect(name: str, note: str = "") -> bool:
        label, func = engines[name]
        try:
            items = func()
        except Exception as exc:
            print(f"[搜索] {label} 异常：{exc}")
            items = []
        lines = []
        for title, link, snippet in items:
            if "duckduckgo.com/l/?uddg=" in link:
                link = unquote(link.split("uddg=")[1].split("&")[0])
            if link in seen:
                continue
            seen.add(link)
            position = len(lines) + 1
            lines.append(f"{position}. {title}\n   {link}\n   {snippet[:150]}")
            if len(lines) >= limit:
                break
        if lines:
            extra = " ".join(x for x in (note, notes.get(name, "")) if x)
            header = f"【{label}】" + (f" {extra}" if extra else "")
            blocks.append(header + "\n" + "\n".join(lines))
            produced[name] = True
        elif len(chosen) == 1:
            blocks.append(f"【{label}】没有结果")
        return bool(lines)

    for name in chosen:
        collect(name)

    # SearXNG 没出结果时自动降级到必应，别让用户白等一次
    if (
        has_searxng
        and chosen
        and chosen[0] == "searxng"
        and not produced.get("searxng")
        and "web" not in chosen
    ):
        print("[搜索] SearXNG 无结果，自动改用必应")
        blocks = [b for b in blocks if "没有结果" not in b]
        collect("web", "（SearXNG 没返回结果，已自动改用必应）")

    if not blocks or all("没有结果" in b for b in blocks):
        tip = ""
        if has_searxng and chosen[0] == "searxng":
            tip = (
                "\n（SearXNG 和必应都没返回内容：确认容器在跑，"
                "且 settings.yml 的 search.formats 里有 json）"
            )
        return (
            f"没能搜到「{query}」的结果：{len(chosen)} 个来源都没返回内容，"
            "可能是网络不通或被拦截。换个关键词，或直接给我一个网址让我抓。" + tip
        )

    header = f"「{query}」的搜索结果"
    if days:
        header += f"（最近 {days} 天）"
    return header + "：\n\n" + "\n\n".join(blocks)


def _view_image(path: str) -> str:
    from PIL import Image

    target = Path(path).expanduser()
    if not target.is_absolute():
        target = config.WORKSPACE / target
    if not target.exists():
        return f"图片不存在：{target}"
    try:
        with Image.open(target) as image:
            image = image.convert("RGB")
            limit = config.SCREENSHOT_MAX_SIDE
            if max(image.size) > limit:
                ratio = limit / max(image.size)
                image = image.resize(
                    (int(image.width * ratio), int(image.height * ratio)), Image.LANCZOS
                )
            payload = _encode_best(image)
    except Exception as exc:
        return f"打不开这张图：{exc}"
    return f"{IMAGE_PREFIX}{payload}"


def _download_images(query: str, count: int = 3) -> str:
    import html as html_lib
    from urllib.parse import quote
    from urllib.request import Request, urlopen

    query = (query or "").strip()
    if not query:
        return "关键词不能为空。"
    limit = max(1, min(8, int(count or 3)))

    try:
        page = _http_get(f"https://cn.bing.com/images/search?q={quote(query)}")
    except Exception as exc:
        return f"搜图失败：{exc}"

    urls = [
        html_lib.unescape(u)
        for u in re.findall(r'murl&quot;:&quot;(https?://[^&]+?)&quot;', page)
    ]
    if not urls:
        urls = [
            html_lib.unescape(u)
            for u in re.findall(r'"murl":"(https?://.+?)"', page)
        ]
    if not urls:
        return f"「{query}」没搜到图片，可以换个关键词。"

    folder = config.WORKSPACE / "图片" / re.sub(r'[\\/:*?"<>|]', "_", query)[:40]
    folder.mkdir(parents=True, exist_ok=True)

    saved = []
    for index, url in enumerate(urls):
        if len(saved) >= limit:
            break
        try:
            request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://cn.bing.com/"})
            with urlopen(request, timeout=20) as response:
                data = response.read(8_000_000)
            if len(data) < 15_000:
                continue
            suffix = ".jpg"
            for ext in (".png", ".webp", ".jpeg", ".gif"):
                if url.lower().split("?")[0].endswith(ext):
                    suffix = ext
                    break
            path = folder / f"{index + 1:02d}{suffix}"
            path.write_bytes(data)
            try:
                from PIL import Image as _Image

                with _Image.open(path) as image:
                    fmt = (image.format or "").lower()
                    width, height = image.size
                if width < 200 or height < 200:
                    path.unlink()
                    continue
                correct = {
                    "jpeg": ".jpg",
                    "png": ".png",
                    "webp": ".webp",
                    "gif": ".gif",
                }.get(fmt)
                if correct and path.suffix.lower() != correct:
                    renamed = path.with_suffix(correct)
                    path.rename(renamed)
                    path = renamed
            except Exception:
                path.unlink()
                continue
            saved.append(str(path))
        except Exception:
            continue

    if not saved:
        return f"「{query}」找到了链接但一张都没下载成功，可能被防盗链拦了。"
    return f"已下载 {len(saved)} 张「{query}」的图片：\n" + "\n".join(saved)


def _search_papers(query: str, count: int = 5) -> str:
    """查 arXiv 最新论文，按投稿时间倒序。"""
    import xml.etree.ElementTree as ET
    from urllib.parse import quote

    query = (query or "").strip()
    if not query:
        return "关键词不能为空。"
    limit = max(1, min(20, int(count or 5)))

    url = (
        "https://export.arxiv.org/api/query"
        f"?search_query=all:{quote(query)}"
        f"&sortBy=submittedDate&sortOrder=descending&max_results={limit}"
    )
    try:
        raw = _http_get(url, timeout=30)
    except Exception as exc:
        return f"arXiv 查询失败：{exc}"

    try:
        root = ET.fromstring(raw)
    except Exception as exc:
        return f"arXiv 返回内容解析失败：{exc}"

    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = root.findall("a:entry", ns)
    if not entries:
        return f"arXiv 上没有找到「{query}」相关的论文，换个更通用的英文关键词试试。"

    lines = []
    for index, entry in enumerate(entries, 1):
        title = " ".join((entry.findtext("a:title", "", ns) or "").split())
        published = (entry.findtext("a:published", "", ns) or "")[:10]
        summary = " ".join((entry.findtext("a:summary", "", ns) or "").split())
        authors = [
            (a.findtext("a:name", "", ns) or "")
            for a in entry.findall("a:author", ns)
        ]
        author_text = ", ".join(authors[:3]) + (" 等" if len(authors) > 3 else "")
        link = (entry.findtext("a:id", "", ns) or "").strip()
        pdf = link.replace("/abs/", "/pdf/") if "/abs/" in link else ""
        lines.append(
            f"{index}. {title}\n"
            f"   {published} · {author_text or '作者未知'}\n"
            f"   摘要：{summary[:280]}...\n"
            f"   {link}" + (f"　PDF: {pdf}" if pdf else "")
        )
    return f"「{query}」最新 {len(entries)} 篇（arXiv，按投稿时间倒序）：\n" + "\n".join(lines)


def _fallback_markdown(html: str) -> str:
    """没有 trafilatura 时的降级转换：保住标题、列表、链接、代码、表格。"""
    import html as html_lib

    text = re.sub(
        r"(?is)<(script|style|noscript|svg|iframe|nav|footer|header|aside|form)\b.*?</\1>",
        " ",
        html,
    )
    text = re.sub(r"(?is)<!--.*?-->", " ", text)
    text = re.sub(
        r"(?is)<h([1-6])[^>]*>(.*?)</h\1>",
        lambda m: "\n\n" + "#" * int(m.group(1)) + " " + _strip_tags(m.group(2)) + "\n",
        text,
    )
    text = re.sub(
        r"(?is)<li[^>]*>(.*?)</li>",
        lambda m: "\n- " + _strip_tags(m.group(1)),
        text,
    )
    text = re.sub(
        r"(?is)<a[^>]+href=\"([^\"]+)\"[^>]*>(.*?)</a>",
        lambda m: _strip_tags(m.group(2)) + f"({m.group(1)})",
        text,
    )
    text = re.sub(
        r"(?is)<(p|div|section|article|tr|br)\b[^>]*>", "\n", text
    )
    text = re.sub(r"(?is)<td[^>]*>", " | ", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _html_to_markdown(html: str) -> str:
    """网页转 Markdown：优先 trafilatura 抽正文，失败再降级。"""
    if not html or not html.strip():
        return ""
    try:
        import trafilatura

        md = trafilatura.extract(
            html,
            output_format="markdown",
            include_links=True,
            include_tables=True,
            include_images=False,
            favor_recall=True,
        )
        if md and len(md.strip()) > 60:
            return md.strip()
    except Exception as exc:
        print(f"[抓取] trafilatura 不可用，用降级方案：{exc}")
    return _fallback_markdown(html)


def _bilibili_markdown(url: str) -> str:
    """B 站页面靠风控挡爬虫，直接走官方接口拿标题和简介。"""
    match = re.search(r"(BV[0-9A-Za-z]{10})", url)
    if not match:
        return ""
    bvid = match.group(1)
    try:
        raw = _http_get(
            f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
            referer="https://www.bilibili.com/",
        )
        payload = json.loads(raw)
    except Exception as exc:
        print(f"[抓取] B 站接口失败：{exc}")
        return ""
    if payload.get("code") != 0:
        print(f"[抓取] B 站接口返回 {payload.get('code')}: {payload.get('message')}")
        return ""

    data = payload.get("data") or {}
    owner = (data.get("owner") or {}).get("name", "未知")
    duration = int(data.get("duration") or 0)
    stat = data.get("stat") or {}
    lines = [
        f"# {data.get('title', '')}",
        "",
        f"UP主：{owner}　时长：{duration // 60}:{duration % 60:02d}　"
        f"播放：{stat.get('view', 0)}　弹幕：{stat.get('danmaku', 0)}",
        "",
        "## 简介",
        (data.get("desc") or "(无简介)").strip(),
    ]
    pages = data.get("pages") or []
    if len(pages) > 1:
        lines += ["", f"## 分P（共 {len(pages)} 个）"]
        for index, page in enumerate(pages[:30], 1):
            lines.append(f"{index}. {page.get('part', '')}")
    return "\n".join(lines)


def _github_markdown(url: str) -> str:
    """GitHub 仓库首页直接取原始 README，比渲染后的 HTML 干净。"""
    match = re.match(r"https?://github\.com/([^/]+)/([^/?#]+)/?$", url)
    if not match:
        return ""
    owner, repo = match.group(1), match.group(2)
    for name in ("README.md", "readme.md", "README.MD", "README.rst"):
        try:
            text = _http_get(
                f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/{name}"
            )
            if text and "404: Not Found" not in text[:40]:
                return f"# {owner}/{repo}\n\n{text}"
        except Exception:
            continue
    return ""


def _to_plain(markdown: str) -> str:
    text = re.sub(r"(?m)^#{1,6}\s*", "", markdown)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`>]+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _fetch_url(url: str, max_chars: int = 4000, mode: str = "markdown") -> str:
    from urllib.error import HTTPError, URLError

    if not url.lower().startswith(("http://", "https://")):
        return "网址必须以 http:// 或 https:// 开头"

    text = ""
    if "bilibili.com" in url or "b23.tv" in url:
        text = _bilibili_markdown(url)
    elif "github.com" in url:
        text = _github_markdown(url)

    if not text:
        try:
            body = _http_get(url, referer=url)
        except HTTPError as exc:
            if exc.code in (403, 412):
                return (
                    f"这个站点拒绝了抓取（HTTP {exc.code}，通常是反爬或需要登录）。\n"
                    "可以换一个来源，或者让我用 web_search 找同内容的其他页面。"
                )
            return f"抓取失败：HTTP {exc.code} {exc.reason}"
        except URLError as exc:
            return f"抓不到这个地址：{exc.reason}"
        except Exception as exc:
            return f"抓取失败：{exc}"

        stripped = body.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                text = json.dumps(json.loads(body), ensure_ascii=False, indent=1)
            except json.JSONDecodeError:
                text = body
        else:
            text = _html_to_markdown(body)

    if mode == "text":
        text = _to_plain(text)
    if not text.strip():
        return "页面没有可读正文（可能是纯前端渲染，或者需要登录）。"

    limit = max(500, min(20000, int(max_chars or 4000)))
    if len(text) > limit:
        return text[:limit] + f"\n\n…（已截断，原文共 {len(text)} 字符）"
    return text


def _run_trae(prompt: str, workdir: str = "", timeout: int = 600) -> str:
    import shutil

    exe = shutil.which("traecli")
    if not exe:
        return (
            "没找到 traecli 命令，调用不了 TRAE。需要先安装 TRAE CLI，"
            "并在终端执行一次 traecli login 登录。"
        )

    target = str(Path(workdir).expanduser()) if workdir else str(config.WORKSPACE)
    timeout = max(60, min(1800, int(timeout or 600)))
    out_file = Path(tempfile.gettempdir()) / f"trae_last_{os.getpid()}.txt"
    args = [
        exe,
        "exec",
        "-a",
        "never",
        "-s",
        "workspace-write",
        "-C",
        target,
        "-o",
        str(out_file),
        prompt,
    ]

    try:
        cmd = subprocess.list2cmdline(args) if os.name == "nt" else args
        proc = subprocess.run(
            cmd,
            shell=(os.name == "nt"),
            capture_output=True,
            timeout=timeout,
            cwd=target if Path(target).is_dir() else None,
        )
    except subprocess.TimeoutExpired:
        return f"TRAE 跑了 {timeout} 秒还没结束，已中断。可以把任务拆小一点再试。"
    except Exception as exc:
        return f"调用 TRAE 失败：{exc}"

    text = ""
    if out_file.exists():
        try:
            text = out_file.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            text = ""
        finally:
            try:
                out_file.unlink()
            except Exception:
                pass
    if not text:
        text = _decode(proc.stdout).strip() or _decode(proc.stderr).strip()
    if not text:
        return f"TRAE 没有返回内容（退出码 {proc.returncode}）。"
    return f"TRAE 执行完毕（退出码 {proc.returncode}）：\n{text[:3000]}"


_SEND_FILE = None


def set_file_sender(sender) -> None:
    global _SEND_FILE
    _SEND_FILE = sender


def _send_screenshot() -> str:
    if _SEND_FILE is None:
        return "现在没有可用的发送通道。"
    result = _screenshot()
    if not result.startswith(IMAGE_PREFIX):
        return result
    try:
        return _SEND_FILE(str(_LAST_SHOT))
    except Exception as exc:
        return f"发送截图失败：{exc}"


def _send_file(path: str) -> str:
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = config.WORKSPACE / target
    if not target.exists():
        return f"文件不存在：{target}"
    if _SEND_FILE is None:
        return "现在没有可用的发送通道（定时任务里不能发文件）。"
    try:
        return _SEND_FILE(str(target))
    except Exception as exc:
        return f"发送文件失败：{exc}"


def _uia_scope():
    from pywinauto import Desktop

    desktop = Desktop(backend="uia")
    try:
        import win32gui

        hwnd = win32gui.GetForegroundWindow()
        if hwnd:
            return desktop.window(handle=hwnd), "前台窗口"
    except Exception:
        pass
    return desktop, "桌面"


def _uia_find(name: str, control_type: str = ""):
    if os.name != "nt":
        raise RuntimeError("UI Automation 只支持 Windows")
    try:
        import pywinauto  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("缺少依赖，请运行：pip install pywinauto") from exc

    scope, where = _uia_scope()
    pattern = f"(?i).*{re.escape(name)}.*"

    # 新版本支持 title_re；老版本会抛 TypeError，退回手工筛选
    try:
        if control_type:
            return scope.descendants(control_type=control_type, title_re=pattern), where
        return scope.descendants(title_re=pattern), where
    except TypeError:
        pass

    if control_type:
        try:
            pool = scope.descendants(control_type=control_type)
        except Exception:
            pool = scope.descendants()
    else:
        pool = scope.descendants()

    matched = []
    scanned = 0
    lowered = name.lower()
    for element in pool:
        scanned += 1
        if scanned > 3000 or len(matched) >= 20:
            break
        try:
            if lowered in (element.window_text() or "").lower():
                matched.append(element)
        except Exception:
            continue
    return matched, where


_UI_KINDS = (
    "Button",
    "Edit",
    "CheckBox",
    "RadioButton",
    "ComboBox",
    "MenuItem",
    "TabItem",
    "ListItem",
    "Hyperlink",
    "SplitButton",
    "TreeItem",
)


def _ui_dump(limit: int = 60, window_keyword: str = "") -> str:
    """把窗口里的可点元素列成一张表，比截图便宜得多，坐标还精确。"""
    if os.name != "nt":
        return "UI Automation 只能在 Windows 上用。"
    try:
        from pywinauto import Desktop
    except ImportError:
        return "缺少依赖 pywinauto，重跑一次「一键安装.bat」。"

    try:
        desktop = Desktop(backend="uia")
        if window_keyword:
            scope = desktop.window(title_re=f"(?i).*{re.escape(window_keyword)}.*")
            where = f"标题含「{window_keyword}」的窗口"
        else:
            import win32gui

            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return "没拿到前台窗口，先让用户点一下目标窗口再试。"
            scope = desktop.window(handle=hwnd)
            where = "前台窗口"
    except Exception as exc:
        return f"枚举窗口失败：{type(exc).__name__}: {exc}"

    try:
        title = scope.window_text()
    except Exception:
        title = ""

    try:
        elements = scope.descendants()
    except Exception as exc:
        return f"读不到{where}的控件：{type(exc).__name__}: {exc}"

    rows = []
    for element in elements:
        try:
            info = element.element_info
            kind = str(info.control_type or "")
            name = (info.name or "").strip()
            rect = info.rectangle
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            if not name or len(name) > 40:
                continue
            if width <= 0 or height <= 0:
                continue
            # Text 只保留有实际内容的短句，避免把整段文档倒出来
            interesting = kind in _UI_KINDS or (kind in ("Text", "Image") and len(name) <= 24)
            if not interesting:
                continue
            cx, cy = _to_shot((rect.left + rect.right) / 2, (rect.bottom + rect.top) / 2)
            rows.append(
                (
                    rect.top,
                    rect.left,
                    f"[{kind}] {name}  点击坐标=({cx},{cy})",
                )
            )
        except Exception:
            continue
        if len(rows) >= limit * 5:  # 大页面别无限往下翻，太慢
            break

    if not rows:
        return (
            f"{where}里没有任何可读控件（标题：{title or '无'}）。\n"
            "这多半是 Electron、Qt 自绘或游戏画面，控件树是空的。\n"
            "改用 screenshot 看画面，再用 mouse_click 点。"
        )

    rows.sort(key=lambda item: (item[0], item[1]))
    lines = [item[2] for item in rows[:limit]]
    head = f"{where}（标题：{title or '无'}）共 {len(rows)} 个可点元素"
    if len(rows) > limit:
        head += f"，列前 {limit} 个，要更多就传更大的 limit"
    return head + "：\n" + "\n".join(lines)


def _ocr_screen(x: int = None, y: int = None, w: int = None, h: int = None) -> str:
    """OCR 出屏幕文字和坐标，给控件树读不到的场景兜底。"""
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except ImportError:
        print("[OCR] 首次使用，正在安装识别组件…", file=sys.stderr)
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "rapidocr_onnxruntime",
             "-i", "https://pypi.tuna.tsinghua.edu.cn/simple"],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if result.returncode != 0:
            return (
                "OCR 组件装失败：" + (result.stderr or "")[-200:] + "\n"
                "先用 screenshot + zoom 凑合，或者让用户手动执行：\n"
                "pip install rapidocr_onnxruntime -i https://pypi.tuna.tsinghua.edu.cn/simple"
            )

    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        _OCR_ENGINE = RapidOCR()

    image, origin = _grab_screen()
    if None not in (x, y, w, h):
        cap = _CAPTURE.get("scale", 1.0) or 1.0
        ox, oy = _CAPTURE.get("origin", origin)
        left = int((ox - origin[0]) + int(x) * cap)
        top = int((oy - origin[1]) + int(y) * cap)
        image = image.crop(
            (max(0, left), max(0, top),
             min(image.width, left + int(w * cap)),
             min(image.height, top + int(h * cap)))
        )
        origin = (origin[0] + left, origin[1] + top)

    array = np.array(image.convert("RGB"))
    try:
        result, _ = _OCR_ENGINE(array)
    except Exception as exc:
        return f"OCR 识别失败：{type(exc).__name__}: {exc}"

    if not result:
        return "这块区域没识别出文字。"

    lines = []
    for box, text, score in result:
        text = (text or "").strip()
        if not text or float(score) < 0.5:
            continue
        real_x = sum(point[0] for point in box) / 4 + origin[0]
        real_y = sum(point[1] for point in box) / 4 + origin[1]
        cx, cy = _to_shot(real_x, real_y)
        lines.append((real_y, real_x, f"{text}  点击坐标=({cx},{cy})"))

    if not lines:
        return "识别置信度都太低，没敢用。可以用 screenshot + zoom 看一下。"

    lines.sort()
    return f"识别到 {len(lines)} 行文字：\n" + "\n".join(item[2] for item in lines[:60])


def _find_element(name: str, control_type: str = "") -> str:
    try:
        elements, where = _uia_find(name, control_type)
    except Exception as exc:
        return f"UI Automation 不可用：{exc}"

    if not elements:
        return f"在{where}里没找到名称含「{name}」的控件，改用截图定位。"

    lines = []
    for element in elements[:10]:
        try:
            rect = element.rectangle()
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            lines.append(
                f"[{element.element_info.control_type}] {element.window_text()[:30]} 中心=({cx},{cy})"
            )
        except Exception:
            continue
    return f"在{where}找到 {len(lines)} 个：\n" + "\n".join(lines)


def _click_element(name: str, control_type: str = "") -> str:
    try:
        elements, where = _uia_find(name, control_type)
    except Exception as exc:
        return f"UI Automation 不可用：{exc}"

    if not elements:
        return f"在{where}里没找到名称含「{name}」的控件，改用截图 + mouse_click。"

    for element in elements[:5]:
        try:
            rect = element.rectangle()
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            _pyautogui().click(cx, cy)
            return (
                f"已点击 [{element.element_info.control_type}] "
                f"{element.window_text()[:30]} 于 ({cx},{cy})"
            )
        except Exception:
            continue
    return "找到了控件但点击失败，改用截图定位。"


GUI_TOOLS = {
    "screenshot",
    "zoom",
    "ui_dump",
    "ocr_screen",
    "mouse_click",
    "type_text",
    "press_keys",
    "scroll",
    "click_element",
    "run_macro",
    "send_screenshot",
}


# ---------- MCP 插件 ----------

_MCP = None


def init_mcp(manager) -> None:
    """由 main 在启动时注入 MCP 管理器。"""
    global _MCP
    _MCP = manager


def all_tools() -> list[dict]:
    """内置工具 + MCP 插件工具。"""
    extra = _MCP.tool_schemas() if _MCP is not None else []
    return TOOLS + extra


def run_tool(
    name: str,
    arguments: str,
    approve: Optional[Approve] = None,
    takeover: bool = False,
) -> str:
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return f"参数不是合法 JSON: {arguments}"

    if name.startswith("mcp__"):
        if _MCP is None:
            return "MCP 插件没有启动（检查程序目录下有没有 mcp.json）"
        return _MCP.call(name, args)

    if name in GUI_TOOLS and not takeover:
        return "还没开启接管模式。请先让用户发送 /接管，再操作鼠标键盘。"

    try:
        if name == "run_parallel":
            from agent import run_parallel_tasks

            return run_parallel_tasks(args.get("tasks") or [])
        if name == "check_network":
            import network

            return network.status_text()
        if name == "read_script":
            from macro import describe

            return describe(args["name"])
        if name == "find_files":
            return _find_files(args["keyword"], args.get("root", ""))
        if name == "list_files":
            return _list_files(args.get("path", "."))
        if name == "read_file":
            return _read_file(args["path"])
        if name == "write_file":
            return _write_file(args["path"], args["content"])
        if name == "remember":
            import memory

            return memory.set_fact(args.get("key", ""), args.get("value", ""))
        if name == "recall":
            import memory

            return memory.recall(args.get("query", ""), int(args.get("limit", 8) or 8))
        if name == "forget":
            import memory

            return memory.forget(args.get("key", ""))
        if name == "task_env":
            return _task_env_tool(
                args.get("action", "list"),
                args.get("name", ""),
                args.get("value", ""),
                args.get("mode", ""),
            )
        if name == "run_command":
            return _run_command(args["command"], approve)
        if name == "find_app":
            return _find_app(args["keyword"])
        if name == "open_app":
            return _open_app(args["target"], args.get("elevated", False))
        if name == "screenshot":
            return _screenshot()
        if name == "zoom":
            return _zoom(
                int(args["x"]),
                int(args["y"]),
                int(args["w"]),
                int(args["h"]),
                float(args.get("scale", 2.0)),
            )
        if name == "mouse_click":
            return _mouse_click(args["x"], args["y"], args.get("double", False))
        if name == "type_text":
            return _type_text(args["text"])
        if name == "press_keys":
            return _press_keys(args["keys"])
        if name == "scroll":
            return _scroll(args["amount"])
        if name == "wait":
            return _wait(args["seconds"])
        if name == "wait_process":
            return _wait_process(args.get("keyword", ""), args.get("timeout", 60))
        if name == "run_macro":
            from macro import replay

            return replay(args["name"], bool(args.get("verify", True)))
        if name == "run_trae":
            return _run_trae(
                args["prompt"], args.get("workdir", ""), args.get("timeout", 600)
            )
        if name == "send_file":
            return _send_file(args["path"])
        if name == "send_screenshot":
            return _send_screenshot()
        if name == "fetch_url":
            return _fetch_url(
                args["url"], args.get("max_chars", 4000), args.get("mode", "markdown")
            )
        if name == "web_search":
            return _web_search(
                args["query"],
                args.get("count", 5),
                args.get("source", "auto"),
                args.get("days", 0),
            )
        if name == "search_papers":
            return _search_papers(args["query"], args.get("count", 5))
        if name == "download_images":
            return _download_images(args["query"], args.get("count", 3))
        if name == "view_image":
            return _view_image(args["path"])
        if name == "ui_dump":
            return _ui_dump(
                int(args.get("limit", 60) or 60),
                str(args.get("window_keyword", "") or ""),
            )
        if name == "ocr_screen":
            return _ocr_screen(
                args.get("x"), args.get("y"), args.get("w"), args.get("h")
            )
        if name == "find_element":
            return _find_element(args["name"], args.get("control_type", ""))
        if name == "click_element":
            return _click_element(args["name"], args.get("control_type", ""))
        return f"未知工具: {name}"
    except KeyError as exc:
        return f"缺少参数: {exc}"
    except Exception as exc:  # 工具出错交给模型自行调整
        return f"工具执行失败: {exc}"
