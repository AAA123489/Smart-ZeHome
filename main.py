"""运行通用或城市择居 Deep Research。"""  # 模块说明：命令行入口
import argparse  # 解析命令行参数
import asyncio  # 运行异步主流程
from pathlib import Path  # 处理输出文件路径与 .env 位置
import sys  # 调整标准输出 / 错误输出编码

from dotenv import load_dotenv  # 从 .env 加载环境变量

from llm import create_model  # 创建模型客户端
from relocation import RelocationRequest  # 命令行显式给出择居条件时用它校验
from tools import TavilyWeb  # 创建联网工具
from workflow import build_graph  # 构建研究工作流


def main():  # 同步入口：解析参数、跑流程、输出结果
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("question", nargs="?")
    parser.add_argument("--relocation", nargs="+", metavar="JOB EXPERIENCE CITY",
                        help="岗位、经验和 2 到 5 座城市，例如：--relocation AI算法工程师 应届生 上海 成都 杭州")
    parser.add_argument("--no-web", action="store_true", help="关闭网页检索。")
    parser.add_argument("--no-local", action="store_true", help="关闭本地知识库检索。")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not (args.question or args.relocation):
        parser.error("请输入研究问题或使用 --relocation。")
    try:  # 捕获配置类错误
        request = None
        # 显式参数可直接构成请求，只有自然语言时由 Coordinator 提取。
        if args.relocation:
            if len(args.relocation) < 4:
                parser.error("--relocation 需要 JOB、EXPERIENCE 和至少两座城市。")
            job, experience, *cities = args.relocation
            request = RelocationRequest(cities=cities, job=job, experience=experience)
        # 前面已保证原话与 --relocation 至少给了一个。
        if args.question:
            question = args.question
        else:
            assert request is not None  # 没有原话时，条件必然来自 --relocation
            question = f"比较{'、'.join(request.cities)}的择居条件。"
        result = asyncio.run(run(question, request=request,
                                 enable_web=not args.no_web, enable_local=not args.no_local))
    except ValueError as exc:  # 环境变量缺失等配置错误
        parser.exit(2, f"{exc}\n")  # 打印错误并以退出码 2 结束
    if args.output:  # 指定了输出文件
        args.output.write_text(result["final_report"] + "\n", encoding="utf-8")  # 把报告写入文件
    print("\n" + result["final_report"])  # 同时打印到控制台


async def run(question, request=None, trace=print, *, enable_web=True, enable_local=True, plan=None):  # 异步核心流程：装配图并运行
    # 从同目录读配置。request 用于构图，question 是运行时的初始状态。plan 用于复用已确认/编辑过的计划。
    load_dotenv(Path(__file__).with_name(".env"))  # 加载与本文件同目录的 .env
    web = TavilyWeb() if enable_web else None  # 关闭网页检索时不创建客户端
    graph = build_graph(create_model(), web, request=request, trace=trace, enable_local=enable_local, preset_plan=plan)  # 组装图：模型 + 检索开关 + 可选择居范围 + 可选计划
    return await graph.ainvoke({"question": question}, config={"recursion_limit": 28})  # 以初始状态运行，限制整图递归步数


if __name__ == "__main__":  # 仅在直接运行脚本时执行
    # stdout/stderr 可能是 None（pythonw）或被替换成没有 reconfigure 的对象，
    # 用 getattr 取方法既能避开 TextIO 的类型告警，也能避免直接调用时崩溃。
    for stream in (sys.stdout, sys.stderr):  # 分别处理标准输出和错误输出
        reconfigure = getattr(stream, "reconfigure", None)  # 有方法才取到，否则为 None
        if reconfigure is not None:  # 确实有 reconfigure 才调用
            reconfigure(encoding="utf-8")  # 强制 UTF-8，避免中文乱码
    main()  # 进入主流程
