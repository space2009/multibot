"""CLI 一键安装：白名单命令、后台执行、日志可轮询。

边界：
- 命令只来自本文件的 ``INSTALL_RECIPES``。前端只能传 ``cli_id`` 与 ``method``，
  **不接受**前端传任何命令、路径或参数——这是本机 exec 的唯一入口，不能被当成通用 shell。
- 安装跑在后台线程，输出按行进程内缓存；进程重启即清空（一次性动作，不值得落库）。
- 同一 CLI 同时只允许一个安装任务，连点不会重复装。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

MISSING_PATH = "/ai/cli/missing"
INSTALL_PATH = "/ai/cli/{cli_id}/install"
JOB_PATH = "/ai/cli/install/{job_id}"

INSTALL_TIMEOUT_SEC = 900
MAX_LOG_LINES = 800
MAX_JOBS = 20

_NO_WINDOW = 0
if sys.platform == "win32":  # pragma: no cover - 平台相关
    _NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# 安装清单。npm 包名与 bin 名都按 npm view <pkg> bin 核对过；
# Kiro 是官方 MSI 安装器，可执行名是 kiro-cli（不是 kiro）。
INSTALL_RECIPES: dict[str, dict[str, Any]] = {
    "claude": {
        "name": "Claude Code",
        "bin": ["claude"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@anthropic-ai/claude-code",
                "args": [],
            },
            {
                "id": "ps1",
                "label": "官方安装脚本",
                "kind": "powershell",
                "script": "irm https://claude.ai/install.ps1 | iex",
            },
        ],
    },
    "codex": {
        "name": "Codex CLI",
        "bin": ["codex"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@openai/codex",
                "args": [],
            },
            {
                "id": "ps1",
                "label": "官方安装脚本",
                "kind": "powershell",
                "script": "irm https://chatgpt.com/codex/install.ps1 | iex",
            },
        ],
    },
    "doubao": {
        "name": "豆包 CLI",
        "bin": ["doubao"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@bytedance/doubao-cli",
                "args": ["--registry=https://registry.npmjs.org/"],
            }
        ],
    },
    "dsh": {
        "name": "DeepSeek Harness",
        "bin": ["dsh"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@deepseek-ai/dsh",
                "args": [],
            }
        ],
    },
    "qwen": {
        "name": "Qwen Code",
        "bin": ["qwen"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@qwen-code/qwen-code",
                "args": [],
            }
        ],
    },
    "codebuddy": {
        "name": "CodeBuddy",
        "bin": ["codebuddy"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@tencent-ai/codebuddy-code",
                "args": [],
            }
        ],
    },
    "opencode": {
        "name": "OpenCode",
        "bin": ["opencode"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@opencode/cli",
                "args": [],
            }
        ],
    },
    "kilo": {
        "name": "Kilo",
        "bin": ["kilo"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@kilocode/cli",
                "args": [],
            }
        ],
    },
    "copilot": {
        "name": "GitHub Copilot CLI",
        "bin": ["copilot"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "@github/copilot",
                "args": [],
            }
        ],
    },
    "freebuff": {
        "name": "Freebuff",
        "bin": ["freebuff"],
        "methods": [
            {
                "id": "npm",
                "label": "npm 全局安装",
                "kind": "npm",
                "package": "freebuff",
                "args": [],
            }
        ],
    },
    "kiro": {
        "name": "Kiro CLI",
        "bin": ["kiro-cli"],
        "methods": [
            {
                "id": "ps1",
                "label": "官方安装脚本（MSI）",
                "kind": "powershell",
                "script": "irm https://cli.kiro.dev/install.ps1 | iex",
            }
        ],
    },
}


class InstallError(RuntimeError):
    """可读的失败原因，直接回给前端。"""


def _find_npm() -> str | None:
    """找系统 npm，**跳过** sandbox_runtime 里那份。

    PATH 第一位常是豆包运行时自带的 node，用它的 npm 装全局包会装进沙箱目录，
    用户自己看不到，等于白装。所以按 PATH 顺序挑第一个非沙箱的 npm，
    再兜底常见安装位置。
    """
    for entry in str(os.environ.get("PATH") or "").split(os.pathsep):
        if not entry:
            continue
        for name in ("npm.cmd", "npm.exe", "npm"):
            candidate = os.path.join(entry, name)
            if os.path.isfile(candidate) and "sandbox_runtime" not in candidate.lower():
                return candidate
    fallbacks = [
        r"C:\Program Files\nodejs\npm.cmd",
        r"C:\Program Files (x86)\nodejs\npm.cmd",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        fallbacks.insert(0, os.path.join(appdata, "npm", "npm.cmd"))
    for candidate in fallbacks:
        if os.path.isfile(candidate):
            return candidate
    return None


def _npm_command(package: str, extra: list[str]) -> list[str]:
    npm = _find_npm()
    if not npm:
        raise InstallError("本机没有 npm，先装 Node.js（https://nodejs.org）再来")
    args = [npm, "install", "-g", package, *extra]
    # Windows 上 npm 是 .cmd，CreateProcess 不能直接执行，必须过一层 cmd。
    if sys.platform == "win32":
        return ["cmd.exe", "/c", *args]
    return args


def _powershell_command(script: str) -> list[str]:
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        raise InstallError("本机没有 PowerShell")
    return [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script]


def build_command(cli_id: str, method_id: str = "") -> tuple[str, list[str]]:
    """(方法 id, 命令行)。只认白名单，任何不认识的输入都当错误。"""
    recipe = INSTALL_RECIPES.get(cli_id)
    if recipe is None:
        raise InstallError(f"没有 {cli_id} 的安装方案")
    methods = recipe.get("methods") or []
    method = next((m for m in methods if m["id"] == method_id), None) or methods[0]
    kind = method.get("kind")
    if kind == "npm":
        return method["id"], _npm_command(str(method["package"]), list(method.get("args") or []))
    if kind == "powershell":
        return method["id"], _powershell_command(str(method["script"]))
    raise InstallError(f"未知安装方式：{kind}")


@dataclass
class InstallJob:
    id: str
    cli_id: str
    method: str
    command: list[str]
    state: str = "running"  # running / ok / failed
    lines: list[str] = field(default_factory=list)
    exit_code: int | None = None
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None

    def push(self, line: str) -> None:
        text = _ANSI_RE.sub("", line.rstrip())
        if not text:
            return
        self.lines.append(text)
        if len(self.lines) > MAX_LOG_LINES:
            del self.lines[: len(self.lines) - MAX_LOG_LINES]

    def as_dict(self, *, tail: int = 400) -> dict[str, Any]:
        return {
            "id": self.id,
            "cliId": self.cli_id,
            "method": self.method,
            "state": self.state,
            "exitCode": self.exit_code,
            "error": self.error,
            "startedAt": self.started_at,
            "endedAt": self.ended_at,
            "lineCount": len(self.lines),
            # 只回尾部：日志可能几百行，前端只需要滚动窗口
            "lines": self.lines[-tail:] if tail else [],
        }


class InstallManager:
    """安装任务表。同一 CLI 只跑一个，避免连点装两遍。"""

    def __init__(self, *, timeout_sec: float = INSTALL_TIMEOUT_SEC) -> None:
        self.timeout_sec = float(timeout_sec)
        self._jobs: dict[str, InstallJob] = {}
        self._lock = threading.Lock()

    def _running_for(self, cli_id: str) -> InstallJob | None:
        for job in self._jobs.values():
            if job.cli_id == cli_id and job.state == "running":
                return job
        return None

    def start(self, cli_id: str, method_id: str = "") -> InstallJob:
        if cli_id not in INSTALL_RECIPES:
            raise InstallError(f"没有 {cli_id} 的安装方案")
        with self._lock:
            running = self._running_for(cli_id)
            if running is not None:
                return running
            method, command = build_command(cli_id, method_id)
            job = InstallJob(
                id=uuid.uuid4().hex[:12],
                cli_id=cli_id,
                method=method,
                command=command,
            )
            job.push("$ " + " ".join(command))
            self._jobs[job.id] = job
            self._trim()
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def get(self, job_id: str) -> InstallJob | None:
        return self._jobs.get(job_id)

    def running_job(self, cli_id: str) -> InstallJob | None:
        with self._lock:
            return self._running_for(cli_id)

    def _trim(self) -> None:
        if len(self._jobs) <= MAX_JOBS:
            return
        finished = sorted(
            (j for j in self._jobs.values() if j.state != "running"),
            key=lambda j: j.started_at,
        )
        for job in finished[: len(self._jobs) - MAX_JOBS]:
            self._jobs.pop(job.id, None)

    def _run(self, job: InstallJob) -> None:
        env = dict(os.environ)
        # npm 装在 %APPDATA%\npm，装完要让“立刻重扫”能找到它
        if sys.platform == "win32":
            appdata = env.get("APPDATA")
            if appdata:
                npm_dir = os.path.join(appdata, "npm")
                if npm_dir not in env.get("PATH", ""):
                    env["PATH"] = npm_dir + os.pathsep + env.get("PATH", "")
        try:
            proc = subprocess.Popen(
                job.command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(os.path.expanduser("~")),
                creationflags=_NO_WINDOW,
                shell=False,
            )
        except OSError as exc:
            job.state = "failed"
            job.error = f"起不了安装进程：{exc.strerror or exc}"
            job.push(job.error)
            job.ended_at = time.time()
            return

        def _pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                job.push(line)

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()
        try:
            code = proc.wait(timeout=self.timeout_sec)
        except subprocess.TimeoutExpired:
            proc.kill()
            job.state = "failed"
            job.error = f"安装超时（>{int(self.timeout_sec)}s），已中止"
            job.push(job.error)
            reader.join(timeout=2)
            job.ended_at = time.time()
            return

        reader.join(timeout=5)
        job.exit_code = code
        job.state = "ok" if code == 0 else "failed"
        if code != 0 and not job.error:
            job.error = f"安装脚本退出码 {code}"
        job.push(f"[结束] 退出码 {code}")
        job.ended_at = time.time()


def missing_payload(found_ids: set[str], manager: InstallManager | None = None) -> dict[str, Any]:
    """未装但有安装方案的 CLI。给前端渲染“一键安装”。"""
    items: list[dict[str, Any]] = []
    for cli_id, recipe in INSTALL_RECIPES.items():
        if cli_id in found_ids:
            continue
        job = None
        if manager is not None:
            job = manager.running_job(cli_id)
        items.append(
            {
                "id": cli_id,
                "name": recipe["name"],
                "bin": list(recipe.get("bin") or []),
                "methods": [
                    {"id": m["id"], "label": m["label"]} for m in recipe.get("methods") or []
                ],
                "installing": job.as_dict(tail=0)["id"] if job else None,
            }
        )
    return {
        "missing": items,
        "hasNpm": bool(_find_npm()),
        "hasPowershell": bool(shutil.which("powershell") or shutil.which("pwsh")),
    }


def attach_cli_install_routes(app: Any, *, manager: InstallManager, found_ids) -> None:
    """安装端点。``found_ids`` 是可调用对象，返回当前已装 CLI 的 id 集合。"""
    from fastapi import Body, HTTPException

    @app.get(MISSING_PATH, name="ai.cli.missing")
    def ai_cli_missing() -> dict[str, Any]:
        return missing_payload(set(found_ids()), manager)

    @app.post(INSTALL_PATH, name="ai.cli.install")
    def ai_cli_install(cli_id: str, payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        method = str((payload or {}).get("method") or "")
        try:
            job = manager.start(cli_id, method)
        except InstallError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return job.as_dict()

    @app.get(JOB_PATH, name="ai.cli.install.job")
    def ai_cli_install_job(job_id: str, tail: int = 400) -> dict[str, Any]:
        job = manager.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="没有这个安装任务")
        return job.as_dict(tail=max(0, min(int(tail), MAX_LOG_LINES)))


__all__ = [
    "INSTALL_RECIPES",
    "InstallError",
    "InstallJob",
    "InstallManager",
    "attach_cli_install_routes",
    "build_command",
    "missing_payload",
]