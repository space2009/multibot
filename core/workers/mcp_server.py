# -*- coding: utf-8 -*-
"""MCP stdio server：bot 伸手派 worker 的唯一入口。

为什么是 MCP 而不是「回答里写一段动作块」：动作块要靠我们自己扫正文，模型换个
写法就漏了（历史上就被吞过一次）。MCP 是 CLI 自己的工具协议 —— 工具列在它的
工具表里，调用、失败、超时都由它管；换哪家 CLI 都是同一套。

协议形状按官方 spec（2025-06-18）：``initialize`` 协商版本与能力，
``notifications/initialized`` 之后才是 ``tools/list`` / ``tools/call``；
stdout 只走 JSON-RPC，一行一条，日志一律 stderr。

这个进程本身不持有任何状态：所有动作都打到后端 ``/ai/workers/*``，
台账只有一份，GUI 看到的和 bot 看到的是同一份。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "multibot-workers", "title": "多 Bot · Worker", "version": "1.0.0"}

API = os.environ.get("MULTIBOT_WORKER_API", "").strip().rstrip("/")
TOKEN = os.environ.get("MULTIBOT_WORKER_TOKEN", "").strip()
PARENT_BOT = os.environ.get("MULTIBOT_WORKER_BOT", "").strip()
PARENT_CHAT = os.environ.get("MULTIBOT_WORKER_CHAT", "").strip()


def _depth() -> int:
    try:
        return int(os.environ.get("MULTIBOT_WORKER_DEPTH") or 0)
    except ValueError:
        return 0


def _log(message: str) -> None:
    try:
        sys.stderr.write(f"[multibot-workers] {message}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _call(method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0) -> Any:
    if not API or not TOKEN:
        raise RuntimeError("没有连上后端（缺 MULTIBOT_WORKER_API / MULTIBOT_WORKER_TOKEN）")
    url = f"{API}{path}"
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("X-Worker-Token", TOKEN)
    # 谁在调：后端按这个把 worker_list 收成「你自己的」。
    request.add_header("X-Worker-Bot", PARENT_BOT)
    request.add_header("X-Worker-Depth", str(_depth()))
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(body)
        except ValueError:
            detail = {"reason": body[:400]}
        raise RuntimeError(
            f"{detail.get('code') or 'http_' + str(exc.code)}：{detail.get('reason') or detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连不上后端（{API}）：{exc.reason}") from exc
    try:
        return json.loads(body)
    except ValueError:
        return {"raw": body[:2000]}


def _bot_tools() -> list[dict[str, Any]]:
    """只有 bot（depth=0）拿得到的工具：派 worker + 给别的 bot 留话。

    worker 看不到这一组：它是一次性的，既不能再派活，也没有"另一个 bot"这个概念。
    """
    return [
        {
            "name": "spawn_worker",
            "description": (
                "派一个 worker 去干一件具体的事。worker 不是 bot：bot 是界面上长期存在的角色，"
                "worker 是你临时开的一次性执行进程，只做这一件事，做完就结束，不出现在 bot 列表里，"
                "不保留记忆，也不能再派 worker；不要为干活去新建 bot。它会拿到一个独立的 git 工作树"
                "（默认），改动与主目录隔离。派完立刻返回 id：**接着说完你要说的话就收尾**，"
                "worker 收工会自己回到你下一轮（回报作为系统消息送到你眼前，界面上也能看到它挂着）。"
                "只有「没有这个结果就没法往下走」时才用 worker_wait，并且 timeout 给 60 秒以内："
                "它在原地等的时候你这一轮一直挂住，界面上会显示成「运行中」。可以一次派多个并行干。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "这一件事，写清楚交付物和验收标准"},
                    "label": {"type": "string", "description": "短标签，方便在列表里认出来"},
                    "cli": {"type": "string", "description": "用哪个 CLI 跑（默认跟父 bot 一样）；换模型/换工具集时指定"},
                    "model": {"type": "string", "description": "模型名，可空"},
                    "isolation": {
                        "type": "string",
                        "enum": ["worktree", "none"],
                        "description": "worktree（默认）=独立工作树+分支；none=直接用父 bot 的工作目录",
                    },
                    "repo": {"type": "string", "description": "要改的仓库路径（默认当前项目根）"},
                },
                "required": ["prompt"],
            },
        },
        {
            "name": "worker_respawn",
            "description": "把某个 worker 的任务原样重派一个新的（先停掉旧的）。用于报错/跑偏后顶替。",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        },
        {
            "name": "worker_answer",
            "description": (
                "回答你某个 worker 中途的提问（它用 worker_ask 问的，正卡在那一句上等）。"
                "答案一落，它立刻接着干。答不上就直说「按你说的办 / 先按 A 方案」，"
                "一句话也是答案 —— 不答它就干等到超时，然后自己拍板。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "worker_id": {"type": "string", "description": "哪个 worker（提问里写着 id）"},
                    "ask_id": {"type": "string", "description": "哪个问题（提问里写着 ask-xxxxxxxx）"},
                    "answer": {"type": "string", "description": "你的答复"},
                },
                "required": ["worker_id", "ask_id", "answer"],
            },
        },
        {
            "name": "bot_send",
            "description": (
                "给另一个 bot 留一条消息（不是派 worker：worker 是你自己的一次性执行进程，"
                "bot 是界面上那个长期角色）。type：handoff=把活交给他、question=问他一句、"
                "status=只报一句不指望回。他会在下一个回合看到，忙的话不会被打断。"
                "**只在真的需要另一个角色接手/确认时才用**；主人 @ 出来的交接已经自动带上地址，"
                "那种情况直接在他给你的消息上 bot_reply，不要另开一条。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "对方 bot 的名字或 id"},
                    "type": {
                        "type": "string",
                        "enum": ["handoff", "question", "status"],
                        "description": "默认 handoff",
                    },
                    "subject": {"type": "string", "description": "一句话标题，对方列表里能看到"},
                    "body": {"type": "string", "description": "正文：要他做什么、背景、验收标准"},
                    "thread": {
                        "type": "string",
                        "description": "接着哪条线（t-xxxxxxxx）；开新的就留空",
                    },
                },
                "required": ["to", "body"],
            },
        },
        {
            "name": "bot_reply",
            "description": (
                "回一条别的 bot 发给你的消息。用于中途反馈：已接手、改了范围、卡住了、"
                "做完了。他那边会收到这条（空闲会被叫醒，忙就等他下一个回合）。"
                "收工的结论照常写在回答里，别只 reply 不说话。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "msg": {"type": "string", "description": "回哪条消息（m-xxxxxxxx）"},
                    "body": {"type": "string", "description": "要说什么"},
                },
                "required": ["msg", "body"],
            },
        },
        {
            "name": "bot_inbox",
            "description": "看还有没有别的 bot 留给你、你还没看的消息。一般不用主动调：每个回合开头会自动给你。",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]


def _worker_tools() -> list[dict[str, Any]]:
    """worker 自己能用的就这两件：报进展、提问等答案。

    其余工具（合并、停止、清理、看别人输出）都是派活方的权力，不给 worker ——
    它是一次性执行进程，越权去停别人或合工作树只会把事搞乱。
    """
    return [
        {
            "name": "worker_ask",
            "description": (
                "停下来问派你活的那个 bot 一个问题，并原地等回答。"
                "只在「猜错就白干、而且你自己查不出来」时用（选哪套互斥方案、要不要动任务外的目录），"
                "一次任务最多问两次。问题和你的倾向一起写清楚，给 options 更好答。"
                "等不到回答（超时）不算失败：按最稳妥的做法继续，并在结论里写明你按什么处理的。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "要问什么，说清背景和你倾向哪个"},
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选：把候选做法列出来，最多 6 条",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "最多等多少秒，默认 600，上限 1800",
                    },
                },
                "required": ["question"],
            },
        },
        {
            "name": "worker_note",
            "description": (
                "报一句进展给派你活的 bot（跑通了、换路线了、发现前提错了）。"
                "说完立刻继续干，不要等回应 —— 它会在下一个回合看到，不会打断你。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "一句话，说清进展或变化"}},
                "required": ["text"],
            },
        },
    ]


# 派活方（bot）才该有的工具：看、等、停、合、清。worker 看不到这一组。
COMMON_TOOLS: list[dict[str, Any]] = [
    {
        "name": "worker_list",
        "description": "列出你派出去的 worker 及状态。states 可筛 running/done/failed/stopped/orphaned。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "states": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "只看这些状态；留空=全部",
                }
            },
        },
    },
    {
        "name": "worker_status",
        "description": "看一个 worker 的当前状态与结论摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "worker_output",
        "description": "看一个 worker 的完整输出（它会话的正交 + 工具调用摘要）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "tail": {"type": "integer", "description": "返回末尾多少字符，默认 6000"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "worker_wait",
        "description": (
            "等这些 worker 全部收工（最多 timeout 秒）。返回各自状态与结论；超时会标 timedOut。"
            "**能不等就别等**：等待期间你这一轮一直挂住、界面显示「运行中」，收工回报本来就会"
            "自己回到你下一轮。确实要结果才能继续时再调，timeout 给 60 秒以内，超时就去干别的、"
            "回头用 worker_status 查。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}},
                "timeout": {"type": "integer", "description": "秒，默认 60，上限 900"},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "worker_stop",
        "description": "停掉一个 worker（杀它的进程树并落终态）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "worker_diff",
        "description": "看一个 worker 的隔离工作树相对主分支改了什么：文件清单 + diff 原文。合并前先看这个。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "worker_merge",
        "description": (
            "把这个 worker 的分支合回主工作区。干净合上就直接提交；"
            "有冲突会返回 state=conflict + 冲突块，主工作区里留着冲突标记，"
            "由你自己改文件、git add、git commit 收尾（不是让人去手搓）。"
            "给了 verify 命令就会在提交前跑一遍，跑不过自动回滚。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "verify": {"type": "string", "description": "验证命令，如 py -3.12 -m compileall core"},
                "commit": {"type": "boolean", "description": "合并后是否直接提交，默认 true"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "worker_merge_abort",
        "description": "放弃一次进行中的合并，退回合并前。",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "worker_prune",
        "description": "清理过期的工作区与终态 worker（分支保留）。默认清 24 小时前收工的。",
        "inputSchema": {
            "type": "object",
            "properties": {"hours": {"type": "number", "description": "多久之前算过期，默认 24"}},
        },
    },
]


def tools() -> list[dict[str, Any]]:
    """工具面按 depth 分：

    - bot（depth=0）：派活 + 管工人 + 回答提问 + 跟别的 bot 说话；
    - worker（depth>=1）：只有 worker_ask / worker_note。合并、停止、清理这些
      是派活方的权力，不往下发。

    这是闸的第一层（工具表里就没有），后端另有一道校验兜底。
    """
    if _depth() >= 1:
        return _worker_tools()
    return _bot_tools() + COMMON_TOOLS


def _text(payload: Any) -> dict[str, Any]:
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": body}]}


def _error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _require_id(args: dict[str, Any]) -> str:
    value = str(args.get("id") or args.get("worker_id") or "").strip()
    if not value:
        raise RuntimeError("缺 id：要操作哪个 worker？")
    return value


def _self_worker(args: dict[str, Any] | None = None) -> str:
    """worker 自己的 id。

    worker 是拿合成 bot id 跑的（``<父bot>~<workerId>``），它自己根本没有 id 这个概念，
    所以默认从环境里那个合成 id 的后半段取；显式传了就用传的（GUI/调试用）。
    """
    explicit = str((args or {}).get("id") or (args or {}).get("worker_id") or "").strip()
    if explicit:
        return explicit
    if "~" in PARENT_BOT:
        return PARENT_BOT.rsplit("~", 1)[-1].strip()
    return os.environ.get("MULTIBOT_WORKER_ID", "").strip()


def _bot_only() -> dict[str, Any] | None:
    """bot 间那三个工具的第二道闸：工具表里已经不给 worker，直接点名调用也拦住。"""
    if _depth() >= 1:
        return _error("你是 worker，不能跟别的 bot 发消息；有事先报给派你活的那个 bot。")
    return None


# worker 这一层唯一允许的工具。工具表里只列这两个，这里再兜一道：
# 模型有时会照着别处见过的名字硬调，硬调也不能成。
_WORKER_TOOL_NAMES = frozenset({"worker_ask", "worker_note"})


def handle_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if _depth() >= 1 and name not in _WORKER_TOOL_NAMES:
        return _error(
            f"你这一层只有 worker_ask（提问）和 worker_note（报进展）两个工具，没有 {name}。"
        )
    try:
        if name == "spawn_worker":
            if _depth() >= 1:
                return _error("深度到顶了：worker 不能再派 worker。")
            payload = {
                "parentBotId": PARENT_BOT,
                "parentChatId": PARENT_CHAT,
                "depth": _depth(),
                "prompt": str(args.get("prompt") or ""),
                "label": str(args.get("label") or ""),
                "cli": str(args.get("cli") or ""),
                "model": str(args.get("model") or ""),
                "isolation": str(args.get("isolation") or "worktree"),
                "repo": str(args.get("repo") or ""),
            }
            return _text(_call("POST", "/ai/workers/spawn", payload))
        if name == "worker_respawn":
            wid = _require_id(args)
            return _text(_call("POST", f"/ai/workers/{wid}/respawn", {"depth": _depth()}))
        if name == "worker_list":
            states = args.get("states") or []
            query = ""
            if isinstance(states, list) and states:
                query = "?states=" + ",".join(str(s) for s in states)
            return _text(_call("GET", f"/ai/workers{query}"))
        if name == "worker_status":
            wid = _require_id(args)
            return _text(_call("GET", f"/ai/workers/{wid}"))
        if name == "worker_output":
            wid = _require_id(args)
            tail = int(args.get("tail") or 6000)
            return _text(_call("GET", f"/ai/workers/{wid}/output?tail={tail}", timeout=60))
        if name == "worker_wait":
            ids = args.get("ids")
            if isinstance(ids, str):
                ids = [ids]
            if not isinstance(ids, list) or not ids:
                return _error("缺 ids：要等哪些 worker？")
            timeout = int(args.get("timeout") or 60)
            return _text(
                _call(
                    "POST",
                    "/ai/workers/wait",
                    {"ids": [str(i) for i in ids], "timeout": timeout},
                    timeout=min(timeout, 900) + 30,
                )
            )
        if name == "worker_note":
            wid = _self_worker(args)
            if not wid:
                return _error("认不出自己是哪个 worker（缺 MULTIBOT_WORKER_BOT）")
            return _text(_call("POST", f"/ai/workers/{wid}/note", {"text": str(args.get("text") or "")}))
        if name == "worker_ask":
            wid = _self_worker(args)
            if not wid:
                return _error("认不出自己是哪个 worker（缺 MULTIBOT_WORKER_BOT）")
            raw = args.get("timeout")
            timeout = 600 if raw in (None, "") else int(raw)
            timeout = max(5, min(timeout, 1800))
            options = args.get("options")
            if isinstance(options, str):
                options = [options]
            return _text(
                _call(
                    "POST",
                    f"/ai/workers/{wid}/ask",
                    {
                        "question": str(args.get("question") or ""),
                        "options": [str(o) for o in (options or [])][:6],
                        "timeout": timeout,
                    },
                    # 后端那一头要阻塞等，HTTP 超时必须比它大，否则客户端先断。
                    timeout=timeout + 30,
                )
            )
        if name == "worker_answer":
            wid = _require_id(args)
            ask_id = str(args.get("ask_id") or "").strip()
            if not ask_id:
                return _error("缺 ask_id：要回答哪个问题？（提问那段里写着 ask-xxxxxxxx）")
            return _text(
                _call(
                    "POST",
                    f"/ai/workers/{wid}/asks/{ask_id}/answer",
                    {"answer": str(args.get("answer") or "")},
                )
            )
        if name == "bot_send":
            if (blocked := _bot_only()) is not None:
                return blocked
            if not PARENT_BOT:
                return _error("认不出自己是谁（缺 MULTIBOT_WORKER_BOT），不能发消息")
            to_ref = str(args.get("to") or "").strip()
            body = str(args.get("body") or "")
            if not to_ref or not body.strip():
                return _error("要给谁发、发什么？to 和 body 都要有")
            return _text(
                _call(
                    "POST",
                    "/ai/messages/send",
                    {
                        "fromBotId": PARENT_BOT,
                        "toBotId": to_ref,
                        "type": str(args.get("type") or "handoff"),
                        "subject": str(args.get("subject") or ""),
                        "body": body,
                        "threadId": str(args.get("thread") or args.get("thread_id") or ""),
                    },
                )
            )
        if name == "bot_reply":
            if (blocked := _bot_only()) is not None:
                return blocked
            msg_id = str(args.get("msg") or args.get("msg_id") or args.get("id") or "").strip()
            body = str(args.get("body") or "")
            if not msg_id:
                return _error("缺 msg：要回哪一条？（列表里写着 m-xxxxxxxx）")
            if not body.strip():
                return _error("回什么？body 是空的")
            return _text(
                _call(
                    "POST",
                    f"/ai/messages/{msg_id}/reply",
                    {"fromBotId": PARENT_BOT, "body": body},
                )
            )
        if name == "bot_inbox":
            if (blocked := _bot_only()) is not None:
                return blocked
            if not PARENT_BOT:
                return _error("认不出自己是谁（缺 MULTIBOT_WORKER_BOT）")
            return _text(_call("GET", f"/ai/messages/inbox?botId={PARENT_BOT}"))
        if name == "worker_stop":
            wid = _require_id(args)
            return _text(_call("POST", f"/ai/workers/{wid}/stop", {"reason": str(args.get("reason") or "")}))
        if name == "worker_diff":
            wid = _require_id(args)
            return _text(_call("GET", f"/ai/workers/{wid}/diff", timeout=120))
        if name == "worker_merge":
            wid = _require_id(args)
            return _text(
                _call(
                    "POST",
                    f"/ai/workers/{wid}/merge",
                    {"verify": str(args.get("verify") or ""), "commit": bool(args.get("commit", True))},
                    timeout=960,
                )
            )
        if name == "worker_merge_abort":
            wid = _require_id(args)
            return _text(_call("POST", f"/ai/workers/{wid}/merge-abort", {}))
        if name == "worker_prune":
            raw_hours = args.get("hours")
            hours = 24.0 if raw_hours is None or raw_hours == "" else float(raw_hours)
            return _text(_call("POST", "/ai/workers/prune", {"hours": hours}, timeout=120))
    except RuntimeError as exc:
        return _error(str(exc))
    except Exception as exc:  # noqa: BLE001 - 工具失败要回给模型看，不能让服务器崩
        _log(f"tool {name} 异常：{exc!r}")
        return _error(f"{name} 执行失败：{type(exc).__name__}: {exc}")
    return _error(f"没有这个工具：{name}")


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = str(message.get("method") or "")
    mid = message.get("id")
    is_notification = mid is None
    if method == "initialize":
        client_version = str((message.get("params") or {}).get("protocolVersion") or PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "派临时 worker 干活的工具。worker 是你开的一次性执行进程（独立进程 + 独立 git 工作树），"
                    "不是新 bot：不要新建 bot、不要让用户去加 bot，汇报时说「我派的 worker」而不是「新 bot」。"
                    "worker 干完会回报你；收到回报就接着干（worker_diff 看改动 → worker_merge 合并），"
                    "别再问用户要不要看。"
                ),
            },
        }
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": tools()}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        return {"jsonrpc": "2.0", "id": mid, "result": handle_tool(name, args)}
    if method in ("resources/list", "prompts/list"):
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if is_notification:
        return None
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        sys.stdin.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    _log(f"启动：api={API or '(未配置)'} bot={PARENT_BOT or '-'} depth={_depth()}")
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            _log(f"收到非 JSON 行：{text[:200]}")
            continue
        if not isinstance(message, dict):
            continue
        try:
            reply = handle(message)
        except Exception as exc:  # noqa: BLE001
            _log(f"处理失败：{exc!r}")
            reply = {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {"code": -32603, "message": f"Internal error: {exc}"},
            }
        if reply is None:
            continue
        try:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            return


if __name__ == "__main__":
    main()
