# -*- coding: utf-8 -*-
"""Worker 台账：谁派了谁、租约是什么、结果去哪了。

一个 JSON 文件、一把进程内锁、原子替换写。为什么不是 sqlite：worker 是短命对象，
一次几行，读多写少；JSON 出问题能直接打开看，也方便备份，不需要迁移脚本。

两类记录：
- ``workers``：一次派活一行。``state`` 是唯一的真相：running 之外的都算终态。
- ``notices``：worker 收工时写给派活 bot 的回报。**不在收工时直接打断 bot**，
  而是存着，等 bot 下一个回合开始时随 prompt 注入（Orca 的 task-notification 口径）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

__all__ = ["WorkerStore", "RUNNING_STATES", "TERMINAL_STATES"]

# 还在占租约的状态
RUNNING_STATES = ("starting", "running")
# 终态：不会再自己动了，只能被清理
TERMINAL_STATES = ("done", "failed", "stopped", "orphaned", "pruned")

_KEEP_DELIVERED_NOTICES = 200
_MAX_WORKERS = 2000


class WorkerStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {"version": 1, "workers": {}, "notices": []}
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

    def add_notice(self, *, worker_id: str, parent_bot_id: str, state: str, excerpt: str) -> None:
        with self._lock:
            self._data["notices"].append(
                {
                    "id": f"n-{uuid.uuid4().hex[:8]}",
                    "worker_id": worker_id,
                    "parent_bot_id": parent_bot_id,
                    "state": state,
                    "excerpt": excerpt[:1200],
                    "created_at": time.time(),
                    "delivered_at": 0,
                }
            )
            self._trim_notices()
            self._save()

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

    def pending_notices(self, bot_id: str) -> int:
        with self._lock:
            return len(
                [
                    n
                    for n in self._data["notices"]
                    if not n.get("delivered_at") and str(n.get("parent_bot_id") or "") == bot_id
                ]
            )

    def _trim_notices(self) -> None:
        notices = self._data["notices"]
        delivered = [n for n in notices if n.get("delivered_at")]
        if len(delivered) <= _KEEP_DELIVERED_NOTICES:
            return
        drop = {id(n) for n in delivered[: len(delivered) - _KEEP_DELIVERED_NOTICES]}
        self._data["notices"] = [n for n in notices if id(n) not in drop]
