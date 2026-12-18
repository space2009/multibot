# -*- coding: utf-8 -*-
"""Worker 台账：谁派了谁、租约是什么、结果去哪了。

一个 JSON 文件、一把进程内锁、原子替换写。为什么不是 sqlite：worker 是短命对象，
一次几行，读多写少；JSON 出问题能直接打开看，也方便备份，不需要迁移脚本。

三类记录：
- ``workers``：一次派活一行。``state`` 是唯一的真相：running 之外的都算终态。
- ``notices``：worker 写给派活 bot 的回报。两种 ``kind``：``done``（收工）、
  ``note``（中途报一句进展）。**都不直接打断 bot**，而是存着，等 bot 下一个回合
  开始时随 prompt 注入（Orca 的 task-notification 口径）。
- ``asks``：worker 提的每一个问题一行。``status`` 从 pending 走到 answered / expired；
  worker 那一边在 MCP 调用里阻塞等这一行的答案。提问不走 notices：只要还 pending，
  每个回合都要提醒父 bot 一次。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

__all__ = [
    "WorkerStore",
    "RUNNING_STATES",
    "TERMINAL_STATES",
    "WAKE_KINDS",
    "ASK_PENDING",
    "ASK_ANSWERED",
    "ASK_EXPIRED",
]

# 还在占租约的状态
RUNNING_STATES = ("starting", "running")
# 终态：不会再自己动了，只能被清理
TERMINAL_STATES = ("done", "failed", "stopped", "orphaned", "pruned")

_KEEP_DELIVERED_NOTICES = 200
_KEEP_ASKS = 500
_MAX_WORKERS = 2000

# 会写回报、并且值得叫醒父 bot 的种类。提问不在这里：它不靠 notices 投递，
# 而是每轮从 ``asks`` 表里按 pending 现算 —— 投一次就"已送达"的话，父 bot 那一轮
# 没答，worker 就干等到超时，没人再提醒它。
WAKE_KINDS = ("done",)
ASK_PENDING = "pending"
ASK_ANSWERED = "answered"
ASK_EXPIRED = "expired"


class WorkerStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "workers": {}, "notices": [], "asks": []}
        self._load()

    # ---------- 读写底座 ----------

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 台账坏了不能连带后端起不来：留个坏文件副本，从空台账开始。
            try:
                self.path.replace(self.path.with_suffix(".broken"))
            except OSError:
                pass
            return
        if isinstance(raw, dict):
            self._data["workers"] = dict(raw.get("workers") or {})
            self._data["notices"] = list(raw.get("notices") or [])
            self._data["asks"] = list(raw.get("asks") or [])

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---------- worker 行 ----------

    def new_id(self) -> str:
        return f"worker-{uuid.uuid4().hex[:8]}"

    def add(self, row: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            workers = self._data["workers"]
            workers[row["id"]] = row
            if len(workers) > _MAX_WORKERS:
                # 只清最老的终态，别把正在跑的删了。
                terminal = sorted(
                    (w for w in workers.values() if w.get("state") in TERMINAL_STATES),
                    key=lambda w: float(w.get("created_at") or 0),
                )
                for old in terminal[: len(workers) - _MAX_WORKERS]:
                    workers.pop(str(old.get("id")), None)
            self._save()
            return dict(row)

    def get(self, worker_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._data["workers"].get(str(worker_id or ""))
            return dict(row) if isinstance(row, dict) else None

    def update(self, worker_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            row = self._data["workers"].get(str(worker_id or ""))
            if not isinstance(row, dict):
                return None
            row.update({k: v for k, v in fields.items() if v is not None})
            row["updated_at"] = time.time()
            self._save()
            return dict(row)

    def list(
        self,
        *,
        parent_bot_id: str = "",
        states: tuple[str, ...] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._data["workers"].values())
        if parent_bot_id:
            rows = [r for r in rows if str(r.get("parent_bot_id") or "") == parent_bot_id]
        if states:
            rows = [r for r in rows if str(r.get("state") or "") in states]
        rows.sort(key=lambda r: float(r.get("created_at") or 0))
        return [dict(r) for r in rows[-limit:]]

    def count_running(self, parent_bot_id: str = "") -> int:
        return len(self.list(parent_bot_id=parent_bot_id, states=RUNNING_STATES, limit=10_000))

    def running(self) -> list[dict[str, Any]]:
        return self.list(states=RUNNING_STATES, limit=10_000)

    def terminal(self, older_than: float) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(r)
                for r in self._data["workers"].values()
                if r.get("state") in TERMINAL_STATES and r.get("state") != "pruned"
            ]
        return [r for r in rows if float(r.get("ended_at") or r.get("created_at") or 0) <= older_than]

    # ---------- 回报 ----------

    def add_notice(
        self,
        *,
        worker_id: str,
        parent_bot_id: str,
        state: str,
        excerpt: str,
        kind: str = "done",
    ) -> str:
        """记一条给父 bot 的回报，返回 notice id。

        ``kind``：done=收工 / note=中途进展。提问不走这里，它落在 ``asks`` 表里，
        每个回合现算（见 ``pending_asks_of_bot``）。
        """
        notice_id = f"n-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._data["notices"].append(
                {
                    "id": notice_id,
                    "worker_id": worker_id,
                    "parent_bot_id": parent_bot_id,
                    "kind": str(kind or "done"),
                    "state": state,
                    "excerpt": excerpt[:1200],
                    "created_at": time.time(),
                    "delivered_at": 0,
                }
            )
            self._trim_notices()
            self._save()
        return notice_id

    def take_notices(self, bot_id: str) -> list[dict[str, Any]]:
        """取走这个 bot 还没收到的回报，并标成已送达。"""
        now = time.time()
        with self._lock:
            picked = [
                dict(n)
                for n in self._data["notices"]
                if not n.get("delivered_at") and str(n.get("parent_bot_id") or "") == bot_id
            ]
            if picked:
                for n in self._data["notices"]:
                    if not n.get("delivered_at") and str(n.get("parent_bot_id") or "") == bot_id:
                        n["delivered_at"] = now
                self._trim_notices()
                self._save()
        return picked

    def pending_notices(self, bot_id: str, *, kinds: tuple[str, ...] | None = None) -> int:
        with self._lock:
            return len(
                [
                    n
                    for n in self._data["notices"]
                    if not n.get("delivered_at")
                    and str(n.get("parent_bot_id") or "") == bot_id
                    and (kinds is None or str(n.get("kind") or "done") in kinds)
                ]
            )

    def _trim_notices(self) -> None:
        notices = self._data["notices"]
        delivered = [n for n in notices if n.get("delivered_at")]
        if len(delivered) <= _KEEP_DELIVERED_NOTICES:
            return
        drop = {id(n) for n in delivered[: len(delivered) - _KEEP_DELIVERED_NOTICES]}
        self._data["notices"] = [n for n in notices if id(n) not in drop]

    # ---------- 提问 ----------

    def add_ask(
        self,
        *,
        worker_id: str,
        parent_bot_id: str,
        question: str,
        options: list[str] | None = None,
        timeout: float = 0.0,
    ) -> dict[str, Any]:
        """记一个 worker 的问题。worker 那边会阻塞等这一行变成 answered。"""
        ask_id = f"ask-{uuid.uuid4().hex[:8]}"
        row = {
            "id": ask_id,
            "worker_id": worker_id,
            "parent_bot_id": parent_bot_id,
            "question": str(question or "")[:2000],
            "options": [str(o)[:300] for o in (options or [])][:6],
            "status": ASK_PENDING,
            "answer": "",
            "reason": "",
            "timeout": float(timeout or 0),
            "created_at": time.time(),
            "answered_at": 0.0,
        }
        with self._lock:
            self._data["asks"].append(row)
            self._trim_asks()
            self._save()
            return dict(row)

    def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        with self._lock:
            for row in self._data["asks"]:
                if str(row.get("id") or "") == str(ask_id or ""):
                    return dict(row)
        return None

    def answer_ask(self, ask_id: str, answer: str) -> dict[str, Any] | None:
        """把答案写上。已经答过/已过期的不覆盖 —— 迟到的答案不能用。"""
        with self._lock:
            for row in self._data["asks"]:
                if str(row.get("id") or "") != str(ask_id or ""):
                    continue
                if row.get("status") != ASK_PENDING:
                    return dict(row)
                row["status"] = ASK_ANSWERED
                row["answer"] = str(answer or "")[:6000]
                row["answered_at"] = time.time()
                self._save()
                return dict(row)
        return None

    def expire_ask(self, ask_id: str, reason: str = "") -> dict[str, Any] | None:
        with self._lock:
            for row in self._data["asks"]:
                if str(row.get("id") or "") != str(ask_id or ""):
                    continue
                if row.get("status") != ASK_PENDING:
                    return dict(row)
                row["status"] = ASK_EXPIRED
                row["reason"] = str(reason or "")[:300]
                row["answered_at"] = time.time()
                self._save()
                return dict(row)
        return None

    def asks_of(self, worker_id: str, *, pending_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(r)
                for r in self._data["asks"]
                if str(r.get("worker_id") or "") == str(worker_id or "")
                and (not pending_only or r.get("status") == ASK_PENDING)
            ]
        rows.sort(key=lambda r: float(r.get("created_at") or 0))
        return rows

    def pending_asks_of_bot(self, bot_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(r)
                for r in self._data["asks"]
                if str(r.get("parent_bot_id") or "") == str(bot_id or "")
                and r.get("status") == ASK_PENDING
            ]
        rows.sort(key=lambda r: float(r.get("created_at") or 0))
        return rows

    def _trim_asks(self) -> None:
        asks = self._data["asks"]
        if len(asks) <= _KEEP_ASKS:
            return
        # 只裁已经落定的，pending 的留着 —— 那还有人在等答案。
        closed = [r for r in asks if r.get("status") != ASK_PENDING]
        if len(closed) <= _KEEP_ASKS // 2:
            return
        drop = {id(r) for r in closed[: len(closed) - _KEEP_ASKS // 2]}
        self._data["asks"] = [r for r in asks if id(r) not in drop]
