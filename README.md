# 城市择居调研 Agent

输入 2~5 座城市、目标岗位和经验要求，自动完成**证据取证 → 金额归一化 → 月度结余计算 → 带引用报告生成**的完整链路。

报告中的每一条数据都能回溯到原始出处：联网原文按 URL 编号，本地档案按「源文件 + 行号」编号。

## 能力

- **意图分流**：同一入口同时支持自然语言择居问题与通用调研问题，本地拦截空输入和纯问候，不浪费模型调用。
- **两条取证通道**：Tavily 联网搜索 + 读页，以及基于 Chroma 与 BGE 的本地历史档案库（MCP stdio 服务）。
- **可核验证据链**：证据自动编号，引用片段必须能在原文中精确匹配才计入；同城同类资料去重。
- **口径统一**：薪资、房租、生活费统一折算成元/月，再取中位数，避免不同来源口径混算。
- **受限代码执行**：计算环节由 LLM 生成 Python 表达式，在自研 AST 白名单解释器中执行，不使用 `exec`。

## 架构

```mermaid
flowchart TD
    START([START]) --> C["coordinator<br/>意图判断 + 条件抽取"]
    C -->|可直接答复| END1([END])
    C -->|需要调研| P["planner<br/>结构化任务清单"]
    P --> T["research_team<br/>按步骤类型路由"]
    T -->|research| R["researcher<br/>ReAct：搜索 / 读页 / 查档"]
    T -->|processing| D["coder<br/>ReAct：受限计算"]
    R -->|写回结果| T
    D -->|写回结果| T
    T -->|计划全部完成| O["reporter<br/>生成带引用报告"]
    O --> END2([END])
```

