"""运行评测集，统计任务完成率、引用可核验率、耗时与 token 成本。"""
import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from langchain_core.callbacks import UsageMetadataCallbackHandler

from llm import create_model
from relocation import RelocationRequest
from schema import StepType
from tools import TavilyWeb
from workflow import build_graph

ROOT = Path(__file__).resolve().parents[1]
CASES = Path(__file__).with_name("cases.json")
RESULTS = Path(__file__).with_name("results")

ID_RE = re.compile(r"\b\d+-\d+\b")
URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"'，。；]+")


def city_key(name):
    return (name or "").strip().removesuffix("市")


def normalize_url(url):
    return (url or "").rstrip("/").split("#")[0]


def evidence_rows(state):
    """收集计划里所有步骤写回的证据。"""
    plan = state.get("current_plan")
    rows = []
    if plan is not None:
        for step in plan.steps:
            rows.extend((step.execution_res or {}).get("evidence") or [])
    return rows


def coder_value(state):
    """取最后一个计算步骤写回的结构化结果。"""
    plan = state.get("current_plan")
    if plan is None:
        return None
    values = [
        step.execution_res.get("value")
        for step in plan.steps
        if step.step_type == StepType.PROCESSING and step.execution_res
    ]
    return values[-1] if values else None


def citation_stats(report, evidence):
    """precision：报告引用能回溯到证据的比例；coverage：证据被引用的比例。"""
    found_ids = set(ID_RE.findall(report))
    found_urls = {normalize_url(url) for url in URL_RE.findall(report)}
    id_set = {row.get("id") for row in evidence if row.get("id")}
    url_set = {normalize_url(row.get("url")) for row in evidence if row.get("url")}
    refs = len(found_ids) + len(found_urls)
    verified = len(found_ids & id_set) + len(found_urls & url_set)
    covered = sum(
        1
        for row in evidence
        if row.get("id") in found_ids or normalize_url(row.get("url")) in found_urls
    )
    return {
        "refs": refs,
        "verified": verified,
        "evidence": len(evidence),
        "covered": covered,
    }


def score(case, state):
    expected = case["expected"]
    report = (state.get("final_report") or "").strip()

    if expected["mode"] == "reply":
        return report == expected["equals"], {"report": report}

    if expected["mode"] == "clarify":
        # 同城等无效条件应停在 coordinator，不生成计划。
        return bool(report) and "current_plan" not in state, {"report": report}

    if expected["mode"] == "report":
        checks = [any(alt in report for alt in group) for group in expected["checks"]]
        return all(checks), {"checks": checks}

    value = coder_value(state)
    rows = {}
    if isinstance(value, list):
        for row in value:
            if isinstance(row, dict) and row.get("city"):
                rows[city_key(row["city"])] = row
    elif isinstance(value, dict) and value.get("city"):
        rows[city_key(value["city"])] = value

    per_city = {}
    for city, ranges in expected["values"].items():
        row = rows.get(city_key(city))
        ok = row is not None
        for key, (low, high) in ranges.items():
            number = row.get(key) if row else None
            ok = ok and isinstance(number, (int, float)) and low <= number <= high
        per_city[city] = ok

    higher_ok = True
    if expected.get("higher"):
        margins = {
            city: row.get("conservative")
            for city, row in rows.items()
            if isinstance(row.get("conservative"), (int, float))
        }
        higher_ok = bool(margins) and max(margins, key=margins.get) == city_key(expected["higher"])

    passed = bool(report) and all(per_city.values()) and higher_ok
    return passed, {"per_city": per_city, "higher_ok": higher_ok, "value": value}


def token_totals(handler):
    totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    for usage in handler.usage_metadata.values():
        for key in totals:
            totals[key] += usage.get(key, 0)
    return totals


async def run_case(case, handler):
    request = RelocationRequest(**case["request"]) if case.get("request") else None
    web = TavilyWeb() if case.get("online") else None
    graph = build_graph(
        create_model(),
        web,
        trace=lambda *_: None,
        request=request,
        enable_local=True,
    )
    return await graph.ainvoke(
        {"question": case["question"]},
        config={"recursion_limit": 28, "callbacks": [handler]},
    )


