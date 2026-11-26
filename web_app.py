"""择居研究室网页后端：FastAPI 服务 + NDJSON 事件流。

- 演示模式（DAY09_MODE=demo，默认）：使用固定四步计划和模拟报告，不依赖模型与密钥。
- 真实模式（DAY09_MODE=live）：复用 Day 8 的协调员、规划员和研究图，读取 .env 里的模型与 Tavily 配置。

启动：
    python -m uvicorn web_app:app --host 127.0.0.1 --port 8000
"""
import asyncio
import json
import os
import re
import uuid
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).parent
WEB_DIR = BASE_DIR / "web"

load_dotenv(BASE_DIR / ".env")

MODE = os.getenv("DAY09_MODE", "demo").strip().lower()
if MODE not in {"demo", "live"}:
    MODE = "demo"

app = FastAPI(title="择居研究室")

# 内存计划库：plan_id -> 计划快照（原话、范围、检索开关、步骤）
PLANS: dict[str, dict] = {}

# 资料类别中文名，供活动与提示展示。
KIND_LABEL = {"salary": "岗位与薪资", "rent": "合租月租", "living": "不含租金的月生活费"}

DEMO_CITIES = [
    "杭州", "成都", "上海", "北京", "深圳", "广州", "南京", "武汉", "西安", "苏州",
    "重庆", "天津", "长沙", "郑州", "青岛", "合肥", "厦门", "宁波", "无锡", "济南",
]

DEMO_PLAN = [
    {"title": "核对两城应届岗位的税前薪资", "description": "检索杭州与成都面向应届生的 AI 算法工程师税前招聘报价，并核对是否接受应届。", "step_type": "research", "kind": "salary"},
    {"title": "核对两城合租单间月租", "description": "检索杭州与成都的合租单间月租挂牌价。", "step_type": "research", "kind": "rent"},
    {"title": "核对两城单人非租金生活费", "description": "检索杭州与成都单人每月不含房租的生活费预算。", "step_type": "research", "kind": "living"},
    {"title": "计算两城每月结余", "description": "用已取得的薪资、月租和生活费，估算两城的保守与乐观月结余。", "step_type": "processing", "kind": ""},
]

DEMO_REPORT = """# 杭州与成都：应届 AI 算法工程师择居对比

## 各城市月结余对比

| 指标 | 杭州 | 成都 |
| --- | --- | --- |
| 税前月薪 | 14,000 元 | 11,000 元 |
| 合租单间月租 | 1,800 元 | 资料不足 |
| 非租金生活费 | 2,700 元 | 2,400 元 |
| 保守月结余 | 9,500 元 | 未计算 |
| 乐观月结余 | 9,500 元 | 未计算 |

成都未取得同口径的合租单间月租样本，暂无法计算其月结余。

## 计算口径

本报告按税前月薪减去合租月租与非租金生活费估算月结余，各城市同类样本取中位值。杭州取得薪资、租金与生活费样本；成都取得薪资与生活费样本，租金样本缺失。

## 采用的证据

### 杭州
- **岗位与薪资**：历史招聘报价 14,000 元/月（税前），证据 ID 1-1。
- **合租月租**：合租挂牌 1,800 元/月，证据 ID 1-2。
- **生活费**：单人预算 2,700 元/月（不含房租），证据 ID 1-3。

### 成都
- **岗位与薪资**：历史招聘报价 11,000 元/月（税前），证据 ID 2-1。
- **合租月租**：未取得同口径样本。
- **生活费**：单人预算 2,400 元/月（不含房租），证据 ID 2-2。

## 研究摘要

按本次采用的岗位报价、合租挂牌和生活费估算，杭州每月约可结余 9,500 元。成都因缺少合租月租样本，暂无法计算月结余；补齐租金资料后方可比较两城。
"""


# ---------------------------------------------------------------------------
# 请求体模型
# ---------------------------------------------------------------------------
class ParseRequest(BaseModel):
    question: str


class ScopeModel(BaseModel):
    cities: list[str] = Field(default_factory=list, description="2 到 5 座互不相同的城市。")
    job: str = ""
    experience: str = ""


class PlanRequest(BaseModel):
    question: str
    scope: ScopeModel
    web_search: bool = True
    local_search: bool = True


class StepEdit(BaseModel):
    title: str
    description: str


class EditRequest(BaseModel):
    steps: list[StepEdit]


