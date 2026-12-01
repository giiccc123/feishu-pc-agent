"""示例 MCP 插件服务。

这是一个独立进程，主程序通过 MCP 协议调用它，不会读它的代码。
照着这个文件写自己的插件：加函数 + 加 @app.tool() 装饰器即可。

启用方法：把 mcp.json.example 复制成 mcp.json。
"""

from datetime import datetime

from mcp.server.mcpserver import MCPServer

app = MCPServer("demo")


@app.tool()
def now() -> str:
    """返回当前日期和时间"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@app.tool()
def text_stats(text: str) -> str:
    """统计文本的字符数、行数、是否含中文"""
    has_chinese = any("\u4e00" <= ch <= "\u9fff" for ch in text)
    return (
        f"字符数：{len(text)}\n"
        f"行数：{len(text.splitlines()) or 1}\n"
        f"含中文：{'是' if has_chinese else '否'}"
    )


if __name__ == "__main__":
    app.run()
