"""计划状态合并与条件边路由。"""
import asyncio

import pytest

from schema import Plan, Step, StepType
from workflow import build_graph, continue_to_running_research_team, finish_step, get_current_step


def make_plan(*results, step_type=StepType.RESEARCH):
    steps = [
        Step(title=f"步骤{i}", description="说明", step_type=step_type, execution_res=result)
        for i, result in enumerate(results)
    ]
    return Plan(title="测试计划", steps=steps)


def test_get_current_step_returns_first_pending():
    plan = make_plan({"summary": "已完成"}, None, None)
    assert get_current_step(plan).title == "步骤1"


def test_get_current_step_none_when_finished():
    assert get_current_step(make_plan({"summary": "完成"})) is None


def test_finish_step_only_writes_first_pending():
    plan = make_plan(None, None)
    update = finish_step(plan, {"summary": "ok"})
    steps = update["current_plan"].steps
    assert steps[0].execution_res == {"summary": "ok"}
    assert steps[1].execution_res is None
    # 返回的是新计划，原对象保持不变。
    assert plan.steps[0].execution_res is None


@pytest.mark.parametrize(
    "step_type, expected",
    [(StepType.RESEARCH, "researcher"), (StepType.PROCESSING, "coder")],
)
def test_route_by_step_type(step_type, expected):
    state = {"current_plan": make_plan(None, step_type=step_type)}
    assert continue_to_running_research_team(state) == expected


def test_route_to_reporter_when_all_done():
    state = {"current_plan": make_plan({"summary": "完成"})}
    assert continue_to_running_research_team(state) == "reporter"


class _UnusedStructured:
    async def ainvoke(self, messages):
        raise AssertionError("该场景不应调用模型")


class UnusedModel:
    """只满足构图期的结构化输出调用，真正调用即报错。"""

    def with_structured_output(self, schema, method=None):
        return _UnusedStructured()


@pytest.mark.parametrize(
    "question, expected",
    [
        ("   ", "请输入需要研究的问题。"),
        ("你好！", "你好，请告诉我你想研究的问题。"),
    ],
)
def test_coordinator_short_circuits_without_model(question, expected):
    graph = build_graph(UnusedModel(), None, trace=lambda *_: None, enable_local=False)
    result = asyncio.run(graph.ainvoke({"question": question}))
    assert result["final_report"] == expected