class ResearchRequest(BaseModel):
    question: str
    scope: ScopeModel
    plan_id: str


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _normalize_city(name: str) -> str:
    return name.strip().removesuffix("市").removesuffix("特别行政区")


def validate_scope(scope: ScopeModel) -> tuple[bool, str]:
    """网页范围校验，复用「2-5 座互不相同城市」规则并给出可读错误。"""
    cities = [c.strip() for c in scope.cities if c and c.strip()]
    job = (scope.job or "").strip()
    if len(cities) < 2:
        return False, "请至少填写两座城市。"
    if len(cities) > 5:
        return False, "最多支持 5 座城市。"
    if not job:
        return False, "请填写目标岗位。"
    if len({_normalize_city(c) for c in cities}) != len(cities):
        return False, "请选择互不相同的城市。"
    return True, ""


def _scope_dict(scope: ScopeModel) -> dict:
    return {
        "cities": [c.strip() for c in scope.cities if c and c.strip()],
        "job": (scope.job or "").strip(),
        "experience": (scope.experience or "").strip(),
    }


def _new_plan_id() -> str:
    return uuid.uuid4().hex[:12]


def _steps_payload(steps: list[dict]) -> list[dict]:
    """统一输出步骤列表：附带前端需要的 status 默认值。"""
    payload = []
    for step in steps:
        payload.append({
            "title": step.get("title", ""),
            "description": step.get("description", ""),
            "step_type": step.get("step_type", "research"),
            "kind": step.get("kind", ""),
            "status": step.get("status", "pending"),
        })
    return payload


# ---------------------------------------------------------------------------
# 演示模式：解析 / 计划 / 研究
# ---------------------------------------------------------------------------
def demo_parse(question: str) -> dict:
    # 按问题中的出现顺序取城市，最多 5 座。
    found = sorted(((question.index(c), c) for c in DEMO_CITIES if c in question))
    cities = [c for _, c in found][:5]
    job = ""
    for kw in ("AI 算法工程师", "AI算法工程师", "算法工程师", "Python 后端", "后端开发",
               "前端开发", "数据分析", "产品经理", "测试", "运营"):
        if kw in question:
            job = kw
            break
    experience = ""
    if "应届" in question:
        experience = "应届生"
    elif "实习" in question:
        experience = "实习"
    else:
        m = re.search(r"(\d+)\s*年", question)
        if m:
            experience = f"{m.group(1)} 年"
    return {"cities": cities, "job": job, "experience": experience}


def demo_plan(scope: ScopeModel) -> list[dict]:
    # 根据解析出的岗位微调第一步标题，其余沿用固定计划。
    steps = [dict(s) for s in DEMO_PLAN]
    job = (scope.job or "目标岗位").strip()
    steps[0]["title"] = f"核对两城应届岗位的税前薪资（{job}）"
    return steps


