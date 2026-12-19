# HireFlow · AI 招聘 Agent 系统

**JD 解析 → 简历解析 → 向量 + BM25 混合粗筛 → 多 Agent 圆桌讨论精筛 → 面试邀约调度**
三服务 Monorepo：**Go 业务中台**（鉴权 / 状态 / 任务队列 / SSE）· **Python Agent 服务**（LLM / 嵌入 / 重排 / 多 Agent 协作）· **React 管理台**。

---

## 核心特性

- **多 Agent 圆桌协议（四阶段）**：多位专家并行**独立评估**（3 位 LLM 专家 + 规则型稳定性分析）→ 分歧检测（标准差 **σ > 12** 才开会）→ 圆桌讨论（**≤2 轮**，得分差 >3 才续辩）→ **加权仲裁**（tech: interviewer 0.35 / skill 0.35 / culture_fit 0.15 / stability 0.15）；全员 ≥80 分时注入**魔鬼代言人**质证。讨论全过程逐轮留痕、可回放。
- **混合粗筛**：BGE-M3 向量召回 + BM25（rank-bm25）+ RRF 融合 + 重排（默认向量余弦，可切 cross-encoder），简历按 chunk 入 ChromaDB。
- **长任务工程**：Go worker 池（4 worker / 队列 64）+ Redis 事件通道 + SSE 实时进度 + **失败任务断点续跑**（只补未完成候选）；**幂等缓存键 = 简历指纹 + 岗位配置指纹**，同岗重筛零 LLM 消耗。
- **岗位级配置**：`PUT /api/v1/jobs/:id/overrides` 覆盖专家权重与检索参数，白名单校验；配置变更自动使精筛缓存失效重算。
- **可观测**：双端 Prometheus 文本 `/metrics`（HTTP 时延、筛选阶段耗时、LLM token/成本、缓存命中、连接池）；结构化日志。
- **邮件 MCP**：面试邀约经 MCP 工具（9000 邮件 / 9001 日历）发送；未配置 SMTP 时走 `mock` 模式并释放幂等锁允许重发，配置后真实发送。

## 评测结果：圆桌精筛协议

真实 DeepSeek（`deepseek-chat`）运行 `agent/eval/run_eval.py`：2 个岗位（Go 后端 / 技术负责人）× 5 份**虚构**简历，共 10 人；`expected_order` 为作者按 JD 人工标注（非真实 HR 数据）。
完整方法、逐轮记录与解读见 [`agent/eval/README.md`](agent/eval/README.md)。

| 运行 | σ 阈值 / 魔鬼阈值 | 圆桌触发 | 专家发言 / 改分 | 初始σ → 最终σ | NDCG@3 | Recall@3 | LLM 调用 | 成本 | 耗时 |
|---|---|---:|---|---|---:|---:|---:|---:|---:|
| 默认 | 12 / 80 | 0 / 10 | 0 / 0 | — | 0.986 | 1.000 | 40 | $0.0117 | 21.0s |
| 灵敏度 | 5 / 80 | 2 / 10 | 12 / 1 (8.3%) | 7.54 → 7.07 | 0.909 | 1.000 | 52 | $0.0141 | 33.5s |
| 灵敏度+魔鬼 | 5 / 70 | 1 / 10 | 3 / 2 (66.7%) | 7.54 → 4.71 | 0.909 | 1.000 | 44 | $0.0125 | 27.7s |

**发现（含负结果）**：① 默认 σ>12 在这 10 份候选上 0 触发，阈值需按真实简历分布重新标定；② 降低阈值后圆桌会触发，但 12 次发言仅 1 次改分，说明当前分歧多为**维度性差异**而非事实冲突；③ 魔鬼代言人是更有效的扰动（3 次发言 2 次改分，σ 7.54→4.71，但样本仅 1）；④ 默认配置下 Top-3 全中、10 人全链路仅 $0.012 / 21s。

## 架构

```
浏览器 / HR ── HTTP + SSE ──▶ frontend (React18 + Vite5 + AntD5，nginx 托管)
                                   │ /api/v1/**（SSE 关闭缓冲）
                                   ▼
                    backend（Go + Gin，:8080）
                    · JWT 鉴权 / 角色 hr·manager·admin
                    · MySQL 7 表（内嵌迁移）· Redis 限流/事件通道/幂等锁
                    · 筛选 worker 池（4 / 队列 64）· SSE 进度
                    │ HTTP + X-Internal-Key
                    ▼
                    agent（Python + FastAPI，:8001）
                    · 简历/JD 解析（PyMuPDF）· BGE-M3 嵌入 / 重排
                    · 混合粗筛（向量 + BM25 + RRF）· 多 Agent 圆桌精筛
                    │                         │
                    ▼                         ▼
                 ChromaDB 1.0.15          DeepSeek API
                                             │
                                   MCP 面试工具（:9000 邮件 / :9001 日历）
```

