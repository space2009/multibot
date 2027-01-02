# -*- coding: utf-8 -*-
"""Worker 运行时：把「一个临时会话干一件事，干完就收」做成 bot 能调用的东西。

一条 worker 的一生：
    spawn   → 建隔离工作区（可选 worktree）+ 借父 bot 的 CLI 模型起一轮（不落历史）
    running → 有租约：chat_id 写进台账，pid 从日志里取，收工时由 sweep 判定
    done    → 结论进台账，并给父 bot 留一条回报（下一个回合边界注入）
    终态     → 只能被 stop / prune 收掉，不会再自己动

三条硬边界（对齐 Orca 的 subagent 语义）：
1. **深度闸**：``depth >= max_depth`` 直接拒。广度靠这个而不是靠模型自觉——
   worker 那边连工具都拿不到（MCP 配置根本不给它），后端再拦一层。
2. **租约**：一个 worker 同时只有一个 chat_id + 一个进程树。后端重启过就按孤儿
   收割，绝不出现「界面说在跑、实际没人跑」。
3. **不打断父会话**：worker 用合成 bot id 跑（``<父id>~<workerId>``），
   不占父 bot 的「正在跑」槽，也不会把父会话从日志里顶掉。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from . import worktree
from .store import (
    ASK_ANSWERED,
    ASK_EXPIRED,
    ASK_PENDING,
    RUNNING_STATES,
    TERMINAL_STATES,
    WAKE_KINDS,
    WorkerStore,
)

logger = logging.getLogger(__name__)

__all__ = ["WorkerError", "WorkerRuntime", "WORKER_PERSONA"]

_RESULT_CHARS = 20_000
_NOTICE_CHARS = 600
_MAX_WAIT_SEC = 900
# 提问等答案的上限。CLI 侧对单次工具调用也有自己的超时，给太长等于让 worker
# 干等着被掐断；默认 10 分钟，够父 bot 被叫醒后答一句。
_ASK_DEFAULT_SEC = 600
_ASK_MAX_SEC = 1800
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

WORKER_PERSONA = """\
你是 worker：一个临时会话，只做下面这一件事，做完就结束。

- 没有人盯着你：能自己查就自己查、能自己跑就自己跑，**默认自己拿主意**。
- 只有一种情况可以停下来问：这个选择一旦猜错，活儿就白干了，而且你自己查不出来
  （比如要在两套互斥的方案里选一套、要动不属于这个任务的目录）。这时候用 multibot ask
  问，把选项和你的倾向写清楚，然后原地等答案 —— 一次任务里最多问两次。
- 干到一半有值得让人知道的进展（跑通了、换路线了、发现前提是错的），用 multibot note
  说一句，说完继续干，不要等回应。
- 结论要落得住：改了什么文件、跑了什么命令、结果是什么。拿不到就说拿不到，不要编。
  自己拍板过的决定，在结论里写明「我按 X 决定，因为……」，别让它悄悄过去。
