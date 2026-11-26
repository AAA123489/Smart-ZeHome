"""通用研究与择居共用六节点工作流。"""  # 模块说明：协调 → 规划 → 调度 → 研究/计算 → 写报告 的 LangGraph 流程
import json  # 用来把 task / plan 这类字典序列化成 JSON 文本交给模型
from pathlib import Path  # 定位与 workflow.py 同级的报告模板
from typing import cast  # 只做静态类型断言，运行时不会做任何转换
from langchain.agents import create_agent  # 创建 ReAct 子 agent 的工厂函数（模型↔工具自动循环）
from langchain.agents.middleware.types import InputAgentState  # 子 agent 初始输入状态的类型定义
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # 三类消息：模型回复、人/任务输入、工具返回
from langgraph.errors import GraphRecursionError  # 递归步数超限异常，用来兜底退出 ReAct 循环
from langgraph.graph import END, START, StateGraph  # 图构建三件套：结束节点、起始节点、状态图
from pydantic import ValidationError  # 择居条件校验失败时用来追问
from prompts import load_prompt  # 按名字读取 prompts/ 下的节点提示词
from relocation import RelocationRequest, archive_tool, normalize_evidence  # 校验择居条件、包装查档工具、把原文折成月度记录
from schema import Plan, PlanDraft, RelocationCoordination, RelocationPlanDraft, State, Step, StepType  # 导入结构化输出模型与图状态、步骤枚举
from tools import python_tool, web_tools  # 自研工具：Python 计算工具、联网搜索+读页工具集


MAX_AGENT_STEPS = 34  # 单个 ReAct 子 agent 允许的最大循环步数（防无限调工具）
# researcher 每步最多 5 轮工具调用：5 次 model + 5 次 tools 共 10 步，再加 1 次最终总结 = 11 步。
RESEARCHER_MAX_STEPS = 11

def get_current_step(plan):  # 取出计划里第一个"还没执行"的步骤
    # 按计划顺序找首个未执行任务，已尝试但无资料的任务也会被跳过。
    return next((step for step in plan.steps if step.execution_res is None), None)  # 找到首个 execution_res 为空的步骤；全都执行完则返回 None

def finish_step(plan, result):  # 把某一步的执行结果写回计划，并返回图状态的增量更新
    # 只复制需要更新的步骤，向外图交回新的计划。
    steps = list(plan.steps)  # 先浅拷贝步骤列表，避免改动原来那份计划对象
    position = next(i for i, step in enumerate(steps) if step.execution_res is None)  # 定位当前第一个待执行步骤的下标
    steps[position] = steps[position].model_copy(update={"execution_res": result})  # 用 pydantic 的 model_copy 生成"只替换 execution_res"的新步骤
    return {"current_plan": plan.model_copy(update={"steps": steps})}  # 返回新的计划对象（替换 steps），交给 LangGraph 合并进状态


def continue_to_running_research_team(state):  # 条件边路由函数：research_team 跑完后决定下一步去哪个节点
    step = get_current_step(state["current_plan"])  # 看看是否还有待办步骤
    if step is None:  # 没有待办 → 所有步骤都已完成
        return "reporter"  # 进入写报告节点
    return "coder" if step.step_type == StepType.PROCESSING else "researcher"  # 计算类走 coder，检索类走 researcher