**边界约定**：agent 不直连 MySQL（数据由 backend 随请求传入，只写 ChromaDB）；backend↔agent 用 `X-Internal-Key` 鉴权；SSE 前端用 `fetch` 读流，nginx 必须 `proxy_buffering off`。

## 技术栈

| 层 | 技术 |
|---|---|
| 前端 | React 18 · Vite 5 · TypeScript 5 · Ant Design 5 · Zustand · Axios |
| 业务中台 | Go（go 1.24）· Gin 1.10 · GORM · MySQL 8.0 · Redis 7 · JWT v5 · zerolog |
| AI 服务 | Python · FastAPI · pydantic-settings · openai SDK · chromadb · sentence-transformers/FlagEmbedding（BGE-M3 + Reranker）· rank-bm25 · PyMuPDF |
| 部署 | Docker Compose 六容器 · nginx 1.27 · 多阶段构建 · 本机一键启动器 `deploy/dev_up.py` |

## 快速开始

```bat
:: 方式 A：本机一键启动（Windows，推荐）
deploy\dev_up.bat init      :: 生成 backend/.env、agent/.env（填 LLM_API_KEY）
deploy\dev_up.bat start     :: 起容器 → 等模型预热 → 编 backend → 起前端（每步等就绪）
:: 访问 http://localhost:3000
```

```bash
# 方式 B：Docker Compose（六服务）
cp .env.example .env        # 必填 MYSQL_ROOT_PASSWORD / AGENT_INTERNAL_KEY / JWT_SECRET_KEY / LLM_API_KEY
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build
```

> 模型权重（bge-m3 / bge-reranker-v2-m3，约 6.5GB）不入库，放 `agent/models/`；缺失时首次调用会尝试从 hf-mirror 下载。
> 端口：frontend 3000 / backend 8080 / agent 8001 / MySQL 13306 / Redis 6379 / Chroma 18001。
> 手动分步启动、全部环境变量、API 契约、排障 FAQ 见 [`docs/DESIGN.md`](docs/DESIGN.md)。

## 测试与评测

```bash
cd agent   && .venv/Scripts/python.exe -m pytest tests/ -q          # 39 项（含评测指标 5 项）
cd agent   && .venv/Scripts/python.exe eval/run_eval.py             # 圆桌协议评测（真实 LLM）
cd backend && go test ./...                                         # Go 单测（6 个测试包）
cd frontend && npm run build                                        # tsc + Vite 构建（CI 质量门）
```

## 项目结构

```
├── backend/                # Go 业务中台（cmd/server + internal/{api,handler,service,repository,model,config,pkg}）
├── agent/                  # Python Agent 服务
│   ├── app/{api,agents,services,core,infra}/
│   ├── eval/               # 圆桌精筛评测（dataset.json / metrics.py / run_eval.py / results/）
│   ├── tests/              # pytest 34 项 + 评测指标 5 项
│   └── models/             # 本地权重（不入库）
├── frontend/               # React18 + TS 管理台
├── deploy/                 # docker-compose.yml · nginx.conf · dev_up.py/.bat · mock_mcp.py · RUNBOOK.md
├── docs/                   # DESIGN.md（详版设计/配置/API/FAQ）· REQUIREMENTS_V5.md
├── progress.md             # 过程记录与 7 项落地级优化（带前后实测）
├── findings.md / task_plan.md
└── .env.example
```

## 文档索引

- [`docs/DESIGN.md`](docs/DESIGN.md) — 架构/配置/API/圆桌机制/优化实测/FAQ 完整详版
- [`agent/eval/README.md`](agent/eval/README.md) — 圆桌评测集、指标定义、三组实测与负结果解读
- [`deploy/RUNBOOK.md`](deploy/RUNBOOK.md) — 运维手册（启停、端口、日志、备份、排障）
- [`progress.md`](progress.md) · [`findings.md`](findings.md) · [`task_plan.md`](task_plan.md) — 优化前后实测、踩坑与决策记录
- [`docs/REQUIREMENTS_V5.md`](docs/REQUIREMENTS_V5.md) — 需求与验收说明
- [`.env.example`](.env.example) — 环境变量模板

## 已知限制

- 评测集仅 10 份**虚构**简历、作者标注，样本小且非真实 HR 偏序，数字仅用于回归对比；LLM 温度非 0，单次运行存在采样波动。
- 默认 σ>12 在当前评测集 0 触发；「降低阈值触发后改分率仅 8.3%」说明圆桌机制收益依赖分歧类型，尚需在真实简历上继续标定。
- agent 依赖本地 6.5GB 模型权重，首次启动较慢；Docker 镜像内不含权重（需挂载）。
- 评测仅覆盖精筛协议，不含粗筛召回（向量/BM25/RRF）与解析链路；全链路验证脚本在 `tmp/`（见 `docs/DESIGN.md`）。

## License

MIT
