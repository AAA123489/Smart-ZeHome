"""把本地课程档案作为一个 stdio MCP 工具发布。"""
import numpy  # Windows 上先加载向量工具的原生运行库，再启动 MCP。
from mcp.server.fastmcp import FastMCP

from regional_knowledge.local_data import search_local_knowledge

# 把现成的 Chroma 查询函数注册为 stdio 服务工具。
server = FastMCP("relocation-archive")
server.tool()(search_local_knowledge)

if __name__ == "__main__":
    # stdout 用于 MCP 消息，调试日志走 stderr。
    server.run(transport="stdio")