调度由条件边驱动：`research_team` 每次取出第一个 `execution_res is None` 的步骤，`research` 类型派给 `researcher`，`processing` 类型派给 `coder`，全部执行完转 `reporter`。实现见 [workflow.py](workflow.py#L31-L35)。

## 关键设计

### 1. 双层循环：外层调度 + 内层 ReAct

外层图只负责「下一个该做哪一步」，每个步骤内部的模型—工具多轮循环交给 `create_agent` 子图完成（[workflow.py](workflow.py#L38-L64)）。子图以 `stream_mode="values"` 流式返回状态快照，只读取增量消息做 trace，避免重复打印历史。

递归上限双层兜底：单步子 agent 34 步，整图 28 步。子 agent 触顶后捕获 `GraphRecursionError`，保留已取得的证据继续往下走，而不是整轮失败。

### 2. 计划结构由代码校验，不靠提示词约定

Planner 通过 `with_structured_output(..., method="function_calling")` 返回 Pydantic 模型（[schema.py](schema.py)）。择居模式下额外强制两条不变量（[workflow.py](workflow.py#L111-L114)）：

- 前面所有步骤必须是有类别的取证任务（`salary` / `rent` / `living`）；
- 最后一步必须是 `processing`，即计算必须发生在取证之后。

不合规直接抛 `ValueError`，不把错误计划写进状态。节点被调用时还用 `assert` 声明前置条件，让路由错误尽早暴露。

### 3. AST 白名单沙箱

[python_subset.py](python_subset.py) 把 LLM 生成的代码解析成语法树后逐节点求值，而不是交给 `exec`：

- 只允许字面量、变量、四则运算、比较（含链式比较与 `in` / `not in`）、下标、三元表达式、单层列表推导、白名单函数调用；
- 运算数限界（`1e12`），列表推导长度上限 30，求值节点数上限 2000；
- 只允许「单目标赋值给新变量名」，不能覆盖输入变量。

被拒绝时返回可读的错误类型给模型，让它在下一轮自行改正。

### 4. 可核验证据链

| 环节 | 做法 |
|---|---|
| 编号 | 联网证据按「步骤号-序号」生成 `source_id`；本地档案用 `源文件#行号` 作为 `archive_id` |
| 白名单 | `read_page` 只接受本步骤搜索结果里出现过的 URL，兼容末尾斜杠差异 |
| 原文核对 | 标准化后的引用片段必须能在原文中按空白归一化后匹配，否则整条丢弃（[relocation.py](relocation.py#L141-L143)） |
| 去重 | 同城 + 同类别 + 同来源只计一次，避免重复样本污染中位数 |
| 口径 | 月薪、月租、月生活费统一折算，区间下限大于上限的记录直接拒绝 |

### 5. 本地档案通过 MCP 隔离

[mcp_server.py](mcp_server.py) 用 FastMCP 把 Chroma 查询包装成 stdio 服务。主流程启动子进程时显式移除 `OPENAI_API_KEY` 与 `TAVILY_API_KEY`（[relocation.py](relocation.py#L44-L53)），并给整次调用套 70 秒超时。档案工具失败时只返回异常类型，Researcher 可以自动退回联网工具。

检索策略：先按城市、类别（薪资再加岗位与经验）做元数据过滤；候选数量不超过上限时直接返回，超过时才用 BGE 向量排序。

## 快速开始

需要 Python 3.12。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

复制并填写 `.env`（放在项目根目录）：

```ini
OPENAI_API_KEY=your-key
OPENAI_MODEL=deepseek-chat
OPENAI_BASE_URL=https://api.deepseek.com/v1
OPENAI_EXTRA_BODY={"thinking": {"type": "disabled"}}
TAVILY_API_KEY=your-tavily-key
```

> `OPENAI_BASE_URL` 必须是 OpenAI 兼容端点。使用 DeepSeek 时若不关闭思考模式，`function_calling` 结构化输出会不稳定。

## 使用

```powershell
# 直接给结构化条件（JOB EXPERIENCE 后跟 2~5 座城市）
python main.py --relocation AI算法工程师 应届生 上海 成都 杭州 --output report.md

# 自然语言（由 coordinator 抽取城市、岗位、经验）
python main.py "比较上海和成都应届 AI 算法工程师的月结余"

# 关闭某一条取证通道
python main.py "..." --no-web
python main.py "..." --no-local
```

查看计划与证据结构（停在计算节点前）：

```powershell
python preview.py "比较上海和成都应届 AI 算法工程师的月结余"
```

查询本地档案库：

```powershell
python -m regional_knowledge.local_data --build
python -m regional_knowledge.local_data --query "成都 合租月租" --city 成都 --kind rent --limit 5
```

示例输出见 [relocation-report.md](relocation-report.md)。

## 测试

覆盖沙箱解释器的允许与拒绝语法、择居条件校验、证据标准化去重与原文核对、计划状态合并与条件边路由。测试不依赖网络和模型服务。

```powershell
python -m pytest
```

## 评测

[eval/cases.json](eval/cases.json) 共 23 条用例：16 条择居对比（10 条给定结构化条件、6 条自然语言，覆盖 5 城两两组合与岗位/经验写法变体）、4 条输入边界、1 条无效条件、2 条需要联网的通用调研（默认跳过）。

标准答案由 [data/relocation_sources.json](data/relocation_sources.json) 按 Coder 口径离线计算，判分允许 ±15% 容差，避免表述差异被误判。

| 指标 | 定义 |
|---|---|
| 任务完成率 | 结构化计算结果覆盖全部城市，保守/乐观结余落在标准区间，且结余最高的城市与标准一致 |
| 引用可核验率 | 报告中出现的证据 ID 与 URL 能回溯到本次证据表的比例 |
| 证据覆盖率 | 本次证据表中的资料被报告实际引用的比例 |
| 耗时 / 成本 | 单次运行的墙钟时间与模型 token 总量 |

```powershell
python -m eval.run_eval                   # 默认 24 条，仅用本地档案
python -m eval.run_eval --limit 5         # 先跑少量
python -m eval.run_eval --include-online  # 附带联网用例
```

结果写入 `eval/results/<时间戳>.json`。

### 基线结果

2026-11-25，DeepSeek，默认 21 条用例，原始数据见 [eval/results/final.json](eval/results/final.json)。

| 指标 | 结果 |
|---|---|
| 任务完成率 | **100%**（21/21） |
| 引用可核验率 | **82.6%** |
| 证据覆盖率 | **86.5%** |
| 平均耗时 | 58.0s（单条完整择居约 76s） |
| 平均 token | 29,828（单条完整择居约 39,100） |

16 条择居用例的结构化计算结果全部落在标准答案区间内，两城结余高低判断全部正确。引用质量存在波动：多数用例在 85%~95%，最低一条为 43%，原因是报告列出的部分来源链接与本次证据表的 URL 写法不一致。

N 城扩展验证：重构为 2~5 城对比后新增 5 城用例（上海/深圳/杭州/成都/南京，见 [eval/results/five-city.json](eval/results/five-city.json)），五城结余全部落在标准区间、最高城市判断正确，引用可核验率 88.7%，耗时 108s / 7.4 万 token。

## 数据与知识库

| 数据 | 内容 |
|---|---|
| [data/relocation_sources.json](data/relocation_sources.json) | 37 条公开档案，覆盖上海、深圳、杭州、成都、南京的岗位报价、合租挂牌与生活支出 |
| [data/calibrated_salaries.jsonl](data/calibrated_salaries.jsonl) | 23,662 条地区薪资参考，覆盖 61 城、44 个岗位方向 |
| `regional_knowledge/chroma` | 上述数据对应的两个 Chroma 集合 |
| `regional_knowledge/models/bge-small-zh-v1.5` | 本地向量模型，无需联网 |

公开岗位不足时，查档工具会从地区薪资库补充参考；但最终计算只采用有出处的岗位报价与支出记录，参考数据标注为 `salary_reference` 并在标准化阶段剔除以避免循环引用。

## 目录结构

```
.
├── main.py                  # 命令行入口：解析参数、运行工作流、写出报告
├── workflow.py              # LangGraph 六节点状态图与条件边路由
├── schema.py                # Pydantic 结构化输出模型与图状态定义
├── tools.py                 # 联网工具（Tavily 封装）与受限计算工具
├── python_subset.py         # AST 白名单沙箱解释器
├── relocation.py            # 条件校验、MCP 档案工具、证据标准化
├── llm.py                   # OpenAI 兼容客户端工厂
├── preview.py               # 调试入口：查看计划与证据
├── mcp_server.py            # 本地档案 MCP stdio 服务
├── prompts/                 # 各节点提示词
├── templates/               # 报告模板
├── regional_knowledge/      # Chroma 建库与查询、BGE 模型
├── data/                    # 源数据
├── eval/                    # 评测集与评测脚本
├── tests/                   # pytest 用例
└── docs/                    # 逐步实现笔记
```

## 已知限制

- 择居对比支持 2~5 城；本地档案覆盖 5 城，其余城市依赖联网检索，结果质量受搜索源影响。
- 单机 CLI 形态，尚未提供服务化接口与流式前端。
- 默认评测只覆盖本地档案路径，联网检索尚未纳入基线。

## 文档

- [择居模式说明](Day8-择居教学文档.md)：数据口径、档案结构与逐项设计缘由。
- [逐步实现笔记](docs/Day7-查证与计算.md)：从同步调用到异步 ReAct 的实现过程与调试方法。
