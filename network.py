"""判断当前走的是国内直连还是代理线路，给搜索和模型调用做路由参考。

注意：Windows 上的「系统代理」写在注册表里，不一定有 HTTP_PROXY 环境变量。
SakuraCat、Clash 这类软件在「系统代理」模式下就是这种情况，所以两边都要查。
"""

import urllib.error
import urllib.request
from urllib.parse import urlparse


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


if __name__ == "__main__":
    print(status_text())