async def agent_reply(model, role, prompt, task, tools, trace, max_steps=MAX_AGENT_STEPS):  # 跑完一整个 ReAct 子任务，只返回模型最后一句总结
    #“跑完一整个 ReAct 子任务，把过程打给 trace，只把最终那句话交回去” 。
    """真实 ReAct 负责模型/工具循环。外图只等待当前步骤的最终结果。"""  # 说明模型↔工具的循环在子 agent 内部完成，外图只拿最终结果
    agent = create_agent(model, tools, system_prompt=prompt, name=role)  # 用角色 prompt + 对应工具集创建一个子 agent
    initial = cast(InputAgentState, {"messages": [HumanMessage(content=json.dumps(task, ensure_ascii=False))]})  # 初始状态：task 字典转 JSON 字符串，包成一条用户消息
    trace(f"{role} HumanMessage · {task['task']}")  # 打印这条人类消息，标记当前步骤开始
    # 流回的是整段消息历史，记录旧长度后就能只读新增消息。
    messages = initial["messages"]  # 记下已知消息列表（下一轮用 history[len(messages):] 只取新增部分）
    try:  # 包一层 try，捕获递归超限，避免整张图崩掉
        async for update in agent.astream(initial, config={"recursion_limit": max_steps},  # 以流式方式跑子 agent，并限制最大递归步数
                                          stream_mode="values"):  # values 模式：每次拿到的是完整状态快照
            history = update["messages"]  # 本次快照里的完整消息历史
            for message in history[len(messages):]:  # 只遍历相对上一轮新增的消息
                if isinstance(message, AIMessage):  # 模型发出的消息
                    if not message.tool_calls:  # 没有工具调用 → 本轮是模型的最终答复
                        trace(f"{role} AIMessage · 结束当前步骤")  # 记录本轮为收尾发言
                    for call in message.tool_calls:  # 遍历模型请求调用的每个工具
                        trace(f"{role} AIMessage.tool_calls {call['name']} {call['id']}")  # 打印工具名和调用 ID，便于与返回对齐
                elif isinstance(message, ToolMessage):  # 工具执行后返回的消息
                    # 工具返回保留请求的 ID，多条请求也能逐条对上。
                    trace(f"{role} ToolMessage {message.name} {message.tool_call_id}")  # 打印工具名和被回应的调用 ID
            messages = history  # 更新"已知长度"，下一轮只读它之后的新消息
    except GraphRecursionError:  # 子 agent 循环次数超过 recursion_limit
        trace(f"{role} 工具轮次达到上限，保留已取得资料。")  # 提示循环被截断，但工具已写入的资料仍然保留
        return ""  # 返回空串，表示本步骤没拿到最终总结
    message = messages[-1]  # 取最后一条消息
    return message.text.strip() if isinstance(message, AIMessage) and not message.tool_calls else ""  # 只有"不带工具调用的 AI 消息"才算有效总结，否则返回空串


