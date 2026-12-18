#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""面试邀约链路的 MCP 工具服务（本机开发用，仅需 fastapi+uvicorn）。

由 `deploy/dev_up.py start` 自动拉起；也可单独运行：

    agent\\.venv\\Scripts\\python.exe deploy\\mock_mcp.py

提供两个"工具"端点（agent 侧 app/infra/mcp_client.py 按 POST {base}/tools/{tool} 调用）：

    邮件 MCP   http://localhost:9000/tools/send_email      → {"result": {"email_id": "...", "mode": "..."}}
    日历 MCP   http://localhost:9001/tools/calendar_api    → {"result": {"event_id": "event_N"}}

约定（勿改，改了会破坏面试邀约链路的联调）：

  * 返回值形状必须与 agent/app/services/interview/scheduler.py 的读取方式一致：
    邮件失败（error 非空）会让 send_interview 抛 UpstreamError（可重试），日历失败只告警。
  * **故意不提供 9002 视觉检索 MCP**：agent 的 experts.py 在 visual_search 取到 similarity
    时会直接拿它当分数，mock 一个假相似度会污染筛选结果。9002 连不上时 agent 自动降级为
    LLM 文本评估 —— 这才是本项目已验证的基线行为。

邮件双模式（历史问题：只记录不发送，收件人永远收不到邮件）：

  * 在 agent/.env（或环境变量）配置 SMTP 后走真实发送，result.mode = "smtp"；
    失败返回 error → agent 抛错可重试，backend 会释放幂等锁。
  * 未配置 SMTP 时保持原 mock 行为（仅记录），result.mode = "mock"；
    backend 据此在"模拟发送"后释放幂等锁，允许配置好 SMTP 后向同一候选人重发。

SMTP 配置（写入 agent/.env 即可，环境变量优先）：

    SMTP_HOST=smtp.qq.com          # 必填才启用真实发送；留空 = 模拟模式
    SMTP_PORT=465                  # 465=SSL（默认），587=STARTTLS
    SMTP_USER=xxx@qq.com           # 登录账号，默认发件人
    SMTP_PASSWORD=xxxx             # QQ/163 等用授权码，不是登录密码
    SMTP_FROM=xxx@qq.com           # 缺省取 SMTP_USER

调试：GET / 看端点与计数；GET /stats 看已捕获的请求体（便于确认字段是否拼对）。
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import uvicorn
from fastapi import FastAPI, Request

try:                                     # Windows 控制台默认 GBK，避免中文日志乱码
    sys.stdout.reconfigure(encoding="utf-8")            # type: ignore[attr-defined]
except Exception:                        # noqa: BLE001
    pass

EMAIL_PORT = int(os.environ.get("MOCK_MCP_EMAIL_PORT", "9000"))
CALENDAR_PORT = int(os.environ.get("MOCK_MCP_CALENDAR_PORT", "9001"))


def _load_env_files() -> None:
    """读 agent/.env 与根 .env（后者兜底），已存在的环境变量优先；与 backend 的 loadDotEnv 语义一致。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for path in (os.path.join(root, "agent", ".env"), os.path.join(root, ".env")):
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and os.environ.get(k) == "":
                    os.environ[k] = v


_load_env_files()

SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip() or SMTP_USER
SMTP_SENDER_NAME = os.environ.get("SMTP_SENDER_NAME", "AI 招聘助手")
SMTP_TIMEOUT = float(os.environ.get("SMTP_TIMEOUT", "15"))
# 端口约定：465 隐式 SSL，587 STARTTLS；SMTP_USE_SSL 可显式覆盖
SMTP_USE_SSL = os.environ.get("SMTP_USE_SSL", "1" if SMTP_PORT == 465 else "0") == "1"
SMTP_STARTTLS = os.environ.get("SMTP_STARTTLS", "0" if SMTP_USE_SSL else "1") == "1"

store: dict[str, list] = {"emails": [], "events": []}

email_app = FastAPI(title="MCP · Email", version="2.0.0")
calendar_app = FastAPI(title="Mock MCP · Calendar", version="1.0.0")


def _smtp_send(to: str, subject: str, body: str) -> None:
    """同步 SMTP 发送（调用方用 to_thread 包裹，避免阻塞事件循环）。失败抛异常。"""
    import smtplib

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header(SMTP_SENDER_NAME, "utf-8")), SMTP_FROM))
    msg["To"] = to
    if SMTP_USE_SSL:
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT)
    try:
        if SMTP_STARTTLS:
            server.starttls()
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.sendmail(SMTP_FROM, [to], msg.as_string())
    finally:
        server.quit()


@email_app.post("/tools/send_email")
async def send_email(req: Request):
    body = await req.json()
    to = str(body.get("to") or "").strip()
    if not SMTP_HOST:
        store["emails"].append({**body, "mode": "mock"})
        print(f"[mock-email] #{len(store['emails'])} to={to} "
              f"subject={body.get('subject')}", flush=True)
        return {"result": {"email_id": f"email_{len(store['emails'])}", "mode": "mock"}}
    if not to or "@" not in to:
        return {"error": "invalid or missing 'to'", "result": None}
    try:
        await asyncio.to_thread(_smtp_send, to, str(body.get("subject") or ""), str(body.get("body") or ""))
    except Exception as exc:             # noqa: BLE001 失败上抛给 agent（可重试）
        print(f"[smtp-email] FAILED to={to}: {exc}", flush=True)
        return {"error": f"smtp send failed: {exc}", "result": None}
    store["emails"].append({**body, "mode": "smtp"})
    print(f"[smtp-email] #{len(store['emails'])} to={to} "
          f"subject={body.get('subject')}", flush=True)
    return {"result": {"email_id": f"email_{len(store['emails'])}", "mode": "smtp"}}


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
        "email_mode": "smtp" if SMTP_HOST else "mock",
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
    mode = f"smtp({SMTP_HOST}:{SMTP_PORT})" if SMTP_HOST else "mock（未配置 SMTP_HOST，仅记录不发送）"
    print(f"mock mcp ready: email=:{EMAIL_PORT} [{mode}] calendar=:{CALENDAR_PORT}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
