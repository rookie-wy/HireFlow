"""圆桌精筛协议评测运行器（真实 LLM）。

直接调用 `FineScreeningEngine.screen_candidates`（精筛链路：独立评估 → 分歧检测 →
圆桌讨论 → 仲裁 → 推荐语），不依赖 Chroma/Go 网关，可在 agent 目录独立运行：

    .venv/Scripts/python.exe eval/run_eval.py                 # 全量
    .venv/Scripts/python.exe eval/run_eval.py --limit 3       # 每岗位只跑前 3 份
    .venv/Scripts/python.exe eval/run_eval.py --job job_be_go # 只评某个岗位

产出 JSON 报告（默认 eval/results/roundtable_eval.json）并打印摘要表。
指标：圆桌触发率、初始/收敛后标准差、轮次与收敛分布、辩论改分率与改分幅度、
魔鬼代言人使用次数、仲裁分变化、Top-K 排序指标（NDCG@3 / Recall@3 / Hit@1）、token 与成本。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

AGENT_ROOT = Path(__file__).resolve().parent.parent
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from eval.metrics import candidate_metrics, hit_at_1, ndcg_at_k, recall_at_k, summarize  # noqa: E402


def _load_dataset(path: Path) -> Dict:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


async def _run_job(engine, job: Dict, limit: int) -> Dict:
    candidates = job.get("candidates") or []
    if limit > 0:
        candidates = candidates[:limit]
    payload = {
        "job_id": job["job_id"],
        "title": job.get("title", ""),
        "jd_json": job.get("jd_json") or {},
        "weights_override": job.get("weights_override"),
    }
    t0 = time.perf_counter()
    reports, usages = await engine.screen_candidates(payload, candidates, on_event=None)
    elapsed = time.perf_counter() - t0

    rows = [candidate_metrics(r.model_dump()) for r in reports]
    predicted = [r.candidate_id for r in sorted(reports, key=lambda r: r.overall_score, reverse=True)]
    expected = list(job.get("expected_order") or [])
    ranking = {
        "job_id": job["job_id"],
        "title": job.get("title", ""),
        "n": len(reports),
        "predicted_order": predicted,
        "expected_order": expected,
        "hit@1": hit_at_1(expected, predicted),
        "recall@3": recall_at_k(expected, predicted, 3),
        "ndcg@3": ndcg_at_k(expected, predicted, 3),
    }
    tokens_prompt = sum(u.tokens_prompt for u in usages if u is not None)
    tokens_completion = sum(u.tokens_completion for u in usages if u is not None)
    cost = sum(u.cost for u in usages if u is not None)
    return {
        "job": ranking,
        "rows": rows,
        "usage": {
            "llm_calls": sum(1 for u in usages if u is not None),
            "tokens_prompt": tokens_prompt,
            "tokens_completion": tokens_completion,
            "cost_usd": round(cost, 6),
            "elapsed_seconds": round(elapsed, 2),
        },
    }


def _print_summary(summary: Dict) -> None:
    print("\n=== HireFlow 圆桌精筛评测摘要 ===")
    print(f"候选人 {summary['candidates']} 人 | 触发圆桌 {summary['triggered']} 人 | 触发率 {summary['trigger_rate']:.1%}")
    print(f"触发样本：初始 std 均值 {summary['mean_initial_std_triggered']} → 收敛后 std 均值 {summary['mean_final_std_triggered']}")
    print(f"平均轮次 {summary['mean_rounds_triggered']} | 收敛分布 {summary['convergence_dist']} | 魔鬼代言人使用 {summary['devil_advocate_used']} 次")
    print(f"专家发言 {summary['expert_turns']} 次，其中改分 {summary['revise_turns']} 次（改分率 {summary['revise_rate']:.1%}），"
          f"改分幅度均值 {summary['mean_abs_delta_revised']}")
    print(f"触发样本专家分数平均绝对变化 {summary['mean_abs_agent_delta_triggered']}")
    print(f"排序：NDCG@3 {summary['ranking_mean_ndcg@3']} | Recall@3 {summary['ranking_mean_recall@3']} | Hit@1 {summary['ranking_hit@1_rate']:.1%}")
    t = summary["totals"]
    print(f"LLM 调用 {t['llm_calls']} 次 | tokens {t['tokens_prompt']}+{t['tokens_completion']} | 成本 ${t['cost_usd']} | 耗时 {t['elapsed_seconds']}s")


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HireFlow 圆桌精筛协议评测")
    ap.add_argument("--dataset", default=str(Path(__file__).parent / "dataset.json"))
    ap.add_argument("--out", default=str(Path(__file__).parent / "results" / "roundtable_eval.json"))
    ap.add_argument("--limit", type=int, default=0, help="每个岗位最多评测的候选人数（0=不限）")
    ap.add_argument("--job", default="", help="只评测指定 job_id（逗号分隔可多个）")
    ap.add_argument("--std-threshold", type=float, default=None,
                    help="临时覆盖分歧阈值 DEBATE_STD_THRESHOLD（灵敏度实验用，不改变仓库默认值）")
    ap.add_argument("--devil-threshold", type=float, default=None,
                    help="临时覆盖魔鬼代言人阈值 DEVILS_ADVOCATE_THRESHOLD")
    args = ap.parse_args(argv)

    # 环境变量优先于 .env（pydantic-settings 默认优先级），且须在导入 app 配置前写入
    if args.std_threshold is not None:
        os.environ["DEBATE_STD_THRESHOLD"] = str(args.std_threshold)
    if args.devil_threshold is not None:
        os.environ["DEVILS_ADVOCATE_THRESHOLD"] = str(args.devil_threshold)

    from app.agents.engine import FineScreeningEngine
    from app.core.config import get_settings

    settings = get_settings()
    if not settings.llm_api_key:
        print("ERROR: 未配置 LLM_API_KEY（请在 agent/.env 中设置后再运行实时评测）。", file=sys.stderr)
        return 2

    dataset = _load_dataset(Path(args.dataset))
    jobs = dataset.get("jobs") or []
    only = {j.strip() for j in args.job.split(",") if j.strip()}
    if only:
        jobs = [j for j in jobs if j.get("job_id") in only]
    if not jobs:
        print("ERROR: 数据集为空或没有匹配的岗位。", file=sys.stderr)
        return 2

    engine = FineScreeningEngine()
    started = time.perf_counter()
    job_results: List[Dict] = []
    all_rows: List[Dict] = []
    for job in jobs:
        print(f"[eval] job={job['job_id']} ({job.get('title', '')}) ...", flush=True)
        result = asyncio.run(_run_job(engine, job, args.limit))
        job_results.append(result)
        all_rows.extend(result["rows"])
        j = result["job"]
        print(f"[eval] done: predicted={j['predicted_order']} expected={j['expected_order']} "
              f"ndcg@3={j['ndcg@3']} ({result['usage']['elapsed_seconds']}s, "
              f"{result['usage']['llm_calls']} calls)", flush=True)

    totals = {
        "llm_calls": sum(jr["usage"]["llm_calls"] for jr in job_results),
        "tokens_prompt": sum(jr["usage"]["tokens_prompt"] for jr in job_results),
        "tokens_completion": sum(jr["usage"]["tokens_completion"] for jr in job_results),
        "cost_usd": round(sum(jr["usage"]["cost_usd"] for jr in job_results), 6),
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }
    summary = summarize(all_rows, [jr["job"] for jr in job_results], totals)
    payload = {
        "meta": {
            "dataset": dataset.get("meta", {}),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "llm_model": settings.llm_model,
            "debate": {
                "std_threshold": settings.debate_std_threshold,
                "max_rounds": settings.debate_max_rounds,
                "score_delta": settings.debate_score_delta,
                "devils_advocate_threshold": settings.devils_advocate_threshold,
            },
        },
        "summary": summary,
        "jobs": job_results,
        "candidates": all_rows,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _print_summary(summary)
    print(f"\n报告已写入: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
