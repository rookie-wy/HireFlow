"""圆桌精筛评测的纯指标计算（不依赖 LLM，可离线单测）。

输入是 `OverallReport.model_dump()` 的字典与岗位期望排序，输出结构化指标。
"""
from __future__ import annotations

from typing import Dict, List, Optional


def ndcg_at_k(expected: List[str], predicted: List[str], k: int = 3) -> float:
    """NDCG@k：期望排序前 k 个按名次给相关性（第 1 名 k 分，第 k 名 1 分），其余 0。"""
    if k <= 0 or not expected:
        return 0.0
    rel = {cid: float(k - i) for i, cid in enumerate(expected[:k])}
    dcg = 0.0
    for i, cid in enumerate(predicted[:k]):
        dcg += rel.get(cid, 0.0) / _log2(i + 2)
    ideal = sum(v / _log2(i + 2) for i, v in enumerate(sorted(rel.values(), reverse=True)))
    return round(dcg / ideal, 4) if ideal > 0 else 0.0


def recall_at_k(expected: List[str], predicted: List[str], k: int = 3) -> float:
    exp, pred = set(expected[:k]), set(predicted[:k])
    if not exp:
        return 0.0
    return round(len(exp & pred) / len(exp), 4)


def hit_at_1(expected: List[str], predicted: List[str]) -> float:
    return 1.0 if expected and predicted and expected[0] == predicted[0] else 0.0


def candidate_metrics(report: Dict) -> Dict:
    """从单份 OverallReport 抽取圆桌协议指标。"""
    disc = report.get("discussion")
    triggered = bool(disc)
    out: Dict = {
        "candidate_id": report.get("candidate_id", ""),
        "overall_score": float(report.get("overall_score") or 0.0),
        "triggered": triggered,
        "initial_std": None,
        "final_std": None,
        "rounds": 0,
        "convergence": "consensus",
        "devil_advocate_used": False,
        "expert_turns": 0,
        "revise_turns": 0,
        "revise_rate": 0.0,
        "mean_abs_delta_revised": 0.0,
        "mean_abs_agent_delta": 0.0,
        "recommendation_chars": len(str(report.get("recommendation_text") or "")),
        "turns": [],
    }
    if not triggered:
        # 未触发讨论：标准差由 agent_details 直接算
        scores = [float(a.get("score") or 0.0) for a in (report.get("agent_details") or [])
                  if a.get("agent") != "stability_analyzer"]
        out["final_std"] = round(_pstdev(scores), 2) if scores else 0.0
        out["initial_std"] = out["final_std"]
        return out

    meta = disc.get("meta") or {}
    turns = disc.get("turns") or []
    expert_turns = [t for t in turns if t.get("agent") != "devils_advocate"]
    revise_turns = [t for t in expert_turns if t.get("stance") == "revise"]
    deltas = [abs(float(t.get("score_delta") or 0.0)) for t in revise_turns]
    initial = {str(k): float(v) for k, v in (meta.get("initial_scores") or {}).items()}
    final = {str(k): float(v) for k, v in (meta.get("final_scores") or {}).items()}
    spoke = {t.get("agent") for t in expert_turns}
    agent_deltas = [abs(final.get(a, initial[a]) - initial[a]) for a in spoke if a in initial and a in final]
    out.update({
        "initial_std": round(float(meta.get("initial_std") or 0.0), 2),
        "final_std": round(float(meta.get("final_std") or 0.0), 2),
        "rounds": int(meta.get("rounds") or 0),
        "convergence": str(meta.get("convergence") or "consensus"),
        "devil_advocate_used": bool(meta.get("devil_advocate_used")),
        "expert_turns": len(expert_turns),
        "revise_turns": len(revise_turns),
        "revise_rate": round(len(revise_turns) / len(expert_turns), 4) if expert_turns else 0.0,
        "mean_abs_delta_revised": round(sum(deltas) / len(deltas), 2) if deltas else 0.0,
        "mean_abs_agent_delta": round(sum(agent_deltas) / len(agent_deltas), 2) if agent_deltas else 0.0,
        "turns": [
            {
                "round": t.get("round"), "agent": t.get("agent"), "stance": t.get("stance"),
                "score": t.get("score"), "score_delta": t.get("score_delta"),
                "content": str(t.get("content") or "")[:200],
            }
            for t in turns
        ],
    })
    return out


def summarize(rows: List[Dict], rankings: List[Dict], totals: Dict) -> Dict:
    """汇总候选指标 + 排序指标 + 成本。"""
    n = len(rows)
    triggered = [r for r in rows if r["triggered"]]
    revise_total = sum(r["expert_turns"] for r in triggered)
    revise_turns = sum(r["revise_turns"] for r in triggered)
    conv: Dict[str, int] = {}
    for r in triggered:
        conv[r["convergence"]] = conv.get(r["convergence"], 0) + 1
    rounds_dist: Dict[str, int] = {}
    for r in triggered:
        rounds_dist[str(r["rounds"])] = rounds_dist.get(str(r["rounds"]), 0) + 1
    return {
        "candidates": n,
        "triggered": len(triggered),
        "trigger_rate": round(len(triggered) / n, 4) if n else 0.0,
        "mean_initial_std_triggered": _mean([r["initial_std"] for r in triggered]),
        "mean_final_std_triggered": _mean([r["final_std"] for r in triggered]),
        "mean_rounds_triggered": _mean([r["rounds"] for r in triggered]),
        "convergence_dist": conv,
        "rounds_dist": rounds_dist,
        "devil_advocate_used": sum(1 for r in triggered if r["devil_advocate_used"]),
        "expert_turns": revise_total,
        "revise_turns": revise_turns,
        "revise_rate": round(revise_turns / revise_total, 4) if revise_total else 0.0,
        "mean_abs_delta_revised": _mean([r["mean_abs_delta_revised"] for r in triggered if r["revise_turns"]]),
        "mean_abs_agent_delta_triggered": _mean([r["mean_abs_agent_delta"] for r in triggered]),
        "ranking": rankings,
        "ranking_mean_ndcg@3": _mean([r.get("ndcg@3", 0.0) for r in rankings]),
        "ranking_mean_recall@3": _mean([r.get("recall@3", 0.0) for r in rankings]),
        "ranking_hit@1_rate": _mean([r.get("hit@1", 0.0) for r in rankings]),
        "totals": totals,
    }


def _mean(values: List[Optional[float]]) -> float:
    vals = [float(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), 3) if vals else 0.0


def _log2(x: float) -> float:
    import math

    return math.log2(x) if x > 0 else 1.0


def _pstdev(values: List[float]) -> float:
    import statistics

    return statistics.pstdev(values) if values else 0.0