async def demo_research_events(plan_id: str):
    """按固定节奏发出 stage / activity / report_delta / done 事件。"""
    snapshot = PLANS[plan_id]
    steps = snapshot["steps"]

    def send(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    for index, step in enumerate(steps):
        steps[index]["status"] = "done"
        yield send({"type": "stage", "index": index, "steps": _steps_payload(steps)})
        await asyncio.sleep(0.15)

        kind = step.get("kind", "")
        title = step.get("title", "")
        if step.get("step_type") == "processing":
            activities = [
                f"执行计算 · 汇总两城月度记录并估算月结余",
            ]
        else:
            cities = snapshot["scope"]["cities"]
            activities = [
                f"本地知识库查证 · {city} {KIND_LABEL.get(kind, title)}"
                for city in cities
            ]
        for message in activities:
            yield send({"type": "activity", "index": index, "message": message})
            await asyncio.sleep(0.28)

    # 进入报告生成阶段。
    yield send({"type": "stage", "index": len(steps), "steps": _steps_payload(steps)})
    await asyncio.sleep(0.2)

    # 逐段发送报告正文。
    chunks = re.split(r"(\n\n)", DEMO_REPORT)
    for chunk in chunks:
        if not chunk:
            continue
        yield send({"type": "report_delta", "text": chunk})
        await asyncio.sleep(0.02)

    yield send({"type": "done", "steps": _steps_payload(steps), "markdown": DEMO_REPORT})


# ---------------------------------------------------------------------------
# 真实模式：复用 Day 8 能力
# ---------------------------------------------------------------------------
def _live_components():
    """惰性导入 Day 8 组件，避免演示模式加载重依赖。"""
    from llm import create_model
    from prompts import load_prompt
    from schema import RelocationCoordination, RelocationPlanDraft, Step, StepType
    from relocation import RelocationRequest
    return create_model, load_prompt, RelocationCoordination, RelocationPlanDraft, Step, StepType, RelocationRequest


async def live_parse(question: str) -> dict:
    create_model, load_prompt, RelocationCoordination, *_ = _live_components()
    model = create_model()
    coordinator = model.with_structured_output(RelocationCoordination, method="function_calling")
    decision = await coordinator.ainvoke([
        ("system", load_prompt("coordinator")),
        ("human", question),
    ])
    cities = decision.cities or []
    return {
        "cities": cities,
        "job": decision.job or "",
        "experience": decision.experience or "",
        "message": decision.reply.strip() if not decision.is_relocation else "",
    }


async def live_plan(scope: ScopeModel) -> list[dict]:
    create_model, load_prompt, _, RelocationPlanDraft, Step, StepType, RelocationRequest = _live_components()
    model = create_model()
    planner = model.with_structured_output(RelocationPlanDraft, method="function_calling")
    cities = [c.strip() for c in scope.cities if c and c.strip()]
    request = RelocationRequest(
        cities=cities,
        job=scope.job,
        experience=scope.experience or "未限定",
    )
    city_str = "、".join(cities)
    planner_input = {
        "topic": f"比较{city_str}的{scope.job}岗位与生活成本",
        "question": f"比较{city_str}的{scope.job}岗位、合租月租和不含房租的生活成本。",
        "request": request.model_dump(),
    }
    draft = await planner.ainvoke([
        ("system", load_prompt("planner")),
        ("human", json.dumps(planner_input, ensure_ascii=False)),
    ])
    steps = []
    for item in draft.steps:
        steps.append({
            "title": item.title,
            "description": item.description,
            "step_type": item.step_type.value,
            "kind": (item.kind.value if item.kind else ""),
            "status": "pending",
        })
    return steps


async def live_research_events(plan_id: str):
    """用 Day 8 研究图执行，trace 转成 stage/activity，最终报告整体发出。"""
    from main import run
    from relocation import RelocationRequest
    from schema import Plan, Step, StepType

    snapshot = PLANS[plan_id]
    scope = snapshot["scope"]
    request = RelocationRequest(
        cities=scope["cities"],
        job=scope["job"],
        experience=scope["experience"] or "未限定",
    )

    steps = snapshot["steps"]
    # 复用已保存/编辑过的计划，避免执行时再让 Planner 生成一份不一致的计划。
    plan = Plan(
        title="择居研究",
        steps=[
            Step(
                title=s["title"],
                description=s["description"],
                step_type=StepType(s["step_type"]),
                kind=s.get("kind", ""),
            )
            for s in steps
        ],
    )

    queue: asyncio.Queue = asyncio.Queue()
    current_index = 0
    title_to_index = {s["title"]: i for i, s in enumerate(steps)}

    def trace(message: str):
        queue.put_nowait(("trace", message))

    def send(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    async def worker():
        try:
            result = await run(
                snapshot["question"],
                request=request,
                trace=trace,
                enable_web=snapshot["web_search"],
                enable_local=snapshot["local_search"],
                plan=plan,
            )
            queue.put_nowait(("done", result))
        except Exception as exc:  # noqa: BLE001 - 研究失败要回给前端
            queue.put_nowait(("error", f"{type(exc).__name__}: {exc}"))

    task = asyncio.create_task(worker())

    # 先发一次 stage 0，让前端进入执行态。
    yield send({"type": "stage", "index": 0, "steps": _steps_payload(steps)})

    while True:
        kind, payload = await queue.get()
        if kind == "done":
            result = payload
            plan = result.get("current_plan")
            final_steps = steps
            if plan is not None:
                final_steps = []
                for step in plan.steps:
                    res = step.execution_res
                    status = "pending"
                    if res is not None:
                        status = "incomplete" if res.get("status") == "incomplete" else "done"
                    final_steps.append({
                        "title": step.title,
                        "description": step.description,
                        "step_type": step.step_type.value,
                        "kind": step.kind or "",
                        "status": status,
                    })
            markdown = result.get("final_report", "") or "当前计划未生成可用报告。"
            yield send({"type": "stage", "index": len(final_steps), "steps": _steps_payload(final_steps)})
            yield send({"type": "report_delta", "text": markdown})
            yield send({"type": "done", "steps": _steps_payload(final_steps), "markdown": markdown})
            await task
            return
        if kind == "error":
            yield send({"type": "error", "message": str(payload)})
            await task
            return

        message: str = payload
        # 阶段推进：research_team 会报出下一个要执行的步骤标题。
        if message.startswith("research_team → "):
            target = message[len("research_team → "):].strip()
            if target == "reporter":
                current_index = len(steps)
                yield send({"type": "stage", "index": current_index, "steps": _steps_payload(steps)})
            elif target in title_to_index:
                current_index = title_to_index[target]
                yield send({"type": "stage", "index": current_index, "steps": _steps_payload(steps)})
            continue

        # 工具活动。
        activity = None
        if message.startswith("web_search "):
            activity = "网页搜索 · " + message[len("web_search "):]
        elif message.startswith("read_page "):
            activity = "阅读原文 · " + message[len("read_page "):]
        elif message.startswith("mcp search_local_knowledge "):
            parts = message[len("mcp search_local_knowledge "):].split()
            city = parts[0] if parts else ""
            kind = parts[1] if len(parts) > 1 else ""
            activity = f"本地知识库查证 · {city} {KIND_LABEL.get(kind, kind)}"
        elif message.startswith("python_repl_tool "):
            activity = "执行计算 · " + message[len("python_repl_tool "):]
        elif message.startswith("normalize_evidence "):
            activity = "标准化证据 · " + message[len("normalize_evidence "):]
        elif message == "reporter → Markdown":
            activity = "撰写报告"
        if activity:
            yield send({"type": "activity", "index": current_index, "message": activity})

    await task


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------
@app.get("/")
async def index():
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/config")
async def get_config():
    if MODE == "live":
        web_available = bool(os.getenv("TAVILY_API_KEY"))
    else:
        web_available = True
    return {
        "mode": MODE,
        "web_search": web_available,
        "local_search": True,
    }


@app.post("/api/parse")
async def parse(req: ParseRequest):
    question = (req.question or "").strip()
    if not question:
        raise HTTPException(status_code=422, detail="请输入研究问题。")
    if MODE == "live":
        result = await live_parse(question)
    else:
        result = demo_parse(question)
    message = result.pop("message", "")
    return {"scope": result, "message": message}


@app.post("/api/plan")
async def plan(req: PlanRequest):
    ok, error = validate_scope(req.scope)
    if not ok:
        raise HTTPException(status_code=422, detail=error)
    scope = _scope_dict(req.scope)
    if MODE == "live":
        steps = await live_plan(req.scope)
    else:
        steps = demo_plan(req.scope)
    plan_id = _new_plan_id()
    PLANS[plan_id] = {
        "question": req.question,
        "scope": scope,
        "web_search": req.web_search,
        "local_search": req.local_search,
        "steps": steps,
    }
    return {"plan_id": plan_id, "scope": scope, "steps": _steps_payload(steps)}


@app.post("/api/plan/{plan_id}/edit")
async def edit_plan(plan_id: str, req: EditRequest):
    snapshot = PLANS.get(plan_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="计划不存在，请重新生成。")
    steps = []
    for item in req.steps:
        title = (item.title or "").strip()
        description = (item.description or "").strip()
        if not title or not description:
            raise HTTPException(status_code=422, detail="步骤标题和说明不能为空。")
        steps.append({
            "title": title,
            "description": description,
            "step_type": snapshot["steps"][len(steps)]["step_type"] if len(steps) < len(snapshot["steps"]) else "research",
            "kind": snapshot["steps"][len(steps)]["kind"] if len(steps) < len(snapshot["steps"]) else "",
            "status": "pending",
        })
    new_id = _new_plan_id()
    PLANS[new_id] = {
        "question": snapshot["question"],
        "scope": snapshot["scope"],
        "web_search": snapshot["web_search"],
        "local_search": snapshot["local_search"],
        "steps": steps,
    }
    return {"plan_id": new_id, "scope": snapshot["scope"], "steps": _steps_payload(steps)}


@app.post("/api/research")
async def research(req: ResearchRequest):
    snapshot = PLANS.get(req.plan_id)
    if snapshot is None:
        raise HTTPException(status_code=409, detail="计划编号已失效，请重新生成计划。")
    if MODE == "live":
        gen = live_research_events(req.plan_id)
    else:
        gen = demo_research_events(req.plan_id)
    return StreamingResponse(gen, media_type="application/x-ndjson")
