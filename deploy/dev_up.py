#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HireFlow 本机开发一键启动器（Windows 优先 / 纯标准库 / 幂等）。

用法（cmd / PowerShell / Git Bash 均可）：

    deploy\\dev_up.bat start          # 一键拉起整套服务（推荐入口）
    deploy\\dev_up.bat status         # 只看状态：容器 / 端口 / 健康 / PID
    deploy\\dev_up.bat stop           # 停掉脚本启动的应用进程（容器默认保留）
    deploy\\dev_up.bat restart        # = stop + start
    deploy\\dev_up.bat init           # 首次：生成 backend/.env 与 agent/.env（不覆盖已有）

也能用任意 Python 3.9+ 直接跑：

    py -3 deploy\\dev_up.py start
    agent\\.venv\\Scripts\\python.exe deploy\\dev_up.py status

启动顺序（每一步都等到「就绪判据」成立才进下一步，失败即停并给出修复建议）：

    0 自检       命令 / 依赖 / 模型权重 / .env 拓扑 / 端口占用
    1 Docker 引擎 未运行则尝试自动拉起 Docker Desktop 并等待
    2 依赖容器    mysql-rec(13306) · redis-rec(6379) · chroma-rec(18001)
    3 mock MCP    9000 邮件 · 9001 日历（面试邀约链路用，默认开，--no-mock 跳过）
    4 agent       8001，等 /healthz：chroma=ok 且 embedder=true（模型预热完成）
    5 backend     8080，必要时 go build，等 /readyz：mysql/redis/agent 三项全 ok
    6 frontend    3000，等首页 200

产物与日志：

    logs/<服务>.log     各服务 stdout+stderr（每次启动覆盖）
    logs/dev_up.log     编排过程日志
    run/<服务>.pid      进程号（供 status / stop 使用）
    以上目录均已在 .gitignore 中，不会进仓库。

安全：只读取 .env 做校验，**从不打印任何密钥明文**。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# --------------------------------------------------------------------------- 路径
ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT / "backend"
AGENT_DIR = ROOT / "agent"
FRONTEND_DIR = ROOT / "frontend"
LOG_DIR = ROOT / "logs"
RUN_DIR = ROOT / "run"

# --------------------------------------------------------------------------- 端口约定（与 deploy/RUNBOOK.md 一致，勿随手改）
MYSQL_PORT = 13306      # 宿主 13306 → 容器 3306（宿主 3306 常被本机 MySQL 占用）
REDIS_PORT = 6379
CHROMA_PORT = 18001     # 宿主 18001 → 容器 8000
AGENT_PORT = 8001
BACKEND_PORT = 8080
FRONTEND_PORT = 3000
MCP_EMAIL_PORT = 9000
MCP_CALENDAR_PORT = 9001

DOCKER_DESKTOP_EXE = Path(os.environ.get(
    "DOCKER_DESKTOP_EXE", r"C:\Program Files\Docker\Docker\Docker Desktop.exe"))
DOCKER_BIN_FALLBACK = Path(os.environ.get(
    "DOCKER_EXE_FALLBACK", r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"))

# 容器规格：与历史容器（tmp/dev_stack.py 建的）完全同名同卷，避免重复建容器抢端口
CONTAINERS: dict[str, dict] = {
    "mysql-rec": dict(
        image="mysql:8.0", host_port=MYSQL_PORT, cport=3306,
        volume="mysql_rec_data", vtarget="/var/lib/mysql",
        extra=["-e", "MYSQL_ROOT_PASSWORD=password", "-e", "MYSQL_DATABASE=recruitment",
               "-e", "TZ=Asia/Shanghai"],
    ),
    "redis-rec": dict(
        image="redis:7-alpine", host_port=REDIS_PORT, cport=6379,
        volume="redis_rec_data", vtarget="/data",
        extra=[],
    ),
    "chroma-rec": dict(
        image="chromadb/chroma:1.0.15", host_port=CHROMA_PORT, cport=8000,
        volume="chroma_data", vtarget="/chroma/chroma",
        extra=["-e", "IS_PERSISTENT=TRUE", "-e", "ANONYMIZED_TELEMETRY=FALSE"],
    ),
}

# --------------------------------------------------------------------------- 默认超时（秒），可用命令行覆盖
T_DOCKER = 180
T_CONTAINER = 150
T_AGENT = 300       # 含 BGE-M3 预热（本机约 30~60s，首次加载更久）
T_BACKEND = 150
T_FRONTEND = 90

_ANSI = re.compile(r"\033\[[0-9;]*m")
SYM_OK, SYM_WARN, SYM_BAD = "✅", "⚠️ ", "❌"


def _init_console() -> None:
    """Windows 控制台默认 GBK，直接 print 中文/符号会炸；统一改 UTF-8。"""
    global SYM_OK, SYM_WARN, SYM_BAD
    try:
        sys.stdout.reconfigure(encoding="utf-8")       # type: ignore[attr-defined]
    except Exception:                                   # noqa: BLE001
        pass
    enc = (getattr(sys.stdout, "encoding", "") or "").lower()
    if "utf" not in enc:
        SYM_OK, SYM_WARN, SYM_BAD = "[OK]", "[!]", "[X]"


USE_COLOR = (not os.environ.get("NO_COLOR")) and sys.stdout.isatty()


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if USE_COLOR else s


def emit(line: str = "") -> None:
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / "dev_up.log", "a", encoding="utf-8") as f:
            f.write(_ANSI.sub("", line) + "\n")
    except Exception:                                   # noqa: BLE001
        pass


def head(title: str) -> None:
    emit("")
    emit(_c("36;1", f"──── {title} " + "─" * max(0, 58 - len(title))))


def info(msg: str) -> None:
    emit(f"   {msg}")


def good(msg: str) -> None:
    emit(_c("32", f"   {SYM_OK} {msg}"))


def warn(msg: str) -> None:
    emit(_c("33", f"   {SYM_WARN}{msg}"))


def bad(msg: str) -> None:
    emit(_c("31", f"   {SYM_BAD} {msg}"))


def skip(msg: str) -> None:
    emit(_c("90", f"   ↷ {msg}"))


# --------------------------------------------------------------------------- 基础工具
def sh(cmd, cwd=None, timeout=120, env=None) -> subprocess.CompletedProcess:
    """执行外部命令；超时/缺命令都返回 CompletedProcess（不抛异常，调用方看 returncode）。"""
    argv = [str(c) for c in cmd]
    try:
        return subprocess.run(
            argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"命令超时（{timeout}s）")
    except FileNotFoundError as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))


