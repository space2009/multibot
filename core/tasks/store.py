# -*- coding: utf-8 -*-
"""任务持久化（总方案 §3.1-§3.7）：tasks / task_steps / task_artifacts / effects。

单一库 ``data/bot.db``（SQLite，``journal_mode=WAL``、``foreign_keys=ON``），
迁移由 ``data/migrations/00X_*.sql`` 顺序执行，``schema_migrations`` 记已应用版本。

三条红线写在代码里，不靠调用方自觉：

1. **写操作先插 effects 再执行**（§3.6）。``claim_effect`` 的 UNIQUE 冲突即"已执行"，
   ``run_capability_once`` 把它包装成"重复调用直接返回上次结果"。
2. **认领用 generation 乐观锁**（§7）。``claim_task`` 是
   ``UPDATE ... WHERE id=? AND generation=?``，改到行才算拿到 lease。
3. **启动时残留的 running 步回到 pending**（§7 掉线恢复）。``recover()`` 一把做完。
"""
from __future__ import annotations

import hashlib
import json
import re
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import machine

__all__ = [
    "DB_PATH_ENV",
    "DEFAULT_ARTIFACT_ROOT",
    "DEFAULT_DB_PATH",
    "MIGRATIONS_DIR",
    "SETTLED_STAGES",
    "TaskStore",
    "TaskStoreError",
    "default_db_path",
    "is_settled",
    "now_iso",
]

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = ROOT / "data" / "tasks.db"
DEFAULT_ARTIFACT_ROOT = ROOT / "data" / "artifacts"
MIGRATIONS_DIR = ROOT / "core" / "migrations"

# 任务库与 scorecard 必须同一个库：两条路径都只认这一个环境变量（测试隔离的
# 唯一开关）。以前任务库把默认值写死，测试起一次调度器就会写进生产 bot.db。
DB_PATH_ENV = "MULTIBOT_DB_PATH"


def default_db_path() -> Path:
    raw = os.environ.get(DB_PATH_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_DB_PATH

TASK_ID_RE = re.compile(r"^T-[0-9a-f]{8}$")
MAX_DETAIL_CHARS = 4000


class TaskStoreError(ValueError):
    """参数或状态不合法；路由层原样回给调用方。"""


def now_iso(at: datetime | None = None) -> str:
    return (at or datetime.now()).isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)


def _loads(text: Any, default: Any) -> Any:
    if not isinstance(text, str) or text == "":
        return default
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return default
    return value


def _trim(value: Any) -> str:
    text = _json(value)
    if len(text) <= MAX_DETAIL_CHARS:
        return text
    return json.dumps({"_truncated": True, "text": text[:MAX_DETAIL_CHARS]}, ensure_ascii=False)


# 一个任务算「落定」的两个出口：跑完进了待复核（人的判断还没给，但不该再等它），
# 或者已经被人收尾/取消/卡死。父任务等子任务就是等这个。
SETTLED_STAGES: tuple[str, ...] = ("review", "done")


def is_settled(task: Mapping[str, Any] | None) -> bool:
    if not task:
        return True
    if str(task.get("stage") or "") in SETTLED_STAGES:
        return True
    return str(task.get("status") or "") in ("done", "canceled", "blocked")


