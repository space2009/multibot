# -*- coding: utf-8 -*-
"""后台调度：认领任务 → 起执行（dispatch）→ 收汇报 → 唤醒父任务汇总。

一次执行（dispatch）活多久：一个 Bot 回合。我们不是在复用常驻终端，而是每回合起一个
CLI 子进程，所以「worker」在这套代码里的实体就是 ``worker_dispatches`` 的一行：

    pid / worktree / branch / started_at / heartbeat_at / ended_at / exit_code / progress_note

三条闭环，缺一条就退化成"派完就不管了"：

1. **收得到结果**：回合结束写 ``task.result``（结构化汇报）+ 一条 ``worker_done`` 消息；
2. **等得齐子任务**：还有没落定的子任务时，父任务进 ``waiting``，不是假装跑完了；
3. **叫得醒父任务**：最后一个子任务落定时把父任务转 ``aggregating`` 并 kick 一个汇总回合。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Mapping

from . import machine
from .events import key_step_done, key_task_done
from .store import TaskStore, TaskStoreError, is_settled, now_iso
from .worktree import WorktreeError, ensure_worktree, remove_worktree

logger = logging.getLogger(__name__)

# 一个任务每天最多消耗几个模型回合（汇总回合也算一个）。
TURNS_PER_TASK_PER_DAY = int(os.environ.get("MULTIBOT_TURNS_PER_DAY", "12") or 12)
MAX_DEPTH = int(os.environ.get("MULTIBOT_MAX_DEPTH", "3") or 3)
MAX_CHILDREN = int(os.environ.get("MULTIBOT_MAX_CHILDREN", "6") or 6)
# 并行执行的条数：一个执行一个 CLI 进程，按机器扛得住的来（Orca 自己也不设上限）。
MAX_CONCURRENT = int(os.environ.get("MULTIBOT_MAX_CONCURRENT", "6") or 6)
LEASE_TTL_SEC = 1800.0
TICK_SEC = 3.0
# 执行期间的心跳间隔：界面上「N 秒前还活着」看的就是它。
HEARTBEAT_SEC = float(os.environ.get("MULTIBOT_DISPATCH_HEARTBEAT_SEC", "15") or 15)
# 单个子任务的结果进父任务 prompt 的字数：太长会把本轮目标挤没。
CHILD_SUMMARY_CHARS = 500
CHILD_BLOCK_CHARS = 2600

# 当前回合属于哪个任务的第几步（派活要按它做幂等与深度判断）。
CURRENT_TURN: ContextVar[dict[str, Any] | None] = ContextVar("multibot_current_turn", default=None)

__all__ = [
    "CURRENT_TURN",
    "MAX_CHILDREN",
    "MAX_CONCURRENT",
    "MAX_DEPTH",
    "TURNS_PER_TASK_PER_DAY",
    "TaskScheduler",
    "build_task_prompt",
]


def _clip(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[:limit].rstrip() + "…"


def _child_block(task: Mapping[str, Any]) -> str:
    """一个子任务进父任务 prompt 的样子：结果比状态重要。"""
    result = task.get("result") or {}
    outcome = str(result.get("outcome") or "")
    summary = str(result.get("summary") or "")
    stage = f"{task.get('stage')}/{task.get('status')}"
    head = f"- {task.get('id')} {task.get('title')}｜{stage}"
    if outcome:
        head += f"｜{outcome}"
    if not summary:
        # 空结论要显式说出来：父任务据此知道这份活没落地，而不是以为它做完了。
        return head + "\n  结果：（这个子任务没有给出结论，不要当成做完了）"
    return head + "\n  结果：" + _clip(summary, CHILD_SUMMARY_CHARS).replace("\n", " ")


def build_task_prompt(
    task: Mapping[str, Any],
    *,
    children: list[Mapping[str, Any]] = (),
    depth: int | None = None,
    aggregate: bool = False,
) -> str:
    """任务回合的输入。不含聊天历史：任务要的是把这件事做完，不是接着上一句聊。"""
    level_depth = int(task.get("depth") or 0) if depth is None else int(depth)
    lines = [
        f"[任务 {task.get('id')}] {task.get('title')}",
        f"目标：{task.get('goal')}",
        "",
    ]

    workspace = str(task.get("workspace") or "").strip()
    if workspace:
        lines += [
            f"工作区：{workspace}",
            "这就是你这次执行的工作目录（git 隔离目录，已切到专用分支）。"
            "要改的代码只改在这里：不要 cd 出去，也不要动主仓库和别的项目。",
            "",
        ]
    else:
        lines += [
            "边界：只做这一件事。这一轮没有指定工作区，就在你自己的家目录里落地，"
            "需要参考别处就自己去看、去查，本机路径都够得到。"
            "事实只取这段目标和你亲手读到的内容，不要套用你长期记忆里别的项目的情况。"
            "缺资料就写清缺什么，不要拿别处的结论凑。",
            "",
        ]

    if aggregate:
        lines += [
            "这一轮是汇总：子任务都跑完了，把它们的结果合成一份能直接交代的结论。",
            "要写清：整体做完没做完、每个子任务各自的结论、还有哪些没解决、下一步要人做什么。",
            "不要再派一遍同样的活。",
            "",
        ]
    else:
        lines.append("做法：直接把这件事做完，给出可交付的结果。不要复述任务，不要空话。")

    if children:
        lines += ["", "已经派出去的子任务（它们的产出各自单独记录，不要替它们做）："]
        budget = CHILD_BLOCK_CHARS
        for child in children:
            block = _child_block(child)
            if budget - len(block) <= 0:
                lines.append(f"- 还有 {len(children)} 个子任务未展开（结果太长，已省略）")
                break
            lines.append(block)
            budget -= len(block)

    send_back = str((task.get("payload") or {}).get("sendBack") or "").strip()
    if send_back:
        lines += ["", f"上一轮被打回，人的意见是：{send_back}", "这一轮针对性地改，别重复上一轮的回答。"]

    answer = str((task.get("payload") or {}).get("answer") or "").strip()
    if answer:
        lines += ["", f"你上一轮提的问题，人已经回答了：{answer}", "按这个答复继续做完，不要重复提问。"]

    if level_depth >= MAX_DEPTH:
        lines += ["", f"你已经在派活深度上限（{MAX_DEPTH} 层），不要再派子任务，自己给出结论。"]
    else:
        lines += [
            "",
            "需要别的 Bot 接力时，在回答末尾另起一行写：",
            '<<AI_ACTION>>{"action":"task.spawn","payload":{"title":"...","goal":"...","bot":"<Bot 名字或 id>"}}<<END_ACTION>>',
            "要改某个仓库的代码时，在 payload 里加 \"workspace\":\"E:/myworkspace/xxx\"（那个目录必须是 git 仓库）；"
            "几件事互不依赖就一次派几个，它们会并行跑。",
            f"（一个任务最多派 {MAX_CHILDREN} 个子任务；能自己做完就别派。）",
            "",
            "缺一个必须人拍板的决定（选方案、要不要删、用哪个账号）时，别猜，另起一行写：",
            '<<AI_ACTION>>{"action":"task.ask","payload":{"question":"...","options":["A","B"]}}<<END_ACTION>>',
            "这一轮就停在这里等人回答，答完会自动接着跑。",
        ]

    lines += [
        "",
        "收尾必须给两段，格式照抄：",
        "## 结论",
        "<一段话：做完没做完、关键取舍、还差什么>",
        "## 产物",
        "<改了哪些文件 / commit / 分支，或产出的文件路径>",
    ]
    return "\n".join(lines)


def parse_report(answer: str) -> dict[str, Any]:
    """从终稿里切出「结论」段，作为结构化汇报的 summary。"""
    text = str(answer or "").strip()
    summary = ""
    marker = text.find("## 结论")
    if marker >= 0:
        rest = text[marker + len("## 结论"):]
        end = rest.find("\n## ")
        summary = rest[: end if end >= 0 else len(rest)].strip()
    if not summary:
        summary = text
    return {"summary": _clip(summary, 1200)}


class TaskScheduler:
    """后台循环：认领 queued 任务 → 跑一个 Bot 回合 → 收汇报 / 等子任务 → 汇总。"""

    def __init__(
        self,
        *,
        store: TaskStore,
        events: Any,
        bots: Any,
        chat: Any,
        max_concurrent: int = MAX_CONCURRENT,
        tick_sec: float = TICK_SEC,
        turns_per_day: int = TURNS_PER_TASK_PER_DAY,
        heartbeat_sec: float = HEARTBEAT_SEC,
    ) -> None:
        self.store = store
        self.events = events
        self.bots = bots
        self.chat = chat
        self.max_concurrent = max(1, int(max_concurrent))
        self.tick_sec = float(tick_sec)
        self.turns_per_day = int(turns_per_day)
        self.heartbeat_sec = max(2.0, float(heartbeat_sec))
        self._busy: set[str] = set()  # 正在跑的 taskId
        # 正在跑的 botId：一个 Bot 同时只跑一轮，不然 CLI 那侧会直接拒绝（"还在跑上一条"）。
        self._busy_bots: set[str] = set()
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._loop_task: asyncio.Task[Any] | None = None
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._stopping = False
        self.owner = f"sched-{int(time.time())}"

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._stopping = False
            self._event_loop = asyncio.get_running_loop()
            self._loop_task = self._event_loop.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task is not None:
            self._loop_task.cancel()
        for task in list(self._tasks.values()):
            task.cancel()

    def recover(self) -> dict[str, int]:
        """启动时收尾：running 步回 pending、残留 lease 清掉、上次没结束的执行标 stopped、
        卡在 running 的任务回队列。"""
        result = self.store.recover()
        result["dispatches"] = self.store.close_stale_dispatches()
        result["tasks"] = len(self.store.reset_running_tasks())
        return result

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - 一个 tick 出错不能把循环弄死
                logger.warning("调度 tick 失败", exc_info=True)
            await asyncio.sleep(self.tick_sec)

    # ---------------------------------------------------------------- 一轮
    async def tick(self) -> list[str]:
        self.store.reclaim_expired_leases()
        started: list[str] = []
        room = self.max_concurrent - len(self._busy)
        if room <= 0:
            return started
        for row in self.store.ready_tasks(stages=["queued", "aggregating"], limit=room * 3):
            if room <= 0:
                break
            task_id = str(row["id"])
            bot_id = str(row["bot_id"])
            if task_id in self._busy:
                continue
            if bot_id in self._busy_bots:
                continue  # 这个 Bot 手里还有一轮没跑完
            ready, _waiting_on = self.store.deps_ready(row)
            if not ready:
                continue  # 依赖还没落定，留在队列里等
            if self.chat.is_running(bot_id):
                continue  # 这个 Bot 正在跟人聊天，先不抢它
            self._spawn(task_id, bot_id)
            started.append(task_id)
            room -= 1
        return started

    def _spawn(self, task_id: str, bot_id: str = "") -> None:
        """排上一轮。路由是同步函数（跑在线程池里），所以这里要能把任务投回主循环。"""
        self._busy.add(task_id)
        if bot_id:
            self._busy_bots.add(bot_id)

        def make() -> None:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self.run(task_id))
            self._tasks[task_id] = task
            task.add_done_callback(lambda _t, tid=task_id, bid=bot_id: self._release(tid, bid))

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop = self._event_loop
            if loop is None:
                self._busy.discard(task_id)
                if bot_id:
                    self._busy_bots.discard(bot_id)
                raise RuntimeError("调度器还没启动，排不上任务")
            loop.call_soon_threadsafe(make)
        else:
            make()

    def _release(self, task_id: str, bot_id: str = "") -> None:
        self._busy.discard(task_id)
        self._tasks.pop(task_id, None)
        if not bot_id:
            return
        # 这个 Bot 可能又接了下一条，只有真的没在跑时才释放占用。
        still = False
        for other in list(self._busy):
            row = self.store.get_task(other)
            if row is not None and str(row["bot_id"]) == bot_id:
                still = True
                break
        if not still:
            self._busy_bots.discard(bot_id)

    def kick(self, task_id: str) -> bool:
        """手动触发：立刻把某个任务排上（不等 tick）。"""
        if task_id in self._busy:
            return False
        row = self.store.get_task(task_id)
        if row is None or row["stage"] not in ("queued", "aggregating"):
            return False
        bot_id = str(row["bot_id"])
        if bot_id in self._busy_bots or self.chat.is_running(bot_id):
            return False  # 这个 Bot 正忙，等它空出来再排
        self._spawn(task_id, bot_id)
        return True

    # ------------------------------------------------------------- 跑一个任务
    async def run(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if task is None:
            return {"ok": False, "reason": "没有这个任务"}
        if task["status"] != "active" or task["stage"] not in ("queued", "aggregating"):
            return {"ok": False, "reason": f"任务不在可跑状态：{task['stage']}/{task['status']}"}
        # 同一个 Bot 一次只跑一轮：CLI 那侧会直接拒绝，抢跑只会把任务打成 blocked，
        # 还不如留在队列里等它空出来。
        if self.chat.is_running(str(task["bot_id"])):
            return {"ok": False, "reason": "bot_busy"}

        claimed = self.store.claim_task(
            task_id, owner=self.owner, generation=int(task["generation"]), ttl_seconds=LEASE_TTL_SEC
        )
        if claimed is None:
            return {"ok": False, "reason": "被别的 worker 抢走了"}

        bot = self.bots.get(str(claimed["bot_id"])) or {}
        if not bot or not bot.get("enabled", True) or not bot.get("cliId"):
            self._block(claimed, "bot_missing", "这个任务指派的 Bot 不存在、被停用，或者还没绑 CLI")
            return {"ok": False, "reason": "bot_unavailable"}

        day = datetime.now().strftime("%Y-%m-%d")
        if not self.store.consume_turn(task_id, day, limit=self.turns_per_day):
            self._block(
                claimed, "budget_exceeded", f"这个任务今天的回合额度（{self.turns_per_day}）用完了"
            )
            return {"ok": False, "reason": "budget_exceeded"}

        children = self.store.children_of(task_id)
        aggregate = str(claimed["stage"]) == "aggregating" or bool((claimed.get("payload") or {}).get("aggregate"))

        # 工作区：任务带了目录就开一个隔离 worktree，cwd 跟着走。
        workspace = str(claimed.get("workspace") or "").strip() or None
        worktree_path: str | None = None
        branch: str | None = None
        if workspace:
            try:
                path, branch = ensure_worktree(workspace, task_id)
                worktree_path = str(path)
            except WorktreeError as exc:
                self._block(claimed, "contract_violation", f"工作区不可用：{exc}")
                return {"ok": False, "reason": str(exc)}

        steps = self.store.list_steps(task_id)
        seq = (max(int(s["seq"]) for s in steps) + 1) if steps else 1
        attempt = max([int(d["attempt"]) for d in self.store.list_dispatches(task_id=task_id)] or [0]) + 1
        dispatch = self.store.open_dispatch(
            task_id=task_id,
            bot_id=str(bot["id"]),
            attempt=attempt,
            workspace=workspace,
            worktree=worktree_path,
            branch=branch,
        )
        self.store.add_step(task_id, seq, "aggregate" if aggregate else "turn",
                            input={"goal": claimed["goal"]}, bot_id=str(bot["id"]))
        self.store.start_step(task_id, seq)
        self.store.set_stage(task_id, "running")
        # 合并而不是覆盖：打回意见（sendBack）、人的回答（answer）要留给这一轮的 prompt 用。
        self.store.update_task(task_id, payload={**(claimed.get("payload") or {}), "step": seq})

        prompt = build_task_prompt(
            {**claimed, "payload": {**(claimed.get("payload") or {}), "step": seq}},
            children=children,
            aggregate=aggregate,
        )
        started = time.monotonic()
        answer = ""
        failures: list[str] = []
        token = CURRENT_TURN.set(
            {"taskId": task_id, "seq": seq, "depth": int(claimed.get("depth") or 0)}
        )
        beat = asyncio.get_running_loop().create_task(self._beat(str(dispatch["id"])))
        try:
            async for event in self.chat.stream(
                bot_id=str(bot["id"]),
                cli_id=str(bot["cliId"]),
                message=prompt,
                with_history=False,
                # 任务回合只进日志和产物，不写进这个 Bot 的对话历史。
                record=False,
                cwd=worktree_path,
                # 派活就是要动手：任务回合一律 act 档，不受聊天档位限制。
                level="act",
            ):
                kind = event.get("type")
                if kind == "delta":
                    pass  # 正文在 done 里一次拿到，这里只消费事件
                elif kind == "done":
                    # 产物只要终稿：带工具的一轮里，全文是「我先看…我再看…」的过程叙述。
                    answer = str(event.get("finalText") or event.get("text") or "")
                    if not event.get("ok", True):
                        failures.append("模型这一轮没跑成")
                elif kind == "error":
                    failures.append(str(event.get("reason") or "运行失败"))
        except Exception as exc:  # noqa: BLE001 - 崩溃也要把任务落成一个可读状态
            failures.append(f"{type(exc).__name__}: {exc}")
        finally:
            beat.cancel()
            CURRENT_TURN.reset(token)

        elapsed_ms = int((time.monotonic() - started) * 1000)

        if not answer.strip():
            # 一个字都没吐：撞车（Bot 还在跑上一条）、登录掉了、额度用尽、上游限流都长这样。
            # 这类都不是任务的错，不能当成功落账（否则父任务拿着空结论去汇总），
            # 也不能一撞就判死：先退回队列重试一次，还空才标成人要看的故障。
            reason = "；".join(failures)[:400] or "CLI 跑完这一轮没有任何输出"
            busy = any("还在跑上一条" in f for f in failures)
            payload = dict(claimed.get("payload") or {})
            retried = int(payload.get("emptyRetry") or 0)
            self.store.fail_step(
                task_id,
                seq,
                error_code="bot_busy" if busy else "empty_report",
                error_note=reason,
                retry=True,
            )
            self.store.close_dispatch(
                str(dispatch["id"]), status="stopped" if busy else "failed", last_error=reason
            )
            if busy or retried < 1:
                if not busy:
                    payload["emptyRetry"] = retried + 1
                    self.store.update_task(task_id, payload=payload)
                if self.store.get_task(task_id)["stage"] == "running":
                    self.store.set_stage(task_id, "queued")
                self.store.release_task(task_id, owner=self.owner)
                return {
                    "ok": False,
                    "reason": "bot_busy" if busy else "这一轮没有任何输出，已退回队列重试一次",
                }
            self._block(claimed, "provider_error", f"连着两轮没有任何输出：{reason}")
            return {"ok": False, "reason": reason}

        artifact = self.store.put_artifact(
            task_id,
            "answer",
            {"text": answer, "step": seq, "botId": bot["id"], "elapsedMs": elapsed_ms},
            meta={"botId": bot["id"], "step": seq, "dispatchId": dispatch["id"]},
        )
        self.store.finish_step(
            task_id,
            seq,
            output={"sha256": artifact["sha256"], "chars": len(answer), "elapsedMs": elapsed_ms},
        )
        self.store.close_dispatch(
            str(dispatch["id"]),
            status="succeeded",
            exit_code=0,
            result_sha256=str(artifact["sha256"]),
        )

        # 结构化汇报：谁执行的、这一轮结果如何、结论摘要。父任务和界面都读它。
        report = parse_report(answer)
        result = {
            "provenance": "worker_report",
            "outcome": "succeeded",
            "dispatchId": dispatch["id"],
            "attempt": attempt,
            "botId": bot["id"],
            "summary": report["summary"],
            "artifact": artifact["sha256"],
            "worktree": worktree_path,
            "branch": branch,
            "elapsedMs": elapsed_ms,
            "at": now_iso(),
        }
        self.store.set_result(task_id, result)

        run_id = str(claimed.get("run_id") or "")
        coordinator = str((self.store.get_run(run_id) or {}).get("coordinator_bot_id") or bot["id"])
        await self._settle(task_id, claimed, aggregate=aggregate)

        final_stage = str((self.store.get_task(task_id) or {}).get("stage") or "")
        if final_stage == "waiting":
            subject = f"{claimed['title']}：已派出子任务，等它们落定"
        elif aggregate:
            subject = f"{claimed['title']}：汇总完成"
        else:
            subject = f"{claimed['title']}：完成"

        self.store.add_message(
            run_id=run_id,
            task_id=task_id,
            dispatch_id=str(dispatch["id"]),
            type="worker_done",
            from_ref=str(bot["id"]),
            to_ref=coordinator,
            subject=subject,
            body=report["summary"],
            payload=result,
        )
        self.events.produce(
            "step.done",
            key=key_step_done(task_id, seq),
            task_id=task_id,
            payload={"step": seq, "sha256": artifact["sha256"], "botId": bot["id"]},
        )

        self.store.release_task(task_id, owner=self.owner)
        return {
            "ok": True,
            "taskId": task_id,
            "dispatchId": dispatch["id"],
            "step": seq,
            "sha256": artifact["sha256"],
            "elapsedMs": elapsed_ms,
        }

    async def _beat(self, dispatch_id: str) -> None:
        """执行期间写心跳：界面据此判断这个 worker 还活着，还是已经断了。"""
        try:
            while True:
                await asyncio.sleep(self.heartbeat_sec)
                self.store.heartbeat(dispatch_id)
        except asyncio.CancelledError:
            return

    # --------------------------------------------------- 收尾：等子任务 / 汇总 / 复核
    async def _settle(self, task_id: str, task: Mapping[str, Any], *, aggregate: bool) -> None:
        """一个回合结束后的去向：等人答问题 → waiting；等子任务 → waiting；
        子任务齐了还没汇总 → aggregating 并立刻排一轮；否则进 review 等人验收。"""
        pending = self.store.list_questions(task_id=task_id, status="pending", limit=1)
        current = self.store.get_task(task_id) or {}
        if pending:
            if current.get("stage") != "waiting":
                self.store.set_stage(task_id, "waiting")
            return

        unfinished = self.store.unfinished_children(task_id)
        if unfinished:
            self.store.set_stage(task_id, "waiting")
            return

        has_children = bool(self.store.children_of(task_id))
        if has_children and not aggregate:
            # 派出去的子任务在回合之内就跑完了：别在 review 里等人，直接排汇总回合。
            self.store.set_stage(task_id, "aggregating")
            self.kick(task_id)
            return

        self.store.set_stage(task_id, "review")
        parent_id = str(task.get("parent_task_id") or "")
        if parent_id:
            await self._wake_parent(parent_id)

    async def _wake_parent(self, parent_id: str) -> None:
        """最后一个子任务落定 → 把父任务转成「待汇总」并排上。

        没有这一步，父任务就永远停在 waiting：人得自己一个个点开子任务、再回来催父任务。
        """
        parent = self.store.get_task(parent_id)
        if parent is None or parent["status"] != "active":
            return
        if self.store.unfinished_children(parent_id):
            return
        stage = str(parent["stage"])
        if stage == "waiting":
            self.store.set_stage(parent_id, "aggregating")
        elif stage != "aggregating":
            # running 的那一侧收尾时自己会看到子任务已齐；review/done 说明人已经收过这一支。
            return
        self.store.update_task(parent_id, payload={**(parent.get("payload") or {}), "aggregate": True})
        self.store.add_message(
            run_id=str(parent.get("run_id") or ""),
            task_id=parent_id,
            type="status",
            from_ref="scheduler",
            to_ref=str(parent["bot_id"]),
            subject="子任务已全部落定，开始汇总",
            body="、".join(str(c["id"]) for c in self.store.children_of(parent_id)),
        )
        self.kick(parent_id)

    # ---------------------------------------------------------------- 工具
    def _block(self, task: Mapping[str, Any], code: str, note: str) -> None:
        task_id = str(task["id"])
        try:
            current = self.store.get_task(task_id)
            # 跑挂了就退回队列：否则任务卡在 running，人想重跑都跑不了。
            if current and current["stage"] in ("running", "aggregating"):
                self.store.set_stage(task_id, "queued")
            self.store.set_status(task_id, "blocked", blocked_code=code, blocked_note=note)
        except (TaskStoreError, machine.StageError):  # pragma: no cover - 状态非法时只记日志，不吞
            logger.warning("置 blocked 失败 task=%s code=%s", task_id, code, exc_info=True)
        self.store.release_task(task_id, owner=self.owner)

    def finish_task(self, task_id: str, *, note: str = "") -> dict[str, Any]:
        """人点了「完成」：review → done。"""
        task = self.store.get_task(task_id)
        if task is None:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        self.store.set_stage(task_id, "done")
        self.store.set_status(task_id, "done")
        self.events.produce("task.done", key=key_task_done(task_id), task_id=task_id, payload={"note": note})
        # 根任务收尾 = 这次协作结束。
        parent_id = str(task.get("parent_task_id") or "")
        if not parent_id and task.get("run_id"):
            self.store.set_run_status(str(task["run_id"]), "done")
        return self.store.get_task(task_id) or {}

    def send_back(self, task_id: str, *, note: str = "") -> dict[str, Any]:
        """人点了「打回」：review → queued，再跑一轮；打回理由写进 payload 供下一轮读。"""
        task = self.store.get_task(task_id)
        if task is None:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        self.store.set_stage(task_id, "queued")
        self.store.update_task(task_id, payload={**(task.get("payload") or {}), "sendBack": note})
        step = self.store.get_step(task_id, int((task.get("payload") or {}).get("step") or 0))
        if step is not None:
            self.store.add_step(
                task_id,
                int(step["seq"]) + 1,
                "send_back",
                input={"note": note},
                bot_id=str(task["bot_id"]),
            )
        # 父任务已经汇总过的，重跑子任务后要能再汇总一次。
        parent_id = str(task.get("parent_task_id") or "")
        if parent_id:
            parent = self.store.get_task(parent_id) or {}
            self.store.update_task(parent_id, payload={**(parent.get("payload") or {}), "aggregate": False})
        return self.store.get_task(task_id) or {}

    def cancel(self, task_id: str) -> dict[str, Any]:
        task = self.store.get_task(task_id) or {}
        # 只改库不改进程的话，CLI 还在跑、跑完还会把产物写回来，人以为停了其实没停。
        running = task_id in self._busy or task.get("stage") == "running"
        self.store.set_status(task_id, "canceled", blocked_note="人取消")
        for dispatch in self.store.list_dispatches(task_id=task_id):
            if dispatch.get("status") == "working":
                self.store.close_dispatch(str(dispatch["id"]), status="stopped", last_error="人取消")
        if running:
            handle = self._tasks.get(task_id)
            if handle is not None and not handle.done():
                handle.cancel()
            bot_id = str(task.get("bot_id") or "")
            if bot_id:
                try:
                    self.chat.abort(bot_id)
                except Exception:  # noqa: BLE001 - 进程可能已经自己退了
                    logger.warning("中断 bot 失败 bot=%s", bot_id, exc_info=True)
        return self.store.get_task(task_id) or {}

    # ------------------------------------------------------------ 工作区清理
    def drop_worktree(self, task_id: str) -> dict[str, str]:
        """删掉这个任务的隔离目录（分支保留：里面是这次执行的提交，可能还要合并）。"""
        task = self.store.get_task(task_id)
        if task is None:
            raise TaskStoreError(f"没有这个任务：{task_id}")
        workspace = str(task.get("workspace") or "").strip()
        if not workspace:
            raise TaskStoreError("这个任务没有工作区")
        try:
            return remove_worktree(workspace, task_id)
        except WorktreeError as exc:
            raise TaskStoreError(str(exc)) from exc
