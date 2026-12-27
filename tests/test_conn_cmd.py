# -*- coding: utf-8 -*-
"""multibot conn：只报「这条线通了没、命令怎么敲、能力说明在哪」，不代跑业务。

不打后端、不联网：把 tools._call 换成本地桩，只验命令行这层怎么说话。

跑法：py -3.12 tests\\test_conn_cmd.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import tools  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"ok - {name}")
    else:
        FAILS.append(name)
        print(f"FAIL - {name} {extra}")


def patch(rows: list[dict], env: dict | None = None, skill: str = "") -> list[tuple]:
    """把后端换掉，并记下每次调用。"""
    calls: list[tuple] = []

    def fake(method, path, payload=None, *, timeout=30.0):
        calls.append((method, path, payload, timeout))
        if path == "/ai/connectors":
            return {"ok": True, "error": "", "connectors": rows}
        if path.startswith("/ai/connectors/env"):
            return {"ok": True, "env": env if env is not None else {}, "skill": skill}
        raise AssertionError(f"不该打这个口：{path}")

    tools._call = fake  # type: ignore[assignment]
    return calls


def run(argv: list[str]) -> str:
    return tools.run(argv)


ARK = {
    "id": "ark", "name": "火山方舟", "kind": "cli", "version": "2.0.0", "installed": True,
    "installedVersion": "2.0.0", "status": "ready", "usable": True, "authType": "cli",
    "summary": "方舟官方 CLI", "hasSkill": True,
    "runtime": {"cmd": "arkcli", "external": True, "path": "C:/bin/arkcli.exe", "found": True},
}
BAILIAN = {
    "id": "bailian", "name": "阿里百炼", "kind": "cli", "version": "2.0.0", "installed": True,
    "installedVersion": "2.0.0", "status": "cli_missing", "usable": False, "authType": "cli",
    "summary": "百炼 CLI", "hasSkill": True,
    "runtime": {"cmd": "bl", "external": True, "path": "", "found": False},
}
QIANCHUAN = {
    "id": "qianchuan", "name": "巨量千川", "kind": "mcp", "version": "2.0.0", "installed": True,
    "installedVersion": "2.0.0", "status": "installed", "usable": False, "authType": "key",
    "summary": "千川官方 MCP", "hasSkill": True, "runtime": {},
}
JIMENG = {
    "id": "jimeng", "name": "即梦", "kind": "cli", "version": "2.0.0", "installed": False,
    "status": "not_installed", "usable": False, "authType": "cli", "summary": "即梦 CLI", "runtime": {},
}

# ---------- 一、谁能看见它 ----------
check("bot 看得见 conn", any(s["name"] == "conn" for s in tools.visible(0)), "")
check("worker 也看得见 conn", any(s["name"] == "conn" for s in tools.visible(1)), "")
check("worker 仍然看不见 spawn", not any(s["name"] == "spawn" for s in tools.visible(1)), "")
brief = tools.prompt_brief(1)
check("提示词里有 conn list 与 conn show", "conn list" in brief and "conn show" in brief, brief[:300])
check("提示词里不再有 conn call（引擎不代跑）", "conn call" not in brief, brief[:300])

# ---------- 二、list 只列装了的，说清通到哪一步 ----------
patch([ARK, BAILIAN, QIANCHUAN, JIMENG])
out = run(["conn", "list"])
check("list 里家 ark 标已连接", "ark" in out and "已连接" in out, out)
check("list 不列没装的", "jimeng" not in out, out)
check("没登录的标还没登录", "还没登录" in out, out)
check("缺程序的标出来点名命令", "缺程序" in out and "bl" in out, out)
check("有可用的就不劝退", "一条都没连上" not in out, out)

patch([dict(ARK, status="installed", usable=False), BAILIAN])
out = run(["conn", "list"])
check("一条都没就绪时明确说别硬编", "一条都没连上" in out and "先让主人完成登录" in out, out)

patch([dict(JIMENG)])
try:
    run(["conn", "list"])
    check("一条都没装要报错", False, "居然没报错")
except tools.ToolError as exc:
    check("一条都没装要报错并指路", "能力商店" in str(exc) and "连接" in str(exc), str(exc))

# ---------- 三、show：状态 + 命令 + 注入变量 + 能力说明 ----------
calls = patch([ARK], env={"PATH": "C:/shims;...", "ARK_KEY": "abcdef1234567890"}, skill="# 方舟 CLI 用法\n\n- `arkcli image --prompt 猫`\n")
out = run(["conn", "show", "--id", "ark"])
check("show 写清 id/版本/状态/类型", all(k in out for k in ("ark", "2.0.0", "ready", "cli")), out)
check("show 写清该敲哪个命令、在不在本机", "arkcli" in out and "在本机" in out, out)
check("show 把连接器自带的能力说明原样给出来", "arkcli image --prompt" in out, out)
check("show 列注入变量但不漏明文", "ARK_KEY" in out and "abcdef1234567890" not in out, out)

patch([ARK], env={}, skill="")
out = run(["conn", "show", "--id", "ark"])
check("没有注入变量时明说没带能力说明", "没带能力说明" in out, out)

patch([ARK])
try:
    run(["conn", "show", "--id", "nope"])
    check("show 不存在的连接器要报错", False)
except tools.ToolError as exc:
    check("show 不存在的连接器要报错", "nope" in str(exc), str(exc))

try:
    run(["conn", "show"])
    check("show 缺 --id 要报错", False, "居然过了")
except tools.ToolError as exc:
    check("show 缺 --id 要报错", "--id" in str(exc), str(exc))

# ---------- 四、env：只交注入值，长的遮一下 ----------
patch([ARK], env={"PATH": "C:/a;C:/b", "ARK_KEY": "abcdef1234567890"})
out = run(["conn", "env", "--id", "ark"])
check("env 回键值对", "ARK_KEY=" in out and "PATH=" in out, out)
check("env 把长值遮住", "abcd…7890" in out and "abcdef1234567890" not in out, out)

patch([ARK], env={})
try:
    run(["conn", "env", "--id", "ark"])
    check("没东西可注入要报错", False, "居然过了")
except tools.ToolError as exc:
    check("没东西可注入要报错并说原因", "没有可注入" in str(exc), str(exc))

# ---------- 五、不认识的用法 ----------
patch([ARK], env={})
try:
    run(["conn", "call", "--id", "ark"])
    check("call 已经不存在", False, "居然还能调")
except tools.ToolError as exc:
    check("call 已经不存在，只剩三种用法", "list" in str(exc) and "show" in str(exc) and "env" in str(exc), str(exc))

# ---------- 六、参数表与帮助同源 ----------
spec = next(s for s in tools.SPECS if s["name"] == "conn")
check("conn usage 写全三种用法", all(k in spec["usage"] for k in ("list", "show", "env")), spec["usage"])
check("conn 不再有 --action/--args/--args-file", not any(
    a[0] in ("--action", "--args", "--args-file") for a in spec["args"]), str(spec["args"]))
check("help 里有 conn", "conn" in tools.help_text(0), "")

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
