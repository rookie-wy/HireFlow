"""圆桌评测指标纯函数单测（不调用 LLM）。"""
from __future__ import annotations

from eval.metrics import candidate_metrics, hit_at_1, ndcg_at_k, recall_at_k, summarize


def test_ndcg_perfect_and_reversed():
    exp = ["a", "b", "c"]
    assert ndcg_at_k(exp, ["a", "b", "c"], 3) == 1.0
    assert ndcg_at_k(exp, ["c", "b", "a"], 3) < ndcg_at_k(exp, ["b", "a", "c"], 3)
    assert ndcg_at_k([], ["a"]) == 0.0
    assert ndcg_at_k(exp, [], 3) == 0.0


def test_recall_and_hit():
    exp = ["a", "b", "c"]
    assert recall_at_k(exp, ["a", "x", "b"], 3) == round(2 / 3, 4)
    assert hit_at_1(exp, ["a", "c", "b"]) == 1.0
    assert hit_at_1(exp, ["b"]) == 0.0


def test_candidate_metrics_triggered():
    report = {
        "candidate_id": "c1",
        "overall_score": 72.5,
        "recommendation_text": "推荐",
        "discussion": {
            "meta": {
                "rounds": 1,
                "convergence": "converged",
                "devil_advocate_used": True,
                "initial_std": 15.2,
                "final_std": 6.0,
                "initial_scores": {"interviewer": 80, "skill_evaluator": 55, "culture_fit": 70, "stability_analyzer": 60},
                "final_scores": {"interviewer": 78, "skill_evaluator": 62, "culture_fit": 70, "stability_analyzer": 60},
            },
            "turns": [
                {"round": 0, "agent": "devils_advocate", "stance": "advocate", "content": "质疑", "score": None, "score_delta": None},
                {"round": 1, "agent": "interviewer", "stance": "revise", "content": "改分", "score": 78, "score_delta": -2.0},
                {"round": 1, "agent": "skill_evaluator", "stance": "revise", "content": "改分", "score": 62, "score_delta": 7.0},
                {"round": 1, "agent": "culture_fit", "stance": "maintain", "content": "维持", "score": 70, "score_delta": 0.0},
            ],
        },
    }
    m = candidate_metrics(report)
    assert m["triggered"] is True
    assert m["initial_std"] == 15.2 and m["final_std"] == 6.0
    assert m["devil_advocate_used"] is True
    assert m["expert_turns"] == 3 and m["revise_turns"] == 2
    assert m["revise_rate"] == round(2 / 3, 4)
    assert m["mean_abs_delta_revised"] == 4.5
    assert m["mean_abs_agent_delta"] == 3.0


def test_candidate_metrics_no_discussion():
    report = {
        "candidate_id": "c2",
        "overall_score": 60.0,
        "recommendation_text": "",
        "discussion": None,
        "agent_details": [
            {"agent": "interviewer", "score": 60},
            {"agent": "skill_evaluator", "score": 60},
            {"agent": "stability_analyzer", "score": 90},
        ],
    }
    m = candidate_metrics(report)
    assert m["triggered"] is False
    assert m["rounds"] == 0
    assert m["initial_std"] == 0.0
    assert m["revise_rate"] == 0.0


def test_summarize_aggregates():
    rows = [
        {"candidate_id": "a", "triggered": True, "initial_std": 14.0, "final_std": 5.0, "rounds": 1,
         "convergence": "converged", "devil_advocate_used": True, "expert_turns": 4, "revise_turns": 1,
         "revise_rate": 0.25, "mean_abs_delta_revised": 4.0, "mean_abs_agent_delta": 1.0},
        {"candidate_id": "b", "triggered": False, "initial_std": 6.0, "final_std": 6.0, "rounds": 0,
         "convergence": "consensus", "devil_advocate_used": False, "expert_turns": 0, "revise_turns": 0,
         "revise_rate": 0.0, "mean_abs_delta_revised": 0.0, "mean_abs_agent_delta": 0.0},
    ]
    rankings = [{"job_id": "j", "ndcg@3": 0.8, "recall@3": 2 / 3, "hit@1": 1.0}]
    s = summarize(rows, rankings, {"llm_calls": 5, "tokens_prompt": 100, "tokens_completion": 50, "cost_usd": 0.01, "elapsed_seconds": 1.0})
    assert s["candidates"] == 2 and s["triggered"] == 1
    assert s["trigger_rate"] == 0.5
    assert s["mean_initial_std_triggered"] == 14.0
    assert s["revise_rate"] == 0.25
    assert s["convergence_dist"] == {"converged": 1}
    assert s["ranking_mean_ndcg@3"] == 0.8
