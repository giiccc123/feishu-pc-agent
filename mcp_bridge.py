"""MCP 插件桥：用标准 MCP 协议加载外部工具服务。

配置文件 mcp.json（和 Claude Desktop 一个格式）：

{
  "mcpServers": {
    "demo": {
      "command": "python",
      "args": ["插件/示例服务.py"],
      "env": {}
    }
  }
}

工具会以 mcp__<服务名>__<工具名> 的形式暴露给模型。
服务崩了只影响它自己，不会拖垮主程序。
"""

import asyncio
import json
import sys
import threading
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
PREFIX = "mcp__"
START_TIMEOUT = 40.0


def _leaf_error(exc: BaseException) -> str:
    """把 ExceptionGroup 拆开，拿到真正的原因。"""
    subs = getattr(exc, "exceptions", None)
    if subs:
        return "; ".join(_leaf_error(item) for item in subs)[:300]
    return f"{type(exc).__name__}: {exc}"[:300]


class _Server:
    def __init__(self, name: str, config: dict):
        self.name = name
        self.config = config
        self.session = None
        self.tools: list[dict] = []
        self.error = ""
        self.ready = threading.Event()
        self.stop_event = None
        self.task = None
        self.restarts = 0
        self.restarting = False

    MAX_RESTARTS = 3


class McpManager:
    def __init__(self, config_path: Optional[Path] = None):
        self.config_path = Path(config_path or ROOT / "mcp.json")
        self.servers: dict[str, _Server] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._shutdown = None

    # ---------- 生命周期 ----------

    def start(self) -> str:
        if not self.config_path.exists():
            return ""
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return f"MCP 配置解析失败：{exc}"

        servers = raw.get("mcpServers") or raw.get("servers") or {}
        if not isinstance(servers, dict) or not servers:
            return ""

        for name, config in servers.items():
            if not isinstance(config, dict) or config.get("disabled"):
                continue
            self.servers[name] = _Server(name, config)

        if not self.servers:
            return ""

        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()

        lines = []
        for server in self.servers.values():
            if not server.ready.wait(START_TIMEOUT):
                server.error = server.error or "启动超时"
            if server.error:
                lines.append(f"  × {server.name}：{server.error}")
            else:
                lines.append(f"  √ {server.name}：{len(server.tools)} 个工具")
        if not lines:
            return ""
        return "MCP 插件：\n" + "\n".join(lines)

    def _thread_main(self) -> None:
        # stdio_client 用的是 anyio，必须在 asyncio.run 里跑，不能自己开 loop
        try:
            asyncio.run(self._supervise())
        except Exception as exc:
            print(f"[MCP] 运行线程退出：{_leaf_error(exc)}")

    async def _supervise(self) -> None:
        import anyio

        self._loop = asyncio.get_running_loop()
        self._shutdown = asyncio.Event()
        async with anyio.create_task_group() as group:
            for server in self.servers.values():
                group.start_soon(self._serve, server)
            await self._shutdown.wait()
            group.cancel_scope.cancel()

    def stop(self) -> None:
        if self._loop and self._shutdown:
            self._loop.call_soon_threadsafe(self._shutdown.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self.servers.clear()
        self._loop = None
        self._thread = None

    def restart(self) -> str:
        self.stop()
        return self.start()

    # ---------- 对外接口 ----------

    def tool_schemas(self) -> list[dict]:
        schemas = []
        for server in self.servers.values():
            schemas.extend(server.tools)
        return schemas

    def summary(self) -> str:
        if not self.servers:
            return "还没有加载任何 MCP 插件。"
        lines = []
        for server in self.servers.values():
            state = server.error or f"{len(server.tools)} 个工具"
            lines.append(f"{server.name}：{state}")
            for tool in server.tools:
                name = tool["function"]["name"].split("__", 2)[-1]
                desc = (tool["function"].get("description") or "").split("\n")[0][:40]
                lines.append(f"  · {name}　{desc}")
        return "\n".join(lines)

    def call(self, full_name: str, args: dict) -> str:
        body = full_name[len(PREFIX):]
        server_name, _, tool_name = body.partition("__")
        server = self.servers.get(server_name)
        if server is None:
            return f"插件服务 {server_name} 不存在（可能没启动成功）"
        if server.session is None:
            # 插件进程中途崩了，这里顺手把它拉起来，不用等用户发 /插件重载
            if self._respawn(server):
                return f"插件 {server_name} 刚才断开了，正在重连，几秒后再调用一次就行"
            return f"插件服务 {server_name} 没连上：{server.error or '未知原因'}"
        if self._loop is None:
            return "MCP 运行环境没启动"

        async def _invoke():
            return await server.session.call_tool(tool_name, args or {})

        try:
            future = asyncio.run_coroutine_threadsafe(_invoke(), self._loop)
            result = future.result(timeout=180)
        except Exception as exc:
            return f"调用 {full_name} 失败：{exc}"

        texts = []
        for item in getattr(result, "content", None) or []:
            text = getattr(item, "text", None)
            if text:
                texts.append(text)
        body_text = "\n".join(texts).strip()
        if getattr(result, "isError", False):
            return f"插件报错：{body_text or '（无详情）'}"
        return body_text or "（插件没有返回内容）"

    # ---------- 内部 ----------

    def _respawn(self, server: _Server) -> bool:
        """插件进程掉线后重新拉起，最多 3 次，避免崩溃循环。"""
        if self._loop is None or server.restarting:
            return False
        if server.restarts >= server.MAX_RESTARTS:
            return False

        server.restarting = True
        server.restarts += 1
        server.ready.clear()
        server.error = ""
        print(f"[MCP] {server.name} 掉线，第 {server.restarts} 次重连")
        asyncio.run_coroutine_threadsafe(self._serve(server), self._loop)
        return True

    async def _serve(self, server: _Server) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        config = server.config
        command = str(config.get("command") or "")
        if command in ("python", "python3"):
            command = sys.executable
        if not command:
            server.error = "缺少 command"
            server.ready.set()
            return

        args = []
        for item in config.get("args") or []:
            text = str(item)
            candidate = ROOT / text
            args.append(str(candidate) if candidate.exists() else text)

        params = StdioServerParameters(
            command=command, args=args, env=config.get("env") or None
        )

        try:
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    server.session = session
                    server.tools = []
                    for tool in listed.tools:
                        schema = (
                            getattr(tool, "inputSchema", None)
                            or getattr(tool, "input_schema", None)
                            or {"type": "object", "properties": {}}
                        )
                        server.tools.append(
                            {
                                "type": "function",
                                "function": {
                                    "name": f"{PREFIX}{server.name}__{tool.name}",
                                    "description": (tool.description or "")[:400],
                                    "parameters": schema,
                                },
                            }
                        )
                    server.ready.set()
                    await asyncio.Event().wait()
        except Exception as exc:
            server.error = _leaf_error(exc)
        finally:
            server.session = None
            server.restarting = False
            server.ready.set()
