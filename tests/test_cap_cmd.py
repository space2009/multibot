# -*- coding: utf-8 -*-
"""multibot cap：列本机装了哪些能力、把某个能力的 SKILL.md 整篇打出来。

不打后端、不联网：把 tools._call 换成本地桩，只验命令行这层怎么说话。

跑法：py -3.12 tests\\test_cap_cmd.py
"""

from __future__ import annotations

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


def patch(rows: list[dict] | None = None, skill_rows: dict[str, dict] | None = None) -> list[tuple]:
    """把后端换掉，并记下每次调用。"""
    calls: list[tuple] = []

    def fake(method, path, payload=None, *, timeout=30.0):
        calls.append((method, path, payload, timeout))
        if path == "/ai/caps":
            return {"ok": True, "capabilities": rows if rows is not None else []}
        if path.startswith("/ai/caps/skill?id="):
            cid = path.split("id=", 1)[1]
            return (skill_rows or {}).get(cid) or {"ok": False, "reason": "没有这个能力"}
        raise AssertionError(f"不该打这个口：{path}")

    tools._call = fake  # type: ignore[assignment]
    return calls


def run(argv: list[str]) -> str:
    return tools.run(argv)


DEMO = {"id": "demo", "name": "演示能力", "version": "0.1.0", "summary": "一句话"}
FRAMEKIT = {"id": "framekit", "name": "分镜", "version": "1.2.3", "summary": "分镜 kit"}
SKILL = "# 演示能力\n\n- 敲 `demo --help`\n"

# ---------- 一、谁能看见它 ----------
check("bot 看得见 cap", any(s["name"] == "cap" for s in tools.visible(0)), "")
check("worker 也看得见 cap", any(s["name"] == "cap" for s in tools.visible(1)), "")
check("worker 仍然看不见 spawn", not any(s["name"] == "spawn" for s in tools.visible(1)), "")
brief = tools.prompt_brief(1)
check("提示词里自动有 cap list 与 cap show", "cap list" in brief and "cap show" in brief, brief[:300])
check("help 里自动有 cap", "cap" in tools.help_text(0) and "cap" in tools.help_text(1), "")

# ---------- 二、list ----------
calls = patch([DEMO, FRAMEKIT])
out = run(["cap", "list"])
check("默认就是 list", calls and calls[0][:2] == ("GET", "/ai/caps"), str(calls[:2]))
check("list 写清 id 与版本", "demo" in out and "v0.1.0" in out and "framekit" in out and "v1.2.3" in out, out)
check("list 带用法指引", "cap show --id" in out, out)

patch([])
try:
    run(["cap", "list"])
    check("一台能力都没装要报错", False, "居然没报错")
except tools.ToolError as exc:
    check("一台能力都没装要报错并指路", "能力商店" in str(exc) and "技能" in str(exc), str(exc))

# ---------- 三、show：整篇 SKILL.md，不截断 ----------
long_skill = "# 长说明书\n" + ("示例行：照着跑就行。\n" * 700)
calls = patch([DEMO], {"demo": {"ok": True, "id": "demo", "version": "0.1.0",
                                "path": "C:/data/extras/demo/skill/SKILL.md",
                                "skillDir": "C:/data/extras/demo/skill",
                                "skill": long_skill}})
out = run(["cap", "show", "--id", "demo"])
check("show 打的是 /ai/caps/skill", calls and calls[0][:2] == ("GET", "/ai/caps/skill?id=demo"), str(calls[:2]))
check("show 写清 id/版本/说明书路径", "demo" in out and "v0.1.0" in out
      and "C:/data/extras/demo/skill/SKILL.md" in out, out[:300])
check("show 打出 SKILL.md 全文且不截断", long_skill.strip() in out, str(len(out)))

patch([DEMO], {"demo": {"ok": True, "id": "demo", "path": "C:/demo/SKILL.md", "skill": ""}})
out = run(["cap", "show", "--id", "demo"])
check("没带说明书时明说", "没带说明书" in out, out)

# ---------- 四、报错 ----------
patch([DEMO])
try:
    run(["cap", "show"])
    check("show 缺 --id 要报错", False, "居然过了")
except tools.ToolError as exc:
    check("show 缺 --id 要报错", "--id" in str(exc), str(exc))

try:
    run(["cap", "show", "--id", "ghost"])
    check("show 不存在的能力要报错", False, "居然过了")
except tools.ToolError as exc:
    check("show 不存在的能力要报错", "ghost" in str(exc), str(exc))

try:
    run(["cap", "env", "--id", "demo"])
    check("不认识的用法要报错", False, "居然过了")
except tools.ToolError as exc:
    check("不认识的用法要报错并给出可用项", "list" in str(exc) and "show" in str(exc), str(exc))

# ---------- 五、参数表与帮助同源 ----------
spec = next(s for s in tools.SPECS if s["name"] == "cap")
check("cap 用法写全 list 与 show", "cap list" in spec["usage"] and "cap show" in spec["usage"], spec["usage"])
check("cap 参数只有 verb 和 --id", [a[0] for a in spec["args"]] == ["verb", "--id"], str(spec["args"]))
check("cap 对 bot 和 worker 都开着", spec["scope"] == "bot" and spec.get("also") == "worker", str(spec))

print()
if FAILS:
    print(f"{len(FAILS)} 条失败：{FAILS}")
    sys.exit(1)
print("ALL PASS")
