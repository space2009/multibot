# -*- coding: utf-8 -*-
"""bot / worker 的工具面：一份定义，一个入口。

为什么不再走 MCP：MCP 要 CLI 自己支持并被我们注入配置，实际只接得上 claude 和
codebuddy 两家；codex、doubao、qwen、dsh、mimo 全都拿不到工具 —— 同一个功能，
一半 bot 看得见，一半 bot 看不见，而看不见的那一半没有任何提示，只是静静地
不能派活、不能回消息。

现在收成一条本机命令：``multibot <子命令>``。身份不从参数来，只从环境来
（每轮由 ``AgentChatService._env_for`` 注入，任何 CLI 子进程都继承）：

    MULTIBOT_WORKER_API / TOKEN / BOT / CHAT / DEPTH

所以能跑 shell 的 CLI 就一定能用工具，新接一家 CLI 零改动。

这个进程不持有状态：所有动作都打到后端 ``/ai/workers`` / ``/ai/messages``，
台账只有一份，GUI 看到的和 bot 看到的是同一份。

工具清单只在 ``SPECS`` 里写一遍，命令行的参数表、``multibot help``、写进提示词
的那段、以及按 depth 收权的规则，全部由它生成 —— 不再有第二份可以漂。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

PROG = "multibot"

_TIMEOUT_DEFAULT = 30.0
# 跟后端 uploads 的上限对齐：这边先拦一下，别等后端回 413 才说清楚。
MAX_ATTACH_BYTES = 10 * 1024 * 1024


class ToolError(RuntimeError):
    """给模型看的一句话错误：不抛栈，只回原因。"""


# ---------- 身份：只从环境来 ----------


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def api_base() -> str:
    return _env("MULTIBOT_WORKER_API").rstrip("/")


def token() -> str:
    return _env("MULTIBOT_WORKER_TOKEN")


def caller_bot() -> str:
    return _env("MULTIBOT_WORKER_BOT")


def caller_chat() -> str:
    return _env("MULTIBOT_WORKER_CHAT")


def depth() -> int:
    try:
        return int(_env("MULTIBOT_WORKER_DEPTH") or 0)
    except ValueError:
        return 0


def self_worker() -> str:
    """worker 自己的 id。

    worker 拿的是合成 bot id（``<父bot>~<workerId>``），它自己没有 id 这个概念，
    所以从环境里那个合成 id 的后半段取。
    """
    me = caller_bot()
    if "~" in me:
        return me.rsplit("~", 1)[-1].strip()
    return _env("MULTIBOT_WORKER_ID")


# ---------- 后端调用 ----------


def _call(
    method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = _TIMEOUT_DEFAULT
) -> Any:
    api, tok = api_base(), token()
    if not api or not tok:
        raise ToolError(
            "没有连上后端（缺 MULTIBOT_WORKER_API / MULTIBOT_WORKER_TOKEN）—— 我是被单独跑起来的，不在某轮对话里"
        )
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(f"{api}{path}", data=data, method=method)
    request.add_header("X-Worker-Token", tok)
    # 谁在调：后端按这个把 worker 列表收成「你自己的」。
    request.add_header("X-Worker-Bot", caller_bot())
    request.add_header("X-Worker-Depth", str(depth()))
    request.add_header("X-Worker-Chat", caller_chat())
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
        raise ToolError(
            f"{detail.get('code') or 'http_' + str(exc.code)}：{detail.get('reason') or detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"连不上后端（{api}）：{exc.reason}") from exc
    try:
        return json.loads(body)
    except ValueError:
        return {"raw": body[:2000]}


def _upload_bytes(raw: bytes, name: str) -> dict[str, Any]:
    """传一次原始字节到 uploads（不走 JSON，也不做 base64 放大）。"""
    api, tok = api_base(), token()
    if not api or not tok:
        raise ToolError(
            "没有连上后端（缺 MULTIBOT_WORKER_API / MULTIBOT_WORKER_TOKEN）—— 我是被单独跑起来的，不在某轮对话里"
        )
    query = f"botId={quote(caller_bot())}&name={quote(name)}"
    request = urllib.request.Request(f"{api}/ai/chat/upload?{query}", data=raw, method="POST")
    request.add_header("X-Worker-Token", tok)
    request.add_header("Content-Type", "application/octet-stream")
    try:
        with urllib.request.urlopen(request, timeout=60.0) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(detail)
        except ValueError:
            payload = {"reason": detail[:300]}
        raise ToolError(
            f"{payload.get('code') or 'http_' + str(exc.code)}：{payload.get('reason') or payload}"
        ) from exc
    except urllib.error.URLError as exc:
        raise ToolError(f"连不上后端（{api}）：{exc.reason}") from exc
    try:
        return json.loads(body)
    except ValueError:
        raise ToolError(f"后端回了看不懂的东西：{body[:200]}") from None


def _row(result: Any, key: str = "worker") -> dict[str, Any]:
    if isinstance(result, dict) and isinstance(result.get(key), dict):
        return result[key]
    return {}


def _line(*parts: Any) -> str:
    return "  ".join(str(p) for p in parts if str(p or "").strip())


# ---------- 各子命令 ----------


def _do_spawn(ns: argparse.Namespace) -> str:
    payload = {
        "parentBotId": caller_bot(),
        "parentChatId": caller_chat(),
        "depth": depth(),
        "prompt": ns.prompt or "",
        "label": ns.label or "",
        "cli": ns.cli or "",
        "model": ns.model or "",
        "isolation": ns.isolation or "worktree",
        "repo": ns.repo or "",
    }
    row = _row(_call("POST", "/ai/workers/spawn", payload))
    wid = str(row.get("id") or "")
    label = str(row.get("label") or "")
    return _line(f"ok {wid}" if wid else "ok", f"（{label}）" if label else "",
                 "已派出，接着说你的事就收尾；它收工会自己回到你下一轮。")


def _do_respawn(ns: argparse.Namespace) -> str:
    row = _row(_call("POST", f"/ai/workers/{ns.id}/respawn", {"depth": depth()}))
    return _line(f"ok {row.get('id') or ns.id}", "旧的那个已停，新的一样的活")


def _do_answer(ns: argparse.Namespace) -> str:
    result = _call(
        "POST",
        f"/ai/workers/{ns.id}/asks/{ns.ask}/answer",
        {"answer": ns.answer or ""},
    )
    if isinstance(result, dict) and result.get("ok") is False:
        return _line(f"未生效 {result.get('status') or ''}", result.get("hint") or "")
    return f"ok 已答 {ns.ask}，{ns.id} 接着干了"


def _do_send(ns: argparse.Namespace) -> str:
    to_ref = str(ns.to or "").strip()
    body = str(ns.body or "")
    if not to_ref or not body.strip():
        raise ToolError("要给谁发、发什么？--to 和 --body 都要有")
    result = _call(
        "POST",
        "/ai/messages/send",
        {
            "fromBotId": caller_bot(),
            "toBotId": to_ref,
            "type": ns.type or "handoff",
            "subject": ns.subject or "",
            "body": body,
            "threadId": ns.thread or "",
        },
    )
    row = _row(result, "message")
    return _line(f"ok {row.get('id') or ''}", f"→ {result.get('to') or to_ref}" if isinstance(result, dict) else "")


def _do_reply(ns: argparse.Namespace) -> str:
    body = str(ns.body or "")
    if not body.strip():
        raise ToolError("回什么？--body 是空的")
    result = _call("POST", f"/ai/messages/{ns.msg}/reply", {"fromBotId": caller_bot(), "body": body})
    row = _row(result, "message")
    return _line(f"ok {row.get('id') or ''}", f"回了 {ns.msg}")


def _do_inbox(ns: argparse.Namespace) -> str:
    me = caller_bot()
    if not me:
        raise ToolError("认不出自己是谁（缺 MULTIBOT_WORKER_BOT）")
    result = _call("GET", f"/ai/messages/inbox?botId={me}")
    rows = (result or {}).get("messages") if isinstance(result, dict) else None
    if not rows:
        return "没有未读消息。"
    lines = []
    for row in rows:
        head = _line(
            str(row.get("id") or ""),
            f"来自 {row.get('from_name') or row.get('from_bot') or ''}",
            f"[{row.get('type') or ''}]",
            str(row.get("subject") or ""),
        )
        lines.append(head)
        body = str(row.get("body") or "").strip()
        if body:
            lines.append("  " + body.replace("\n", "\n  "))
    return "\n".join(lines)


def _do_attach(ns: argparse.Namespace) -> str:
    """把一张本机图片贴到当前这轮对话里：图先落 uploads，再挂到这一轮的运行态。

    以前 bot 只能把 ``C:\\...\\out.png`` 写进正文，主人在页面上只看到一个空行：
    WebView 是 http 页面，本机路径当不了 src。走这条命令，图才会出现在回答下面。
    """
    raw_path = str(ns.file or "").strip()
    if not raw_path:
        raise ToolError("贴哪张图？--file 给个本机路径")
    path = Path(raw_path).expanduser()
    if not path.is_file():
        raise ToolError(f"找不到文件：{path}")
    size = path.stat().st_size
    if size <= 0:
        raise ToolError(f"这个文件是空的：{path.name}")
    if size > MAX_ATTACH_BYTES:
        raise ToolError(
            f"图太大（{size // 1024 // 1024}MB）：单张上限 {MAX_ATTACH_BYTES // 1024 // 1024}MB"
        )
    row = _upload_bytes(path.read_bytes(), str(ns.name or path.name))
    aid = str(row.get("id") or "")
    if not aid:
        raise ToolError("后端没给附件 id，没贴成")
    name = str(row.get("name") or path.name)
    chat_id = caller_chat()
    if chat_id:
        try:
            _call("POST", "/ai/chat/attach", {"chatId": chat_id, "attachmentId": aid})
            return _line(f"ok 已贴到这一轮：{name}", "主人在回答下面就能看到这张图")
        except ToolError:
            # 这一轮已经收尾（或运行态没挂上）：退回正文里放图，前端照样显示
            pass
    return _line(
        f"ok 已存：{name}",
        f"这一轮已经收尾，把这一句写进回答：![](/ai/uploads/{aid})",
    )


def _worker_lines(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "没有 worker。"
    out = []
    for row in rows:
        out.append(
            _line(
                str(row.get("id") or ""),
                f"[{row.get('state') or ''}]",
                str(row.get("label") or ""),
                f"({row.get('cli_id') or ''})" if row.get("cli_id") else "",
            )
        )
    return "\n".join(out)


def _do_list(ns: argparse.Namespace) -> str:
    query = ""
    states = [s for s in (ns.states or []) if str(s).strip()]
    if states:
        query = "?states=" + ",".join(states)
    result = _call("GET", f"/ai/workers{query}")
    return _worker_lines(list((result or {}).get("workers") or []))


def _do_status(ns: argparse.Namespace) -> str:
    row = _row(_call("GET", f"/ai/workers/{ns.id}"))
    parts = [
        _line(str(row.get("id") or ns.id), f"[{row.get('state') or ''}]", str(row.get("label") or "")),
        f"任务：{str(row.get('prompt') or '')[:400]}",
    ]
    for key, title in (("reason", "原因"), ("excerpt", "结论")):
        value = str(row.get(key) or "").strip()
        if value:
            parts.append(f"{title}：{value}")
    return "\n".join(parts)


def _do_output(ns: argparse.Namespace) -> str:
    result = _call("GET", f"/ai/workers/{ns.id}/output?tail={int(ns.tail or 6000)}", timeout=60)
    if not isinstance(result, dict):
        return str(result)
    text = str(result.get("assistant") or result.get("text") or "").strip()
    tools = result.get("tools") or []
    lines = [f"== {ns.id} 输出 =="]
    if text:
        lines.append(text)
    if tools:
        lines.append("-- 工具调用 --")
        for item in tools[:40]:
            if isinstance(item, dict):
                lines.append(_line(str(item.get("name") or ""), str(item.get("summary") or "")))
            else:
                lines.append(str(item))
    return "\n".join(lines) if len(lines) > 1 else "（还没有输出）"


def _do_wait(ns: argparse.Namespace) -> str:
    ids = [str(i) for i in (ns.ids or []) if str(i).strip()]
    if not ids:
        raise ToolError("要等哪些 worker？给 id")
    timeout = int(ns.timeout or 60)
    result = _call(
        "POST",
        "/ai/workers/wait",
        {"ids": ids, "timeout": timeout},
        timeout=min(timeout, 900) + 30,
    )
    if not isinstance(result, dict):
        return str(result)
    lines = ["超时，还没全部收工" if result.get("timedOut") else "全部收工"]
    for row in result.get("workers") or []:
        if isinstance(row, dict):
            lines.append(
                _line(str(row.get("id") or ""), f"[{row.get('state') or ''}]", str(row.get("excerpt") or ""))
            )
    return "\n".join(lines)


def _do_stop(ns: argparse.Namespace) -> str:
    _call("POST", f"/ai/workers/{ns.id}/stop", {"reason": ns.reason or ""})
    return f"ok 已停 {ns.id}"


def _do_diff(ns: argparse.Namespace) -> str:
    result = _call("GET", f"/ai/workers/{ns.id}/diff", timeout=120)
    if not isinstance(result, dict):
        return str(result)
    files = result.get("files") or []
    lines = [f"== {ns.id} 改动（分支 {result.get('branch') or '-'}）=="]
    if files:
        lines.extend(f"  {name}" for name in files)
    else:
        lines.append("  （没改文件）")
    patch = str(result.get("patch") or "").strip()
    if patch:
        lines.append(patch)
    pending = result.get("pending") or []
    if pending:
        lines.append("未提交/未跟踪：" + "、".join(str(p) for p in pending))
    return "\n".join(lines)


def _do_merge(ns: argparse.Namespace) -> str:
    result = _call(
        "POST",
        f"/ai/workers/{ns.id}/merge",
        {"verify": ns.verify or "", "commit": bool(ns.commit)},
        timeout=960,
    )
    if not isinstance(result, dict):
        return str(result)
    state = str(result.get("state") or "")
    if state == "conflict":
        conflicts = result.get("conflicts") or []
        lines = [f"冲突：{ns.id} 没合上，主工作区里留着冲突标记，自己改完 git add + commit"]
        for item in conflicts:
            lines.append(str(item)[:2000] if not isinstance(item, str) else item[:2000])
        return "\n".join(lines)
    return _line(f"ok {state or 'merged'}", str(result.get("commit") or result.get("detail") or ""))


def _do_merge_abort(ns: argparse.Namespace) -> str:
    _call("POST", f"/ai/workers/{ns.id}/merge-abort", {})
    return f"ok 已放弃合并 {ns.id}，退回合并前"


def _do_prune(ns: argparse.Namespace) -> str:
    result = _call("POST", "/ai/workers/prune", {"hours": float(ns.hours if ns.hours is not None else 24)}, timeout=120)
    removed = result.get("removed") if isinstance(result, dict) else None
    kept = result.get("kept") if isinstance(result, dict) else None
    return _line("ok", f"清掉 {len(removed or [])} 个" if removed is not None else "",
                 f"留下 {len(kept or [])} 个" if kept is not None else "")


def _do_note(ns: argparse.Namespace) -> str:
    wid = self_worker()
    if not wid:
        raise ToolError("认不出自己是哪个 worker（缺 MULTIBOT_WORKER_BOT）")
    _call("POST", f"/ai/workers/{wid}/note", {"text": ns.text or ""})
    return "ok 已记下，你继续干"


def _do_ask(ns: argparse.Namespace) -> str:
    wid = self_worker()
    if not wid:
        raise ToolError("认不出自己是哪个 worker（缺 MULTIBOT_WORKER_BOT）")
    timeout = int(ns.timeout if ns.timeout is not None else 600)
    timeout = max(5, min(timeout, 1800))
    result = _call(
        "POST",
        f"/ai/workers/{wid}/ask",
        {
            "question": ns.question or "",
            "options": [str(o) for o in (ns.option or [])][:6],
            "timeout": timeout,
        },
        # 后端那头阻塞等，HTTP 超时必须比它大，否则客户端先断。
        timeout=timeout + 30,
    )
    if not isinstance(result, dict):
        return str(result)
    status = str(result.get("status") or "")
    if status == "answered":
        return f"答：{result.get('answer') or ''}"
    if status == "timeout":
        return "没等到回答。按最稳妥的做法继续，并在结论里写明你按什么处理的。"
    return json.dumps(result, ensure_ascii=False)[:2000]


# 确认卡片的等待，跟 ask 完全对齐（默认 600、上限 1800）。数值在这边只能写一遍
# 字面量：这个文件是被 runpy 当独立脚本跑的，导不进 core.approvals。改动时跟
# core/approvals.py 的 DEFAULT_WAIT / MAX_WAIT 一起改。
_CONFIRM_WAIT = 600
_CONFIRM_WAIT_MAX = 1800


def _parse_action(raw: str) -> dict[str, Any]:
    """``id:标签[:reason]`` → 动作对象。给了 reason 就是要人填理由。"""
    parts = str(raw or "").split(":")
    aid = parts[0].strip() if parts else ""
    if not aid:
        raise ToolError(f"--action 要写成 id:标签[:reason]，这条是空的")
    item: dict[str, Any] = {"id": aid, "label": (parts[1].strip() if len(parts) > 1 else "") or aid}
    if len(parts) > 2 and parts[2].strip().lower() in ("reason", "1", "true", "yes"):
        item["require_reason"] = True
    return item


def _do_confirm(ns: argparse.Namespace) -> str:
    title = " ".join(str(ns.title or "").split())
    if not title:
        raise ToolError('要说清让人确认什么：--title "锁剧本"')
    actions = [_parse_action(a) for a in (ns.action or [])]
    payload: dict[str, Any] = {}
    if ns.payload:
        try:
            payload = json.loads(ns.payload)
        except ValueError as exc:
            raise ToolError(f"--payload 要是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise ToolError("--payload 要是 JSON 对象，例如 '{\"dir\":\"D:\\\\片子\\\\ep01\"}'")
    wait = int(ns.wait if ns.wait is not None else _CONFIRM_WAIT)
    wait = max(0, min(wait, _CONFIRM_WAIT_MAX))
    body: dict[str, Any] = {
        "title": title,
        "detail": str(ns.detail or ""),
        "actions": actions,
        "payload": payload,
        "hook": str(ns.hook or ""),
        "wait": wait,
    }
    # 后端那头原地等人，HTTP 超时必须比它大，否则客户端先断（跟 ask 一个道理）。
    result = _call("POST", "/ai/approvals", body, timeout=wait + 30)
    card = (result or {}).get("card") if isinstance(result, dict) else None
    if not isinstance(card, dict):
        return json.dumps(result, ensure_ascii=False)[:2000]
    card_id = str(card.get("id") or "")
    if str(card.get("state")) == "decided":
        label = card.get("action") or ""
        for a in card.get("actions") or []:
            if str(a.get("id")) == str(card.get("action")):
                label = a.get("label") or label
                break
        text = f"确认结果：{label}"
        if card.get("reason"):
            text += f" · 理由：{card['reason']}"
        return text
    if wait <= 0:
        return f"卡片已发出：{card_id}（人点完会起你下一轮）"
    return (
        f"卡片 {card_id} 已发出，等了 {wait} 秒还没人点。这一轮先收工，"
        "人点完会起你下一轮 —— 不要自己往下走，也不要重复发卡。"
    )


# ---------- 定义表：唯一的真相 ----------

def _do_conn(ns: argparse.Namespace) -> str:
    """连接器：这条线通了没、通了之后怎么用。

    连接器只做连接：凭证与登录态都在第三方 CLI / 官方 MCP 那边。这里不代跑任何业务请求，
    只告诉你「这条通了」「该敲哪个命令」「能力说明在哪」。
    """
    verb = str(ns.verb or "list").strip()
    if verb == "list":
        data = _call("GET", "/ai/connectors")
        rows = data.get("connectors") or [] if isinstance(data, dict) else []
        rows = [r for r in rows if isinstance(r, dict) and r.get("installed")]
        if not rows:
            why = (data or {}).get("error") if isinstance(data, dict) else ""
            raise ToolError(
                "这台机器上还没有连任何通道" + (f"（{why}）" if why else "")
                + "：让主人去 能力商店 →「连接」，点一下要用的那条"
            )
        out = []
        for row in rows:
            status = str(row.get("status") or "")
            if status == "ready":
                mark = "已连接"
            elif status == "connecting":
                mark = "连接中(浏览器/二维码那边还没完成)"
            elif status == "cli_missing":
                cmd = str((row.get("runtime") or {}).get("cmd") or "")
                mark = f"缺程序({cmd or '命令'} 不在本机)"
            elif status == "installed":
                mark = "还没登录"
            else:
                mark = status
            out.append(_line(mark, str(row.get("id")), str(row.get("kind") or ""),
                             str(row.get("summary") or "")[:40]))
        if not any(r.get("usable") for r in rows):
            out.append("一条都没连上：先让主人完成登录，别硬编。")
        out.append("用法细节：conn show --id <连接器>")
        return "\n".join(out)

    cid = str(ns.id or "").strip()
    if not cid:
        raise ToolError("要指定哪条：conn show --id <连接器>")
    if verb == "env":
        data = _call("GET", "/ai/connectors/env?id=" + cid)
        env = (data or {}).get("env") or {}
        if not env:
            raise ToolError(f"「{cid}」没有可注入的变量（或还没连上）")
        return "\n".join(f"{k}={_mask(v)}" for k, v in env.items())

    if verb != "show":
        raise ToolError(f"不认识的用法：{verb}（能用的：list / show / env）")

    data = _call("GET", "/ai/connectors/env?id=" + cid)
    env = (data or {}).get("env") or {}
    skill = str((data or {}).get("skill") or "")
    listing = _call("GET", "/ai/connectors")
    rows = listing.get("connectors") or [] if isinstance(listing, dict) else []
    row = next((r for r in rows if isinstance(r, dict) and r.get("id") == cid), None)
    if row is None:
        raise ToolError(f"没有这个连接器：{cid}")
    lines = [
        _line(str(row.get("id")), "v" + str(row.get("installedVersion") or row.get("version") or "")),
        _line("状态", str(row.get("status") or ""), "·", "类型", str(row.get("kind") or "")),
    ]
    cmd = str((row.get("runtime") or {}).get("cmd") or "")
    if cmd:
        lines.append(_line("命令", cmd, "·", "在本机" if (row.get("runtime") or {}).get("found") else "找不到"))
    if env:
        lines.append(_line("注入变量", "/".join(k for k in env if k != "PATH")))
    lines.append("")
    lines.append(skill.strip() or "（这条连接器没带能力说明）")
    return "\n".join(lines)


def _mask(value: str) -> str:
    text = str(value or "")
    if len(text) <= 8:
        return text
    return text[:4] + "…" + text[-4:]


def _do_cap(ns: argparse.Namespace) -> str:
    """能力：本机装了哪些、某个能力怎么用。装一次全机共用，跟是哪只 Bot 无关。"""
    verb = str(ns.verb or "list").strip()
    if verb == "list":
        data = _call("GET", "/ai/caps")
        rows = [r for r in (data.get("capabilities") or []) if isinstance(r, dict)] \
            if isinstance(data, dict) else []
        if not rows:
            raise ToolError("这台机器上还没有装任何能力：让主人去 能力商店 →「技能」，点一下要用的那个")
        out = [_line(str(r.get("id")), "v" + str(r.get("version") or ""),
                     str(r.get("summary") or "")[:40]) for r in rows]
        out.append("用法细节：cap show --id <能力>")
        return "\n".join(out)

    cid = str(ns.id or "").strip()
    if not cid:
        raise ToolError("要指定哪个能力：cap show --id <能力>")
    if verb != "show":
        raise ToolError(f"不认识的用法：{verb}（能用的：list / show）")

    data = _call("GET", "/ai/caps/skill?id=" + cid)
    if not isinstance(data, dict) or not data.get("ok"):
        raise ToolError(f"没有这个能力：{cid}")
    lines = [
        _line(cid, "v" + str(data.get("version") or "")),
        _line("说明书", str(data.get("path") or "")),
        "",
    ]
    lines.append(str(data.get("skill") or "").strip() or "（这个能力没带说明书）")
    return "\n".join(lines)


def _do_assets(ns: argparse.Namespace) -> str:
    """资产库的四个动作：收素材、建品牌、建产品、把旧号换到正式产品号上。

    记账这件事只在这一处发生，不在每个工位各写一遍：文件按目录规范落好，
    收工扫一次就够了，而且扫一百次结果一样（同指纹只会补空，不会长出重复）。

    产品号由后端发（b01-P0001），这里不接受"人编一个号"：产品叫什么就传名字，
    传了 ``--brand`` 就顺手把品牌和产品建出来，拿回号再归户。
    """
    verb = str(getattr(ns, "verb", "") or "add").strip() or "add"
    if verb == "brand":
        return _assets_brand(ns)
    if verb == "product":
        return _assets_product(ns)
    if verb == "rehome":
        return _assets_rehome(ns)

    raw = str(getattr(ns, "path", "") or "").strip()
    if not raw:
        raise ToolError("得给 --path（一个文件，或一个 job 目录）")
    target = Path(raw).expanduser()
    if not target.exists():
        raise ToolError(f"没有这个路径：{raw}")
    product = str(getattr(ns, "product", "") or "").strip()
    brand = str(getattr(ns, "brand", "") or "").strip()
    made = ""
    made_new = False
    if brand and product and not _looks_like_product_id(product):
        row = _call("POST", "/ai/assets/products", {"brand": brand, "name": product})
        row = row if isinstance(row, dict) else {}
        if row.get("product_id"):
            made = str(row["product_id"])
            made_new = not row.get("existed")
            product = made
    if target.is_dir():
        res = _call("POST", "/ai/assets/scan", {
            "root": str(target),
            "product_id": product,
            "recursive": True,
        })
        res = res if isinstance(res, dict) else {}
        return _line(
            "收进", str(res.get("added") or 0), "条 · 跳过", str(res.get("skipped") or 0),
            "· 失败", str(res.get("failed") or 0),
            ("· 归到 " + product) if product else "· 未归产品",
            ("（" + ("新建产品号 " if made_new else "已有产品号 ") + made + "）") if made else "",
        )
    origin: dict[str, Any] = {"bot": caller_bot()}
    job = str(getattr(ns, "job", "") or "").strip()
    shot = str(getattr(ns, "shot", "") or "").strip()
    if job:
        origin["job"] = job
    if shot:
        origin["shot"] = shot
    row = _call("POST", "/ai/assets/ingest", {
        "path": str(target),
        "product_id": product,
        "kind": str(getattr(ns, "kind", "") or "").strip(),
        "origin": origin,
    })
    row = row if isinstance(row, dict) else {}
    aid = str(row.get("id") or "")
    status = str(getattr(ns, "status", "") or "").strip()
    if aid and status:
        _call("PATCH", f"/ai/assets/{aid}", {"status": status})
    return _line("收了", aid or "？", "·", str(row.get("kind") or ""),
                 "·", str(row.get("bytes") or 0), "字节",
                 "·", str(row.get("product_id") or product or "未归产品"),
             ("（" + ("新建产品号 " if made_new else "已有产品号 ") + made + "）") if made else "",
                 ("· " + job) if job else "",
                 ("· 置 " + status) if status else "")


def _looks_like_product_id(text: str) -> bool:
    return bool(re.fullmatch(r"b\d+-P\d+", str(text or "").strip()))


def _assets_brand(ns: argparse.Namespace) -> str:
    name = str(getattr(ns, "name", "") or "").strip()
    if not name:
        data = _call("GET", "/ai/assets/brands")
        rows = data.get("rows") or [] if isinstance(data, dict) else []
        if not rows:
            return "还没有品牌。要加：multibot assets brand --name <品牌名>"
        lines = []
        for b in rows:
            lines.append(_line(str(b.get("brand_id")), str(b.get("name")),
                               "·", f"{len(b.get('products') or [])} 个产品 · {b.get('count') or 0} 条素材"))
            for p in b.get("products") or []:
                lines.append("    " + _line(str(p.get("product_id")), str(p.get("name")),
                                            "·", f"{p.get('count') or 0} 条"))
        return "\n".join(lines)
    row = _call("POST", "/ai/assets/brands", {"name": name})
    row = row if isinstance(row, dict) else {}
    return _line("品牌", str(row.get("brand_id") or "？"), str(row.get("name") or name),
                 "（已存在）" if row.get("existed") else "（新建）")


def _assets_product(ns: argparse.Namespace) -> str:
    brand = str(getattr(ns, "brand", "") or "").strip()
    name = str(getattr(ns, "name", "") or "").strip()
    if not name:
        data = _call("GET", "/ai/assets/products")
        rows = data.get("rows") or [] if isinstance(data, dict) else []
        if not rows:
            return "还没有产品号。要建：multibot assets product --brand <品牌名> --name <产品名>"
        return "\n".join(
            _line(str(r.get("product_id")), str(r.get("brand_name") or "—"), "/",
                  str(r.get("name") or "（未登记）"), "·", f"{r.get('count') or 0} 条")
            for r in rows)
    if not brand:
        raise ToolError("得给 --brand（品牌名或品牌号），产品号由品牌号发出来")
    row = _call("POST", "/ai/assets/products", {
        "brand": brand, "name": name,
        "category": str(getattr(ns, "category", "") or "").strip(),
    })
    row = row if isinstance(row, dict) else {}
    return _line("产品", str(row.get("product_id") or "？"), str(row.get("brand_name") or brand),
                 "/", str(row.get("name") or name),
                 "（已存在）" if row.get("existed") else "（新建）")


def _assets_rehome(ns: argparse.Namespace) -> str:
    src = str(getattr(ns, "from_id", "") or "").strip()
    dst = str(getattr(ns, "to_id", "") or "").strip()
    if not src or not dst:
        raise ToolError("得给 --from 旧产品号 和 --to 产品号或产品名")
    row = _call("POST", "/ai/assets/products/rehome", {"from": src, "to": dst})
    row = row if isinstance(row, dict) else {}
    return _line("换户", src, "→", str(row.get("to") or dst),
                 "·", f"{row.get('moved') or 0} 条改到新号")


# scope: bot = 只有 bot（depth 0）；worker = 只有 worker（depth>=1）
# also = 除了本层，再放开给另一层（出图这件事 bot 和 worker 都得能做）
SPECS: list[dict[str, Any]] = [
    {
        "name": "spawn",
        "scope": "bot",
        "usage": 'spawn --prompt "<这一件事>" [--label 短标签] [--cli 名字] [--model 名字] [--isolation worktree|none] [--repo 路径]',
        "summary": "派一个 worker 去干一件具体的事",
        "args": [
            ("--prompt", {"required": True, "help": "这一件事，写清交付物和验收标准"}),
            ("--label", {"help": "短标签，方便在列表里认出来"}),
            ("--cli", {"help": "用哪个 CLI 跑（默认跟父 bot 一样）"}),
            ("--model", {"help": "模型名，可空"}),
            ("--isolation", {"choices": ["worktree", "none"], "default": "worktree",
                             "help": "worktree=独立工作树+分支（默认）；none=直接用父 bot 的工作目录"}),
            ("--repo", {"help": "要改的仓库路径（默认当前项目根）"}),
        ],
        "run": _do_spawn,
    },
    {
        "name": "respawn",
        "scope": "bot",
        "usage": "respawn --id <worker>",
        "summary": "把一个 worker 的任务原样重派一个新的（先停掉旧的）",
        "args": [("--id", {"required": True, "help": "哪个 worker"})],
        "run": _do_respawn,
    },
    {
        "name": "answer",
        "scope": "bot",
        "usage": 'answer --id <worker> --ask <ask-xxxx> --answer "<答复>"',
        "summary": "回答某个 worker 中途的提问",
        "args": [
            ("--id", {"required": True, "help": "哪个 worker"}),
            ("--ask", {"required": True, "help": "哪个问题（提问里写着 ask-xxxxxxxx）"}),
            ("--answer", {"required": True, "help": "你的答复，一句「按 A 方案办」也算"}),
        ],
        "run": _do_answer,
    },
    {
        "name": "send",
        "scope": "bot",
        "usage": 'send --to <名字或id> --body "<正文>" [--type handoff|question|status] [--subject 标题]',
        "summary": "给另一个 bot 留一条消息（不打断它，它下一个回合看到）",
        "args": [
            ("--to", {"required": True, "help": "对方 bot 的名字或 id"}),
            ("--body", {"required": True, "help": "正文：要他做什么、背景、验收标准"}),
            ("--type", {"choices": ["handoff", "question", "status"], "default": "handoff",
                        "help": "默认 handoff"}),
            ("--subject", {"help": "一句话标题"}),
            ("--thread", {"help": "接着哪条线（t-xxxxxxxx）；开新的留空"}),
        ],
        "run": _do_send,
    },
    {
        "name": "reply",
        "scope": "bot",
        "usage": 'reply --msg <m-xxxxxxxx> --body "<要说什么>"',
        "summary": "回一条别的 bot 发给你的消息（已接手 / 改范围 / 卡住 / 做完）",
        "args": [
            ("--msg", {"required": True, "help": "回哪条消息（m-xxxxxxxx）"}),
            ("--body", {"required": True, "help": "要说什么"}),
        ],
        "run": _do_reply,
    },
    {
        "name": "inbox",
        "scope": "bot",
        "usage": "inbox",
        "summary": "看还有没有别的 bot 留给你、你还没看的消息",
        "args": [],
        "run": _do_inbox,
    },
    {
        "name": "note",
        "scope": "worker",
        "usage": 'note --text "<一句话>"',
        "summary": "报一句进展给派你活的 bot（说完立刻继续干，不等回应）",
        "args": [("--text", {"required": True, "help": "一句话，说清进展或变化"})],
        "run": _do_note,
    },
    {
        "name": "ask",
        "scope": "worker",
        "usage": 'ask --question "<要问什么>" [--option 候选做法 ...] [--timeout 600]',
        "summary": "停下来问派你活的 bot 一个问题，并原地等回答",
        "args": [
            ("--question", {"required": True, "help": "要问什么，说清背景和你倾向哪个"}),
            ("--option", {"action": "append", "help": "可选：把候选做法列出来，最多 6 条"}),
            ("--timeout", {"type": int, "help": "最多等多少秒，默认 600，上限 1800"}),
        ],
        "run": _do_ask,
    },
    {
        "name": "confirm",
        "scope": "bot",
        "usage": 'confirm --title "<要人确认什么>" [--detail "<多行说明>"] '
                 '[--action "pass:通过"] [--action "reject:打回:reason"] '
                 '[--payload \'{"dir":"…"}\'] [--hook studio] [--wait 600]',
        "summary": "弹一张确认卡给主人并原地等人点：点完把结果给你；等不到就收工，"
                   "人点完会起你下一轮。凡是要人点头才能往下走的（闸门、发邮件、删东西、花钱）都用它，"
                   "别自己编话说「请回复通过」",
        "args": [
            ("--title", {"help": "这件事要人确认什么，一句话"}),
            ("--detail", {"help": "补充说明，可多行"}),
            ("--action", {"action": "append",
                          "help": "可选动作，格式 id:标签[:reason]；给了 reason 就要求人填理由。"
                                  "不给则默认 通过 / 打回（打回要理由）"}),
            ("--payload", {"help": "任意 JSON 对象，原样存下，人点完原样回给你（放目录、编号这类上下文）"}),
            ("--hook", {"help": "接入方声明的 hook 名（例如 studio）；不给就只回执不写业务状态"}),
            ("--wait", {"type": int, "help": "最多等多少秒，默认 600、上限 1800；传 0 表示发完就走"}),
        ],
        "run": _do_confirm,
    },
    {
        "name": "list",
        "scope": "bot",
        "usage": "list [--states running,done,...]",
        "summary": "列出你派出去的 worker 及状态",
        "args": [("--states", {"action": "append", "help": "只看这些状态：running/done/failed/stopped/orphaned"})],
        "run": _do_list,
    },
    {
        "name": "status",
        "scope": "bot",
        "usage": "status --id <worker>",
        "summary": "看一个 worker 的当前状态与结论摘要",
        "args": [("--id", {"required": True, "help": "哪个 worker"})],
        "run": _do_status,
    },
    {
        "name": "output",
        "scope": "bot",
        "usage": "output --id <worker> [--tail 6000]",
        "summary": "看一个 worker 的完整输出",
        "args": [
            ("--id", {"required": True, "help": "哪个 worker"}),
            ("--tail", {"type": int, "help": "返回末尾多少字符，默认 6000"}),
        ],
        "run": _do_output,
    },
    {
        "name": "wait",
        "scope": "bot",
        "usage": 'wait --ids <id> [<id> ...] [--timeout 60]',
        "summary": "等这些 worker 全部收工（能不等就别等）",
        "args": [
            ("--ids", {"required": True, "nargs": "+", "help": "要等哪些 worker"}),
            ("--timeout", {"type": int, "help": "秒，默认 60，上限 900"}),
        ],
        "run": _do_wait,
    },
    {
        "name": "stop",
        "scope": "bot",
        "usage": "stop --id <worker> [--reason 原因]",
        "summary": "停掉一个 worker（杀进程树并落终态）",
        "args": [
            ("--id", {"required": True, "help": "哪个 worker"}),
            ("--reason", {"help": "为什么停"}),
        ],
        "run": _do_stop,
    },
    {
        "name": "diff",
        "scope": "bot",
        "usage": "diff --id <worker>",
        "summary": "看一个 worker 的工作树相对主分支改了什么（合并前先看）",
        "args": [("--id", {"required": True, "help": "哪个 worker"})],
        "run": _do_diff,
    },
    {
        "name": "merge",
        "scope": "bot",
        "usage": 'merge --id <worker> [--verify "命令"] [--no-commit]',
        "summary": "把这个 worker 的分支合回主工作区（有冲突会把冲突块交给你）",
        "args": [
            ("--id", {"required": True, "help": "哪个 worker"}),
            ("--verify", {"help": "验证命令，跑不过自动回滚"}),
            ("--no-commit", {"action": "store_false", "dest": "commit", "default": True,
                             "help": "合并后不自动提交"}),
        ],
        "run": _do_merge,
    },
    {
        "name": "merge-abort",
        "scope": "bot",
        "usage": "merge-abort --id <worker>",
        "summary": "放弃一次进行中的合并，退回合并前",
        "args": [("--id", {"required": True, "help": "哪个 worker"})],
        "run": _do_merge_abort,
    },
    {
        "name": "prune",
        "scope": "bot",
        "usage": "prune [--hours 24]",
        "summary": "清理过期的工作区与终态 worker（分支保留）",
        "args": [("--hours", {"type": float, "help": "多久之前算过期，默认 24 小时"})],
        "run": _do_prune,
    },
    {
        "name": "conn",
        "scope": "bot",
        "also": "worker",
        "usage": "conn list | conn show --id <连接器> | conn env --id <连接器>",
        "summary": "看外部通道连上了没、该怎么用：list 列哪条通了，show 给出该敲的命令与能力说明，"
                   "env 看这条连接注入的变量名。真正干活直接敲第三方 CLI / 调官方 MCP，链路不经过我们",
        "args": [
            ("verb", {"nargs": "?", "default": "list", "choices": ["list", "show", "env"],
                      "help": "默认 list"}),
            ("--id", {"help": "连接器 id，例如 ark / bailian / jimeng / qianchuan"}),
        ],
        "run": _do_conn,
    },
    {
        "name": "cap",
        "scope": "bot",
        "also": "worker",
        "usage": "cap list | cap show --id <能力>",
        "summary": "看本机装了哪些能力、某个能力怎么用：list 列装了什么，show 把它的 SKILL.md "
                   "整篇打给你。能力装一次就全机一份，各 Bot 一样，不用逐只开",
        "args": [
            ("verb", {"nargs": "?", "default": "list", "choices": ["list", "show"],
                      "help": "默认 list"}),
            ("--id", {"help": "能力 id，例如 framekit / voiceclone"}),
        ],
        "run": _do_cap,
    },
    {
        "name": "assets",
        "scope": "bot",
        "also": "worker",
        "usage": 'assets add --path <文件或 job 目录> [--brand 品牌名 --product 产品名] [--job 场次号] '
                 '[--shot 镜头号] [--kind image|video|audio|text] [--status draft|review|approved]\n'
                 'assets brand [--name 品牌名]\n'
                 'assets product [--brand 品牌名 --name 产品名 [--category 类目]]\n'
                 'assets rehome --from 旧产品号 --to 产品号或产品名',
        "summary": "资产库四件事：收素材（给目录整套扫、给文件收一条）、建品牌、建产品号、把旧号换到正式产品号上。"
                   "产品号由后端发（b01-P0001），不要自己编号；产品叫什么就传什么",
        "args": [
            ("verb", {"nargs": "?", "default": "add",
                      "choices": ["add", "brand", "product", "rehome"],
                      "help": "默认 add（收素材）"}),
            ("--path", {"help": "add 用：要收的文件，或整个 job 目录"}),
            ("--brand", {"help": "品牌名（add 时给了就顺手建品牌与产品）"}),
            ("--product", {"help": "add 用：产品号或产品名；不带就是暂未归户"}),
            ("--name", {"help": "brand / product 用：品牌名或产品名"}),
            ("--category", {"help": "product 用：类目，可空"}),
            ("--from-id", {"help": "rehome 用：要换下来的旧产品号"}),
            ("--to-id", {"help": "rehome 用：换到哪个产品号（或产品名）"}),
            ("--job", {"help": "场次号（目录名里的 {job_id}），写进 origin 便于归因"}),
            ("--shot", {"help": "镜头号，细分到镜头才谈得上单镜头返工"}),
            ("--kind", {"help": "单文件时强制类型；不给就按扩展名认"}),
            ("--status", {"choices": ["draft", "review", "approved"], "help": "收完置什么状态，默认 draft"}),
        ],
        "run": _do_assets,
    },
    {
        "name": "attach",
        "scope": "bot",
        "usage": "attach --file <本机图片> [--name 显示名]",
        "summary": "把一张图贴到当前这轮对话里，主人直接在回答下面看到图。"
                   "产出的图要给人看就走它 —— 正文里写 C:\\... 的路径，主人在页面上只看到空行",
        "args": [
            ("--file", {"help": "要贴的图片路径（png/jpg/webp/gif）"}),
            ("--name", {"help": "显示名，默认用文件名"}),
        ],
        "run": _do_attach,
    },
]

_BY_NAME = {spec["name"]: spec for spec in SPECS}


def visible(at_depth: int) -> list[dict[str, Any]]:
    """这一层能看见哪些子命令。

    bot（depth 0）能派活、管工人、跟别的 bot 说话；worker 是一次性执行进程，只能
    报进展和提问 —— 合并、停止、清理、看别人的输出都是派活方的权力，不给它。
    这是闸的第一层，后端另有一道校验兜底。
    """
    if at_depth >= 1:
        # also=worker 的也放开：出图这种活是 worker 干的，不能只给 bot
        return [s for s in SPECS if s["scope"] == "worker" or s.get("also") == "worker"]
    return [s for s in SPECS if s["scope"] == "bot"]


def prompt_brief(at_depth: int) -> str:
    """写进提示词的那段工具说明：由 SPECS 生成，跟命令行同源。"""
    lines = [
        "[工具]",
        "本机有 " + PROG + " 命令（已在本轮 PATH 里，直接敲，不用装）。身份不用传：它自己知道你是谁、在哪一轮。",
        "用 bash/sh 跑：`" + PROG + " <子命令> ...`；成功回 `ok ...`，失败回 `error: 原因`。",
    ]
    for spec in visible(at_depth):
        lines.append(f"- {PROG} {spec['usage']}" + (f"：{spec['summary']}" if spec["summary"] else ""))
    # 资产库怎么分类、落哪、收什么，只有那一份说明写着。被写进提示词的只是"去读它"，
    # 不再把口径复制到各处 —— 复制出来的第二份迟早会跟那份不一致。
    spec_path = _env("MULTIBOT_ASSET_SPEC")
    if spec_path:
        lines.append(f"- 资产库（素材放哪、怎么收）：动手产出或收素材前先读一遍 {spec_path}")
    return "\n".join(lines)


# ---------- 命令行 ----------


class _Parser(argparse.ArgumentParser):
    """参数错也要说得能被模型看懂，并且走 stdout（有的 CLI 只看 stdout）。"""

    def error(self, message: str) -> Any:  # noqa: D401 - argparse 契约
        raise ToolError(f"{message}（{PROG} help 看用法）")


def build_parser(at_depth: int | None = None) -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description="bot / worker 的工具面：派活、回消息、管 worker")
    sub = parser.add_subparsers(dest="cmd", metavar="<子命令>")
    for spec in visible(depth() if at_depth is None else at_depth):
        child = sub.add_parser(spec["name"], help=spec["summary"], description=spec["summary"])
        for flag, opts in spec.get("args", []):
            child.add_argument(flag, **opts)
    return parser


def help_text(at_depth: int | None = None) -> str:
    level = depth() if at_depth is None else at_depth
    lines = ["用法：" + PROG + " <子命令> [参数]", ""]
    for spec in visible(level):
        lines.append(f"  {PROG} {spec['usage']}")
        if spec["summary"]:
            lines.append(f"      {spec['summary']}")
    return "\n".join(lines)


def run(argv: list[str]) -> str:
    if not argv or argv[0] in ("help", "-h", "--help"):
        return help_text()
    name = argv[0]
    spec = _BY_NAME.get(name)
    if spec is None:
        near = [s["name"] for s in visible(depth())]
        raise ToolError(f"没有这个子命令：{name}（能用的是 {'、'.join(near)}）")
    if spec not in visible(depth()):
        if spec["scope"] == "worker":
            raise ToolError("这个子命令只有 worker 能用；你是 bot，派活/管工人用别的子命令。")
        raise ToolError("你是 worker，不能再派活或跟别的 bot 发消息；有事先用 note/ask 报给派你活的那个 bot。")
    parser = build_parser()
    ns = parser.parse_args(argv)
    if not ns.cmd:
        return help_text()
    return str(spec["run"](ns) or "ok")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        text = run(args)
    except ToolError as exc:
        print(f"error: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - 工具失败要回给模型看，不能抛栈
        print(f"error: {type(exc).__name__}: {exc}")
        return 1
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
