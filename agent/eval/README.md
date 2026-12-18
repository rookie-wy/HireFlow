# 圆桌精筛评测（HireFlow Agent）

对 **精筛链路**（独立评估 → 分歧检测 → 圆桌讨论 → 加权仲裁 → 推荐语）做可复现的效果与成本观测。
直接调用 `app.agents.engine.FineScreeningEngine.screen_candidates`，不依赖 Chroma / Go 网关，真实调用 DeepSeek。

## 运行

```bash
cd agent
.venv/Scripts/python.exe eval/run_eval.py                    # 默认阈值（σ>12）
.venv/Scripts/python.exe eval/run_eval.py --std-threshold 5  # 灵敏度：降低圆桌触发阈值
.venv/Scripts/python.exe eval/run_eval.py --std-threshold 5 --devil-threshold 70
.venv/Scripts/python.exe eval/run_eval.py --limit 3 --job job_be_go   # 子集
```

- 需要 `agent/.env` 中配置 `LLM_API_KEY`（DeepSeek）。
- 指标纯函数在 `eval/metrics.py`，离线单测：`pytest tests/test_eval_metrics.py`。
- 输出：`eval/results/*.json`（`summary` + 每岗位排序 + 每候选人逐轮发言）。

## 评测集

`eval/dataset.json`：2 个岗位（Go 后端 tech / 技术负责人 management）× 5 份**虚构**简历（人名、公司、经历均为构造）；
`expected_order` 为作者按 JD 人工给出的期望排序，**不是真实 HR 标注**，仅用于排序回归与协议观测。

| 岗位 | 类别 | 候选人数 | 设计意图 |
|---|---|---|---|
| 高级后端工程师（Go） | tech | 5 | 强匹配 / 转语言 / 初级 / 资深但近 2 年偏管理（稳定性低分→天然分歧）/ 描述空洞但技能堆砌 |
| 技术团队负责人（管理岗） | management | 5 | 成熟管理者 / 管理年限短的强技术 / 小团队 CTO / 无研发背景 PM / 套话型副总 |

## 指标

| 指标 | 含义 |
|---|---|
| `trigger_rate` | 专家标准差 σ > 阈值而触发圆桌的比例 |
| `mean_initial_std_triggered` → `mean_final_std_triggered` | 触发样本讨论前/后的专家分歧 |
| `revise_rate` | 圆桌发言中 `stance=revise` 的比例（专家是否真的改分） |
| `mean_abs_delta_revised` | 改分样本的平均绝对改分幅度 |
| `mean_abs_agent_delta_triggered` | 触发样本中每位专家分数相对初始的变化均值 |
| `devil_advocate_used` | 全员高分（min ≥ 阈值）时注入魔鬼代言人的次数 |
| `ndcg@3` / `recall@3` / `hit@1` | 仲裁后 `overall_score` 排序 vs 人工期望排序 |
| `totals` | LLM 调用数、prompt/completion tokens、成本（USD）、耗时 |

## 实测结果（2026-12-18，deepseek-chat，温度非 0 有采样波动，以下为各次运行原始记录）

| 运行 | σ 阈值 / 魔鬼阈值 | 触发圆桌 | 专家发言 / 改分 | 初始 std → 最终 std | NDCG@3 | Recall@3 | Hit@1 | 调用 | 成本 | 耗时 |
|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|
| `roundtable_eval.json` | 12 / 80（默认） | 0 / 10 | 0 / 0 | — | 0.986 | 1.000 | 100% | 40 | $0.0117 | 21.0s |
| `roundtable_eval_std5.json` | 5 / 80 | 2 / 10 | 12 / 1 (8.3%) | 7.54 → 7.07 | 0.909 | 1.000 | 50% | 52 | $0.0141 | 33.5s |
| `roundtable_eval_std5_devil70.json` | 5 / 70 | 1 / 10 | 3 / 2 (66.7%) | 7.54 → 4.71 | 0.909 | 1.000 | 50% | 44 | $0.0125 | 27.7s |

`Hit@1 50%` 只出现在 σ=5 的两次运行：技术负责人岗预测第 1 与期望第 1 一致（NDCG@3=1.0）；Go 岗把 `be_go_04` 排到了第 1（期望 `be_go_01` 第 1、`be_go_04` 第 3），该岗 NDCG@3 降到 0.8175。默认阈值运行里同一岗位为 `be_go_01 > be_go_04 > be_go_02`（NDCG@3=0.9725）。

## 怎样解读（含负结果）

1. **默认阈值 σ>12 在 10 份候选上 0 触发**：结构化评分下专家分歧普遍在 σ=2–8，圆桌几乎不会被默认配置唤醒；阈值需要按真实简历分布重新标定（或用「同维度冲突/关键证据矛盾」替代单一全局 σ）。
2. **降低阈值后圆桌会触发，但改分率低**：σ>5 时 2 人触发、6 位专家两轮共 12 次发言仅 1 次改分（8.3%），最终 σ 仅从 7.54 降到 7.07。说明当前分歧多数是**维度性差异**（culture_fit 72 vs skill 88），而非事实性冲突；仅靠互相展示总分卡片不足以让专家修正判断。
3. **魔鬼代言人是更有效的扰动**：σ>5 且魔鬼阈值降到 70 时，1 位触发者注入质疑后 3 次发言 2 次改分，σ 7.54 → 4.71。不过样本量只有 1，只能作为「值得进一步验证」的信号。
4. **排序与成本**：默认配置下 Top-3 全中（Recall@3=1.0），10 份候选全链路 40 次 LLM 调用、约 $0.012、21s；触发圆桌会显著增加调用数（+30%）但收益未在本评测中体现。

## 局限

- 10 份虚构简历、作者标注：样本小且非真实 HR 偏序，数字只用于**回归对比**，不能当业务准确率。
- 只覆盖精筛（多 Agent 协议），不含粗筛召回（向量/BM25/RRF）与解析阶段；全链路评测见 `tmp/` 下的 e2e 脚本。
- LLM 温度非 0，单次运行存在采样波动；比较方案时应多次重复取均值。
