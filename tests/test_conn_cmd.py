# -*- coding: utf-8 -*-
"""multibot conn：画面工位唯一该用的出图入口。

不打后端、不联网：把 tools._call 换成本地桩，只验命令行这层怎么说话。

跑法：py -3.12 tests\\test_conn_cmd.py
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import tools  # noqa: E402

FAILS = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def ns(**kw) -> argparse.Namespace:
    base = {"verb": "list", "id": "", "action": "", "args": "", "args_file": ""}
    base.update(kw)
    return argparse.Namespace(**base)


def patch(rows: list[dict], result: dict | None = None, error: str = "") -> list[tuple]:
    """把后端换掉，并记下每次调用。"""
    calls: list[tuple] = []

    def fake(method, path, payload=None, *, timeout=30.0):
        calls.append((method, path, payload, timeout))
        if path == "/ai/connectors":
            return {"ok": True, "error": error, "connectors": rows}
        return result if result is not None else {"ok": True, "data": {}}

    tools._call = fake  # type: ignore[assignment]
    return calls


ARK = {
    "id": "ark", "name": "火山方舟", "kind": "http", "version": "1.0.0",
    "installed": True, "status": "ready", "authType": "apikey", "actions": ["image"],
}
JIMENG = {
    "id": "jimeng", "name": "即梦", "kind": "cli", "version": "1.0.0",
    "installed": False, "status": "not_installed", "authType": "device_code",
    "actions": ["account", "models", "image", "wait", "download"],
}

# ---------- 一、谁能看见它 ----------
check("bot 看得见 conn", any(s["name"] == "conn" for s in tools.visible(0)), "")
check("worker 也看得见 conn（出图是 worker 干的）", any(s["name"] == "conn" for s in tools.visible(1)), "")
check("worker 仍然看不见 spawn", not any(s["name"] == "spawn" for s in tools.visible(1)), "")
brief = tools.prompt_brief(1)
check("提示词里写了 conn call", "conn call" in brief and "conn list" in brief, brief[:200])

# ---------- 二、list 只列装了的，醒目标出就绪 ----------
patch([ARK, JIMENG])
out = tools.run(["conn", "list"])
check("list 里有 ark 且标就绪", "ark" in out and "就绪" in out, out)
check("list 不列没装的", "jimeng" not in out, out)
check("list 带动作名", "image" in out, out)

not_ready = dict(ARK, status="installed")
patch([not_ready])
out = tools.run(["conn", "list"])
check("一条都没就绪时明确说别硬调", "先让主人授权" in out, out)

patch([dict(ARK, installed=False)])
try:
    tools.run(["conn", "list"])
    check("一个都没装要报错", False, "居然没报错")
except tools.ToolError as exc:
    check("一个都没装要报错并指路", "能力商店" in str(exc), str(exc))

# ---------- 三、show 给动作清单 ----------
patch([ARK])
out = tools.run(["conn", "show", "--id", "ark"])
check("show 写清 id/状态/动作", "ark" in out and "ready" in out and "image" in out, out)
try:
    tools.run(["conn", "show", "--id", "nope"])
    check("show 不存在的连接器要报错", False)
except tools.ToolError as exc:
    check("show 不存在的连接器要报错", "nope" in str(exc), str(exc))

# ---------- 四、call 成功 / 失败 / 参数 ----------
calls = patch([ARK], {"ok": True, "data": {"stdout": '{"url":"http://x/1.png"}'}})
out = tools.run([
    "conn", "call", "--id", "ark", "--action", "image",
    "--args", '{"model":"doubao-seedream-5-5-261028","prompt":"猫"}',
])
sent = [c for c in calls if c[1] == "/ai/connectors/call"][0]
check("call 把 id/action/args 原样送后端", sent[2]["id"] == "ark" and sent[2]["action"] == "image"
      and sent[2]["args"]["model"] == "doubao-seedream-5-5-261028", str(sent))
check("call 给足超时（出图慢）", sent[3] >= 600, str(sent[3]))
check("call 成功回 stdout", "http://x/1.png" in out and out.startswith("ok"), out)

patch([ARK], {"ok": False, "error": {"code": "QUOTA", "message": "额度耗尽，01-17 重置"}})
out = tools.run(["conn", "call", "--id", "ark", "--action", "image"])
check("上游失败只回六个码之一", out.startswith("error QUOTA") and "重置" in out, out)

with tempfile.TemporaryDirectory() as raw:
    arg_file = Path(raw) / "args.json"
    arg_file.write_text(json.dumps({"prompt": "一间花店"}, ensure_ascii=False), encoding="utf-8")
    calls = patch([ARK], {"ok": True, "data": {"output": {"task_id": "t-1"}}})
    out = tools.run(["conn", "call", "--id", "bailian", "--action", "qwen", "--args-file", str(arg_file)])
    sent = [c for c in calls if c[1] == "/ai/connectors/call"][0]
    check("--args-file 里的参数被读进来", sent[2]["args"]["prompt"] == "一间花店", str(sent))
    check("异步回 task_id 也照原样给", "t-1" in out, out)

patch([ARK])
try:
    tools.run(["conn", "call", "--id", "ark", "--action", "image", "--args", "{坏 json"])
    check("坏的 --args 要报错", False, "居然过了")
except tools.ToolError as exc:
    check("坏的 --args 要报错", "JSON" in str(exc), str(exc))

try:
    tools.run(["conn", "call", "--id", "ark"])
    check("缺 --action 要报错", False, "居然过了")
except tools.ToolError as exc:
    check("缺 --action 要报错", "--action" in str(exc), str(exc))

# ---------- 五、参数表与帮助同源 ----------
spec = next(s for s in tools.SPECS if s["name"] == "conn")
check("conn 只有一个定义、usage 写全三种用法", all(k in spec["usage"] for k in ("list", "show", "call")), spec["usage"])
check("help 里有 conn", "conn" in tools.help_text(0), "")

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
