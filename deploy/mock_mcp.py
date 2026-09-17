#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""面试邀约链路的 mock MCP 工具服务（本机开发用，零外部依赖之外仅需 fastapi+uvicorn）。

由 `deploy/dev_up.py start` 自动拉起；也可单独运行：

    agent\\.venv\\Scripts\\python.exe deploy\\mock_mcp.py

提供两个"工具"端点（agent 侧 app/infra/mcp_client.py 按 POST {base}/tools/{tool} 调用）：

    邮件 MCP   http://localhost:9000/tools/send_email      → {"result": {"email_id": "email_N"}}
    日历 MCP   http://localhost:9001/tools/calendar_api    → {"result": {"event_id": "event_N"}}

约定（勿改，改了会破坏面试邀约链路的联调）：

  * 返回值形状必须与 agent/app/services/interview/scheduler.py 的读取方式一致：
    邮件失败会让 send_interview 抛 UpstreamError（可重试），日历失败只告警。
  * **故意不提供 9002 视觉检索 MCP**：agent 的 experts.py 在 visual_search 取到 similarity
    时会直接拿它当分数，mock 一个假相似度会污染筛选结果。9002 连不上时 agent 自动降级为
    LLM 文本评估 —— 这才是本项目已验证的基线行为。

调试：GET / 看端点与计数；GET /stats 看已捕获的请求体（便于确认字段是否拼对）。
"""
from __future__ import annotations

import os
import sys
import threading
import time

import uvicorn
from fastapi import FastAPI, Request

try:                                     # Windows 控制台默认 GBK，避免中文日志乱码
    sys.stdout.reconfigure(encoding="utf-8")            # type: ignore[attr-defined]
except Exception:                        # noqa: BLE001
    pass

EMAIL_PORT = int(os.environ.get("MOCK_MCP_EMAIL_PORT", "9000"))
CALENDAR_PORT = int(os.environ.get("MOCK_MCP_CALENDAR_PORT", "9001"))

store: dict[str, list] = {"emails": [], "events": []}

email_app = FastAPI(title="Mock MCP · Email", version="1.0.0")
calendar_app = FastAPI(title="Mock MCP · Calendar", version="1.0.0")


@email_app.post("/tools/send_email")
async def send_email(req: Request):
    body = await req.json()
    store["emails"].append(body)
    print(f"[mock-email] #{len(store['emails'])} to={body.get('to')} "
          f"subject={body.get('subject')}", flush=True)
    return {"result": {"email_id": f"email_{len(store['emails'])}"}}


@calendar_app.post("/tools/calendar_api")
async def calendar_api(req: Request):
    body = await req.json()
    store["events"].append(body)
    print(f"[mock-calendar] #{len(store['events'])} action={body.get('action')} "
          f"start={body.get('start_time')}", flush=True)
    return {"result": {"event_id": f"event_{len(store['events'])}"}}


@email_app.get("/")
@calendar_app.get("/")
async def index():
    return {
        "service": "mock-mcp",
        "endpoints": {
            f"http://localhost:{EMAIL_PORT}/tools/send_email": "邮件发送（POST）",
            f"http://localhost:{CALENDAR_PORT}/tools/calendar_api": "日历创建（POST）",
        },
        "captured": {k: len(v) for k, v in store.items()},
        "stats": "/stats",
    }


@email_app.get("/stats")
@calendar_app.get("/stats")
async def stats():
    return store


def run(app: FastAPI, port: int) -> None:
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


def main() -> int:
    threading.Thread(target=run, args=(email_app, EMAIL_PORT), daemon=True).start()
    threading.Thread(target=run, args=(calendar_app, CALENDAR_PORT), daemon=True).start()
    time.sleep(1.0)
    print(f"mock mcp ready: email=:{EMAIL_PORT} calendar=:{CALENDAR_PORT}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
