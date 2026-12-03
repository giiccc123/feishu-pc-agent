"""判断当前走的是国内直连还是代理线路，给搜索和模型调用做路由参考。

注意：Windows 上的「系统代理」写在注册表里，不一定有 HTTP_PROXY 环境变量。
SakuraCat、Clash 这类软件在「系统代理」模式下就是这种情况，所以两边都要查。
"""

import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse


def prefer_ipv4() -> bool:
    """把 IPv4 地址排在 IPv6 前面，进程内只打一次补丁。

    国内不少网络 IPv6 是「半通」的：能解析、连不上。
    连接时按地址列表逐个尝试，每个都要等满 connect 超时，
    看起来就像卡了二三十秒，然后才重试成功。
    """
    if getattr(socket.getaddrinfo, "_fpa_patched", False):
        return True
    original = socket.getaddrinfo

    def patched(host, port, family=0, type=0, proto=0, flags=0):
        infos = original(host, port, family, type, proto, flags)
        try:
            return sorted(infos, key=lambda item: 0 if item[0] == socket.AF_INET else 1)
        except Exception:
            return infos

    patched._fpa_patched = True
    socket.getaddrinfo = patched
    return True


def resolve_ips(host: str, port: int = 443) -> list[str]:
    """按连接顺序列出解析到的地址，出错时用来给人看。"""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except Exception:
        return []
    seen = []
    for family, _, _, _, addr in infos:
        tag = "IPv6" if family == socket.AF_INET6 else "IPv4"
        item = f"{tag}:{addr[0]}"
        if item not in seen:
            seen.append(item)
    return seen


def proxies() -> dict:
    """当前生效的代理配置（环境变量 + Windows 系统代理）。"""
    try:
        found = urllib.request.getproxies()
    except Exception:
        return {}
    return {key: value for key, value in found.items() if value}


def proxy_on() -> bool:
    found = proxies()
    return any(key in found for key in ("http", "https", "all"))


def proxy_url() -> str:
    """当前代理地址，没有就返回空串。每次调用都重新读，能反映中途开关。"""
    found = proxies()
    for key in ("https", "http", "all"):
        if found.get(key):
            return found[key]
    return ""


def describe_proxy() -> str:
    found = proxies()
    for key in ("https", "http", "all"):
        if found.get(key):
            return f"开（{found[key]}）"
    return "关（国内直连）"


def reachable(url: str, use_proxy: bool = True, timeout: float = 5.0) -> tuple[bool, str]:
    """访问一次，能拿到任何 HTTP 响应就算通（4xx 也算，说明服务端在）。"""
    if use_proxy:
        opener = urllib.request.build_opener()
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        response = opener.open(urllib.request.Request(url, method="GET"), timeout=timeout)
        return True, f"HTTP {response.status}"
    except urllib.error.HTTPError as exc:
        return True, f"HTTP {exc.code}"
    except Exception as exc:
        return False, type(exc).__name__


def status_text(with_probe: bool = True) -> str:
    """给模型和用户看的一行结论。"""
    on = proxy_on()
    lines = [f"代理：{describe_proxy()}"]
    if not with_probe:
        return lines[0]

    deepseek, detail = reachable("https://api.deepseek.com/", use_proxy=on)
    lines.append(f"DeepSeek：{'通' if deepseek else '不通'}（{detail}）")

    google, google_detail = reachable("https://www.google.com/", use_proxy=on, timeout=4)
    lines.append(f"Google：{'通' if google else '不通'}（{google_detail}）")

    lines.append("")
    if not on:
        if google:
            lines.append("结论：没开代理也能上 Google，国内线路够用。")
        else:
            lines.append("结论：当前未开代理，只能走国内线路。需要 Google、YouTube 这类站点时得先开代理。")
        return "\n".join(lines)

    if deepseek and google:
        lines.append("结论：代理线路正常，境外站点和模型都能用。")
    elif deepseek and not google:
        lines.append("结论：模型能通，但 Google 走代理也不通——检查代理是全局模式还是规则模式，或换个节点。")
    elif not deepseek:
        direct_ok, _ = reachable("https://api.deepseek.com/", use_proxy=False)
        if direct_ok:
            lines.append("结论：代理挡了 DeepSeek，程序会自动改用直连，不用你管。")
        else:
            lines.append("结论：代理开着但 DeepSeek 直连、代理都不通，先看看代理软件是不是断了。")
    return "\n".join(lines)