def tail(text: str, n: int = 12) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join("      " + ln for ln in lines[-n:])


def tcp_open(port: int, host: str | None = None, timeout: float = 1.5) -> bool:
    """端口是否可连；host 省略时 IPv4/IPv6 回环都试（vite 默认只监听 ::1，踩过）。"""
    hosts = [host] if host else ["127.0.0.1", "::1"]
    for h in hosts:
        try:
            fam = socket.AF_INET6 if ":" in h else socket.AF_INET
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                if s.connect_ex((h, port)) == 0:
                    return True
        except OSError:
            continue
    return False


def http_json(url: str, timeout: float = 3.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:                                   # noqa: BLE001
        return None


def http_text(url: str, timeout: float = 3.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:                                   # noqa: BLE001
        return None


def http_text_any(urls, timeout: float = 3.0) -> str | None:
    for u in urls:
        t = http_text(u, timeout=timeout)
        if t is not None:
            return t
    return None


def http_json_any(urls, timeout: float = 3.0):
    for u in urls:
        t = http_json(u, timeout=timeout)
        if t is not None:
            return t
    return None


def wait_until(fn, timeout: float, desc: str, interval: float = 2.0):
    """轮询直到 fn() 返回真值；超时返回 None。每 10s 打一次心跳，避免看起来卡死。"""
    t0 = time.time()
    last = 0.0
    while True:
        try:
            got = fn()
        except Exception:                               # noqa: BLE001
            got = None
        if got:
            return got
        el = time.time() - t0
        if el >= timeout:
            return None
        if el - last >= 10:
            last = el
            info(_c("90", f"…等待 {desc}（已 {int(el)}s / 上限 {int(timeout)}s）"))
        time.sleep(interval)


# --------------------------------------------------------------------------- 进程管理
def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE = 0x1000, 259
        k = ctypes.windll.kernel32                   # type: ignore[attr-defined]
        h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_pid(name: str) -> int | None:
    f = RUN_DIR / f"{name}.pid"
    if not f.exists():
        return None
    try:
        pid = int(f.read_text(encoding="ascii").strip())
    except Exception:                                   # noqa: BLE001
        return None
    return pid if pid_alive(pid) else None


def write_pid(name: str, pid: int) -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    (RUN_DIR / f"{name}.pid").write_text(str(pid), encoding="ascii")


def clear_pid(name: str) -> None:
    try:
        (RUN_DIR / f"{name}.pid").unlink()
    except Exception:                                   # noqa: BLE001
        pass


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        sh(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=30)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:                               # noqa: BLE001
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:                       # noqa: BLE001
                pass


def pids_on_port(port: int) -> list[int]:
    """谁在监听这个端口（Windows 用 netstat -ano 解析）。"""
    pids: set[int] = set()
    if os.name == "nt":
        out = sh(["netstat", "-ano"], timeout=30).stdout or ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
                if parts[1].endswith(f":{port}"):
                    try:
                        pids.add(int(parts[4]))
                    except ValueError:
                        pass
    else:
        out = sh(["bash", "-lc", f"ss -ltnp 2>/dev/null | grep ':{port} '"], timeout=30).stdout or ""
        for m in re.finditer(r"pid=(\d+)", out):
            pids.add(int(m.group(1)))
    return sorted(pids)


def spawn(name: str, cmd, cwd: Path, env=None) -> subprocess.Popen:
    """后台拉起服务：日志进 logs/<name>.log，PID 进 run/<name>.pid。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(LOG_DIR / f"{name}.log", "wb")
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP      # type: ignore[attr-defined]
                                   | subprocess.CREATE_NO_WINDOW)           # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    p = subprocess.Popen([str(c) for c in cmd], cwd=str(cwd), env=env,
                         stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT, **kwargs)
    write_pid(name, p.pid)
    return p


# --------------------------------------------------------------------------- 命令解析
def resolve_docker() -> str | None:
    for cand in (os.environ.get("DOCKER_EXE"), shutil.which("docker"), str(DOCKER_BIN_FALLBACK)):
        if cand and Path(cand).exists():
            return str(cand)
    return None


def docker_server_version(docker: str) -> str | None:
    r = sh([docker, "version", "--format", "{{.Server.Version}}"], timeout=40)
    v = (r.stdout or "").strip()
    return v if r.returncode == 0 and v else None


def venv_python() -> Path | None:
    for rel in (r"Scripts\python.exe", "bin/python"):
        p = AGENT_DIR / ".venv" / rel
        if p.exists():
            return p
    return None


def npm_argv(args: list[str]) -> list[str]:
    npm = shutil.which("npm") or "npm"
    if os.name == "nt" and npm.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", npm, *args]        # CreateProcess 不能直接跑 .cmd
    return [npm, *args]


def parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


# --------------------------------------------------------------------------- 服务探针
def _urls(port: int, path: str) -> list[str]:
    """localhost 优先（可能解析到 ::1），再退回 127.0.0.1 —— 双栈都能探到。"""
    return [f"http://localhost:{port}{path}", f"http://127.0.0.1:{port}{path}"]


def agent_health():
    j = http_json_any(_urls(AGENT_PORT, "/healthz"), timeout=4)
    return j if isinstance(j, dict) and j.get("service") == "agent" else None


def agent_ready():
    j = agent_health()
    if not j:
        return None
    checks = j.get("checks") or {}
    return j if checks.get("chroma") == "ok" and checks.get("embedder") is True else None


def backend_health():
    j = http_json_any(_urls(BACKEND_PORT, "/healthz"), timeout=4)
    return j if isinstance(j, dict) and j.get("status") == "ok" else None


def backend_ready():
    j = http_json_any(_urls(BACKEND_PORT, "/readyz"), timeout=6)
    if not isinstance(j, dict):
        return None
    checks = j.get("checks") or {}
    return j if all((v or {}).get("status") == "ok" for v in checks.values()) else None


def frontend_ready():
    """vite dev 默认只监听 ::1，故 localhost（解析到 ::1）与 127.0.0.1 都要试。"""
    html = http_text_any([f"http://localhost:{FRONTEND_PORT}/", f"http://127.0.0.1:{FRONTEND_PORT}/"],
                         timeout=4)
    return True if html and "AI 智能招聘助手" in html else None


# --------------------------------------------------------------------------- 预检
def check_topology() -> list[tuple[str, str]]:
    """把踩过的坑做成自动检查：.env 拓扑、内部密钥一致性、端口占用。"""
    F: list[tuple[str, str]] = []
    be, ag = parse_env(BACKEND_DIR / ".env"), parse_env(AGENT_DIR / ".env")

    for name, env in (("backend/.env", be), ("agent/.env", ag)):
        if not env:
            F.append(("bad", f"{name} 不存在或为空 → 先跑 `deploy\\dev_up.bat init` 生成"))

    # backend：必须是 localhost 拓扑（根目录 .env 是 compose 用的 mysql:3306 拓扑，误用必挂）
    db = be.get("DATABASE_URL", "")
    if db:
        m = re.search(r"@tcp\(([^)]+)\)", db)
        host = m.group(1) if m else ""
        if "mysql:3306" in host:
            F.append(("bad", "backend/.env 的 DATABASE_URL 指向 mysql:3306（容器拓扑）→ "
                             "本机开发必须用 localhost:13306；注意不要在仓库根目录启动 backend"))
        elif "13306" in host:
            F.append(("ok", f"backend/.env 数据库拓扑正确（{host}）"))
        else:
            F.append(("warn", f"backend/.env 的 DATABASE_URL 主机是 {host or '?'}，期望 localhost:13306"))

    ab = be.get("AGENT_BASE_URL", "")
    if ab:
        if f":{AGENT_PORT}" in ab and "localhost" in ab:
            F.append(("ok", f"backend/.env AGENT_BASE_URL 正确（{ab}）"))
        else:
            F.append(("warn", f"backend/.env AGENT_BASE_URL={ab}，本机开发应为 http://localhost:{AGENT_PORT}"))

    # agent：Chroma 端口在宿主侧是 18001（容器内才是 8000）
    cp = ag.get("CHROMA_PORT", "")
    if cp and cp != str(CHROMA_PORT):
        F.append(("warn", f"agent/.env CHROMA_PORT={cp}，本机开发应为 {CHROMA_PORT}（8000 是容器内端口）"))

    # 两端内部密钥必须一致，否则 agent 一律 401
    kb, ka = be.get("AGENT_INTERNAL_KEY", ""), ag.get("AGENT_INTERNAL_KEY", "")
    if kb and ka and kb == ka:
        F.append(("ok", "两侧 AGENT_INTERNAL_KEY 一致"))
    elif not ka:
        F.append(("bad", "agent/.env 缺 AGENT_INTERNAL_KEY → agent 会拒绝 backend 的调用（401）"))
    elif kb != ka:
        F.append(("bad", "backend/.env 与 agent/.env 的 AGENT_INTERNAL_KEY 不一致 → 所有 AI 调用 401"))

    # LLM key 占位符提醒（不打印明文）
    lk = ag.get("LLM_API_KEY", "")
    if not lk or "REPLACE" in lk.upper() or lk.upper().startswith("CHANGE_ME"):
        F.append(("warn", "agent/.env 的 LLM_API_KEY 仍是占位值 → 简历解析/筛选会失败，请填真实 DeepSeek key"))

    # 模型权重
    for sub, label in (("bge-m3", "BGE-M3 嵌入"), ("bge-reranker-v2-m3", "BGE-Reranker 重排")):
        d = AGENT_DIR / "models" / sub
        if (d / "config.json").exists():
            F.append(("ok", f"本地模型就位：{sub}（{label}）"))
        else:
            F.append(("warn", f"缺本地权重 agent/models/{sub} → 首次调用会去 HuggingFace 下载（慢/可能 403）"))

    # 端口占用（区分"我们的服务已在跑"和"被别的程序占了"）
    busy = []
    for port, probe, label in (
        (BACKEND_PORT, backend_health, "backend"),
        (AGENT_PORT, agent_health, "agent"),
        (FRONTEND_PORT, frontend_ready, "frontend"),
    ):
        if tcp_open(port) and not probe():
            busy.append((port, label))
    if busy:
        for port, label in busy:
            F.append(("bad", f"端口 {port} 被非本项目进程占用（{label} 起不来）→ "
                             f"用 `netstat -ano | findstr :{port}` 查 PID 后处理"))
    return F


def preflight(args, need_docker=True, need_go=True, need_node=True) -> tuple[bool, dict]:
    head("步骤 0/6 · 环境自检")
    findings: list[tuple[str, str]] = []
    env: dict = {}

    if os.name != "nt":
        findings.append(("warn", "当前不是 Windows：进程/容器管理走 POSIX 分支（项目正式运行环境是 Windows）"))

    env["docker"] = resolve_docker()
    if need_docker:
        if not env["docker"]:
            findings.append(("bad", "找不到 docker 命令 → 请安装并启动 Docker Desktop"))
        else:
            ver = docker_server_version(env["docker"])
            if ver:
                findings.append(("ok", f"Docker 引擎可用（Server {ver}）"))
            else:
                findings.append(("warn", "Docker 引擎当前未运行 → 脚本会尝试自动启动 Docker Desktop"))

    if need_go:
        go = shutil.which("go")
        env["go"] = go
        if go:
            v = (sh([go, "version"], timeout=30).stdout or "").strip()
            findings.append(("ok", f"Go 就绪（{v}）"))
        else:
            findings.append(("bad", "找不到 go 命令 → backend 无法编译（安装 Go 1.24+ 并加入 PATH）"))

    if need_node:
        node, npm = shutil.which("node"), shutil.which("npm")
        env["npm"] = npm
        if node and npm:
            findings.append(("ok", f"Node 就绪（{sh([node, '-v'], timeout=30).stdout.strip()} / "
                                   f"npm {sh([npm, '-v'], timeout=30).stdout.strip()}）"))
        else:
            findings.append(("bad", "找不到 node/npm → frontend 起不来"))

    py = venv_python()
    env["py"] = py
    if py:
        ver = (sh([py, "-V"], timeout=30).stdout or "").strip()
        uv = sh([py, "-c", "import uvicorn;print(uvicorn.__version__)"], timeout=60)
        if uv.returncode == 0:
            findings.append(("ok", f"agent 虚拟环境就绪（{ver} / uvicorn {uv.stdout.strip()}）"))
        else:
            findings.append(("bad", f"agent 虚拟环境缺 uvicorn → 在 agent/ 下执行 `uv sync`"))
    else:
        findings.append(("bad", "缺 agent/.venv → 在 agent/ 下执行 `uv sync` 创建"))

    if need_node and not (FRONTEND_DIR / "node_modules").exists():
        findings.append(("bad", "缺 frontend/node_modules → 在 frontend/ 下执行 "
                                "`npm install --registry=https://registry.npmmirror.com`"))

    findings += check_topology()

    for level, msg in findings:
        {"ok": good, "warn": warn, "bad": bad}[level](msg)

    hard = [m for lvl, m in findings if lvl == "bad"]
    if hard:
        emit("")
        bad(f"自检未通过（{len(hard)} 项阻塞）：")
        for m in hard:
            emit(f"      · {m}")
        emit("")
        info("修完上面的问题再执行一次 `deploy\\dev_up.bat start`（`deploy\\dev_up.bat init` 可生成缺失的 .env）")
        return False, env
    return True, env


# --------------------------------------------------------------------------- 步骤 1：Docker 引擎
def step_docker(env: dict, args) -> bool:
    head("步骤 1/6 · Docker 引擎")
    docker = env.get("docker")
    if docker and docker_server_version(docker):
        good("引擎已在运行")
        return True
    if args.dry_run:
        info(f"[dry-run] 将启动 {DOCKER_DESKTOP_EXE} 并等待引擎就绪")
        return True
    if DOCKER_DESKTOP_EXE.exists():
        info(f"启动 Docker Desktop：{DOCKER_DESKTOP_EXE.name}")
        try:
            os.startfile(str(DOCKER_DESKTOP_EXE))        # type: ignore[attr-defined]
        except Exception as e:                           # noqa: BLE001
            warn(f"自动启动失败（{e}），请手动打开 Docker Desktop")
    else:
        warn("未找到 Docker Desktop.exe，请手动启动 Docker Desktop")

    got = wait_until(lambda: docker and docker_server_version(docker), args.wait_docker,
                     "Docker 引擎就绪")
    if not got:
        bad(f"Docker 引擎 {args.wait_docker}s 内未就绪 → 手动打开 Docker Desktop 后重试")
        return False
    good(f"引擎就绪（Server {got}）")
    return True


# --------------------------------------------------------------------------- 步骤 2：依赖容器
def step_containers(env: dict, args) -> bool:
    head("步骤 2/6 · 依赖容器（MySQL / Redis / Chroma）")
    docker = env["docker"]
    if args.dry_run:
        for name, spec in CONTAINERS.items():
            info(f"[dry-run] 确保容器 {name}（{spec['image']}，{spec['host_port']}→{spec['cport']}）运行")
        return True

    for name, spec in CONTAINERS.items():
        st = sh([docker, "ps", "-a", "--filter", f"name=^{name}$", "--format", "{{.State}}"], timeout=60)
        state = (st.stdout or "").strip()
        if state == "running":
            skip(f"{name} 已在运行")
        elif state:
            r = sh([docker, "start", name], timeout=240)
            (good if r.returncode == 0 else bad)(f"{name} 已启动（原状态 {state}）")
            if r.returncode != 0:
                bad(tail(r.stderr or r.stdout, 6))
                return False
        else:
            cmd = [docker, "run", "-d", "--name", name, "--restart", "unless-stopped",
                   "-p", f"{spec['host_port']}:{spec['cport']}",
                   "-v", f"{spec['volume']}:{spec['vtarget']}", *spec["extra"], spec["image"]]
            info(f"新建容器 {name}（首次会拉镜像，{spec['image']}）")
            r = sh(cmd, timeout=900)
            if r.returncode != 0:
                bad(f"{name} 创建失败：")
                bad(tail(r.stderr or r.stdout, 8))
                return False
            good(f"{name} 已创建")
        # 老容器可能是 restart=no，Docker Desktop 重启后不会自恢复
        sh([docker, "update", "--restart", "unless-stopped", name], timeout=60)

    ok_ports = wait_until(
        lambda: all(tcp_open(p) for p in (MYSQL_PORT, REDIS_PORT, CHROMA_PORT)),
        args.wait_container, "三个依赖端口可连")
    for port, label in ((MYSQL_PORT, "MySQL"), (REDIS_PORT, "Redis"), (CHROMA_PORT, "Chroma")):
        (good if tcp_open(port) else bad)(f"{label} 端口 {port} " + ("可连" if tcp_open(port) else "不可连"))
    if not ok_ports:
        bad(f"依赖容器 {args.wait_container}s 内未全部就绪 → 用 `deploy\\dev_up.bat status` 看容器状态，"
            f"或 `docker logs mysql-rec`（MySQL 首次初始化要 30~60s）")
        return False
    return True


# --------------------------------------------------------------------------- 步骤 3：mock MCP
def step_mock(env: dict, args) -> bool:
    head("步骤 3/6 · mock MCP 面试工具（9000 邮件 / 9001 日历）")
    if args.no_mock:
        skip("按 --no-mock 跳过（面试邀约发送链路会不可用）")
        return True
    if tcp_open(MCP_EMAIL_PORT) and tcp_open(MCP_CALENDAR_PORT):
        skip("已在运行，复用")
        return True
    script = ROOT / "deploy" / "mock_mcp.py"
    if not script.exists():
        warn(f"缺 {script.name}，跳过 mock MCP")
        return True
    if args.dry_run:
        info(f"[dry-run] 启动 {script.name}（{MCP_EMAIL_PORT}/{MCP_CALENDAR_PORT}）")
        return True
    spawn("mock-mcp", [env["py"] or sys.executable, script], ROOT)
    got = wait_until(lambda: tcp_open(MCP_EMAIL_PORT) and tcp_open(MCP_CALENDAR_PORT), 30, "mock MCP 端口")
    (good if got else warn)("mock MCP 就绪" if got else "mock MCP 未就绪（不影响主链路，可忽略）")
    return True


# --------------------------------------------------------------------------- 步骤 4：agent
def step_agent(env: dict, args) -> bool:
    head("步骤 4/6 · agent（Python / FastAPI，:8001）")
    if args.no_agent:
        skip("按 --no-agent 跳过")
        return True
    if agent_ready():
        skip("已在运行且模型预热完成，复用")
        return True
    if tcp_open(AGENT_PORT) and not agent_health():
        bad(f"端口 {AGENT_PORT} 被其它程序占用（不是本项目的 agent）→ 先释放该端口")
        return False
    if args.dry_run:
        info(f"[dry-run] 在 agent/ 下启动 uvicorn app.main:app --port {AGENT_PORT}")
        return True

    cmd = [env["py"] or sys.executable, "-m", "uvicorn", "app.main:app",
           "--host", "0.0.0.0", "--port", str(AGENT_PORT)]
    if not args.no_reload:
        cmd.append("--reload")
    spawn("agent", cmd, AGENT_DIR)
    info(f"已拉起（日志 logs/agent.log），等待模型预热：首次加载 BGE-M3 约 30~60s")

    got = wait_until(agent_ready, args.wait_agent, "agent 就绪（chroma=ok 且 embedder=true）")
    if not got:
        h = agent_health()
        if h:
            bad(f"agent 进程活着但未就绪：{json.dumps(h.get('checks'), ensure_ascii=False)}")
            bad("chroma=fail → Chroma 容器没起来；embedder=false → 权重还在加载（再等等）或加载失败")
        else:
            bad(f"agent 未起来，看 logs/agent.log：")
            bad(tail((LOG_DIR / 'agent.log').read_text(encoding='utf-8', errors='replace')
                     if (LOG_DIR / 'agent.log').exists() else '', 15))
        return False
    good(f"agent 就绪：{json.dumps(got.get('checks'), ensure_ascii=False)}")
    return True


# --------------------------------------------------------------------------- 步骤 5：backend
def backend_binary() -> Path:
    return BACKEND_DIR / ("server.exe" if os.name == "nt" else "server")


def backend_stale() -> bool:
    exe = backend_binary()
    if not exe.exists():
        return True
    try:
        newest = max((p.stat().st_mtime for p in BACKEND_DIR.rglob("*.go")), default=0.0)
        return newest > exe.stat().st_mtime
    except Exception:                                   # noqa: BLE001
        return True


def step_backend(env: dict, args) -> bool:
    head("步骤 5/6 · backend（Go / Gin，:8080）")
    if args.no_backend:
        skip("按 --no-backend 跳过")
        return True
    if backend_ready():
        skip("已在运行且依赖全 ok，复用")
        return True
    if tcp_open(BACKEND_PORT) and not backend_health():
        bad(f"端口 {BACKEND_PORT} 被其它程序占用（不是本项目的 backend）→ 先释放该端口")
        return False

    exe = backend_binary()
    need_build = args.rebuild or backend_stale()
    if args.dry_run:
        info(f"[dry-run] {'go build -o ' + exe.name + ' ./cmd/server' if need_build else '复用已有二进制'}"
             f"，随后在 backend/ 目录启动（注意：必须 backend/ 作为工作目录）")
        return True

    if need_build:
        info("编译 backend（首次约 1~2 分钟）…")
        genv = os.environ.copy()
        genv.setdefault("GOPROXY", "https://goproxy.cn,direct")
        r = sh([env["go"], "build", "-o", exe.name, "./cmd/server"], cwd=BACKEND_DIR,
               timeout=900, env=genv)
        if r.returncode != 0:
            bad("编译失败：")
            bad(tail(r.stderr or r.stdout, 15))
            return False
        good(f"编译完成（{exe.name}）")
    else:
        skip("二进制是最新的，跳过编译（要强制重编加 --rebuild）")

    # 关键：工作目录必须是 backend/ —— 否则会先命中仓库根 .env（compose 拓扑）而连不上 MySQL
    spawn("backend", [exe], BACKEND_DIR)
    info("已拉起（日志 logs/backend.log，含启动迁移与 screening config）")

    got = wait_until(backend_ready, args.wait_backend, "backend /readyz 三项全 ok")
    if not got:
        j = http_json(f"http://127.0.0.1:{BACKEND_PORT}/readyz", timeout=6) or {}
        bad(f"backend 未就绪：{json.dumps(j.get('checks', j), ensure_ascii=False)}")
        logf = LOG_DIR / "backend.log"
        if logf.exists():
            bad("backend 日志尾部：")
            bad(tail(logf.read_text(encoding="utf-8", errors="replace"), 15))
        return False
    good(f"backend 就绪：{json.dumps({k: v.get('status') for k, v in (got.get('checks') or {}).items()}, ensure_ascii=False)}")
    return True


# --------------------------------------------------------------------------- 步骤 6：frontend
def step_frontend(env: dict, args) -> bool:
    head("步骤 6/6 · frontend（React / Vite，:3000）")
    if args.no_frontend:
        skip("按 --no-frontend 跳过")
        return True
    if frontend_ready():
        skip("已在运行，复用")
        return True
    if tcp_open(FRONTEND_PORT) and not frontend_ready():
        bad(f"端口 {FRONTEND_PORT} 被其它程序占用（首页不是本项目）→ 先释放该端口")
        return False
    if args.dry_run:
        info(f"[dry-run] 在 frontend/ 下执行 npm run dev{' -- --host 0.0.0.0' if not args.loopback else ''}")
        return True

    # vite 默认只监听 ::1（IPv6 回环），表现为 "127.0.0.1:3000 拒绝连接"。
    # 故默认带 --host 0.0.0.0（与 README 方式 A 一致）；只想本机访问加 --loopback。
    argv = npm_argv(["run", "dev"] + ([] if args.loopback else ["--", "--host", "0.0.0.0"]))
    spawn("frontend", argv, FRONTEND_DIR)
    info("已拉起（日志 logs/frontend.log，vite 把 /api 代理到 :8080）")
    got = wait_until(frontend_ready, args.wait_frontend, "frontend 首页 200")
    if not got:
        bad("frontend 未起来，看 logs/frontend.log：")
        logf = LOG_DIR / "frontend.log"
        if logf.exists():
            bad(tail(logf.read_text(encoding="utf-8", errors="replace"), 15))
        return False
    good(f"frontend 就绪：http://localhost:{FRONTEND_PORT}")
    return True


# --------------------------------------------------------------------------- start / status / stop
def cmd_start(args) -> int:
    t0 = time.time()
    emit(_c("1;36", "\nHireFlow 本机开发一键启动"))
    ok_pre, env = preflight(args, need_docker=not args.no_containers,
                            need_go=not args.no_backend, need_node=not args.no_frontend)
    if not ok_pre:
        return 2

    steps = []
    if not args.no_containers:
        steps.append(("containers", lambda: step_docker(env, args) and step_containers(env, args)))
    else:
        head("步骤 1-2/6 · 依赖容器")
        skip("按 --no-containers 跳过（假定 MySQL/Redis/Chroma 已在跑）")
    steps += [
        ("mock", lambda: step_mock(env, args)),
        ("agent", lambda: step_agent(env, args)),
        ("backend", lambda: step_backend(env, args)),
        ("frontend", lambda: step_frontend(env, args)),
    ]
    for _, fn in steps:
        if not fn():
            emit("")
            bad(f"启动中断（已耗时 {int(time.time() - t0)}s）。修完上面的问题后重跑即可，"
                f"已经就绪的服务会被自动复用。")
            return 1

    emit("")
    emit(_c("32;1", "═" * 64))
    if args.dry_run:
        good(f"预演结束（--dry-run：自检通过，未启动任何服务，耗时 {int(time.time() - t0)}s）")
        emit(_c("32;1", "═" * 64))
        emit("   去掉 --dry-run 即可真正启动：deploy\\dev_up.bat start")
        emit("")
        return 0
    good(f"全部就绪（本次耗时 {int(time.time() - t0)}s）")
    emit(_c("32;1", "═" * 64))
    emit(f"   前端入口    {_c('36;4', f'http://localhost:{FRONTEND_PORT}')}   ← 浏览器打开这个")
    emit(f"   backend     http://localhost:{BACKEND_PORT}/readyz      （依赖三项应全 ok）")
    emit(f"   agent       http://localhost:{AGENT_PORT}/healthz      （chroma=ok, embedder=true）")
    emit(f"   业务指标    http://localhost:{BACKEND_PORT}/metrics")
    emit(f"   AI 指标     http://localhost:{AGENT_PORT}/healthz/metrics")
    if not args.no_mock:
        emit(f"   mock MCP    邮件 http://localhost:{MCP_EMAIL_PORT}/docs · 日历 http://localhost:{MCP_CALENDAR_PORT}/docs")
    emit("")
    emit(f"   服务日志    logs\\<服务>.log        （agent / backend / frontend / mock-mcp）")
    emit(f"   停止服务    deploy\\dev_up.bat stop")
    emit(f"   查看状态    deploy\\dev_up.bat status")
    emit("")
    return 0


def cmd_status(args) -> int:
    env = {"docker": resolve_docker(), "py": venv_python()}
    head("容器")
    if not env["docker"]:
        bad("找不到 docker 命令")
    elif not docker_server_version(env["docker"]):
        bad("Docker 引擎未运行")
    else:
        good(f"Docker 引擎可用（Server {docker_server_version(env['docker'])}）")
        for name, spec in CONTAINERS.items():
            r = sh([env["docker"], "ps", "-a", "--filter", f"name=^{name}$",
                    "--format", "{{.State}}\t{{.Status}}"], timeout=60)
            line = (r.stdout or "").strip()
            state = line.split("\t")[0] if line else "missing"
            port_ok = tcp_open(spec["host_port"])
            if state == "running" and port_ok:
                good(f"{name:11} running  {spec['host_port']} 可连")
            elif state == "running":
                warn(f"{name:11} running  但 {spec['host_port']} 不可连")
            else:
                bad(f"{name:11} {state or 'missing'}  {spec['host_port']} {'可连' if port_ok else '不可连'}")

    head("服务")
    procs = [("agent", AGENT_PORT, agent_health), ("backend", BACKEND_PORT, backend_health),
             ("frontend", FRONTEND_PORT, frontend_ready)]
    for name, port, probe in procs:
        pid = read_pid(name)
        alive = f"pid={pid}" if pid else "非脚本启动"
        j = probe()
        if j:
            extra = ""
            if name == "agent":
                extra = f"  {json.dumps(j.get('checks'), ensure_ascii=False)}"
            good(f"{name:9} :{port} 健康  ({alive}){extra}")
        elif tcp_open(port):
            bad(f"{name:9} :{port} 端口被占但非本项目（{alive}）→ {pids_on_port(port)}")
        else:
            warn(f"{name:9} :{port} 未运行（{alive}）")

    if tcp_open(MCP_EMAIL_PORT) and tcp_open(MCP_CALENDAR_PORT):
        good(f"mock-mcp  :{MCP_EMAIL_PORT}/{MCP_CALENDAR_PORT} 运行中")
    else:
        warn(f"mock-mcp  :{MCP_EMAIL_PORT}/{MCP_CALENDAR_PORT} 未运行（面试邀约发送会失败）")

    if backend_ready():
        head("就绪")
        good(f"浏览器打开 http://localhost:{FRONTEND_PORT} 即可使用")
    return 0


def cmd_stop(args) -> int:
    head("停止应用服务")
    for name in ("frontend", "backend", "agent", "mock-mcp"):
        if name == "mock-mcp" and args.no_mock:
            continue
        pid = read_pid(name)
        if pid:
            kill_tree(pid)
            clear_pid(name)
            good(f"{name} 已停止（pid={pid}）")
        else:
            skip(f"{name} 不是本脚本启动的，跳过")
    # 兜底：端口还占着就按端口杀（只在确实还监听时）
    if args.force:
        for name, port in (("frontend", FRONTEND_PORT), ("backend", BACKEND_PORT), ("agent", AGENT_PORT)):
            for pid in pids_on_port(port):
                warn(f"强制结束占用 :{port} 的进程 pid={pid}")
                kill_tree(pid)
    if args.with_containers:
        head("停止依赖容器")
        docker = resolve_docker()
        for name in CONTAINERS:
            r = sh([docker, "stop", name], timeout=180) if docker else None
            (good if r and r.returncode == 0 else warn)(
                f"{name} 已停止" if r and r.returncode == 0 else f"{name} 停止失败/不存在")
    else:
        info("依赖容器保持运行（要一起停：deploy\\dev_up.bat stop --with-containers）")
    return 0


def cmd_init(args) -> int:
    head("生成本机开发 .env（已存在则跳过，绝不覆盖）")
    be_path, ag_path = BACKEND_DIR / ".env", AGENT_DIR / ".env"
    be, ag = parse_env(be_path), parse_env(ag_path)

    key = be.get("AGENT_INTERNAL_KEY") or ag.get("AGENT_INTERNAL_KEY") or secrets.token_hex(16)
    jwt = be.get("JWT_SECRET_KEY") or secrets.token_hex(32)
    llm = ag.get("LLM_API_KEY") or args.llm_key or "sk-REPLACE_WITH_YOUR_DEEPSEEK_KEY"

    if be_path.exists():
        skip(f"{be_path.relative_to(ROOT)} 已存在（{len(be)} 个键），未改动")
    else:
        be_path.write_text(
            "# 本机开发配置（由 deploy/dev_up.py init 生成）——已被 .gitignore 忽略，不会进仓库\n"
            "APP_ENV=development\n"
            f"HTTP_PORT={BACKEND_PORT}\n"
            f"DATABASE_URL=root:password@tcp(localhost:{MYSQL_PORT})/recruitment?charset=utf8mb4&parseTime=True&loc=Local\n"
            f"REDIS_URL=redis://localhost:{REDIS_PORT}/0\n"
            f"AGENT_BASE_URL=http://localhost:{AGENT_PORT}\n"
            f"AGENT_INTERNAL_KEY={key}\n"
            f"JWT_SECRET_KEY={jwt}\n"
            f"CORS_ORIGINS=http://localhost:{FRONTEND_PORT},http://localhost:5173\n",
            encoding="utf-8")
        good(f"已生成 {be_path.relative_to(ROOT)}（本地 localhost 拓扑）")

    if ag_path.exists():
        skip(f"{ag_path.relative_to(ROOT)} 已存在（{len(ag)} 个键），未改动")
    else:
        ag_path.write_text(
            "# 本机开发配置（由 deploy/dev_up.py init 生成）——已被 .gitignore 忽略，不会进仓库\n"
            "APP_ENV=development\n"
            f"LLM_API_KEY={llm}\n"
            "LLM_BASE_URL=https://api.deepseek.com/v1\n"
            "LLM_MODEL=deepseek-chat\n"
            "CHROMA_HOST=localhost\n"
            f"CHROMA_PORT={CHROMA_PORT}\n"
            f"AGENT_INTERNAL_KEY={key}\n"
            "\n"
            "# 面试邮件真实发送（不配置则邮件 MCP 走模拟模式：仅记录，收件人收不到）\n"
            "# SMTP_HOST=smtp.qq.com\n"
            "# SMTP_PORT=465\n"
            "# SMTP_USER=xxx@qq.com\n"
            "# SMTP_PASSWORD=xxxx        # QQ/163 用授权码，不是登录密码\n"
            "# SMTP_FROM=xxx@qq.com\n",
            encoding="utf-8")
        good(f"已生成 {ag_path.relative_to(ROOT)}")

    if llm.startswith("sk-REPLACE"):
        warn(f"agent/.env 的 LLM_API_KEY 还是占位值 → 请填入真实 DeepSeek key"
             f"（或重跑：dev_up.py init --llm-key sk-xxxx）")
    info("根目录 .env 仅 Docker Compose 部署需要，本机开发不用生成")
    return 0


# --------------------------------------------------------------------------- main
def _add_common(p: argparse.ArgumentParser) -> None:
    """全局开关：主命令与子命令都接受（argparse 默认不允许子命令后跟主命令参数）。"""
    p.add_argument("--dry-run", action="store_true", help="只做自检并打印将要执行的动作，不产生副作用")
    p.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    p.add_argument("--wait-docker", type=int, default=T_DOCKER, help=f"Docker 引擎等待上限秒（默认 {T_DOCKER}）")
    p.add_argument("--wait-container", type=int, default=T_CONTAINER, help=f"依赖端口等待上限秒（默认 {T_CONTAINER}）")
    p.add_argument("--wait-agent", type=int, default=T_AGENT, help=f"agent 预热等待上限秒（默认 {T_AGENT}）")
    p.add_argument("--wait-backend", type=int, default=T_BACKEND, help=f"backend 就绪等待上限秒（默认 {T_BACKEND}）")
    p.add_argument("--wait-frontend", type=int, default=T_FRONTEND, help=f"frontend 就绪等待上限秒（默认 {T_FRONTEND}）")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common(common)

    p = argparse.ArgumentParser(
        prog="dev_up.py", add_help=True, parents=[common],
        description="HireFlow 本机开发一键启动器（详见文件头注释）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  deploy\\dev_up.bat start                 一键启动全部\n"
               "  deploy\\dev_up.bat start --no-frontend   只起后端链路\n"
               "  deploy\\dev_up.bat restart --rebuild     重编 backend 后重启\n"
               "  deploy\\dev_up.bat stop --with-containers 连容器一起停\n")

    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("start", help="一键启动（不带子命令时的默认动作）", parents=[common])
    s.add_argument("--no-containers", action="store_true", help="不碰 Docker（假定依赖已在跑）")
    s.add_argument("--no-mock", action="store_true", help="不起 mock MCP 面试工具")
    s.add_argument("--no-agent", action="store_true", help="不起 agent")
    s.add_argument("--no-backend", action="store_true", help="不起 backend")
    s.add_argument("--no-frontend", action="store_true", help="不起 frontend")
    s.add_argument("--no-reload", action="store_true", help="agent 关闭热重载（--reload）")
    s.add_argument("--rebuild", action="store_true", help="强制重新编译 backend")
    s.add_argument("--loopback", action="store_true",
                   help="frontend 只监听本机回环（默认 0.0.0.0，与 README 方式 A 一致）")
    s.set_defaults(fn=cmd_start)

    st = sub.add_parser("status", help="查看状态：容器 / 端口 / 健康 / PID", parents=[common])
    st.set_defaults(fn=cmd_status)

    sp = sub.add_parser("stop", help="停止服务（默认保留依赖容器）", parents=[common])
    sp.add_argument("--with-containers", action="store_true", help="连三个依赖容器一起停")
    sp.add_argument("--force", action="store_true", help="按端口兜底强杀（不是本脚本启动的也杀）")
    sp.add_argument("--no-mock", action="store_true", help="跳过 mock MCP")
    sp.set_defaults(fn=cmd_stop)

    sub.add_parser("restart", help="重启（stop + start）", parents=[common])

    ip = sub.add_parser("init", help="生成 backend/.env 与 agent/.env（已存在则跳过）", parents=[common])
    ip.add_argument("--llm-key", default="", help="写入 agent/.env 的 DeepSeek key（缺省用占位值）")
    ip.set_defaults(fn=cmd_init)
    return p


def main(argv=None) -> int:
    _init_console()
    raw = list(argv) if argv is not None else sys.argv[1:]
    global USE_COLOR
    if "--no-color" in raw:
        USE_COLOR = False

    parser = build_parser()
    args = parser.parse_args(raw)
    if not args.cmd:                                    # 不带子命令 = start
        args = parser.parse_args(["start"] + raw)

    if args.cmd == "restart":
        stop_args = argparse.Namespace(with_containers=False, force=False, no_mock=False)
        cmd_stop(stop_args)
        time.sleep(2)
        start_argv = ["start" if a == "restart" else a for a in raw] or ["start"]
        if "start" not in start_argv:
            start_argv.insert(0, "start")
        return cmd_start(parser.parse_args(start_argv))

    return args.fn(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        emit("\n已中断（已启动的服务仍在后台运行，用 deploy\\dev_up.bat stop 停掉）")
        raise SystemExit(130)
