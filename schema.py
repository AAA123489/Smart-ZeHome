"""结构化任务、搜索证据和外层研究状态。整个文件只有数据结构，
没有任何业务逻辑。它定义了各节点之间传什么、
模型必须按什么格式返回、LangGraph 的全局状态长什么样。"""  # 模块说明：本文件只放数据结构定义
from typing import NotRequired, TypedDict  # NotRequired：TypedDict 里的可选键；TypedDict：声明图的全局状态
from enum import Enum  # 用来定义步骤类型枚举
from pydantic import BaseModel, Field  # BaseModel：数据模型基类；Field：字段约束与描述


class Coordination(BaseModel):  # coordinator 节点的结构化输出
    topic: str = Field(description="可独立理解的研究题目。闲聊或需要澄清时填空字符串。")  # 调研主题；空串表示不需要调研
    reply: str = Field(description="需要直接答复时填写，否则填空字符串。")  # 需要直接回复用户时填这里


class RelocationCoordination(Coordination):
    # is_relocation 标记意图。下面三项允许模型留空，Coordinator 据此追问。
    is_relocation: bool
    cities: list[str] = Field(default_factory=list, description="2 到 5 座互不相同的城市。")
    job: str = ""
    experience: str = ""


class StepType(str, Enum):  # 步骤类型枚举；继承 str 便于序列化和比较
    RESEARCH = "research"  # 检索类任务：搜索 + 读原文
    PROCESSING = "processing"  # 计算类任务：调用 Python 工具


class EvidenceKind(str, Enum):
    SALARY = "salary"
    RENT = "rent"
    LIVING = "living"


# 模型只列调查清单，执行结果由程序写回。
class PlanItem(BaseModel):  # 计划中的单项任务（草稿态，没有执行结果）
    title: str  # 任务标题
    description: str  # 任务说明
    step_type: StepType  # 任务类型，决定调度到 researcher 还是 coder


class PlanDraft(BaseModel):  # planner 节点的结构化输出（草稿计划）
    title: str  # 计划标题
    steps: list[PlanItem] = Field(min_length=1, max_length=4)  # 草稿限定 1–4 步


class RelocationPlanItem(PlanItem):
    # step_type 决定交给哪个节点，kind 决定 Researcher 调查哪类资料。
    kind: EvidenceKind | None = Field(description="取证的类别；processing 必须填 null。")


class RelocationPlanDraft(BaseModel):
    title: str
    steps: list[RelocationPlanItem]


class Step(PlanItem):  # 执行版步骤：在草稿项基础上增加执行结果
    # 择居研究用 kind 标明证据类别，通用任务和计算项保留空值。
    kind: str = ""
    execution_res: dict | None = None  # 执行结果；None 表示尚未执行


class Plan(BaseModel):  # 执行版计划，写入图状态
    title: str  # 计划标题
    # 执行版保留任务顺序，每项还能保存本次找到的资料。
    steps: list[Step] = Field(min_length=1, max_length=6)  # 最多 6 步（含用户额外补充的 processing）


class State(TypedDict):  # LangGraph 全局状态：各节点读写的共享字段
    # 命令行传入的用户原话，Coordinator 从这里接单。
    question: str  # 用户原始输入，必填
    # 本次研究的任务清单，由 Planner 写入。
    current_plan: NotRequired[Plan]  # 可选：规划完成后才有
    # Coordinator 整理出的清楚题目，供 Planner 和报告环节使用。
    research_topic: NotRequired[str]  # 可选：判断为需要调研时才有
        # 只有择居任务写入研究范围，通用任务沿用原来的状态。
    relocation_request: NotRequired[dict[str, str]]
    # 交给用户的文字，可以是澄清回复，也可以是带来源的报告。
    final_report: NotRequired[str]  # 可选：流程结束时才有