- 你不能再派 worker（没有这个能力）；需要拆活儿就直接说清怎么拆。
- 这一轮结束即终止，不保留记忆，所以结论必须写在回答里，别指望"下次再说"。
"""


class WorkerError(RuntimeError):
    """派活被拒（深度/容量/参数）。``code`` 给调用方做分支用。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        if sys.platform == "win32":  # pragma: no cover - 平台相关
            done = subprocess.run(
                ["tasklist", "/FI", f"PID eq {int(pid)}", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=_NO_WINDOW,
            )
            return str(pid) in (done.stdout or "")
        os.kill(int(pid), 0)
        return True
    except Exception:  # noqa: BLE001 - 查不到就当死了，宁可早收也不留幽灵
        return False


class WorkerRuntime:
    def __init__(
        self,
        *,
        chat: Any,
        bot_store: Any,
        project_root: Path,
        state_dir: Path,
        max_running: int = 100,
        max_depth: int = 1,
        default_verify: str = "",
    ) -> None:
        self.chat = chat
        self.bot_store = bot_store
        self.project_root = Path(project_root).resolve()
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = WorkerStore(self.state_dir / "workers.json")
        self.max_running = max(1, int(max_running or 1))
        self.max_depth = max(1, int(max_depth or 1))
        self.default_verify = str(default_verify or "")
        self.token = self._load_token()
        self.tool_bin = self.state_dir / "bin"
        # 收尾互斥：sweep 同时被 3 秒轮询线程和同步路由的工作线程调。
        # 必须是线程锁 —— asyncio.Lock 在 to_thread / 线程池里用不了，也不该跨线程持有。
        self._sweep_mutex = threading.Lock()

    # ---------- 启动期装配 ----------

    def _load_token(self) -> str:
        path = self.state_dir / "workers.token"
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if not text:
            text = secrets.token_hex(16)
            try:
                path.write_text(text, encoding="utf-8")
            except OSError:
                pass
        return text

    def bind_port(self, port: int) -> None:
        """后端实际端口：MCP 子进程靠它回连（源码直跑、换端口都按这个走）。"""
        try:
            (self.state_dir / "backend.json").write_text(
                json.dumps({"port": int(port), "pid": os.getpid()}), encoding="utf-8"
            )
        except OSError:
            logger.warning("写 backend.json 失败", exc_info=True)

    def api_base(self) -> str:
        port = 0
        try:
            payload = json.loads((self.state_dir / "backend.json").read_text(encoding="utf-8"))
            port = int(payload.get("port") or 0)
        except (OSError, ValueError):
            port = 0
        port = port or int(os.environ.get("MULTIBOT_BACKEND_PORT") or 0) or 8790
        return f"http://127.0.0.1:{port}"

    def write_tool_shims(self) -> str:
        """写 ``multibot`` 命令：工具面的唯一入口，放在一个目录里由 PATH 带进子进程。

        为什么绕一层 ``multibot_launcher.py`` 而不是把目标路径直接写进 ``.cmd``：
        cmd.exe 按**当前代码页**读批处理文件，项目根一旦是中文路径（本机就是
        ``E:\\myworkspace\\多bot协作系统``），在没开 UTF-8 的机器上那行会被读成乱码，
        命令就静默失效。现在 ``.cmd`` 里只有 ASCII 的 ``%~dp0`` 和一个文件名，中文路径
        写在 launcher 里 —— Python 读源文件固定按 UTF-8，跟代码页无关。

        为什么用脚本绝对路径而不是 ``-m core.tools``：worker 的 cwd 是隔离工作树，
        ``-m`` 会把 cwd 放进 sys.path 最前面，于是加载的是**工作树里那份 core** ——
        工作树是从某个提交 checkout 的，拿不到没提交的改动，工具表就是旧的。

        打包成 exe 后没有 python 解释器，直接 ``<exe> tools``（app.py 在那里分发）。
        """
        frozen = bool(getattr(sys, "frozen", False))
        self.tool_bin.mkdir(parents=True, exist_ok=True)
        if frozen:
            cmd_target = f'"{sys.executable}" tools'
            sh_target = f'"{sys.executable}" tools'
        else:
            launcher = self.tool_bin / "multibot_launcher.py"
            launcher.write_text(
                "# -*- coding: utf-8 -*-\n"
                '"""`multibot` 的启动器：把中文路径留在 Python 里，别让 cmd.exe 去读。"""\n'
                "import runpy\n"
                "import sys\n"
                "\n"
                f"TARGET = {str(self.project_root / 'core' / 'tools.py')!r}\n"
                "\n"
                "if __name__ == '__main__':\n"
                "    sys.argv = [TARGET, *sys.argv[1:]]\n"
                "    runpy.run_path(TARGET, run_name='__main__')\n",
                encoding="utf-8",
            )
            cmd_target = f'"{sys.executable}" "%~dp0{launcher.name}"'
            sh_target = f'"{sys.executable}" "$(dirname "$0")/{launcher.name}"'
        try:
            # 按字节写：文本模式会把 \n 再翻成 \r\n，批处理里就多出空行。
            (self.tool_bin / "multibot.cmd").write_bytes(
                f"@echo off\r\n{cmd_target} %*\r\n".encode("ascii", errors="replace")
            )
            shim = self.tool_bin / "multibot"
            shim.write_bytes(f'#!/bin/sh\nexec {sh_target} "$@"\n'.encode("utf-8"))
            shim.chmod(0o755)
        except OSError:
            logger.warning("写 multibot 命令失败", exc_info=True)
        return str(self.tool_bin)

    def startup_reconcile(self) -> int:
        """后端刚起来：台账里还 running 的 worker 一律是孤儿。

        父后端已经不在了，它们的进程树没人管 —— 先杀，再按 orphaned 收尾，
        否则界面会一直显示在跑，还会挡住新的派活名额。
        """
        killed = 0
        for row in self.store.running():
            wid = str(row.get("id") or "")
            chat_id = str(row.get("chat_id") or "")
            pid = None
            if chat_id:
                try:
                    pid = self.chat.journal.pid_of(chat_id)
                except Exception:  # noqa: BLE001 - 日志读不到不影响收割
                    pid = None
            if pid and _pid_alive(pid):
                try:
                    subprocess.run(
                        ["taskkill", "/pid", str(pid), "/T", "/F"],
                        capture_output=True,
                        timeout=8,
                        creationflags=_NO_WINDOW,
                    )
                    killed += 1
                except Exception:  # noqa: BLE001
                    logger.warning("收孤儿 worker 进程失败 %s", pid, exc_info=True)
            self.store.update(
                wid,
                state="orphaned",
                reason="后端重启，这一轮已无执行者",
                ended_at=time.time(),
            )
        if killed:
            logger.info("重启收割：杀掉 %s 个孤儿 worker 进程", killed)
        return killed

    # ---------- 派活 ----------

    async def spawn(
        self,
        *,
        parent_bot_id: str,
        prompt: str,
        depth: int = 0,
        label: str = "",
        cli_id: str | None = None,
        model: str | None = None,
        isolation: str = "worktree",
        repo: str | None = None,
        replaces: str = "",
    ) -> dict[str, Any]:
        """起一个 worker，立刻返回台账行（含 id，不含结论）。

        **必须在这个进程的事件循环里调**：``chat.start`` 要 ``ensure_future`` 一个
        后台 task，从线程池（同步路由）里调会报 "There is no current event loop"。
        建工作树是子进程，扔 to_thread 去等，别把事件循环占住。
        """
        text = str(prompt or "").strip()
        if not text:
            raise WorkerError("empty", "prompt 是空的：worker 得知道要干什么")
        if int(depth or 0) >= self.max_depth:
            raise WorkerError(
                "depth",
                f"深度到顶了（max_depth={self.max_depth}）：worker 不能再派 worker。"
                "要拆活儿就把它写成一个 worker 的任务，别在 worker 里继续分。",
            )
        parent = self.bot_store.get(parent_bot_id) if self.bot_store is not None else None
        if self.bot_store is not None and parent is None:
            raise WorkerError("unknown_bot", f"没有这个 bot：{parent_bot_id}")

        row_cli = str(cli_id or (parent or {}).get("cliId") or "").strip()
        if not row_cli:
            raise WorkerError("no_cli", "父 bot 没绑 CLI，worker 不知道用谁跑")
        try:
            resolved = self.chat.resolve_path(row_cli)
        except Exception:  # noqa: BLE001
            resolved = None
        if not resolved:
            raise WorkerError("no_cli", f"CLI「{row_cli}」没探测到，worker 起不来")

        # 容量：按「还没收工」的算。满了直接把在跑的清单一并回给调用方，
        # 让它自己决定是等还是停一个 —— 排队是额外的状态机，这版不做。
        running = self.store.list(states=RUNNING_STATES, limit=10_000)
        if len(running) >= self.max_running:
            brief = "、".join(f"{r['id']}({r.get('label') or ''})" for r in running[:6])
            raise WorkerError(
                "busy",
                f"同时在跑的 worker 已经到上限 {self.max_running} 个：{brief}。"
                "先用 multibot stop --id <worker> 停掉不要的，或等它干完。",
            )

        wid = self.store.new_id()
        mode = "worktree" if str(isolation or "").strip() in ("worktree", "wt", "") else "none"
        repo_path = str(Path(str(repo or self.project_root)).resolve())
        cwd = ""
        branch = ""
        if mode == "worktree":
            try:
                wt_path, branch = await asyncio.to_thread(worktree.ensure, repo_path, wid)
            except worktree.WorktreeError as exc:
                raise WorkerError("worktree", f"建隔离工作区失败：{exc}") from exc
            cwd = str(wt_path)
        else:
            # 不隔离时落在父 bot 自己的家里：共用目录，改动互相可见。
            home = None
            if self.bot_store is not None:
                try:
                    home = self.bot_store.home_of(parent_bot_id)
                except Exception:  # noqa: BLE001
                    home = None
            cwd = str(home or self.project_root)

        now = time.time()
        # 子进程的层数 = 调用方层数 + 1。少传这一步，worker 会以 depth=0 起：
        # 拿得到 spawn/respawn 工具，深度闸整条失效（env 也按这个值写给 MCP）。
        child_depth = int(depth or 0) + 1
        row: dict[str, Any] = {
            "id": wid,
            "label": str(label or "").strip()[:40] or text.splitlines()[0][:24],
            "parent_bot_id": parent_bot_id,
            "parent_name": str((parent or {}).get("name") or ""),
            "depth": child_depth,
            "cli_id": row_cli,
            "model": str(model or ""),
            "level": "act",
            "prompt": text,
            "repo": repo_path if mode == "worktree" else "",
            "cwd": cwd,
            "branch": branch,
            "isolation": mode,
            "state": "starting",
            "reason": "",
            "result": "",
            "chat_id": "",
            "replaces": str(replaces or ""),
            "replaced_by": "",
            "created_at": now,
            "started_at": 0.0,
            "ended_at": 0.0,
            "merged": None,
        }
        self.store.add(row)

        synthetic = self._synthetic_bot(wid, parent_bot_id)
        try:
            chat_id = self.chat.start(
                bot_id=synthetic,
                cli_id=row_cli,
                message=text,
                with_history=False,
                model=str(model or "") or None,
                record=False,
                cwd=cwd,
                level="act",
                persona=WORKER_PERSONA,
                turn_key=synthetic,
                depth=child_depth,
            )
        except Exception as exc:  # noqa: BLE001 - 起不来就把登记撤了，别留半条命
            self.store.update(wid, state="failed", reason=f"起不来：{exc}", ended_at=time.time())
            raise WorkerError("spawn", f"worker 起不来：{exc}") from exc

        row = self.store.update(wid, state="running", chat_id=chat_id, started_at=time.time()) or row
        if replaces:
            self.store.update(replaces, replaced_by=wid)
        return {**row, "synthetic_bot_id": synthetic}

    async def respawn(self, worker_id: str) -> dict[str, Any]:
        """拿同一个任务重派一个新的：旧 worker 先停，任务原文照搬。

        重派不复用旧工作区（``wt-<旧id>`` 可能被改动弄得半死不活），新 worker 拿
        一个新的 worktree；旧分支留着，要不要合由 bot 定。
        """
        old = self.store.get(worker_id)
        if old is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        if str(old.get("state") or "") in RUNNING_STATES:
            await self.stop(worker_id, reason="被新 worker 顶替")
        # 重派是「同一个任务换个人」，不是往深一层派。旧 worker 自己就是 depth 1，
        # 它顶替出来的新 worker 也必须停在 depth 1 —— 按旧的层数减一当调用方层数传，
        # 少了这一句，每次重派都把层数抹回 0，深度闸就成了摆设。
        caller_depth = max(0, int(old.get("depth") or 1) - 1)
        return await self.spawn(
            parent_bot_id=str(old.get("parent_bot_id") or ""),
            prompt=str(old.get("prompt") or ""),
            depth=caller_depth,
            label=str(old.get("label") or ""),
            cli_id=str(old.get("cli_id") or "") or None,
            model=str(old.get("model") or "") or None,
            isolation=str(old.get("isolation") or "worktree"),
            repo=str(old.get("repo") or "") or None,
            replaces=worker_id,
        )

    @staticmethod
    def _synthetic_bot(worker_id: str, parent_bot_id: str) -> str:
        # 合成 id：不占父 bot 的「正在跑」槽，也不会把父会话从日志里顶掉。
        return f"{parent_bot_id}~{worker_id}"

    # ---------- 状态与结论 ----------

    def sweep_once(self) -> int:
        """把「日志里已经收尾」的 worker 落成终态，并给父 bot 留回报。

        这条会被两个地方同时调（3 秒轮询线程 + 同步路由的工作线程）：抢不到锁就
        直接返回 0，下一拍再来 —— 让人等着抢锁没意义，后台本来就在循环。
        """
        if not self._sweep_mutex.acquire(blocking=False):
            return 0
        try:
            return self._sweep_locked()
        finally:
            self._sweep_mutex.release()

    def _sweep_locked(self) -> int:
        changed = 0
        for row in self.store.running():
            wid = str(row.get("id") or "")
            chat_id = str(row.get("chat_id") or "")
            if not chat_id:
                if time.time() - float(row.get("created_at") or 0) > 60:
                    self.store.update(
                        wid, state="failed", reason="没起来（没有 chat 记录）", ended_at=time.time()
                    )
                    self._notify(wid)
                    changed += 1
                continue
            try:
                state = self.chat.journal.state(chat_id)
            except Exception:  # noqa: BLE001
                continue
            if state is None:
                self.store.update(
                    wid, state="failed", reason="日志里没有这一轮", ended_at=time.time()
                )
                self._notify(wid)
                changed += 1
                continue
            status = str(state.get("status") or "")
            if status in RUNNING_STATES:
                # 状态还 running，但进程没了：孤儿。晚 3 秒再判，避免刚起来那一下误杀。
                pid = None
                try:
                    pid = self.chat.journal.pid_of(chat_id)
                except Exception:  # noqa: BLE001
                    pid = None
                alive = _pid_alive(pid) if pid else True
                idle = time.time() - float(state.get("last_activity_at") or time.time())
                if not alive and idle > 3:
                    try:
                        self.chat.journal.finish_if_running(
                            chat_id, status="error", reason="进程已退出，没有人收尾"
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    self._finalize(row, "orphaned", "进程已退出，没有人收尾")
                    changed += 1
                continue
            final = self._result_text(chat_id)
            if status == "done":
                self._finalize(row, "done" if final else "failed", "" if final else "这一轮没有产出正文")
            elif status == "aborted":
                self._finalize(row, "stopped", str(state.get("reason") or "被中止"))
            else:
                self._finalize(
                    row, "failed", str(state.get("reason") or f"这一轮以 {status} 结束")
                )
            changed += 1
        return changed

    def _result_text(self, chat_id: str) -> str:
        try:
            tail = self.chat.journal.text_tail(chat_id)
        except Exception:  # noqa: BLE001
            return ""
        text = str(tail.get("assistant") or "").strip()
        return text[:_RESULT_CHARS]

    def _snapshot(self, row: dict[str, Any]) -> None:
        """把 worker 工作树里的改动落成提交。

        worker 只会"写文件"，不会自己 commit；不落提交，``base...branch`` 就看不见
        它的改动（diff 空、merge 说没东西可合）。所以收工和合并前各落一次，幂等。
        """
        wid = str(row.get("id") or "")
        repo = str(row.get("repo") or "")
        if not repo or str(row.get("isolation") or "") != "worktree":
            return
        try:
            snap = worktree.commit_all(
                repo, wid, message=f"worker {wid}: {row.get('label') or ''}".strip()
            )
        except worktree.WorktreeError as exc:
            self.store.update(wid, snapshot={"committed": False, "reason": str(exc)})
            return
        self.store.update(wid, snapshot=snap)

    def _finalize(self, row: dict[str, Any], state: str, reason: str) -> None:
        wid = str(row.get("id") or "")
        # 手上的 row 可能是几秒前的快照：这期间 stop() 或另一拍 sweep 已经收过尾了。
        # 已经不是 running 就别再落一次终态、也别再发一条回报。
        fresh = self.store.get(wid)
        if fresh is None or str(fresh.get("state") or "") not in RUNNING_STATES:
            return
        self._snapshot(row)
        if state == "done":
            result = self._result_text(str(row.get("chat_id") or ""))
        else:
            result = self._result_text(str(row.get("chat_id") or "")) or str(row.get("result") or "")
        self.store.update(
            wid,
            state=state,
            reason=str(reason or ""),
            result=result[:_RESULT_CHARS],
            ended_at=time.time(),
        )
        self._notify(wid)

    def _notify(self, worker_id: str) -> None:
        row = self.store.get(worker_id)
        if not row:
            return
        excerpt = str(row.get("result") or "").strip() or str(row.get("reason") or "").strip()
        self.store.add_notice(
            worker_id=worker_id,
            parent_bot_id=str(row.get("parent_bot_id") or ""),
            state=str(row.get("state") or ""),
            excerpt=excerpt[:_NOTICE_CHARS],
            kind="done",
        )

    def get(self, worker_id: str) -> dict[str, Any]:
        self.sweep_once()
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        return self._public(row)

    def list(self, *, parent_bot_id: str = "", states: Iterable[str] | None = None) -> list[dict[str, Any]]:
        self.sweep_once()
        picked = tuple(states) if states else None
        return [
            self._public(row)
            for row in self.store.list(parent_bot_id=parent_bot_id, states=picked)
        ]

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        """对外一行：去掉内部字段，结论只给头尾，全文走 output。"""
        keep = (
            "id", "label", "state", "reason", "cli_id", "model", "isolation", "branch",
            "depth", "cwd", "repo", "parent_bot_id", "parent_name", "chat_id", "created_at",
            "started_at", "ended_at", "merged", "replaces", "replaced_by",
        )
        out = {key: row.get(key) for key in keep}
        out["result"] = str(row.get("result") or "")
        out["resultHead"] = str(row.get("result") or "")[:800]
        return out

    def output(self, worker_id: str, *, tail: int = 6000) -> dict[str, Any]:
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        self.sweep_once()
        row = self.store.get(worker_id) or row
        chat_id = str(row.get("chat_id") or "")
        text = ""
        tools: list[dict[str, Any]] = []
        if chat_id:
            try:
                text = str(self.chat.journal.text_tail(chat_id).get("assistant") or "")
            except Exception:  # noqa: BLE001
                text = ""
            try:
                for event in self.chat.journal.events(chat_id, after=0, limit=400):
                    # events() 已经把 payload 解包成顶层字段，类型在 type 上；
                    # 以前读 payload/kind，永远取不到东西，tools 恒为空。
                    if event.get("type") != "tool":
                        continue
                    tools.append(
                        {
                            "name": event.get("name"),
                            "summary": event.get("summary"),
                            "status": event.get("status"),
                        }
                    )
            except Exception:  # noqa: BLE001
                pass
        return {
            "id": worker_id,
            "state": row.get("state"),
            "reason": row.get("reason"),
            "text": text[-max(200, int(tail)):],
            "tools": tools[-30:],
        }

    def wait(self, worker_ids: list[str], *, timeout: float = 120.0) -> dict[str, Any]:
        """等到这些 worker 全部收工，或超时。返回各自状态，不抛错。"""
        wanted = [str(w) for w in worker_ids if str(w).strip()]
        if not wanted:
            raise WorkerError("empty", "要等哪些 worker？给 ids")
        deadline = time.monotonic() + max(1.0, min(float(timeout or 120), _MAX_WAIT_SEC))
        while True:
            self.sweep_once()
            rows = [self.store.get(w) for w in wanted]
            missing = [w for w, row in zip(wanted, rows) if row is None]
            if missing:
                raise WorkerError("not_found", "没有这些 worker：" + "、".join(missing))
            pending = [r for r in rows if str((r or {}).get("state")) in RUNNING_STATES]
            if not pending or time.monotonic() >= deadline:
                return {
                    "timedOut": bool(pending),
                    "workers": [
                        {
                            "id": (r or {}).get("id"),
                            "state": (r or {}).get("state"),
                            "reason": (r or {}).get("reason"),
                            "result": str((r or {}).get("result") or "")[:2000],
                        }
                        for r in rows
                    ],
                }
            time.sleep(1.0)

    async def stop(self, worker_id: str, *, reason: str = "被 bot 停掉") -> dict[str, Any]:
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        if str(row.get("state") or "") in TERMINAL_STATES:
            return self._public(row)
        synthetic = self._synthetic_bot(worker_id, str(row.get("parent_bot_id") or ""))
        try:
            self.chat.abort(synthetic)
        except Exception:  # noqa: BLE001 - 杀不到也要把台账落定
            logger.warning("停 worker 失败 %s", worker_id, exc_info=True)
        # 停之前它可能已经改了一半：先落成提交，不然这些改动合不上也看不全。
        self._snapshot(row)
        self.store.update(worker_id, state="stopped", reason=reason, ended_at=time.time())
        return self._public(self.store.get(worker_id) or row)

    # ---------- 工作树 ----------

    def diff(self, worker_id: str, *, limit: int = 40_000) -> dict[str, Any]:
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        repo = str(row.get("repo") or "")
        if not repo:
            raise WorkerError("no_worktree", "这个 worker 没有隔离工作区（isolation=none），改动就在它自己的工作目录里")
        self._snapshot(row)
        try:
            files = worktree.changed_files(repo, worker_id)
            patch = worktree.diff_text(repo, worker_id, limit=limit)
            pending = worktree.pending_files(repo, worker_id)
        except worktree.WorktreeError as exc:
            raise WorkerError("git", str(exc)) from exc
        return {
            "id": worker_id,
            "branch": row.get("branch"),
            "files": files,
            "pending": pending,
            "patch": patch,
        }

    def merge(
        self, worker_id: str, *, verify: str = "", commit: bool = True
    ) -> dict[str, Any]:
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        repo = str(row.get("repo") or "")
        if not repo:
            raise WorkerError("no_worktree", "这个 worker 没有隔离工作区，没有东西可合")
        self._snapshot(row)
        try:
            result = worktree.merge(
                repo,
                worker_id,
                verify=str(verify or self.default_verify),
                commit=bool(commit),
            )
        except worktree.WorktreeError as exc:
            raise WorkerError("git", str(exc)) from exc
        if result.get("state") in ("merged", "merged_uncommitted"):
            # 合进去了，工作树目录就没用了：不在这里清，它会在仓库同级一直堆着，
            # 等到 prune(hours=24) 才收，等于留一堆 wt-worker-* 给人看。
            cleaned = self._cleanup_worktree(row, merged=result.get("state") == "merged")
            result = {**result, "cleaned": cleaned}
            self.store.update(worker_id, merged={**result, "at": time.time()})
        return result

    def _cleanup_worktree(self, row: dict[str, Any], *, merged: bool = False) -> dict[str, Any]:
        """合并成功后立刻清掉隔离目录；已落成提交的合并连分支一起清。

        合之前 ``_snapshot`` 已经把没提交的改动落成提交，分支里是全量的，目录只是一份
        副本 —— 留着只会让仓库同级堆满 ``wt-worker-*``。分支同理：改动进了主分支之后它
        就是一份重复的副本，留着唯一的用处是回看 diff 和重试合并，那都发生在合并之前。

        两种不能删的情况：目录里还有没落成提交的文件（只存在于目录里的活）；``--no-commit``
        合并（``merged_uncommitted``，改动合进工作区但没提交，等于还没落定，分支是退路）。
        """
        wid = str(row.get("id") or "")
        repo = str(row.get("repo") or "")
        if not repo or str(row.get("isolation") or "") != "worktree":
            return {"state": "skipped", "reason": "不是隔离工作树"}
        try:
            pending = worktree.pending_files(repo, wid)
        except worktree.WorktreeError as exc:
            return {"state": "kept", "reason": f"查不到未提交文件：{exc}"}
        if pending:
            return {
                "state": "kept",
                "reason": f"目录里还有 {len(pending)} 个没提交的文件，先留着："
                + "、".join(pending[:5]),
            }
        path = worktree.path_for(repo, wid)
        try:
            worktree.remove(repo, wid)
        except worktree.WorktreeError as exc:
            logger.warning("合并后清工作树失败 worker=%s", wid, exc_info=True)
            return {"state": "failed", "reason": str(exc)}
        out: dict[str, Any] = {"state": "removed", "path": path.as_posix()}
        if merged:
            out["branch"] = worktree.drop_branch(repo, wid)
        return out

    def merge_abort(self, worker_id: str) -> dict[str, Any]:
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        repo = str(row.get("repo") or "")
        if not repo:
            raise WorkerError("no_worktree", "这个 worker 没有隔离工作区")
        try:
            return worktree.merge_abort(repo)
        except worktree.WorktreeError as exc:
            raise WorkerError("git", str(exc)) from exc

    def prune(self, *, hours: float = 24.0) -> dict[str, Any]:
        """清掉过期工作区与已经不需要的终态登记。

        - 目录删掉，分支**保留**：分支里是 worker 的提交，删了就真没了；
        - 只动终态（done/failed/stopped/orphaned），在跑的绝不清。
        """
        cutoff = time.time() - max(0.0, float(hours)) * 3600
        removed: list[str] = []
        kept: list[str] = []
        for row in self.store.terminal(cutoff):
            wid = str(row.get("id") or "")
            repo = str(row.get("repo") or "")
            if repo and str(row.get("isolation") or "") == "worktree":
                try:
                    done = worktree.remove(repo, wid)
                    if done.get("removed"):
                        removed.append(wid)
                except worktree.WorktreeError as exc:
                    kept.append(f"{wid}：{exc}")
                    continue
            self.store.update(wid, state="pruned", pruned_at=time.time())
        if removed:
            for repo in {str(r.get("repo") or "") for r in self.store.list(limit=2000)} - {""}:
                try:
                    worktree.prune(repo)
                except worktree.WorktreeError:
                    pass
        orphans = [
            row["id"]
            for row in self.store.list(states=("orphaned",), limit=10_000)
            if float(row.get("ended_at") or 0) <= cutoff
        ]
        for wid in orphans:
            self.store.update(wid, state="pruned", pruned_at=time.time())
        return {"removed": removed, "kept": kept, "orphans": orphans}

    # ---------- 回合边界回报 ----------

    def pending(self, bot_id: str) -> int:
        """这个 bot 手上还有几件事值得叫醒它。

        两类：没收的完工回报、还没人答的提问。进展（note）不算 —— 一条"我还在这儿干"
        就让空闲 bot 白起一轮，等于用进展刷它会话。
        """
        return self.store.pending_notices(bot_id, kinds=WAKE_KINDS) + len(
            self.store.pending_asks_of_bot(bot_id)
        )

    def notice_text(self, bot_id: str) -> str:
        """父 bot 下一个回合开始时调用：把该说的拼成一段，并清掉完工回报。

        三段固定顺序：完工 → 提问 → 进展。完工那段必须留在最前面，前端按首行的
        ``[后台 worker 回报`` 认这个气泡并把它折叠起来（``web/app.js`` 的 WORKER_NOTICE）。

        提问不在这里清账：只要 ``asks`` 里还 pending，每轮都会再提醒一次，直到有人答
        或它超时作废。不然父 bot 那一轮没答、notice 又已经算"送达"，worker 就干等到超时。
        """
        rows = self.store.take_notices(bot_id)
        pending_asks = self.store.pending_asks_of_bot(bot_id)
        if not rows and not pending_asks:
            return ""
        done = [r for r in rows if str(r.get("kind") or "done") == "done"]
        notes = [r for r in rows if str(r.get("kind") or "") == "note"]
        blocks: list[str] = []
        if done:
            blocks.append(self._done_block(done))
        if pending_asks:
            ask_text = self._ask_block(pending_asks)
            if ask_text:
                blocks.append(ask_text)
        if notes:
            blocks.append(self._note_block(notes))
        return "\n\n".join(b for b in blocks if b)

    def _meta_of(self, row: dict[str, Any]) -> tuple[str, str]:
        wid = str(row.get("worker_id") or "")
        meta = self.store.get(wid) or {}
        return wid, str(meta.get("label") or "")

    def _done_block(self, rows: list[dict[str, Any]]) -> str:
        lines = ["[后台 worker 回报 · 你派出去的活儿，已收工]"]
        for row in rows:
            wid, label = self._meta_of(row)
            state = str(row.get("state") or "")
            mark = {"done": "完成", "failed": "失败", "stopped": "被停", "orphaned": "失去执行者"}.get(
                state, state
            )
            head = f"- {wid}" + (f"（{label}）" if label else "") + f"：{mark}"
            body = " ".join(str(row.get("excerpt") or "").split())
            lines.append(head + (f" —— {body}" if body else ""))
        lines.append(
            "看全文用 multibot output --id <worker>；要合并工作树用 multibot diff 看改了什么，"
            "再 multibot merge 合。"
        )
        return "\n".join(lines)

    def _ask_block(self, asks: list[dict[str, Any]]) -> str:
        lines = ["[后台 worker 提问 · 它停下来等你回答，不答就一直等到超时]"]
        for ask in asks:
            wid = str(ask.get("worker_id") or "")
            meta = self.store.get(wid) or {}
            label = str(meta.get("label") or "")
            ask_id = str(ask.get("id") or "")
            question = " ".join(str(ask.get("question") or "").split())
            if not ask_id or not question:
                continue
            head = f"- {wid}" + (f"（{label}）" if label else "") + f"：{question}"
            options = ask.get("options") or []
            if options:
                head += "\n  候选：" + " / ".join(f"{i + 1}. {o}" for i, o in enumerate(options))
            lines.append(head)
            lines.append(
                f"  回答：multibot answer --id \"{wid}\" --ask \"{ask_id}\" --answer \"...\""
            )
        if len(lines) == 1:
            return ""
        lines.append(
            "答不上就直说「按 X 办」，一句话也是答案；worker 拿到答案会继续干，收工再回报你。"
        )
        return "\n".join(lines)

    def _note_block(self, rows: list[dict[str, Any]]) -> str:
        lines = ["[后台 worker 进展 · 还在干，中途报了一句]"]
        for row in rows:
            wid, label = self._meta_of(row)
            body = " ".join(str(row.get("excerpt") or "").split())
            lines.append(f"- {wid}" + (f"（{label}）" if label else "") + (f"：{body}" if body else ""))
        return "\n".join(lines)

    # ---------- worker 的中途通道 ----------

    def note(self, worker_id: str, text: str) -> dict[str, Any]:
        """worker 报一句进展：只落台账，不叫醒父 bot。"""
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        body = " ".join(str(text or "").split())
        if not body:
            raise WorkerError("empty", "note 是空的：要报什么进展？")
        notice_id = self.store.add_notice(
            worker_id=worker_id,
            parent_bot_id=str(row.get("parent_bot_id") or ""),
            state=str(row.get("state") or ""),
            excerpt=body,
            kind="note",
        )
        return {"ok": True, "id": notice_id, "hint": "已记下，父 bot 下一个回合会看到；你继续干。"}

    def ask(
        self,
        worker_id: str,
        question: str,
        *,
        options: list[str] | None = None,
        timeout: float = 0.0,
    ) -> dict[str, Any]:
        """worker 停下来提问，并**阻塞等答案**。

        这是同步函数，路由放在线程池里跑（跟 ``wait`` 一样），不能占事件循环。
        等不到就返回 ``status=timeout``：不算失败，worker 自己决定怎么继续 ——
        它是一次性轮次，没有 resume 的地方，只能就地拍板。
        """
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        if str(row.get("state") or "") not in RUNNING_STATES:
            raise WorkerError(
                "not_running", f"{worker_id} 已经收工（{row.get('state')}），没办法再等答案"
            )
        body = " ".join(str(question or "").split())
        if not body:
            raise WorkerError("empty", "要问什么？把问题和你的倾向写清楚")
        parent = str(row.get("parent_bot_id") or "")
        limit = float(timeout or _ASK_DEFAULT_SEC)
        limit = max(5.0, min(limit, float(_ASK_MAX_SEC)))
        ask = self.store.add_ask(
            worker_id=worker_id,
            parent_bot_id=parent,
            question=body,
            options=list(options or []),
            timeout=limit,
        )
        # 提问不落 notice：notice 一旦"送达"就不会再提醒，父 bot 那一轮没答，
        # worker 只能干等到超时。改成 notice_text 每轮从 asks 表现算 pending。
        deadline = time.monotonic() + limit
        while True:
            cur = self.store.get_ask(str(ask["id"])) or {}
            status = str(cur.get("status") or "")
            if status == ASK_ANSWERED:
                return {
                    "id": ask["id"],
                    "status": "answered",
                    "answer": str(cur.get("answer") or ""),
                    "hint": "拿到答案了，按它继续干。",
                }
            if time.monotonic() >= deadline:
                self.store.expire_ask(str(ask["id"]), f"{int(limit)} 秒内没有回答")
                # 超时要留一句给父 bot：它没答，worker 自己拍了板，别让它以为还能答。
                self.store.add_notice(
                    worker_id=worker_id,
                    parent_bot_id=parent,
                    state=str(row.get("state") or ""),
                    excerpt=f"问「{body[:80]}」没等到回答，我按最可能的做法继续了，结论里会写明。",
                    kind="note",
                )
                return {
                    "id": ask["id"],
                    "status": "timeout",
                    "answer": "",
                    "hint": (
                        "没人回答。别再问了：按你自己判断最稳妥的做法继续，并在最终结论里"
                        "写明「这一点没等到确认，我按 X 处理」。不要空等、不要重复提问。"
                    ),
                }
            time.sleep(1.0)

    def answer(self, worker_id: str, ask_id: str, answer: str) -> dict[str, Any]:
        """bot 回答 worker 的提问。答案一落，worker 那边下一拍就能取到。"""
        row = self.store.get(worker_id)
        if row is None:
            raise WorkerError("not_found", f"没有这个 worker：{worker_id}")
        body = str(answer or "").strip()
        if not body:
            raise WorkerError("empty", "答什么？哪怕一句「按你说的办」也算")
        ask = self.store.get_ask(ask_id)
        if ask is None:
            raise WorkerError("not_found", f"没有这个问题：{ask_id}")
        if str(ask.get("worker_id") or "") != worker_id:
            raise WorkerError("mismatch", f"{ask_id} 不是 {worker_id} 问的")
        current = str(ask.get("status") or "")
        if current == ASK_ANSWERED:
            return {"ok": False, "status": "already", "answer": str(ask.get("answer") or ""),
                    "hint": "这个问题已经答过了，答案不会被覆盖。"}
        if current == ASK_EXPIRED:
            return {"ok": False, "status": "expired",
                    "hint": "这个问题已经超时作废了，worker 按自己的判断继续了，别再答。"}
        self.store.answer_ask(ask_id, body)
        return {"ok": True, "status": "answered", "id": ask_id, "answer": body}
