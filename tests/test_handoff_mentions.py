# -*- coding: utf-8 -*-
"""@ 接力的纯函数自测：不启服务、不起 CLI。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.handoff import find_target, mask, pick_target  # noqa: E402

BOTS = [
    {"id": "b1", "name": "架构师", "cliId": "claude"},
    {"id": "b2", "name": "质检", "cliId": "codex"},
    {"id": "b3", "name": "质检二", "cliId": "codex"},
    {"id": "b4", "name": "没绑二", "cliId": None},
    {"id": "b5", "name": "没绑", "cliId": None},
    {"id": "b6", "name": "老停用", "enabled": False, "cliId": "codex"},
]

CASES = [
    ("主人指令里 @", "@质检 审核这段代码", None, "b2"),
    ("回复里 @", "写好了，见上。\n\n@质检 帮我看下", "b1", "b2"),
    ("最长名优先", "@质检二 你来看", None, "b3"),
    ("全角逗号收尾", "@质检，你看下", None, "b2"),
    ("名字后面粘字不算", "@质检员 你看下", None, None),
    ("代码块里不算", "```\n@质检\n```", None, None),
    ("行内代码里不算", "执行 `@质检` 就行", None, None),
    ("引用行里不算", "> @质检 说的", None, None),
    ("邮箱不算", "发到 a@质检.com", None, None),
    ("不能 @ 自己", "@架构师 我自己来", "b1", None),
    ("没绑 CLI 的不算（二）", "@没绑二 你看下", None, None),
    ("没绑 CLI 的不算", "@没绑 你看下", None, None),
    ("存量 enabled=false 仍可 @", "@老停用 你看下", None, "b6"),
    ("没有 @", "就这样吧", None, None),
    ("@everyone 不是成员", "@everyone 集合", None, None),
]

fails = 0
for title, text, self_id, want in CASES:
    hit = find_target(text, BOTS, exclude=self_id or "")
    got = hit.bot_id if hit else None
    ok = got == want
    fails += 0 if ok else 1
    print(("  ok  " if ok else " FAIL ") + f"{title:16s} → {got!r} (期望 {want!r})")

# 主人优先于回复
hit = pick_target(user_text="写好代码，@质检 审核", answer="完成。@质检二 也看看", bots=BOTS, self_id="b1")
print("  ok  " if hit and hit.bot_id == "b2" else " FAIL ", "主人指定优先 →", hit.bot_id if hit else None)
fails += 0 if hit and hit.bot_id == "b2" else 1

# 规则：mask 等长
src = "看 @质检 一下"
assert len(mask(src)) == len(src), "mask 必须等长"
print("  ok   mask 等长 →", len(mask(src)))

print("\n失败", fails, "条")
sys.exit(1 if fails else 0)