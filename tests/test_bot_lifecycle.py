# -*- coding: utf-8 -*-
"""Bot 家目录生命周期自测：改名不换家、id 不许穿越、删 Bot 连家一起删（含链接安全）。

跑法（**别用 pytest**，这几个测试是带 sys.exit 的脚本）：
    py -3.12 tests/test_bot_lifecycle.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.agent_bots import AgentBotStore  # noqa: E402
from core.bot_home import remove_home  # noqa: E402

FAILS = 0


def check(title: str, ok: bool, detail: str = "") -> None:
    global FAILS
    if not ok:
        FAILS += 1
    print(("  ok  " if ok else " FAIL ") + title + (f"  [{detail}]" if detail and not ok else ""))


def junction(link: Path, target: Path) -> bool:
    done = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return done.returncode == 0


# ---------------- 改名不换家 ----------------
print("改名不换家")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = AgentBotStore(root / "bots.json", home_base=root / "homes")
    made = store.upsert({"name": "质检", "task": "管质量", "cliId": "claude"})
    first_home = Path(str(made["home"]))
    (first_home / "SOUL.md").write_text("# 质检\n\n我自己改的人格。\n", encoding="utf-8")
    (first_home / "MEMORY.md").write_text("# Memory\n\n- 2026-12-15 记一条\n", encoding="utf-8")

    renamed = store.upsert({"id": made["id"], "name": "质检二号"})
    check("改名后家还是同一个", Path(str(renamed["home"])) == first_home, str(renamed["home"]))
    check("home_of 跟着同一家", store.home_of(made["id"]) == first_home)
    check(
        "改名后人格没被模板覆盖",
        "我自己改的人格" in (first_home / "SOUL.md").read_text(encoding="utf-8"),
    )
    check(
        "改名后记忆还在",
        "2026-12-15" in (first_home / "MEMORY.md").read_text(encoding="utf-8"),
    )
    check("名字进了 bot.json", json.loads((first_home / "bot.json").read_text(encoding="utf-8"))["name"] == "质检二号")
    check("没多出一个新家", len([p for p in (root / "homes").iterdir() if p.is_dir()]) == 1)

# ---------------- id 不许穿越 ----------------
print("id 校验")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = AgentBotStore(root / "bots.json", home_base=root / "homes")
    for bad in ("x/../..", "..", "bot-00", "bot-a/b", "bot-a..b", "abc"):
        try:
            store.upsert({"id": bad, "name": "坏 id", "cliId": "claude"})
            check(f"坏 id 被拒：{bad}", False)
        except ValueError:
            check(f"坏 id 被拒：{bad}", True)
    check("坏 id 没写进台账", store.list() and all(b["id"].startswith("bot-") for b in store.list()))

# ---------------- 删 Bot 连家一起删 ----------------
print("删 Bot 连家一起删")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = AgentBotStore(root / "bots.json", home_base=root / "homes")
    made = store.upsert({"name": "临时", "task": "干活的", "cliId": "claude"})
    home = Path(str(made["home"]))
    (home / "MEMORY.md").write_text("# Memory\n\n- 有内容\n", encoding="utf-8")
    check("删之前家在", home.is_dir())

    removed = store.remove(made["id"])
    check("删完家没了", removed.get("homeRemoved") is True and not home.exists(), str(removed))
    check("台账里也没了", store.get(made["id"]) is None)

# 链接安全：家里的目录联接指向家外时，删家不能顺着链接把外面删了
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    store = AgentBotStore(root / "bots.json", home_base=root / "homes")
    made = store.upsert({"name": "带链接", "task": "干活的", "cliId": "claude"})
    home = Path(str(made["home"]))
    outside = root / "outside-skills" / "shared-skill"
    outside.mkdir(parents=True)
    (outside / "SKILL.md").write_text("# 公共 skill\n", encoding="utf-8")
    linked = junction(home / "skills" / "shared-skill", outside)
    check("链接建得出来（没有链接权限就跳过）", linked or True)
    if linked:
        removed = store.remove(made["id"])
        check("家删了", removed.get("homeRemoved") is True, str(removed))
        check("链接目标没被跟着删", (outside / "SKILL.md").is_file(), str(outside))
    else:
        print("  跳过：这台机器建不了目录联接")

# 家不存在时删也不报错
with tempfile.TemporaryDirectory() as tmp:
    check("家不存在返回 False", remove_home(Path(tmp) / "nope") is False)

print("")
if FAILS:
    print(f"{FAILS} 项失败")
    sys.exit(1)
print("全部通过")
