# -*- coding: utf-8 -*-
"""任务层对外接口：任务板、派活、提问答问、复核、派活动作的落地。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .events import EventStore, key_task_created, key_task_delegated
from .machine import StageError
from .scheduler import (
    CURRENT_TURN,
    MAX_CHILDREN,
    MAX_DEPTH,
    TaskScheduler,
    build_task_prompt,
)
from .store import TaskStore, TaskStoreError, is_settled

TASKS_PATH = "/ai/tasks"
TASKS_RUN_PATH = "/ai/tasks/run"
TASKS_FINISH_PATH = "/ai/tasks/finish"
TASKS_SEND_BACK_PATH = "/ai/tasks/send-back"
TASKS_CANCEL_PATH = "/ai/tasks/cancel"
TASKS_DETAIL_PATH = "/ai/tasks/detail"
TASKS_ARTIFACT_PATH = "/ai/tasks/artifact"
TASKS_MESSAGES_PATH = "/ai/tasks/messages"
TASKS_ANSWER_PATH = "/ai/tasks/answer"
TASKS_WORKTREE_PATH = "/ai/tasks/worktree"

# 当前回合属于哪个任务的第几步（派活要按它做幂等与深度判断）。
# 定义在 scheduler 里（那边是唯一的写入方），这里只做导出。


def _pick_workspace(raw: Any, *, parent: Mapping[str, Any] | None) -> str:
    """工作区口径：子任务没写就继承父任务；写了就必须是 git 仓库。"""
    text = str(raw or "").strip()
    if not text and parent:
        text = str(parent.get("workspace") or "").strip()
    if not text:
        return ""
    path = Path(text)
    if not path.is_dir():
        raise TaskStoreError(f"工作区不存在：{path}")
    if not (path / ".git").exists():
        raise TaskStoreError(f"工作区不是 git 仓库（没有 .git）：{path}")
    return str(path)


class TaskActionSink:
    """Bot 在回答里提出的动作落到真任务上。

    可用动作：
    - ``task.spawn``：派一个子任务给别的 Bot（可带 workspace / deps）；
    - ``task.ask``：缺决策时提问，任务停在 waiting，人答完自动续跑。

    任务内的回合用 effects 做幂等（同一步同一条派活只生一次子任务）；
    聊天里的回合没有步号，按「有就生」处理——人在看着，重复了直接取消即可。
    """

    ACTIONS = ("task.spawn", "task.ask")

    def __init__(self, *, store: TaskStore, events: EventStore, bots: Any) -> None:
        self.store = store
        self.events = events
        self.bots = bots

    def __call__(self, *, bot_id: str, action: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        name = str(action or "").strip()
        if name not in self.ACTIONS:
            return {"ok": False, "reason": f"未知动作：{name}（可用：{'/'.join(self.ACTIONS)}）"}
        body = dict(payload or {})
        if name == "task.ask":
            return self._ask(bot_id=bot_id, body=body)
        return self._spawn(bot_id=bot_id, body=body)

    # ------------------------------------------------------------------ 派活
    def _spawn(self, *, bot_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        title = str(body.get("title") or "").strip()
        goal = str(body.get("goal") or "").strip()
        target = str(body.get("bot") or body.get("botId") or "").strip()
        if not title or not goal:
            return {"ok": False, "reason": "派活必须给 title 和 goal"}
        if not target:
            return {"ok": False, "reason": "派活必须指定交给哪个 Bot（bot 字段填名字或 id）"}

        resolved = self._resolve_bot(target)
        if resolved is None:
            names = "、".join(str(b["name"]) for b in self.bots.list()) or "（没有 Bot）"
            return {"ok": False, "reason": f"找不到这个 Bot：{target}（现有：{names}）"}

        scope = CURRENT_TURN.get()
        parent_id = str(scope["taskId"]) if scope else None
        seq = int(scope["seq"]) if scope else 0
        depth = int(scope["depth"]) + 1 if scope else 1
        parent = self.store.get_task(parent_id) if parent_id else None

        if depth > MAX_DEPTH:
            return {"ok": False, "reason": f"派活最多 {MAX_DEPTH} 层，这一层不能再派"}
        if parent_id:
            siblings = self.store.children_of(parent_id)
            if len(siblings) >= MAX_CHILDREN:
                return {"ok": False, "reason": f"一个任务最多派 {MAX_CHILDREN} 个子任务"}
            child_key = f"{resolved['id']}:{title}"
            if not self.store.claim_effect(parent_id, seq, "spawn", child_key, detail={"title": title}):
                return {"ok": False, "reason": "这条派活这一步已经执行过（重复提议被忽略）"}

        try:
            workspace = _pick_workspace(body.get("workspace"), parent=parent)
        except TaskStoreError as exc:
            return {"ok": False, "reason": str(exc)}

        deps = [str(d or "").strip() for d in (body.get("deps") or []) if str(d or "").strip()]

        try:
            child = self.store.create_task(
                bot_id=str(resolved["id"]),
                bot_name=str(resolved.get("name") or ""),
                title=title,
                goal=goal,
                parent_task_id=parent_id,
                depth=depth,
                created_by=str(bot_id or "bot"),
                workspace=workspace or None,
                deps=deps,
            )
        except TaskStoreError as exc:
            return {"ok": False, "reason": str(exc)}

        self.events.produce(
            "task.created", key=key_task_created(str(child["id"])), task_id=str(child["id"])
        )
        if parent_id:
            self.events.produce(
                "task.delegated",
                key=key_task_delegated(parent_id, seq, child_key),
                task_id=parent_id,
                payload={"child": child["id"], "bot": resolved["id"]},
            )
        return {
            "ok": True,
            "request": {
                "taskId": child["id"],
                "bot": resolved["name"],
                "title": title,
                "workspace": workspace,
            },
        }

    # ------------------------------------------------------------------ 提问
    def _ask(self, *, bot_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """worker 缺决策时提问：不硬猜，记一条 pending 问题，这一轮就停在这里。"""
        question = str(body.get("question") or "").strip()
        if not question:
            return {"ok": False, "reason": "提问必须给 question"}
        scope = CURRENT_TURN.get()
        task_id = str(scope["taskId"]) if scope else ""
        if not task_id:
            # 聊天里的提问不是任务闸门：人就在跟前，直接把话问出来就行。
            return {"ok": False, "reason": "当前不在任务回合里，直接把问题问人即可，不需要 task.ask"}
        options = body.get("options") or []
        try:
            row = self.store.ask_question(
                task_id=task_id,
                question=question,
                options=[str(o) for o in options] if isinstance(options, list) else [],
            )
        except TaskStoreError as exc:
            return {"ok": False, "reason": str(exc)}
        task = self.store.get_task(task_id) or {}
        self.store.add_message(
            run_id=str(task.get("run_id") or ""),
            task_id=task_id,
            type="question",
            from_ref=str(bot_id or ""),
            to_ref=str((self.store.get_run(str(task.get("run_id") or "")) or {}).get("coordinator_bot_id") or ""),
            subject="需要人拍板",
            body=question,
            payload={"questionId": row["id"], "options": row["options"]},
        )
        return {"ok": True, "request": {"questionId": row["id"], "question": question}}

    def _resolve_bot(self, target: str) -> dict[str, Any] | None:
        rows = self.bots.list()
        for row in rows:
            if str(row.get("id")) == target:
                return row
        for row in rows:
            if str(row.get("name")) == target:
                return row
        lowered = target.lower()
        for row in rows:
            if str(row.get("name") or "").lower() == lowered:
                return row
        return None


def _tree(store: TaskStore, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把扁平行拼成树；只做一层装饰，不改行本身。"""
    by_parent: dict[str | None, list[dict[str, Any]]] = {}
    for row in rows:
        by_parent.setdefault(row.get("parent_task_id"), []).append(row)

    dispatches: dict[str, list[dict[str, Any]]] = {}
    for row in store.list_dispatches(limit=500):
        dispatches.setdefault(str(row["task_id"]), []).append(row)

    questions: dict[str, list[dict[str, Any]]] = {}
    for row in store.list_questions(status="pending", limit=100):
        questions.setdefault(str(row["task_id"]), []).append(row)

    def build(parent: str | None) -> list[dict[str, Any]]:
        out = []
        for row in by_parent.get(parent, []):
            item = dict(row)
            kids = build(str(row["id"]))
            item["children"] = kids
            item["childCount"] = len(kids)
            mine = dispatches.get(str(row["id"]), [])
            live = [d for d in mine if d.get("status") == "working"]
            item["dispatch"] = live[-1] if live else (mine[-1] if mine else None)
            item["attempts"] = len(mine)
            item["pendingQuestions"] = questions.get(str(row["id"]), [])
            item["settled"] = is_settled(item)
            out.append(item)
        return out

    return build(None)