async def run_case_with_retry(case, handler, retries):
    """网络抖动会让单条整体失败，重试避免把瞬时故障计入完成率。"""
    last = None
    for attempt in range(retries + 1):
        try:
            return await run_case(case, handler)
        except Exception as exc:
            last = exc
            if attempt >= retries:
                raise
            print(f"    重试 {case['id']}（第 {attempt + 1} 次）：{type(exc).__name__}")
            await asyncio.sleep(2 * (attempt + 1))
    raise last


async def evaluate(cases, output, retries=2):
    results = []
    for index, case in enumerate(cases, 1):
        handler = UsageMetadataCallbackHandler()
        started = time.perf_counter()
        try:
            state = await run_case_with_retry(case, handler, retries)
            elapsed = time.perf_counter() - started
            passed, detail = score(case, state)
            report = state.get("final_report") or ""
            cite = citation_stats(report, evidence_rows(state))
            usage = token_totals(handler)
            error = ""
        except Exception as exc:  # 单条失败不中断整轮评测
            elapsed = time.perf_counter() - started
            passed, detail = False, {}
            cite = {"refs": 0, "verified": 0, "evidence": 0, "covered": 0}
            usage = token_totals(handler)
            error = f"{type(exc).__name__}: {exc}"

        result = {
            "id": case["id"],
            "kind": case["kind"],
            "passed": passed,
            "seconds": round(elapsed, 2),
            "tokens": usage,
            "citation": cite,
            "detail": detail,
            "error": error,
        }
        results.append(result)
        flag = "PASS" if passed else "FAIL"
        print(f"[{index:02d}/{len(cases)}] {flag} {case['id']:<22} {elapsed:6.1f}s {usage['total_tokens']:>7} tok {error}")

    summary = summarize(results)
    payload = {"summary": summary, "results": results}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def summarize(results):
    total = len(results)
    passed = sum(1 for row in results if row["passed"])
    refs = sum(row["citation"]["refs"] for row in results)
    verified = sum(row["citation"]["verified"] for row in results)
    evidence = sum(row["citation"]["evidence"] for row in results)
    covered = sum(row["citation"]["covered"] for row in results)
    seconds = sum(row["seconds"] for row in results)
    tokens = sum(row["tokens"]["total_tokens"] for row in results)
    return {
        "cases": total,
        "passed": passed,
        "completion_rate": round(passed / total, 4) if total else 0,
        "citation_precision": round(verified / refs, 4) if refs else None,
        "citation_coverage": round(covered / evidence, 4) if evidence else None,
        "avg_seconds": round(seconds / total, 2) if total else 0,
        "total_tokens": tokens,
        "avg_tokens": round(tokens / total, 1) if total else 0,
    }


def print_summary(summary):
    print("\n" + "=" * 56)
    print(f"用例数        {summary['cases']}")
    print(f"任务完成率    {summary['completion_rate'] * 100:.1f}%  ({summary['passed']}/{summary['cases']})")
    precision = summary["citation_precision"]
    coverage = summary["citation_coverage"]
    print(f"引用可核验率  {'—' if precision is None else f'{precision * 100:.1f}%'}")
    print(f"证据覆盖率    {'—' if coverage is None else f'{coverage * 100:.1f}%'}")
    print(f"平均耗时      {summary['avg_seconds']:.1f}s")
    print(f"平均 token    {summary['avg_tokens']:.0f}")
    print("=" * 56)


def main():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", help="只跑指定用例，逗号分隔。")
    parser.add_argument("--limit", type=int, help="最多跑前 N 条。")
    parser.add_argument("--include-online", action="store_true", help="包含需要联网搜索的用例。")
    parser.add_argument("--retries", type=int, default=2, help="单条失败后的重试次数。")
    parser.add_argument("--output", type=Path, help="结果 JSON 路径。")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    if not args.include_online:
        cases = [case for case in cases if not case.get("online")]
    if args.ids:
        wanted = {item.strip() for item in args.ids.split(",") if item.strip()}
        cases = [case for case in cases if case["id"] in wanted]
    if args.limit:
        cases = cases[: args.limit]
    if not cases:
        parser.error("没有匹配的用例。")

    output = args.output or RESULTS / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
    payload = asyncio.run(evaluate(cases, output, retries=args.retries))
    print_summary(payload["summary"])
    print(f"结果已写入 {output}")


if __name__ == "__main__":
    main()
