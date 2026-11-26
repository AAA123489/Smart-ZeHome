import argparse
import asyncio
from pathlib import Path

from dotenv import load_dotenv

from llm import create_model
from tools import TavilyWeb
from workflow import build_graph


async def inspect(question, *, enable_web=True, enable_local=True):
    load_dotenv(Path(__file__).with_name(".env"))
    web = TavilyWeb() if enable_web else None
    graph = build_graph(create_model(), web, enable_local=enable_local)
    state = await graph.ainvoke({"question": question}, interrupt_after=["coder"],
                                config={"recursion_limit": 28})
    if "current_plan" not in state:
        print("直接回复", state["final_report"])
        return
    print("研究范围", state.get("relocation_request"))
    print("计划", state["current_plan"].model_dump_json(indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("question")
    parser.add_argument("--no-web", action="store_true", help="关闭网页检索。")
    parser.add_argument("--no-local", action="store_true", help="关闭本地知识库检索。")
    args = parser.parse_args()
    asyncio.run(inspect(args.question, enable_web=not args.no_web, enable_local=not args.no_local))
