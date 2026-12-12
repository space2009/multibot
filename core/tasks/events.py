# -*- coding: utf-8 -*-
"""事件层：唤醒由事件不由时钟。

事件表只有一个全局游标 ``seq``；产生方必须能算出稳定的 ``idempotency_key``，
重复产生被 UNIQUE 挡掉——同一个子任务不会因为重跑而被派两次。

键的拼法集中在这里，别处不许就地拼字符串：

=================  ==============================================
task.created       ``task:{id}:created``
task.delegated     ``delegate:{parent}:{seq}:{child}``
step.done          ``step:{task}:{seq}``
task.done          ``task:{id}:done``
=================  ==============================================
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Mapping

from .store import TaskStore, _json, _loads, now_iso

__all__ = [
    "EVENT_TYPES",
    "EventStore",
    "key_step_done",
    "key_task_created",
    "key_task_delegated",
    "key_task_done",
]

# 事件类型：只留任务层自己用得到的。
EVENT_TYPES: tuple[str, ...] = (
    "task.created",
    "task.delegated",
    "step.done",
    "task.done",
    "store_conflict",
)


def key_task_created(task_id: str) -> str:
    return f"task:{task_id}:created"


def key_task_delegated(parent_id: str, step_seq: int, child_key: str) -> str:
    """派活键带父任务+步号+子任务标识：同一父任务的同一轮里，同一个子任务只生一次。"""
    return f"delegate:{parent_id}:{int(step_seq)}:{child_key}"


def key_step_done(task_id: str, seq: int) -> str:
    return f"step:{task_id}:{int(seq)}"


def key_task_done(task_id: str) -> str:
    return f"task:{task_id}:done"
class EventStore:
    """事件生产 / 消费。底层就是 events 表，不自建游标文件。"""

    def __init__(self, store: TaskStore) -> None:
        self.store = store

    # ------------------------------------------------------------------ 生产
    def produce(
        self,
        type: str,
        *,
        key: str,
        task_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """产生一条事件；幂等键重复时返回 None（不报错，调用方当"已产生"处理）。"""
        name = str(type or "").strip()
        if name not in EVENT_TYPES:
            raise ValueError(f"未知事件类型：{type!r}（合法值：{'/'.join(EVENT_TYPES)}）")
        idem = str(key or "").strip()
        if not idem:
            raise ValueError("事件必须带幂等键")
        try:
            with self.store.transaction() as conn:
                cursor = conn.execute(
                    "INSERT INTO events (task_id, type, idempotency_key, payload, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (
                        str(task_id) if task_id else None,
                        name,
                        idem,
                        _json(payload or {}),
                        now_iso(at),
                    ),
                )
                seq = int(cursor.lastrowid)
        except sqlite3.IntegrityError:
            # 同一幂等键已存在：这就是"已经产生过"，不是错误。
            return None
        return self.get(seq)

    # ------------------------------------------------------------------ 读取
    def _row(self, row: Any) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = _loads(item.get("payload"), {})
        return item

    def get(self, seq: int) -> dict[str, Any] | None:
        with self.store.transaction_read() as conn:
            row = conn.execute("SELECT * FROM events WHERE seq=?", (int(seq),)).fetchone()
        return self._row(row) if row is not None else None

    def pending(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """未消费事件，按全局游标顺序（先到先派）。"""
        with self.store.transaction_read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE consumed_at IS NULL ORDER BY seq ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row(row) for row in rows]

    def list(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events"
        params: list[Any] = []
        if task_id:
            sql += " WHERE task_id=?"
            params.append(str(task_id))
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self.store.transaction_read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row(row) for row in rows]

    # ------------------------------------------------------------------ 消费
    def consume(self, seq: int, *, at: datetime | None = None) -> bool:
        """推进游标；幂等（已消费的行写第二次不再改 consumed_at）。"""
        with self.store.transaction() as conn:
            cursor = conn.execute(
                "UPDATE events SET consumed_at=? WHERE seq=? AND consumed_at IS NULL",
                (now_iso(at), int(seq)),
            )
        return bool(cursor.rowcount)

    def consume_many(self, seqs: list[int], *, at: datetime | None = None) -> int:
        stamp = now_iso(at)
        count = 0
        with self.store.transaction() as conn:
            for seq in seqs:
                cursor = conn.execute(
                    "UPDATE events SET consumed_at=? WHERE seq=? AND consumed_at IS NULL",
                    (stamp, int(seq)),
                )
                count += int(cursor.rowcount or 0)
        return count
