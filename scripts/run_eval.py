"""评测入口 — 把「感觉还行」变成「工具选择准确率 xx%」。

用法:

    python scripts/run_eval.py                    # 契约校验（离线，CI 默认跑这个）
    python scripts/run_eval.py --mode live        # 真跑 Agent，输出准确率
    python scripts/run_eval.py --mode live --limit 10
    python scripts/run_eval.py --mode live --include-context

契约模式不需要 API Key、不联网，检查评测集本身是否合法（工具名/字段名拼错、
id 重复、期望工具不在注册表里）。live 模式逐条跑真实 Agent，比对工具序列。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.app.services.eval_harness import (  # noqa: E402
    DEFAULT_GOLDEN,
    aggregate,
    format_table,
    load_golden,
    score_tool_selection,
    validate_contract,
)
from backend.app.services.tools import TOOL_MAP  # noqa: E402


def run_contract(golden: Path) -> int:
    samples = load_golden(golden)
    errors = validate_contract(samples, tool_names=list(TOOL_MAP))

    print(f"评测集: {golden}")
    print(f"样本数: {len(samples)}")
    print(f"工具注册表: {len(TOOL_MAP)} 个")

    if errors:
        print(f"\n✗ 契约校验失败，{len(errors)} 处问题:")
        for err in errors:
            print(f"  - {err}")
        return 1

    categories: dict[str, int] = {}
    for sample in samples:
        category = sample.get("category", "未分类")
        categories[category] = categories.get(category, 0) + 1

    print("\n✓ 契约校验通过")
    print("样本分布:")
    for name, count in sorted(categories.items(), key=lambda kv: -kv[1]):
        print(f"  {name:<10}{count:>3} 条")
    return 0


async def _score_one(sample: dict) -> dict:
    from backend.app.services.agent import analyze

    try:
        result = await analyze(sample["query"], previous_question=sample.get("previous_question"))
        actual = result.get("tools_used") or []
    except Exception as exc:  # noqa: BLE001 - one bad sample must not abort the run
        return {
            "id": sample["id"],
            "query": sample["query"],
            "expected": sample["expected_tools"],
            "actual": [],
            "error": str(exc),
            "coverage": 0.0,
            "missing": list(sample["expected_tools"]),
            "extra": [],
            "order_ok": False,
        }

    score = score_tool_selection(sample["expected_tools"], actual)
    return {
        "id": sample["id"],
        "query": sample["query"],
        "category": sample.get("category", ""),
        "expected": sample["expected_tools"],
        "actual": actual,
        **score,
    }


async def run_live(
    golden: Path,
    limit: int | None,
    include_context: bool,
    out: Path,
    only: str | None = None,
) -> int:
    from backend.app.services.llm import load_config

    if load_config() is None:
        print("✗ 未配置 LLM API Key（LLM_PROVIDER / DEEPSEEK_API_KEY），live 模式无法运行。")
        print("  离线校验请用默认的 --mode contract。")
        return 2

    samples = load_golden(golden)
    errors = validate_contract(samples, tool_names=list(TOOL_MAP))
    if errors:
        print(f"✗ 评测集本身不合法，先修数据再跑：{errors[0]}")
        return 1

    if not include_context:
        skipped = [s for s in samples if s.get("needs_context")]
        samples = [s for s in samples if not s.get("needs_context")]
        if skipped:
            print(f"跳过 {len(skipped)} 条追问样本（用 --include-context 加载预置的上轮问题）")

    if limit:
        samples = samples[:limit]

    if only:
        wanted = {token.strip() for token in only.split(",") if token.strip()}
        unknown = wanted - {s_sample.get("id") for s_sample in samples}
        if unknown:
            print(f"✗ --only 里有不存在的 id：{sorted(unknown)}")
            return 1
        samples = [s_sample for s_sample in samples if s_sample.get("id") in wanted]

    print(f"开始评测 {len(samples)} 条…\n")
    results = []
    for i, sample in enumerate(samples, 1):
        print(f"  [{i}/{len(samples)}] {sample['id']}", flush=True)
        results.append(await _score_one(sample))

    summary = aggregate(results)
    from backend.app.services import observability

    metrics = observability.snapshot()["totals"]
    report = {
        "golden": str(golden),
        "model_mode": "live",
        "summary": summary,
        "agent_metrics": metrics,
        "results": results,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + format_table(results))
    print("\n汇总:")
    print(f"  平均覆盖率      {summary['avg_coverage']:.1%}")
    print(f"  完整召回率      {summary['full_recall_rate']:.1%}  (期望工具全部调用到的样本占比)")
    print(f"  顺序正确率      {summary['order_ok_rate']:.1%}")
    print(f"  平均多余调用    {summary['avg_extra']}")
    print(f"  平均漏调用      {summary['avg_missing']}")
    print(f"  平均重复调用    {summary['avg_duplicated']}  (同一工具被调多次)")
    if metrics.get("tool_deduped"):
        print(f"  本轮拦截重复调用 {metrics['tool_deduped']} 次（同轮同参数去重）")
    if summary["errors"]:
        print(f"  异常样本        {summary['errors']}")
    print(f"\n报告已写入 {out}")

    return 0 if summary["full_recall_rate"] >= 0.85 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="A 股投研 Agent 评测")
    parser.add_argument("--mode", choices=["contract", "live"], default="contract")
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条")
    parser.add_argument(
        "--only",
        default=None,
        help="只跑指定 id（逗号分隔），用于改动后定点回归，如 --only fin-002,fin-007",
    )
    parser.add_argument(
        "--include-context",
        action="store_true",
        help="连追问样本一起跑（提供预置的上轮问题，仅对本轮调用模型）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=PROJECT_ROOT / "eval" / "report.json",
        help="live 模式报告输出路径",
    )
    args = parser.parse_args()

    if args.mode == "contract":
        return run_contract(args.golden)
    return asyncio.run(
        run_live(args.golden, args.limit, args.include_context, args.out, args.only)
    )


if __name__ == "__main__":
    raise SystemExit(main())