def build_graph(model, web, trace=print, *, request=None, enable_local=True, preset_plan=None):  # 组装并编译整张 LangGraph 图；trace 默认用 print 输出过程
    coordinator_model = model.with_structured_output(RelocationCoordination, method="function_calling")  # 协调员按择居条件返回结构化结果
    planner_model = model.with_structured_output(PlanDraft, method="function_calling")  # 通用 Planner 直接返回 PlanDraft 对象
    relocation_planner_model = model.with_structured_output(RelocationPlanDraft, method="function_calling")  # 择居 Planner 的草稿带证据类别 kind

    async def coordinator(state):  #`coordinator` 是第一站：判断是择居还是通用研究，并抽取择居条件。
        # 空问题或纯问候直接本地兜底，不必调用模型。
        question = state["question"].strip()  # 取用户问题并去掉首尾空白
        if not question:  # 问题为空
            return {"final_report": "请输入需要研究的问题。"}  # 直接写死最终回复，流程结束
        # request 来自外层 build_graph()。调用方已提供范围时直接写入状态。
        if request is not None:  # 命令行已给出择居范围
            return {"research_topic": question, "relocation_request": request.model_dump()}  # 跳过模型，直接用已有条件
        if question.rstrip("！!。").strip().lower() in {"你好", "您好", "hi", "hello"}:  # 去掉句末标点、转小写后判断是否纯问候
            return {"final_report": "你好，请告诉我你想研究的问题。"}  # 纯问候直接兜底，省一次模型调用
        decision = await coordinator_model.ainvoke([  # 调模型判断意图并抽取城市列表、岗位和经验
            ("system", load_prompt("coordinator")),  # 协调员提示词
            ("human", question),  # 用户原始问题作为人类消息
        ])
        # 模型只提取条件，RelocationRequest 负责判断是否已经具备规划所需的条件。
        if decision.is_relocation:  # 判定为择居
            try:
                scope = RelocationRequest(cities=decision.cities,  # 用城市列表与两个条件构造校验对象
                                          job=decision.job, experience=decision.experience)  # 城市数量不对或重复时抛 ValidationError
            except ValidationError:
                # 追问也写进 final_report，图会在本轮停在协调节点。
                return {"final_report": decision.reply.strip() or "请提供 2 到 5 座互不相同的城市、目标岗位和经验要求。"}  # 结束本轮并追问
            return {"research_topic": decision.topic.strip() or question,  # 主题为空时退回原问题
                    "relocation_request": scope.model_dump()}  # 把校验通过的范围写入状态
        topic = decision.topic.strip()  # 通用研究：取出模型给的调研主题
        if topic:  # 有明确主题 → 需要调研
            trace(f"coordinator → {topic}")  # 打印主题
            return {"research_topic": topic}  # 写入图状态，条件边会推进到 planner
        return {"final_report": decision.reply.strip() or "请告诉我你想研究的问题。"}  # 无主题 → 用 reply 作为最终回答结束

    async def planner(state):  #`planner` 是第二站： 把“研究主题”翻译成一份可执行的任务清单 ，写进`current_plan`
        if preset_plan is not None:  # 网页已确认/编辑过计划：跳过模型重新规划，直接复用保存的版本。
            trace("计划 " + " → ".join(f"{s.title} [{s.step_type.value}]" for s in preset_plan.steps))
            return {"current_plan": preset_plan}
        scope = state.get("relocation_request")  # 择居任务才有范围，通用任务为 None
        # 原问题保留用户的限制，topic 供各节点围绕同一个研究主题协作。
        planner_input = {"topic": state["research_topic"], "question": state["question"], "request": scope}  # 一次给全模型需要的输入
        messages = [("system", load_prompt("planner")),  # 规划员提示词
                    ("human", json.dumps(planner_input, ensure_ascii=False))]  # 输入转 JSON 文本
        if scope is not None:  # 择居任务：走带 kind 的草稿
            draft = await relocation_planner_model.ainvoke(messages)  # 让模型排调查顺序
            # Coder 只读已完成的步骤，因此计算必须排在取证之后。
            if len(draft.steps) < 2 or draft.steps[-1].step_type != StepType.PROCESSING or any(  # 最后一项必须是计算
                step.step_type != StepType.RESEARCH or step.kind is None for step in draft.steps[:-1]  # 前面各项必须是有类别的取证
            ):
                raise ValueError("请先安排有类别的取证任务，最后安排一次计算。")  # 顺序或类别不合规时不落计划
            # 计算项在草稿里的 null 类别，写入 Step 时转成空字符串。
            steps = [
                Step(title=step.title, description=step.description, step_type=step.step_type, kind=step.kind or "")  # 草稿项转执行项
                for step in draft.steps
            ]
        else:  # 通用研究：沿用原来的草稿类型
            draft = await planner_model.ainvoke(messages)  # 模型按原问题安排任务
            steps = [Step(**step.model_dump()) for step in draft.steps]  # 把草稿步骤转成正式 Step 对象
        # 执行版的每个 Step 都从 execution_res=None 开始。
        plan = Plan(title=draft.title, steps=steps)  # 用草稿标题 + 最终步骤列表组装正式计划
        trace("计划 " + " → ".join(f"{s.title} [{s.step_type.value}]" for s in plan.steps))  # 打印计划：标题 [类型] → 标题 [类型]
        return {"current_plan": plan}  # 写回图状态

    def research_team(state):  #`research_team` 是第三站：根据任务清单，分配任务给不同的角色。
        step = get_current_step(state["current_plan"])  # 看当前待办步骤
        trace(f"research_team → {step.title}" if step else "research_team → reporter")  # 打印下一站：有步骤打印标题，否则说明要去 reporter
        return {}  # 不改状态，真正的路由由条件边 continue_to_running_research_team 决定
    
    async def researcher(state):  #`researcher` 是第四站：负责搜索并查读原文。
        plan = state["current_plan"]  # 取出当前计划
        step = get_current_step(plan)  # 取出当前待执行步骤
        # 条件边保证只有存在待办任务时才会进来。
        assert step is not None  # 断言步骤存在（由条件边保证）
        sources = {}  # 证据表：id → {url, title 等}，工具写入、这里读出
        scope = state.get("relocation_request")  # 择居任务才有范围
        # sources 存可引用证据，searched 存查询历史。prefix 是任务序号，供工具给证据编号。
        searched = {"queries": set(), "urls": set(), "prefix": str(plan.steps.index(step) + 1)}
        # 关闭一种检索时，模型就收不到对应的工具。
        tools = web_tools(web, sources, searched, trace) if web is not None else []  # 有网页客户端才挂联网工具
        task = {"question": state["research_topic"], "task": step.title, "description": step.description}  # 交给子 agent 的任务包
        if scope:  # 择居任务额外带上范围与当前资料类别
            task.update(request=scope, kind=step.kind)
        if scope and enable_local:  # 本地档案只给择居任务
            # 任务已携带类别和岗位范围，模型只需选择城市。
            tools.append(archive_tool(RelocationRequest(**scope), step.kind, sources, searched, trace))
        if not tools:  # 两种检索都关闭
            return finish_step(plan, {"summary": "本轮没有启用可用的检索工具。",
                                      "evidence": [], "status": "incomplete"})
        summary = await agent_reply(model, "researcher", load_prompt("researcher"), task, tools, trace,
                                    max_steps=RESEARCHER_MAX_STEPS)  # 跑 ReAct 子任务，限制 5 轮工具调用
        # 摘要和证据分开保存，后续标准化可以直接读取工具取得的原文。
        evidence = [{**source, "id": identifier} for identifier, source in sources.items()]  # 把证据表转成列表
        if scope:  # 择居任务给每条证据标上类别
            # 类别来自调查计划，方便后续把月度金额归入薪资、租金或生活费。
            evidence = [{**source, "kind": step.kind} for source in evidence]
        return finish_step(plan, {"summary": summary or "该步骤没有生成摘要。", "evidence": evidence,  # 总结为空时给兜底文案
                                  "status": "done" if evidence else "incomplete"})  # 有证据才算完成
    
    async def coder(state):  #`coder` 是第五站：读取前序证据，调用 Python 工具完成计算。
        plan = state["current_plan"]  # 取出当前计划
        step = get_current_step(plan)  # 取出当前待执行步骤
        # 条件边保证只有存在待办任务时才会进来。
        assert step is not None  # 断言步骤存在（由条件边保证）
        # 从已完成的调查取证据，计算任务自己仍是待办。
        completed = [step.execution_res for step in plan.steps if step.execution_res is not None]  # 收集已完成步骤的结果
        evidence = [row for result in completed for row in result.get("evidence", [])]  # 把证据拍平成列表
        scope = state.get("relocation_request")  # 择居任务才有范围
        records = []  # 标准化后的月度记录
        results = []  # 记录每次 Python 工具的返回值
        task = {"question": state["research_topic"], "task": step.title, "description": step.description}  # 基础任务包
        if scope:  # 择居任务：先把原文统一成元/月的记录
            request = RelocationRequest(**scope)
            records = await normalize_evidence(model, request, evidence)
            trace(f"normalize_evidence {len(evidence)} 份原始资料 → {len(records)} 条月度记录")
            if not records:
                return finish_step(plan, {"summary": "没有可用的月度记录。", "value": [],
                                          "evidence": records, "status": "incomplete"})

            # records 直接发给 Coder，也作为同名变量交给 Python 工具。
            task.update(cities=request.cities, records=records)
            values = {"records": records}
        else:  # 通用任务：沿用原始证据
            if not evidence:  # 一条已读原文都没有
                return finish_step(plan, {"summary": "没有已读原文，无法核对计算输入。",
                                          "value": None, "status": "incomplete"})
            values = {"evidence": evidence}
            task.update(previous=[result["summary"] for result in completed], evidence=evidence)
        summary = await agent_reply(model, "coder", load_prompt("coder"), task,
                                    [python_tool(values, results, trace)], trace)  # 跑 ReAct，只提供一个 Python 工具
        # status 表示有没有工具结果，不代表每座城市资料齐全。
        return finish_step(plan, {"summary": summary or "计算步骤结束。", "value": results[-1] if results else None,
                                  "evidence": records, "status": "done" if results else "incomplete"})

    async def reporter(state):  #`reporter` 是第六站：读计划结果写报告。
        # Reporter 根据原文和计算值写报告，也据此说明缺项。
        task = {
            "question": state["question"],
            "topic": state["research_topic"],
            "request": state.get("relocation_request"),
            "plan": state["current_plan"].model_dump(mode="json"),
        }
        prompt = load_prompt("reporter")  # 报告员提示词
        if task["request"] is not None:  # 择居任务额外附上报告模板
            # 模板随系统提示词一起发送，模型据此撰写完整 Markdown。
            template = Path(__file__).with_name("templates") / "relocation_report.md"
            prompt += "\n\n" + template.read_text(encoding="utf-8")
        response = await model.ainvoke([  # 直接用基础模型写报告，不需要工具
            ("system", prompt),
            ("human", json.dumps(task, ensure_ascii=False)),
        ])
        trace("reporter → Markdown")  # 打印里程碑
        return {"final_report": response.text.strip() or "当前计划未生成可用报告。"}

    
    builder = StateGraph(State)  # 用 State 类型创建状态图
    for node in (coordinator, planner, research_team, researcher, coder, reporter):  # 依次注册 6 个节点
        builder.add_node(node.__name__, node)  # 节点名直接用函数名
    builder.add_edge(START, "coordinator")  # 入口固定为 coordinator
    # 已有澄清回复就直接结束；有明确主题才规划。
    builder.add_conditional_edges("coordinator", lambda state: END if state.get("final_report") else "planner",  # 有 final_report 就结束，否则去规划
                                  [END, "planner"])  # 声明可能的两个目标节点
    builder.add_edge("planner", "research_team")  # 规划完进入调度器
    builder.add_conditional_edges("research_team", continue_to_running_research_team, ["researcher", "coder", "reporter"])  # 调度器按任务类型分流
    # 每查完一项，回去检查是否还有待办。
    builder.add_edge("researcher", "research_team")  # 检索完成后回到调度器
    # 计算项完成后同样回到调度器。
    builder.add_edge("coder", "research_team")  # 计算完成后回到调度器
    builder.add_edge("reporter", END)  # 报告写完即结束
    compiled = builder.compile()  # 编译成可执行图
    return compiled  # 返回给调用方