def set_forced_route(route: str) -> str:
    """运行时切换线路偏好，写进状态文件，重启也保留。

    route: auto / direct / proxy
    """
    route = (route or "").strip().lower()
    if route not in ("auto", "direct", "proxy"):
        return "只支持 auto、direct、proxy 三种。"
    state = _read_state()
    if route == "auto":
        state.pop("force", None)
    else:
        state["force"] = route
    _write_state(state)
    return "已恢复自动选择线路。" if route == "auto" else f"已固定使用{'直连' if route == 'direct' else '代理'}。"


def forced_route() -> str:
    """用户指定的强制线路；auto 或未指定返回空串。"""
    state = str(_read_state().get("force", ""))
    if state in ("direct", "proxy"):
        return state
    try:
        import config

        value = str(config.FORCE_ROUTE or "").strip().lower()
    except Exception:
        value = ""
    return value if value in ("direct", "proxy") else ""


def bypass_proxy(host: str) -> bool:
    """NO_PROXY 里列出的域名永远直连。"""
    host = (host or "").lower()
    if not host:
        return False
    try:
        import config

        rules = config.NO_PROXY
    except Exception:
        rules = ""
    for item in str(rules or "").replace(";", ",").split(","):
        rule = item.strip().lower()
        if not rule:
            continue
        if rule.startswith("*."):
            if host.endswith(rule[1:]):
                return True
        elif host == rule or host.endswith("." + rule):
            return True
    return False


def failure_reason(exc) -> str:
    """把连接异常翻译成「卡在哪一步」，便于对症下药。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "handshake" in text:
        return "TCP 通了，但 TLS 握手超时。多半是梯子把 api.deepseek.com 判成了直连，而直连又不通。"
    if "10061" in text or "refused" in text or "拒绝" in text:
        return "端口被拒绝：代理软件可能没在运行，或本地服务没启动。"
    if "certificate" in text or "ssl" in text:
        return "证书校验失败：可能有软件在做 HTTPS 拦截。"
    if "name or service" in text or "getaddrinfo" in text or "解析" in text:
        return "域名解析失败：DNS 有问题。"
    if "connect" in text or "timed out" in text or "timeout" in text:
        return "TCP 连接超时：网络到不了这个地址。"
    return "请求失败。"


def opener(route: str, extra_handlers=None):
    """按线路返回 urllib opener。

    direct 明确不走代理；proxy 明确用当前代理地址。
    这样不依赖「系统代理有没有生效」，中途开关梯子也能立刻反映。
    """
    handlers = list(extra_handlers or [])
    if route == "proxy":
        url = proxy_url()
        if url:
            handlers.append(
                urllib.request.ProxyHandler({"http": url, "https": url})
            )
            return urllib.request.build_opener(*handlers)
    handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


_STATE_FILE = None


def _state_path():
    global _STATE_FILE
    if _STATE_FILE is None:
        from pathlib import Path

        _STATE_FILE = Path(__file__).resolve().parent / "网络线路.json"
    return _STATE_FILE


def _read_state() -> dict:
    try:
        import json

        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(data: dict) -> None:
    try:
        import json

        _state_path().write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def preferred_route() -> str:
    route = str(_read_state().get("route", ""))
    return route if route in ("direct", "proxy") else ""


def set_preferred_route(route: str) -> None:
    """记住这次能通的线路，同时记下当时的代理状态。"""
    if route not in ("direct", "proxy"):
        return
    import time

    state = _read_state()  # 保留 force 等其它字段
    state.update({"route": route, "proxy": proxy_url(), "t": int(time.time())})
    _write_state(state)


def proxy_changed() -> bool:
    """梯子被打开或关掉了吗？和上次记录的代理地址比一下。"""
    return str(_read_state().get("proxy", "")) != proxy_url()


if __name__ == "__main__":
    print(status_text())