def attach_task_routes(
    app: Any,
    *,
    store: TaskStore,
    events: EventStore,
    scheduler: TaskScheduler,
    bots: Any,
) -> None:
    @app.get(TASKS_PATH, name="tasks.list")
    def list_tasks() -> dict[str, Any]:
        rows = store.list_tasks(limit=200)
        return {"tasks": _tree(store, rows), "counts": store.counts()}

    @app.post(TASKS_PATH, name="tasks.create")
    async def create_task(payload: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(payload.get("botId") or "").strip()
        bot = bots.get(bot_id) if bot_id else None
        if not bot:
            return {"ok": False, "reason": "要指定交给哪个 Bot（botId）"}
        try:
            workspace = _pick_workspace(payload.get("workspace"), parent=None)
            row = store.create_task(
                bot_id=str(bot["id"]),
                bot_name=str(bot.get("name") or ""),
                title=str(payload.get("title") or ""),
                goal=str(payload.get("goal") or ""),
                parent_task_id=str(payload.get("parentTaskId") or "") or None,
                depth=int(payload.get("depth") or 0),
                created_by="human",
                workspace=workspace or None,
                deps=[str(d) for d in (payload.get("deps") or []) if str(d or "").strip()],
            )
        except (TaskStoreError, StageError) as exc:
            return {"ok": False, "reason": str(exc)}
        events.produce("task.created", key=key_task_created(str(row["id"])), task_id=str(row["id"]))
        if bool(payload.get("autoRun", True)):
            scheduler.kick(str(row["id"]))
        return {"ok": True, "task": row}

    @app.post(TASKS_RUN_PATH, name="tasks.run")
    def run_task(payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("taskId") or "").strip()
        task = store.get_task(task_id)
        if task is None:
            return {"ok": False, "reason": "没有这个任务"}
        # 被 blocked / review 打回的任务，允许人手动再跑：先回到 queued。
        if task["stage"] in ("queued", "aggregating") and task["status"] != "active":
            store.set_status(task_id, "active")
        elif task["stage"] not in ("queued", "aggregating"):
            return {"ok": False, "reason": f"只能跑排队或待汇总的任务，现在是 {task['stage']}"}
        ready, waiting = store.deps_ready(task)
        if not ready:
            return {"ok": False, "reason": f"依赖还没落定：{'、'.join(waiting)}"}
        ok = scheduler.kick(task_id)
        return {"ok": ok, "reason": "" if ok else "还没排上：这个任务已经在跑，或者它指派的 Bot 正忙"}

    @app.post(TASKS_FINISH_PATH, name="tasks.finish")
    def finish_task(payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("taskId") or "").strip()
        try:
            return {"ok": True, "task": scheduler.finish_task(task_id, note=str(payload.get("note") or ""))}
        except (TaskStoreError, StageError) as exc:
            return {"ok": False, "reason": str(exc)}

    @app.post(TASKS_SEND_BACK_PATH, name="tasks.send_back")
    def send_back(payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("taskId") or "").strip()
        try:
            return {
                "ok": True,
                "task": scheduler.send_back(task_id, note=str(payload.get("note") or "")),
            }
        except (TaskStoreError, StageError) as exc:
            return {"ok": False, "reason": str(exc)}

    @app.post(TASKS_CANCEL_PATH, name="tasks.cancel")
    def cancel_task(payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("taskId") or "").strip()
        try:
            return {"ok": True, "task": scheduler.cancel(task_id)}
        except (TaskStoreError, StageError) as exc:
            return {"ok": False, "reason": str(exc)}

    @app.post(TASKS_ANSWER_PATH, name="tasks.answer")
    def answer_question(payload: dict[str, Any]) -> dict[str, Any]:
        """人答了 worker 的提问：问题落 answered，任务回到队列接着跑。"""
        question_id = str(payload.get("questionId") or "").strip()
        text = str(payload.get("answer") or "").strip()
        try:
            question = store.answer_question(question_id, text)
        except TaskStoreError as exc:
            return {"ok": False, "reason": str(exc)}
        task_id = str(question["task_id"])
        task = store.get_task(task_id) or {}
        store.add_message(
            run_id=str(question.get("run_id") or ""),
            task_id=task_id,
            type="answer",
            from_ref="human",
            to_ref=str(task.get("bot_id") or ""),
            subject="回答 worker 的提问",
            body=text,
            payload={"questionId": question_id},
        )
        store.update_task(task_id, payload={**(task.get("payload") or {}), "answer": text})
        if task.get("stage") == "waiting" and task.get("status") == "active":
            store.set_stage(task_id, "queued")
            scheduler.kick(task_id)
        return {"ok": True, "question": question, "task": store.get_task(task_id)}

    @app.get(TASKS_MESSAGES_PATH, name="tasks.messages")
    def task_messages(taskId: str = "", limit: int = 50) -> dict[str, Any]:
        return {
            "ok": True,
            "messages": store.list_messages(task_id=taskId or None, limit=limit),
        }

    @app.post(TASKS_WORKTREE_PATH, name="tasks.worktree_remove")
    def drop_worktree(payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("taskId") or "").strip()
        try:
            return {"ok": True, "worktree": scheduler.drop_worktree(task_id)}
        except (TaskStoreError, StageError) as exc:
            return {"ok": False, "reason": str(exc)}

    @app.get(TASKS_DETAIL_PATH, name="tasks.detail")
    def task_detail(taskId: str) -> dict[str, Any]:
        task = store.get_task(taskId)
        if task is None:
            return {"ok": False, "reason": "没有这个任务"}
        children = store.children_of(taskId)
        return {
            "ok": True,
            "task": task,
            "children": children,
            "steps": store.list_steps(taskId),
            "artifacts": store.list_artifacts(taskId),
            "dispatches": store.list_dispatches(task_id=taskId),
            "messages": store.list_messages(task_id=taskId, limit=50),
            "questions": store.list_questions(task_id=taskId, limit=20),
            "events": events.list(task_id=taskId, limit=50),
            "prompt": build_task_prompt(
                task, children=children, aggregate=str(task.get("stage")) == "aggregating"
            ),
        }

    @app.get(TASKS_ARTIFACT_PATH, name="tasks.artifact")
    def task_artifact(sha: str) -> dict[str, Any]:
        row = store.get_artifact(sha)
        if row is None:
            return {"ok": False, "reason": "没有这个产物"}
        try:
            import json

            data = json.loads(Path(row["path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {"text": ""}
        return {"ok": True, "artifact": row, "data": data}


__all__ = [
    "CURRENT_TURN",
    "TASKS_ANSWER_PATH",
    "TASKS_MESSAGES_PATH",
    "TASKS_PATH",
    "TASKS_WORKTREE_PATH",
    "TaskActionSink",
    "attach_task_routes",
    "build_task_prompt",
]