class TaskStore:
    """一个连接 + 一把锁；读返回 dict，写一律走 SQL 单语句或显式事务。"""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        artifact_root: str | Path = DEFAULT_ARTIFACT_ROOT,
        migrations_dir: str | Path | None = MIGRATIONS_DIR,
        busy_timeout: float = 5.0,
    ) -> None:
        self.path = str(db_path if db_path is not None else default_db_path())
        self.artifact_root = Path(artifact_root)
        self.migrations_dir = Path(migrations_dir) if migrations_dir else None
        self._lock = threading.RLock()
        self._closed = False
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(f"PRAGMA busy_timeout={int(float(busy_timeout) * 1000)}")
        self._conn.execute("PRAGMA foreign_keys=ON")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        if self.migrations_dir is not None:
            self.migrate()

    # ------------------------------------------------------------ 连接 / 迁移
    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    @contextmanager
    def transaction(self):
        """显式事务：多语句组合要么全成、要么全退。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def transaction_read(self):
        """只读视图：同一把锁，保证不会读到别人写了一半的组合。"""
        with self._lock:
            yield self._conn

    def migrate(self) -> list[str]:
        """按文件序号顺序执行未应用的迁移；返回本次应用的版本列表。"""
        assert self.migrations_dir is not None
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        applied = {
            str(row["version"])
            for row in self._conn.execute("SELECT version FROM schema_migrations")
        }
        done: list[str] = []
        for path in sorted(self.migrations_dir.glob("*.sql")):
            version = path.name.split("_", 1)[0]
            if version in applied:
                continue
            sql = path.read_text(encoding="utf-8")
            with self._lock:
                self._conn.executescript(sql)
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version) VALUES (?)", (version,)
                )
            done.append(version)
            applied.add(version)
        return done

    def journal_mode(self) -> str:
        try:
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])
        except sqlite3.Error:
            return ""

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    # ------------------------------------------------------------------ tasks
    def create_task(
        self,
        *,
        bot_id: str,
        title: str,
        goal: str,
        stage: str = "queued",
        payload: Mapping[str, Any] | None = None,
        priority: int = 100,
        task_id: str | None = None,
        status: str = "active",
        parent_task_id: str | None = None,
        depth: int = 0,
        created_by: str = "human",
        bot_name: str = "",
        run_id: str | None = None,
        workspace: str | None = None,
        deps: Iterable[str] | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        bot = str(bot_id or "").strip()
        name = str(title or "").strip()
        target = str(goal or "").strip()
        if not bot:
            raise TaskStoreError("botId 必填（派给谁）")
        if not name:
            raise TaskStoreError("任务标题必填")
        if not target:
            raise TaskStoreError("任务目标必填")
        stage_value = machine.assert_stage(stage)
        if status not in machine.STATUSES:
            raise TaskStoreError(f"未知 status：{status!r}")
        stamp = now_iso(at)
        new_id = str(task_id or f"T-{secrets.token_hex(4)}")
        if not TASK_ID_RE.match(new_id):
            raise TaskStoreError(f"taskId 格式应为 T-<8位十六进制>：{new_id!r}")
        parent = str(parent_task_id).strip() if parent_task_id else None
        parent_row: dict[str, Any] | None = None
        if parent:
            parent_row = self.get_task(parent)
            if parent_row is None:
                raise TaskStoreError(f"父任务不存在：{parent}")
            parent = str(parent_row["id"])

        # 协作归属：子任务跟父任务；根任务自己开一个 run，协调者就是承接它的这个 Bot。
        scope = str(run_id or "").strip() or (str(parent_row.get("run_id") or "") if parent_row else "")
        if not scope:
            scope = self.create_run(objective=name, coordinator_bot_id=bot, at=at)["id"]

        dep_ids: list[str] = []
        for dep in deps or ():
            text = str(dep or "").strip()
            if not text:
                continue
            if self.get_task(text) is None:
                raise TaskStoreError(f"依赖的任务不存在：{text}")
            if text == new_id:
                raise TaskStoreError("任务不能依赖自己")
            if text not in dep_ids:
                dep_ids.append(text)

        workdir = str(workspace or "").strip() or None
        with self._lock:
            self._conn.execute(
                "INSERT INTO tasks (id, bot_id, bot_name, title, goal, stage, status, payload,"
                " priority, generation, parent_task_id, depth, created_by, created_at, updated_at,"
                " run_id, workspace, deps, result)"
                " VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?,NULL)",
                (
                    new_id, bot, str(bot_name or ""), name, target, stage_value, status,
                    _json(payload), int(priority), parent, int(depth), str(created_by or "human"),
                    stamp, stamp, scope, workdir, _json(dep_ids),
                ),
            )
        row = self.get_task(new_id)
        assert row is not None
        return row

    def _task_row(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = _loads(item.get("payload"), {})
        item["deps"] = _loads(item.get("deps"), [])
        item["result"] = _loads(item.get("result"), None) if item.get("result") else None
        return item

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (str(task_id),)).fetchone()
        return self._task_row(row) if row is not None else None

    def list_tasks(
        self,
        *,
        bot_id: str | None = None,
        status: str | None = None,
        stage: str | None = None,
        parent_task_id: str | None = None,
        roots_only: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if bot_id:
            clauses.append("bot_id=?")
            params.append(str(bot_id))
        if status:
            clauses.append("status=?")
            params.append(str(status))
        if stage:
            clauses.append("stage=?")
            params.append(machine.assert_stage(stage))
        if parent_task_id is not None:
            clauses.append("parent_task_id IS ?")
            params.append(str(parent_task_id) if parent_task_id else None)
        elif roots_only:
            clauses.append("parent_task_id IS NULL")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks{where} ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._task_row(row) for row in rows]

    def children_of(self, task_id: str) -> list[dict[str, Any]]:
        return self.list_tasks(parent_task_id=str(task_id), limit=100)

    def ready_tasks(self, *, stages: Iterable[str], limit: int = 20) -> list[dict[str, Any]]:
        """status=active 且 stage 在给定集合内的任务，按 priority 取。"""
        wanted = [machine.assert_stage(stage) for stage in stages]
        if not wanted:
            return []
        marks = ",".join("?" for _ in wanted)
        sql = (
            "SELECT * FROM tasks WHERE status='active' AND stage IN ("
            f"{marks}) ORDER BY priority ASC, created_at ASC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, [*wanted, max(1, int(limit))]).fetchall()
        return [self._task_row(row) for row in rows]

    def counts(self) -> dict[str, int]:
        """任务板四个计数（W7 直接显示）。"""
        result = {status: 0 for status in machine.STATUSES}
        with self._lock:
            for row in self._conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"):
                result[str(row["status"])] = int(row["n"])
        return result

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {
            "title",
            "goal",
            "priority",
            "payload",
            "blocked_code",
            "blocked_note",
            "workspace",
            "deps",
            "result",
            "run_id",
        }
        values: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                raise TaskStoreError(f"任务字段不可写：{key}")
            if key in ("payload", "deps", "result"):
                values[key] = _json(value) if value is not None else None
            else:
                values[key] = value
        if not values:
            raise TaskStoreError("没有要修改的字段")
        values["updated_at"] = now_iso()
        assignments = ", ".join(f"{key}=?" for key in values)
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id=?",
                [*values.values(), str(task_id)],
            )
        if cursor.rowcount == 0:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        row = self.get_task(task_id)
        assert row is not None
        return row

    def set_stage(self, task_id: str, stage: str, *, at: datetime | None = None) -> dict[str, Any]:
        """校验转移合法性后落新 stage（同一段重复写是幂等的）。"""
        current = self.get_task(task_id)
        if current is None:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        target = machine.assert_stage(stage)
        if target != current["stage"]:
            machine.advance(str(current["stage"]), target)
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET stage=?, updated_at=? WHERE id=?",
                (target, now_iso(at), str(task_id)),
            )
        row = self.get_task(task_id)
        assert row is not None
        return row

    def set_status(
        self,
        task_id: str,
        status: str,
        *,
        blocked_code: str | None = None,
        blocked_note: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        if status not in machine.STATUSES:
            raise TaskStoreError(f"未知 status：{status!r}")
        if status == "blocked":
            if blocked_code not in machine.BLOCKED_CODES:
                raise TaskStoreError(f"blocked 必须给合法 blocked_code：{blocked_code!r}")
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET status=?, blocked_code=?, blocked_note=?, updated_at=? WHERE id=?",
                (
                    status,
                    blocked_code if status == "blocked" else None,
                    blocked_note,
                    now_iso(at),
                    str(task_id),
                ),
            )
        if cursor.rowcount == 0:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        row = self.get_task(task_id)
        assert row is not None
        return row

    # ------------------------------------------------------------- lease 认领
    def claim_task(
        self,
        task_id: str,
        *,
        owner: str,
        generation: int,
        ttl_seconds: float = 120.0,
        at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """§7 乐观锁认领：generation 对得上才 +1 并拿到 lease，否则返回 None。

        未到期的 lease 被别人持有时同样拒绝：lease 不是等回收的僵尸，
        是别人正在跑这一步。调用方先 ``reclaim_expired_leases`` 回收过期 lease。
        """
        moment = at or datetime.now()
        until = now_iso(moment + timedelta(seconds=max(1.0, float(ttl_seconds))))
        now = now_iso(moment)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE tasks SET generation=generation+1, lease_owner=?, lease_until=?,"
                " updated_at=? WHERE id=? AND generation=? AND status='active'"
                " AND (lease_owner IS NULL OR lease_owner=? OR lease_until IS NULL"
                " OR lease_until<=?)",
                (str(owner), until, now, str(task_id), int(generation), str(owner), now),
            )
        if cursor.rowcount == 0:
            return None
        return self.get_task(task_id)

    def release_task(self, task_id: str, *, owner: str | None = None) -> None:
        sql = "UPDATE tasks SET lease_owner=NULL, lease_until=NULL WHERE id=?"
        params: list[Any] = [str(task_id)]
        if owner is not None:
            sql += " AND lease_owner=?"
            params.append(str(owner))
        with self._lock:
            self._conn.execute(sql, params)

    def reclaim_expired_leases(self, *, at: datetime | None = None) -> list[str]:
        """lease 过期回收：generation+1 让原持有者写不进来（它手里的 generation 已过期）。"""
        moment = now_iso(at)
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM tasks WHERE lease_until IS NOT NULL AND lease_until <= ?",
                (moment,),
            ).fetchall()
            ids = [str(row["id"]) for row in rows]
            for task_id in ids:
                self._conn.execute(
                    "UPDATE tasks SET generation=generation+1, lease_owner=NULL, lease_until=NULL,"
                    " updated_at=? WHERE id=?",
                    (moment, task_id),
                )
        return ids

    def recover(self, *, at: datetime | None = None) -> dict[str, int]:
        """启动时掉线恢复：running 步回 pending + 清掉过期 lease。"""
        steps = self.reset_running_steps()
        leases = self.reclaim_expired_leases(at=at)
        with self._lock:
            # 进程内已没有别的 worker：任何残留 lease 都是上次进程的，直接清掉。
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE lease_until IS NOT NULL"
            ).fetchone()
            stale = int(row["n"])
            self._conn.execute(
                "UPDATE tasks SET lease_owner=NULL, lease_until=NULL WHERE lease_until IS NOT NULL"
            )
        return {"steps": steps, "leases": len(leases), "stale": stale}

    # ----------------------------------------------------------------- runs
    def create_run(
        self,
        *,
        objective: str,
        coordinator_bot_id: str,
        run_id: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """开一次协作。协调者负责拆任务、收汇报、做汇总。"""
        text = str(objective or "").strip()
        if not text:
            raise TaskStoreError("run 的目标必填")
        new_id = str(run_id or f"R-{secrets.token_hex(4)}")
        stamp = now_iso(at)
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs (id, objective, coordinator_bot_id, status, created_at, updated_at)"
                " VALUES (?,?,?,'active',?,?)",
                (new_id, text[:400], str(coordinator_bot_id or ""), stamp, stamp),
            )
        row = self.get_run(new_id)
        assert row is not None
        return row

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id=?", (str(run_id),)).fetchone()
        return dict(row) if row is not None else None

    def set_run_status(self, run_id: str, status: str, *, at: datetime | None = None) -> None:
        if status not in ("active", "done", "canceled"):
            raise TaskStoreError(f"未知 run 状态：{status!r}")
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET status=?, updated_at=? WHERE id=?",
                (status, now_iso(at), str(run_id)),
            )

    # ------------------------------------------------------------- dispatch
    def open_dispatch(
        self,
        *,
        task_id: str,
        bot_id: str,
        attempt: int,
        workspace: str | None = None,
        worktree: str | None = None,
        branch: str | None = None,
        pid: int | None = None,
        log_path: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """登记一次执行。每次重跑一行，互不覆盖。"""
        task = self.get_task(task_id)
        if task is None:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        new_id = f"D-{secrets.token_hex(4)}"
        stamp = now_iso(at)
        with self._lock:
            self._conn.execute(
                "INSERT INTO worker_dispatches (id, run_id, task_id, bot_id, attempt, status, depth,"
                " workspace, worktree, branch, pid, log_path, started_at, heartbeat_at)"
                " VALUES (?,?,?,?,?,'working',?,?,?,?,?,?,?,?)",
                (
                    new_id, str(task.get("run_id") or ""), str(task_id), str(bot_id), int(attempt),
                    int(task.get("depth") or 0) + 1, workspace, worktree, branch, pid, log_path,
                    stamp, stamp,
                ),
            )
        row = self.get_dispatch(new_id)
        assert row is not None
        return row

    def get_dispatch(self, dispatch_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM worker_dispatches WHERE id=?", (str(dispatch_id),)
            ).fetchone()
        return dict(row) if row is not None else None

    def heartbeat(self, dispatch_id: str, *, note: str | None = None, at: datetime | None = None) -> None:
        stamp = now_iso(at)
        with self._lock:
            if note is None:
                self._conn.execute(
                    "UPDATE worker_dispatches SET heartbeat_at=? WHERE id=?", (stamp, str(dispatch_id))
                )
            else:
                self._conn.execute(
                    "UPDATE worker_dispatches SET heartbeat_at=?, progress_note=? WHERE id=?",
                    (stamp, str(note)[:400], str(dispatch_id)),
                )

    def close_dispatch(
        self,
        dispatch_id: str,
        *,
        status: str,
        exit_code: int | None = None,
        last_error: str | None = None,
        result_sha256: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any] | None:
        if status not in ("working", "succeeded", "failed", "stopped"):
            raise TaskStoreError(f"未知 dispatch 状态：{status!r}")
        stamp = now_iso(at)
        with self._lock:
            self._conn.execute(
                "UPDATE worker_dispatches SET status=?, exit_code=?, last_error=?, result_sha256=?,"
                " ended_at=?, heartbeat_at=? WHERE id=?",
                (status, exit_code, (last_error or None), result_sha256, stamp, stamp, str(dispatch_id)),
            )
        return self.get_dispatch(dispatch_id)

    def list_dispatches(
        self, *, task_id: str | None = None, run_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM worker_dispatches"
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id=?")
            params.append(str(task_id))
        if run_id:
            clauses.append("run_id=?")
            params.append(str(run_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at ASC, id ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def live_dispatches(self, *, task_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """还在跑的执行（心跳列用得上：界面据此算「N 秒前」）。"""
        sql = "SELECT * FROM worker_dispatches WHERE status='working'"
        params: list[Any] = []
        ids = [str(t) for t in (task_ids or [])]
        if ids:
            sql += f" AND task_id IN ({','.join('?' for _ in ids)})"
            params.extend(ids)
        sql += " ORDER BY started_at ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def close_stale_dispatches(self, *, at: datetime | None = None) -> int:
        """进程重启：上次留下的 working 执行一律收成 stopped（它们的进程已经没了）。"""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE worker_dispatches SET status='stopped', ended_at=?,"
                " last_error='进程重启，这次执行没有收尾' WHERE status='working'",
                (now_iso(at),),
            )
        return int(cursor.rowcount or 0)

    def reset_running_tasks(self, *, at: datetime | None = None) -> list[str]:
        """进程重启：卡在 running 的任务回 queued。

        不修这一条，崩过一次的任务就永远动不了——它既不在队列里（tick 只认 queued /
        aggregating），也没人在跑它。
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, payload FROM tasks WHERE stage='running' AND status='active'"
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            for row in rows:
                task_id = str(row["id"])
                # 合并而不是覆盖：打回意见、人的回答还要留给下一轮 prompt。
                payload = _loads(row["payload"], {})
                payload["interrupted"] = "进程重启，这一轮重跑"
                self._conn.execute(
                    "UPDATE tasks SET stage='queued', payload=?, updated_at=? WHERE id=?",
                    (_json(payload), now_iso(at), task_id),
                )
        return ids

    # -------------------------------------------------------------- 消息总线
    def add_message(
        self,
        *,
        run_id: str,
        task_id: str,
        type: str,
        from_ref: str,
        to_ref: str = "",
        subject: str = "",
        body: str = "",
        payload: Mapping[str, Any] | None = None,
        dispatch_id: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        if type not in ("worker_done", "escalation", "question", "answer", "status"):
            raise TaskStoreError(f"未知消息类型：{type!r}")
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO task_messages (run_id, task_id, dispatch_id, type, from_ref, to_ref,"
                " subject, body, payload, read, created_at) VALUES (?,?,?,?,?,?,?,?,?,0,?)",
                (
                    str(run_id or ""), str(task_id), dispatch_id, str(type), str(from_ref),
                    str(to_ref or ""), str(subject or "")[:200], str(body or "")[:8000],
                    _json(payload or {}), now_iso(at),
                ),
            )
            row_id = int(cursor.lastrowid or 0)
            row = self._conn.execute(
                "SELECT * FROM task_messages WHERE id=?", (row_id,)
            ).fetchone()
        item = dict(row)
        item["payload"] = _loads(item.get("payload"), {})
        return item

    def list_messages(
        self,
        *,
        task_id: str | None = None,
        run_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM task_messages"
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id=?")
            params.append(str(task_id))
        if run_id:
            clauses.append("run_id=?")
            params.append(str(run_id))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out = []
        for row in reversed(rows):
            item = dict(row)
            item["payload"] = _loads(item.get("payload"), {})
            out.append(item)
        return out

    # ------------------------------------------------------------- 提问 / 回答
    def ask_question(
        self,
        *,
        task_id: str,
        question: str,
        options: Iterable[str] | None = None,
        dispatch_id: str | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        task = self.get_task(task_id)
        if task is None:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        text = str(question or "").strip()
        if not text:
            raise TaskStoreError("问题不能为空")
        new_id = f"Q-{secrets.token_hex(4)}"
        opts = [str(o)[:200] for o in (options or []) if str(o).strip()][:6]
        with self._lock:
            self._conn.execute(
                "INSERT INTO task_questions (id, run_id, task_id, dispatch_id, question, options,"
                " status, asked_at) VALUES (?,?,?,?,?,?,'pending',?)",
                (
                    new_id, str(task.get("run_id") or ""), str(task_id), dispatch_id,
                    text[:2000], _json(opts), now_iso(at),
                ),
            )
        row = self.get_question(new_id)
        assert row is not None
        return row

    def get_question(self, question_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_questions WHERE id=?", (str(question_id),)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["options"] = _loads(item.get("options"), [])
        return item

    def list_questions(
        self, *, task_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM task_questions"
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id=?")
            params.append(str(task_id))
        if status:
            clauses.append("status=?")
            params.append(str(status))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY asked_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["options"] = _loads(item.get("options"), [])
            out.append(item)
        return out

    def answer_question(
        self, question_id: str, answer: str, *, at: datetime | None = None
    ) -> dict[str, Any]:
        text = str(answer or "").strip()
        if not text:
            raise TaskStoreError("回答不能为空")
        stamp = now_iso(at)
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE task_questions SET status='answered', answer=?, answered_at=?"
                " WHERE id=? AND status='pending'",
                (text[:8000], stamp, str(question_id)),
            )
        if cursor.rowcount == 0:
            raise TaskStoreError(f"这个问题不存在或已经答过：{question_id}")
        row = self.get_question(question_id)
        assert row is not None
        return row

    # ------------------------------------------------------- 汇报 / 依赖判定
    def set_result(self, task_id: str, result: Mapping[str, Any] | None) -> dict[str, Any]:
        """写结构化汇报（provenance / outcome / summary / dispatchId）。"""
        with self._lock:
            self._conn.execute(
                "UPDATE tasks SET result=?, updated_at=? WHERE id=?",
                (_json(dict(result)) if result is not None else None, now_iso(), str(task_id)),
            )
        row = self.get_task(task_id)
        assert row is not None
        return row

    def deps_ready(self, task: Mapping[str, Any]) -> tuple[bool, list[str]]:
        """依赖是否都落定；没落定的返回 id 列表（调度器据此跳过，人能在界面上看到在等谁）。"""
        waiting: list[str] = []
        for dep in task.get("deps") or ():
            row = self.get_task(str(dep))
            if row is None:
                continue  # 依赖被删了就当它不存在，不把任务永远卡住
            if not is_settled(row):
                waiting.append(str(dep))
        return (not waiting), waiting

    def unfinished_children(self, task_id: str) -> list[dict[str, Any]]:
        return [row for row in self.children_of(task_id) if not is_settled(row)]

    # ------------------------------------------------------------ task_steps
    def add_step(
        self,
        task_id: str,
        seq: int,
        name: str,
        *,
        input: Mapping[str, Any] | None = None,
        bot_id: str = "",
    ) -> dict[str, Any]:
        if not str(name or "").strip():
            raise TaskStoreError("step 名称必填")
        with self._lock:
            self._conn.execute(
                "INSERT INTO task_steps (task_id, seq, name, status, attempts, input, bot_id)"
                " VALUES (?,?,?,'pending',0,?,?)",
                (str(task_id), int(seq), str(name).strip(), _json(input), str(bot_id or "")),
            )
        row = self.get_step(task_id, seq)
        assert row is not None
        return row

    def _step_row(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["input"] = _loads(item.get("input"), {})
        item["output"] = _loads(item.get("output"), None) if item.get("output") else None
        return item

    def get_step(self, task_id: str, seq: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_steps WHERE task_id=? AND seq=?",
                (str(task_id), int(seq)),
            ).fetchone()
        return self._step_row(row) if row is not None else None

    def list_steps(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_steps WHERE task_id=? ORDER BY seq ASC", (str(task_id),)
            ).fetchall()
        return [self._step_row(row) for row in rows]

    def start_step(self, task_id: str, seq: int, *, at: datetime | None = None) -> dict[str, Any]:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE task_steps SET status='running', attempts=attempts+1, started_at=?,"
                " ended_at=NULL, error_code=NULL, error_note=NULL WHERE task_id=? AND seq=?",
                (now_iso(at), str(task_id), int(seq)),
            )
        if cursor.rowcount == 0:
            raise TaskStoreError(f"没有这一步：{task_id}#{seq}")
        row = self.get_step(task_id, seq)
        assert row is not None
        return row

    def finish_step(
        self,
        task_id: str,
        seq: int,
        *,
        output: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                "UPDATE task_steps SET status='done', output=?, ended_at=? WHERE task_id=? AND seq=?",
                (_json(output) if output is not None else None, now_iso(at), str(task_id), int(seq)),
            )
        row = self.get_step(task_id, seq)
        assert row is not None
        return row

    def fail_step(
        self,
        task_id: str,
        seq: int,
        *,
        error_code: str | None = None,
        error_note: str | None = None,
        retry: bool = False,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """失败落步；``retry=True`` 时回 pending 等下一轮重试，尝试次数照样累加。"""
        status = "pending" if retry else "failed"
        with self._lock:
            self._conn.execute(
                "UPDATE task_steps SET status=?, error_code=?, error_note=?, ended_at=?"
                " WHERE task_id=? AND seq=?",
                (status, error_code, error_note, now_iso(at), str(task_id), int(seq)),
            )
        row = self.get_step(task_id, seq)
        assert row is not None
        return row

    def reset_running_steps(self) -> int:
        """§7 掉线恢复：残留 running 步回 pending，并退回它多占的那次尝试。

        照搬 ``server/ai_jobs.py`` ``AgentJobStore.reset_running_steps`` 的口径。
        """
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE task_steps SET status='pending', attempts=MAX(0, attempts-1),"
                " error_code='interrupted', error_note='进程重启，本步重跑', ended_at=NULL"
                " WHERE status='running'"
            )
        return int(cursor.rowcount or 0)

    # --------------------------------------------------------- task_artifacts
    def put_artifact(
        self,
        task_id: str,
        kind: str,
        content: Any,
        *,
        meta: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """内容寻址落 artifact：同内容只存一份（sha256 主键）。"""
        if not str(kind or "").strip():
            raise TaskStoreError("artifact kind 必填")
        if isinstance(content, bytes):
            blob = content
        elif isinstance(content, str):
            blob = content.encode("utf-8")
        else:
            blob = _json(content).encode("utf-8")
        sha = hashlib.sha256(blob).hexdigest()
        path = self.artifact_root / sha[:2] / f"{sha}.json"
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(blob)
            tmp.replace(path)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO task_artifacts"
                " (sha256, task_id, kind, path, bytes, meta, created_at) VALUES (?,?,?,?,?,?,?)",
                (sha, str(task_id), str(kind), str(path), len(blob), _json(meta), now_iso(at)),
            )
        row = self.get_artifact(sha)
        assert row is not None
        return row

    def get_artifact(self, sha256: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_artifacts WHERE sha256=?", (str(sha256),)
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["meta"] = _loads(item.get("meta"), {})
        return item

    def list_artifacts(self, task_id: str, *, kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM task_artifacts WHERE task_id=?"
        params: list[Any] = [str(task_id)]
        if kind:
            sql += " AND kind=?"
            params.append(str(kind))
        sql += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["meta"] = _loads(item.get("meta"), {})
            items.append(item)
        return items

    # ---------------------------------------------------------------- effects
    def claim_effect(
        self,
        task_id: str,
        step_seq: int,
        kind: str,
        target: str,
        *,
        detail: Mapping[str, Any] | None = None,
        at: datetime | None = None,
    ) -> bool:
        """§3.6：先插 effects。True=本次认领（首次执行），False=已执行过。"""
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO effects (task_id, step_seq, kind, target, applied_at, detail)"
                    " VALUES (?,?,?,?,?,?)",
                    (str(task_id), int(step_seq), str(kind), str(target), now_iso(at), _json(detail or {})),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def get_effect(self, task_id: str, step_seq: int, kind: str, target: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM effects WHERE task_id=? AND step_seq=? AND kind=? AND target=?",
                (str(task_id), int(step_seq), str(kind), str(target)),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["detail"] = _loads(item.get("detail"), {})
        return item

    def update_effect(
        self,
        task_id: str,
        step_seq: int,
        kind: str,
        target: str,
        *,
        detail: Mapping[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE effects SET detail=? WHERE task_id=? AND step_seq=? AND kind=? AND target=?",
                (_trim(detail), str(task_id), int(step_seq), str(kind), str(target)),
            )

    def release_effect(self, task_id: str, step_seq: int, kind: str, target: str) -> None:
        """执行失败时撤回认领，让下一轮还能重试（只有崩溃才会留下"已认领"行）。"""
        with self._lock:
            self._conn.execute(
                "DELETE FROM effects WHERE task_id=? AND step_seq=? AND kind=? AND target=?",
                (str(task_id), int(step_seq), str(kind), str(target)),
            )

    def list_effects(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM effects WHERE task_id=? ORDER BY step_seq ASC, id ASC",
                (str(task_id),),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["detail"] = _loads(item.get("detail"), {})
            items.append(item)
        return items

    def count_effects(self, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM effects WHERE task_id=?", (str(task_id),)
            ).fetchone()
        return int(row["n"])

    def run_capability_once(
        self,
        *,
        task_id: str,
        step_seq: int,
        name: str,
        runner: Callable[[], dict[str, Any]],
        target: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """effect-first 的幂等执行包：同一 task+step+kind+target 只真跑一次。

        返回 ``{"ok", "applied", "code", "data"}``；``applied=False`` 表示这次是重复调用，
        data 是上次落下的结果。失败（非崩溃）会撤回认领，下一轮可以重试。
        """
        effect_target = str(target or f"capability:{name}")
        if not self.claim_effect(task_id, step_seq, str(name), effect_target, detail={"params": dict(params or {})}):
            cached = self.get_effect(task_id, step_seq, str(name), effect_target) or {}
            detail = cached.get("detail") or {}
            return {
                "ok": bool(detail.get("ok", True)),
                "applied": False,
                "code": detail.get("code"),
                "data": detail.get("data"),
            }
        try:
            data = runner()
        except NotImplementedError as exc:
            self.release_effect(task_id, step_seq, str(name), effect_target)
            return {"ok": False, "applied": True, "code": "not_implemented", "data": {"reason": str(exc)}}
        except Exception as exc:  # noqa: BLE001 - 能力失败要落码，不吞成静默
            self.release_effect(task_id, step_seq, str(name), effect_target)
            return {
                "ok": False,
                "applied": True,
                "code": str(getattr(exc, "code", "") or "contract_violation"),
                "data": {"reason": str(exc)},
            }
        detail = {"ok": True, "code": None, "artifact": (data or {}).get("artifact"), "data": data}
        self.update_effect(task_id, step_seq, str(name), effect_target, detail=detail)
        return {"ok": True, "applied": True, "code": None, "data": data}

    # -------------------------------------------------------- capability_calls
    def record_capability_call(
        self,
        *,
        name: str,
        ok: bool,
        ms: int,
        params: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        code: str | None = None,
        artifact: str | None = None,
        at: datetime | None = None,
    ) -> None:
        """§3.7 审计：每次能力调用一行，参数原样落库（凭据不进 params）。"""
        with self._lock:
            self._conn.execute(
                "INSERT INTO capability_calls (task_id, name, ok, code, ms, params, artifact, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(task_id) if task_id else None,
                    str(name),
                    1 if ok else 0,
                    code,
                    int(ms),
                    _json(params or {}),
                    artifact,
                    now_iso(at),
                ),
            )

    def list_capability_calls(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM capability_calls"
        params: list[Any] = []
        if task_id:
            sql += " WHERE task_id=?"
            params.append(str(task_id))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------- 模型回合成本闸（§8.3）
    def turns_today(self, task_id: str, day: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT turns FROM task_turns WHERE task_id=? AND turn_date=?",
                (str(task_id), str(day)),
            ).fetchone()
        return int(row["turns"]) if row is not None else 0

    def consume_turn(
        self,
        task_id: str,
        day: str,
        *,
        limit: int,
        at: datetime | None = None,
    ) -> bool:
        """占一个模型回合；超出 ``limit`` 返回 False（不静默停摆，调用方负责置 waiting_human）。"""
        if int(limit) <= 0:
            return False
        with self._lock:
            before = self.turns_today(task_id, day)
            if before >= int(limit):
                return False
            self._conn.execute(
                "INSERT INTO task_turns (task_id, turn_date, turns, updated_at) VALUES (?,?,1,?)"
                " ON CONFLICT(task_id, turn_date) DO UPDATE SET turns=turns+1,"
                " updated_at=excluded.updated_at WHERE task_turns.turns < ?",
                (str(task_id), str(day), now_iso(at), int(limit)),
            )
        return True

    # ------------------------------------------------------ scheduler_state
    def mark_once(self, key: str, value: str = "", *, at: datetime | None = None) -> bool:
        """每日一次类作业的幂等标记：第一次 True，之后 False。"""
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO scheduler_state (key, value, updated_at) VALUES (?,?,?)",
                    (str(key), str(value), now_iso(at)),
                )
        except sqlite3.IntegrityError:
            return False
        return True

    def get_state(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM scheduler_state WHERE key=?", (str(key),)
            ).fetchone()
        return str(row["value"]) if row is not None else None
