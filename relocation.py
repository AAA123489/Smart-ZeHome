"""校验择居范围、查询本地档案并准备月度计算数据。"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys

from langchain_core.tools import tool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import BaseModel, Field, field_validator

from prompts import load_prompt

KINDS = {"salary": "岗位与薪资", "rent": "合租月租", "living": "不含租金的月生活费"}


class RelocationRequest(BaseModel):
    cities: list[str]
    job: str
    experience: str
    # 理想薪资为可选项：Web 表单允许留空，命令行旧调用不传也能正常构造。
    salary: str = ""

    @field_validator("cities")
    @classmethod
    def check_cities(cls, value):
        cities = [item.strip() for item in value]
        if not cities or any(not item or len(item) > 80 for item in cities):
            raise ValueError("请填写长度在 1–80 字符的城市名。")
        if not 2 <= len(cities) <= 5:
            raise ValueError("请选择 2 到 5 座城市。")
        # 比较时忽略「市」后缀，同名城市只允许出现一次。
        keys = [name.removesuffix("市").removesuffix("特别行政区") for name in cities]
        if len(set(keys)) != len(keys):
            raise ValueError("请选择互不相同的城市。")
        return cities

    @field_validator("job", "experience")
    @classmethod
    def required(cls, value):
        value = value.strip()
        if not value or len(value) > 80:
            raise ValueError("请填写长度在 1–80 字符的条件。")
        return value

    @field_validator("salary")
    @classmethod
    def optional_salary(cls, value):
        # 理想薪资可以不填；填写时与其他条件保持相同的长度上限。
        value = value.strip()
        if len(value) > 80:
            raise ValueError("理想薪资长度不能超过 80 字符。")
        return value


# 复用同一个 MCP 子进程与已加载的向量索引，避免每次查档都重新冷启动
# 子进程并加载 Chroma + BGE 模型（单次约 4 秒，且按城市/类别多次调用）。
_archive_session = None  # (ClientSession, AsyncExitStack, 绑定的事件循环)
_archive_lock = asyncio.Lock()  # MCP 会话非并发安全，串行化同轮的并发查档


async def _get_archive_session():
    """惰性建立并缓存本地档案 MCP 会话，跨调用复用子进程与向量模型。"""
    global _archive_session
    loop = asyncio.get_running_loop()
    if _archive_session is not None:
        session, _stack, bound_loop = _archive_session
        if bound_loop is loop:
            return session
        # 上次会话绑定的事件循环已关闭（例如同一进程内多次 asyncio.run），
        # 无法跨循环复用，丢弃引用后重建；旧子进程随管道关闭自动退出。
        _archive_session = None

    # 本地子进程用向量索引查档，启动参数里移除本项目的模型与网页搜索密钥。
    environment = dict(os.environ)
    environment.pop("OPENAI_API_KEY", None)
    environment.pop("TAVILY_API_KEY", None)
    params = StdioServerParameters(command=sys.executable,
                                  args=["-X", "utf8", str(Path(__file__).with_name("mcp_server.py"))],
                                  env=environment)
    # SDK 启动子进程，使用两条管道传递 MCP 请求与响应。
    stack = contextlib.AsyncExitStack()
    reader, writer = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(reader, writer))
    # 先建立 MCP 会话，再用完整参数调用已知的服务工具。
    await session.initialize()
    _archive_session = (session, stack, loop)
    return session


async def _close_archive_session():
    global _archive_session
    if _archive_session is None:
        return
    _session, stack, _loop = _archive_session
    _archive_session = None
    try:
        await stack.aclose()
    except Exception:
        pass  # 会话可能已在子进程侧损坏，关闭失败不影响后续重建


async def search_archive(arguments):
    # 同轮并发查档会争用同一个 MCP 会话，必须串行执行。
    async with _archive_lock:
        async with asyncio.timeout(70):
            session = await _get_archive_session()
            try:
                reply = await session.call_tool("search_local_knowledge", arguments)
            except Exception:
                # 子进程可能已退出或会话损坏，关闭后重建重试一次。
                await _close_archive_session()
                session = await _get_archive_session()
                reply = await session.call_tool("search_local_knowledge", arguments)
    if reply.isError:
        return {"error": "MCP 返回工具错误。", "results": []}
    # FastMCP 可直接返回结构化数据，也兼容工具以文本承载 JSON 的情况。
    if reply.structuredContent is not None:
        return reply.structuredContent
    return json.loads(reply.content[0].text)


def archive_tool(request, kind, sources, searched, trace):
    @tool
    async def search_local_knowledge(city: str) -> dict:
        """查询当前类别的 Chroma 历史档案，返回原始资料和来源编号。"""
        if city not in request.cities:
            return {"results": [], "error": "请选择本次研究的城市。"}
        # 从当前任务补齐 MCP 服务所需的参数，模型传入的是 city。
        arguments = {"city": city, "kind": kind, "limit": 5, "query": f"{city} {KINDS[kind]}"}
        if kind == "salary":
            arguments.update(job=request.job, experience=request.experience,
                             query=f"{city} {request.job} {request.experience} 薪资")
        trace(f"mcp search_local_knowledge {city} {kind}")
        try:
            payload = await search_archive(arguments)
        except Exception as exc:
            # 把失败交回 Researcher，它可以依据当前任务改用已有网页工具。
            return {"results": [], "error": f"本地档案不可用（{type(exc).__name__}）"}
        raw = []
        for row in payload.get("results", []):
            # archive_id 指向源文件的记录位置。identifier 是本次报告能引用的证据编号。
            identity = f'{row["source_path"]}#{row["row_index"]}'
            identifier = next((key for key, value in sources.items() if value.get("archive_id") == identity),
                              f'{searched["prefix"]}-{len(sources) + 1}')
            sources[identifier] = {**row, "city": city, "archive_id": identity}
            raw.append({**sources[identifier], "source_id": identifier})
        return {**payload, "results": raw}

    return search_local_knowledge


class MonthlyRecord(BaseModel):
    source_id: str
    city: str
    title: str
    quote: str
    period: str
    monthly_low: float = Field(gt=0, le=1e8, description="已经折成元/月的下限。")
    monthly_high: float = Field(gt=0, le=1e8, description="已经折成元/月的上限。")


class Normalization(BaseModel):
    records: list[MonthlyRecord]


async def normalize_evidence(model, request, evidence):
    # 地区参考保留可检索，实际计算使用可回查的岗位报价和支出记录。
    evidence = [source for source in evidence if source.get("source_type") != "salary_reference"]
    if not evidence:
        return []
    # 同一份档案可能被不同任务重复查到。标准化只看一次，并用 ID 回查完整原文。
    by_source = {}
    for source in evidence:
        identity = source.get("archive_id") or source.get("url") or source["id"]
        key = (source.get("city"), source["kind"], identity)
        by_source.setdefault(key, source)
    by_id = {source["id"]: source for source in by_source.values()}
    fields = ("id", "city", "kind", "title", "period", "low", "high", "unit", "currency", "archive_id")
    materials = [
        {**{key: source[key] for key in fields if key in source},
         "content": source.get("content") or source.get("quote") or source.get("text", "")}
        for source in by_id.values()
    ]
    response = await model.with_structured_output(Normalization, method="function_calling").ainvoke([
        ("system", load_prompt("normalize")),
        ("human", json.dumps({"request": request.model_dump(), "evidence": materials}, ensure_ascii=False)),
    ])
    records, seen = [], set()
    for item in response.records:
        source = by_id.get(item.source_id)
        if not source or item.city not in request.cities or source.get("city", item.city) != item.city:
            continue
        content = source.get("content") or source.get("quote") or source.get("text", "")
        # 本地档案已经保存摘录。网页则用模型从原文中选出的片段。
        quote = content.strip() if source.get("archive_id") else item.quote.strip()
        # 合并空白后核对摘录，避免换行和排版空格影响原文匹配。
        if (not quote or " ".join(quote.split()) not in " ".join(content.split())
                or item.monthly_low > item.monthly_high):
            continue
        # 同城同类别的一份资料只计一次，避免重复样本影响中位数。
        key = (item.city, source["kind"], source.get("url") or source.get("archive_id") or item.source_id)
        if key in seen:
            continue
        seen.add(key)
        records.append({"id": item.source_id, "city": item.city, "kind": source["kind"],
                        "title": item.title, "quote": quote, "url": source.get("url", ""),
                        "source": source.get("source", "本地历史档案"),
                        "original_source": source.get("source_label", ""),
                        "archive_id": source.get("archive_id", ""),
                        "period": source.get("period", item.period), "low": item.monthly_low,
                        "high": item.monthly_high})
    return records