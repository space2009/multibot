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


def _spawn_tools() -> list[dict[str, Any]]:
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
    ]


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
    """深度到顶的会话（worker 自己）看不到派活工具：这是闸的第一层。"""
    return ([] if _depth() >= 1 else _spawn_tools()) + COMMON_TOOLS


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


def handle_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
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
