# -*- coding: utf-8 -*-
"""任务状态机：产线的唯一真相。

- ``queued``：排上了，等一个 Bot 回合；
- ``running``：正在跑（带 lease，别人抢不走）；
- ``waiting``：这一轮派了子任务，停在这里等它们全部落定（谁在等看得见，不是卡死）；
- ``aggregating``：子任务齐了，正在把结果汇总成一份交代；
- ``review``：跑完了，等人看结果——通过就 done，打回就回 queued 再跑一轮；
- ``done``：终点。

``waiting`` 与 ``aggregating`` 都是为了「派活之后还能跟到完成」：
没有这两段，父任务要么在子任务还没干完时就进 review 骗人，要么永远停着等不到唤醒。

这一层只做校验，不做业务：非法转移抛 ``StageError``，调用方原样回给前端。
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "BLOCKED_CODES",
    "GATE_FOR_STAGE",
    "STAGES",
    "STATUSES",
    "STAGE_DRIVER",
    "StageError",
    "TERMINAL_STAGES",
    "TRANSITIONS",
    "advance",
    "assert_stage",
    "can_advance",
    "driver_of",
    "is_active_stage",
    "next_stages",
    "requires_gate",
]

STAGES: tuple[str, ...] = ("queued", "running", "waiting", "aggregating", "review", "done")

# 谁推进这一段：bot 消耗一个模型回合，human 要人点。
STAGE_DRIVER: dict[str, str] = {
    "queued": "bot",
    "running": "bot",
    "waiting": "bot",
    "aggregating": "bot",
    "review": "human",
    "done": "human",
}

TRANSITIONS: dict[str, tuple[str, ...]] = {
    "queued": ("running",),
    # running 允许退回 queued：这一轮跑挂了（限流/CLI 打嗝），任务本身还要继续。
    # running 去 waiting：这一轮把子任务派出去了，得等它们落定。
    # running 去 aggregating：这一轮就是来汇总的（子任务齐了被唤醒），不做别的事。
    "running": ("review", "done", "queued", "waiting", "aggregating"),
    # 子任务齐了 → 转 aggregating 等一个汇总回合；人也可能直接取消。
    "waiting": ("queued", "running", "waiting", "aggregating", "done"),
    "aggregating": ("running", "review", "waiting", "done"),
    "review": ("queued", "done"),
    "done": (),
}

# 这一版没有独立闸门表：review 段本身就是人工关卡；waiting 段的闸门是 task_questions。
GATE_FOR_STAGE: dict[str, str] = {}

# 终态 stage：任务不会再自己往下走。
TERMINAL_STAGES: tuple[str, ...] = ("done",)

STATUSES: tuple[str, ...] = ("active", "blocked", "done", "canceled")

BLOCKED_CODES: tuple[str, ...] = (
    "budget_exceeded",
    "provider_error",
    "contract_violation",
    "run_timeout",
    "bot_missing",
    "delegation_too_deep",
    "child_limit",
)


class StageError(ValueError):
    """stage / status / 转移不合法。"""


def assert_stage(stage: Any) -> str:
    text = str(stage or "").strip()
    if text not in STAGES:
        raise StageError(f"未知 stage：{stage!r}（合法值：{'/'.join(STAGES)}）")
    return text


def next_stages(stage: str) -> tuple[str, ...]:
    return TRANSITIONS[assert_stage(stage)]


def can_advance(from_stage: str, to_stage: str) -> bool:
    source = str(from_stage or "").strip()
    target = str(to_stage or "").strip()
    return target in TRANSITIONS.get(source, ())


def advance(from_stage: str, to_stage: str) -> str:
    source = assert_stage(from_stage)
    target = assert_stage(to_stage)
    if not can_advance(source, target):
        raise StageError(f"stage 不能从 {source} 走到 {target}（合法出口：{TRANSITIONS[source]}）")
    return target


def requires_gate(to_stage: str) -> str | None:
    return GATE_FOR_STAGE.get(assert_stage(to_stage))


def driver_of(stage: str) -> str:
    return STAGE_DRIVER[assert_stage(stage)]


def is_active_stage(stage: str) -> bool:
    return assert_stage(stage) not in TERMINAL_STAGES