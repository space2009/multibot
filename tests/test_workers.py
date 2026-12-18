# -*- coding: utf-8 -*-
"""worker 能力自测：台账、工作树、深度闸、回报。不启服务、不起真 CLI。

跑法（**别用 pytest**，这几个测试是带 sys.exit 的脚本）：
    py -3.12 tests/test_workers.py
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.workers import WorkerError, WorkerRuntime  # noqa: E402
from core.workers import worktree  # noqa: E402
from core.workers.store import WorkerStore  # noqa: E402

FAILS = 0


def check(title: str, ok: bool, detail: str = "") -> None:
    global FAILS
    if not ok:
        FAILS += 1
    print(("  ok  " if ok else " FAIL ") + title + (f"  [{detail}]" if detail and not ok else ""))


def git(args: list[str], cwd: Path) -> str:
    done = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    assert done.returncode == 0, f"git {args} 失败：{done.stderr}"
    return done.stdout


def make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    git(["init"], repo)
    git(["config", "user.email", "t@example.com"], repo)
    git(["config", "user.name", "tester"], repo)
    git(["checkout", "-b", "main"], repo)
    (repo / "a.txt").write_text("line1\n", encoding="utf-8")
    git(["add", "."], repo)
    git(["commit", "-m", "init"], repo)
    return repo


# ---------------- 台账 ----------------
print("台账")
with tempfile.TemporaryDirectory() as tmp:
    store = WorkerStore(Path(tmp) / "workers.json")
    store.add({"id": "worker-a", "state": "running", "parent_bot_id": "b1", "created_at": time.time()})
    check("新增可取回", store.get("worker-a")["state"] == "running")
    store.update("worker-a", state="done", result="做完了")
    check("更新生效", store.get("worker-a")["result"] == "做完了")
    check("按父 bot 过滤", len(store.list(parent_bot_id="b1")) == 1)
    check("按状态过滤", len(store.list(states=("running",))) == 0)
    store.add_notice(worker_id="worker-a", parent_bot_id="b1", state="done", excerpt="结果")
    check("回报只发一次", len(store.take_notices("b1")) == 1 and len(store.take_notices("b1")) == 0)
    check("别人的回报不串", len(store.take_notices("b2")) == 0)
    # 坏文件不能带崩后端
    (Path(tmp) / "workers.json").write_text("{not json", encoding="utf-8")
    again = WorkerStore(Path(tmp) / "workers.json")
    check("坏台账自愈成空", again.list() == [])

# ---------------- 工作树 ----------------
print("工作树")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    repo = make_repo(root)
    wid = "worker-11112222"
    path, branch = worktree.ensure(repo, wid)
    check("建出隔离目录", path.is_dir() and branch == f"mb/{wid}")
    (path / "b.txt").write_text("hello\n", encoding="utf-8")
    git(["add", "."], path)
    git(["commit", "-m", "worker 改动"], path)

    files = worktree.changed_files(repo, wid)
    check("算得出改了什么", [f["path"] for f in files] == ["b.txt"], str(files))
    check("diff 里有正文", "hello" in worktree.diff_text(repo, wid))

    done = worktree.merge(repo, wid)
    check("干净合并", done.get("state") == "merged" and (repo / "b.txt").is_file(), str(done))
    check("合并后有提交号", bool(done.get("commit")))

    # 验证不过要回滚
    wid2 = "worker-33334444"
    path2, _ = worktree.ensure(repo, wid2)
    (path2 / "c.txt").write_text("bad\n", encoding="utf-8")
    git(["add", "."], path2)
    git(["commit", "-m", "worker2"], path2)
    bad = worktree.merge(repo, wid2, verify=f'{sys.executable} -c "raise SystemExit(3)"')
    check("验证不过判失败", bad.get("state") == "verify_failed", str(bad))
    check("失败自动回滚", not (repo / "c.txt").exists() and not (repo / ".git" / "MERGE_HEAD").exists())

    # 冲突：两边改同一行 → 返回冲突块，abort 能退回
    wid3 = "worker-55556666"
    path3, _ = worktree.ensure(repo, wid3)
    (path3 / "a.txt").write_text("worker 版本\n", encoding="utf-8")
    git(["commit", "-am", "worker3"], path3)
    (repo / "a.txt").write_text("主分支版本\n", encoding="utf-8")
    git(["commit", "-am", "main 改了同一行"], repo)
    conflict = worktree.merge(repo, wid3)
    check("冲突能识别", conflict.get("state") == "conflict", str(conflict)[:200])
    check("冲突块给到 bot", "<<<<<<<" in str(conflict.get("conflicts") or ""))
    check("冲突文件在列", "a.txt" in (conflict.get("files") or []))
    check("abort 退回", worktree.merge_abort(repo).get("state") == "aborted")
    check("退回后主文件是主分支版", (repo / "a.txt").read_text(encoding="utf-8").strip() == "主分支版本")

    worktree.remove(repo, wid3)
    check("删目录保留分支", not worktree.path_for(repo, wid3).is_dir()
          and f"mb/{wid3}" in git(["branch", "--list", f"mb/{wid3}"], repo))


# ---------------- 运行时：深度闸 / 容量 / 收割 / 回报 ----------------
class FakeJournal:
    def __init__(self) -> None:
        self.states: dict[str, dict] = {}
        self.texts: dict[str, str] = {}

    def state(self, chat_id: str):
        return self.states.get(chat_id)

    def pid_of(self, chat_id: str):
        return None

    def text_tail(self, chat_id: str):
        return {"assistant": self.texts.get(chat_id, ""), "reasoning": ""}

    def events(self, chat_id: str, after: int = 0, limit: int = 500):
        return []

    def finish_if_running(self, chat_id: str, status: str = "error", reason: str = "") -> bool:
        state = self.states.get(chat_id)
        if not state or state.get("status") != "running":
            return False
        state.update({"status": status, "reason": reason})
        return True


class FakeChat:
    def __init__(self) -> None:
        self.journal = FakeJournal()
        self.started: list[dict] = []
        self.aborted: list[str] = []
        self._n = 0

    def resolve_path(self, cli_id: str):
        return f"/fake/{cli_id}" if cli_id == "claude" else None

    def start(self, **kwargs):
        self._n += 1
        chat_id = f"chat-{self._n}"
        self.started.append({**kwargs, "chat_id": chat_id})
        self.journal.states[chat_id] = {"status": "running", "reason": "", "last_activity_at": time.time()}
        return chat_id

    def abort(self, bot_id: str) -> bool:
        self.aborted.append(bot_id)
        return True


class FakeBots:
    def get(self, bot_id: str):
        return {"id": bot_id, "name": "派活的", "cliId": "claude"} if bot_id == "bot-1" else None

    def home_of(self, bot_id: str):
        return None


print("运行时")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    repo = make_repo(root)
    chat = FakeChat()
    runtime = WorkerRuntime(
        chat=chat,
        bot_store=FakeBots(),
        project_root=repo,
        state_dir=root / "state",
        max_running=2,
    )
    row = asyncio.run(runtime.spawn(parent_bot_id="bot-1", prompt="跑一件事", label="第一件", repo=str(repo)))
    check("派活成功", row["state"] == "running" and row["chat_id"] == "chat-1", str(row)[:200])
    check("用了独立运行槽", chat.started[0]["turn_key"].startswith("bot-1~worker-"))
    check("worker 拿不到派活工具（子进程进第 1 层）", chat.started[0].get("depth") == 1)
    check("工作树建好", Path(row["cwd"]).is_dir() and str(row["cwd"]).endswith(row["id"]))

    try:
        asyncio.run(runtime.spawn(parent_bot_id="bot-1", prompt="再一件", depth=1, repo=str(repo)))
        check("深度闸拦住 worker 派 worker", False)
    except WorkerError as exc:
        check("深度闸拦住 worker 派 worker", exc.code == "depth", exc.code)

    asyncio.run(runtime.spawn(parent_bot_id="bot-1", prompt="第二件", repo=str(repo)))
    try:
        asyncio.run(runtime.spawn(parent_bot_id="bot-1", prompt="第三件", repo=str(repo)))
        check("容量上限拦得住", False)
    except WorkerError as exc:
        check("容量上限拦得住", exc.code == "busy", exc.code)

    # 让第一个 worker「干完」：只写文件、不提交（真 worker 就是这样）
    (Path(row["cwd"]) / "b.txt").write_text("hello\n", encoding="utf-8")
    chat.journal.states["chat-1"]["status"] = "done"
    chat.journal.texts["chat-1"] = "改好了，新增 b.txt"
    changed = runtime.sweep_once()
    check("收工被收割", changed >= 1 and runtime.get(row["id"])["state"] == "done")
    check("收工时把改动落成提交", runtime.store.get(row["id"])["snapshot"]["committed"] is True)
    work = runtime.diff(row["id"])
    check("没提交的改动也看得见", [f["path"] for f in work["files"]] == ["b.txt"], str(work["files"]))
    merged = runtime.merge(row["id"])
    check("bot 能把工作树合回来", merged.get("state") == "merged" and (repo / "b.txt").is_file(), str(merged))
    notice = runtime.notice_text("bot-1")
    check("回报进到父 bot", "worker" in notice and "完成" in notice, notice[:120])
    check("回报只进一次", runtime.notice_text("bot-1") == "")

    # 停一个：状态落 stopped，进程被杀
    second = runtime.list(parent_bot_id="bot-1", states=("running",))[0]
    stopped = asyncio.run(runtime.stop(second["id"], reason="没用了"))
    check("停掉 worker", stopped["state"] == "stopped" and chat.aborted)

    clone = asyncio.run(runtime.respawn(second["id"]))
    check(
        "报错/跑偏能重派顶替",
        clone["id"] != second["id"] and clone["replaces"] == second["id"],
        str(clone)[:160],
    )
    check("旧台账记下被谁顶替", runtime.store.get(second["id"])["replaced_by"] == clone["id"])
    check("重派不降层（仍是第 1 层）", clone.get("depth") == 1, str(clone.get("depth")))

    # 过期清理：把第一个标成很久以前
    runtime.store.update(row["id"], ended_at=time.time() - 48 * 3600)
    result = runtime.prune(hours=24)
    check("过期工作区被清", row["id"] in result["removed"], str(result))
    check("分支留着", f"mb/{row['id']}" in git(["branch", "--list", f"mb/{row['id']}"], repo))
    check("台账标 pruned", runtime.store.get(row["id"])["state"] == "pruned")

# ---------------- 中途通道：进展 / 提问 / 回答 ----------------
print("中途通道")
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    repo = make_repo(root)
    chat = FakeChat()
    runtime = WorkerRuntime(
        chat=chat, bot_store=FakeBots(), project_root=repo, state_dir=root / "state"
    )
    row = asyncio.run(runtime.spawn(parent_bot_id="bot-1", prompt="干一件事", repo=str(repo)))
    wid = row["id"]

    # 进展：落台账，但不叫醒父 bot
    runtime.note(wid, "第一步  跑通了")
    check("进展落进台账", runtime.store.pending_notices("bot-1", kinds=("note",)) == 1)
    check("进展不叫醒父 bot", runtime.pending("bot-1") == 0)

    # 提问：worker 那边阻塞，父 bot 这边答
    box: dict = {}

    def _ask() -> None:
        box["r"] = runtime.ask(wid, "用 A 还是 B？", options=["A 方案", "B 方案"], timeout=60)

    worker_thread = threading.Thread(target=_ask, daemon=True)
    worker_thread.start()
    for _ in range(100):
        if runtime.store.asks_of(wid, pending_only=True):
            break
        time.sleep(0.05)
    asks = runtime.store.asks_of(wid, pending_only=True)
    check("提问挂成 pending", len(asks) == 1, str(asks))
    check("提问会叫醒父 bot", runtime.pending("bot-1") == 1)
    text = runtime.notice_text("bot-1")
    check("提问进到回合边界", "用 A 还是 B" in text and "worker_answer" in text, text[:300])
    check("提问带候选", "A 方案" in text)
    check("提问没被清账（还 pending 就每轮再提醒）", "worker_answer" in runtime.notice_text("bot-1"))
    late = runtime.answer(wid, asks[0]["id"], "用 A 方案")
    worker_thread.join(10)
    check("答案回到 worker", box.get("r", {}).get("status") == "answered"
          and box["r"]["answer"] == "用 A 方案", str(box.get("r"))[:200])
    check("答完就不再提醒", "worker_answer" not in runtime.notice_text("bot-1"))
    check("答过的不能被覆盖", late["ok"] is True
          and runtime.answer(wid, asks[0]["id"], "改成 B")["status"] == "already")

    # 超时：不算失败，留一句给父 bot
    started = time.time()
    out = runtime.ask(wid, "没人会答我", timeout=5)
    check("超时不算失败", out.get("status") == "timeout", str(out)[:200])
    check("超时等满了才返回", time.time() - started >= 4)
    check("超时留话给父 bot", "没等到回答" in runtime.notice_text("bot-1"))
    check("超时后不能再答", runtime.answer(wid, out["id"], "补一句")["status"] == "expired")

    # 收工：走原来的回报通道
    chat.journal.states[row["chat_id"]]["status"] = "done"
    chat.journal.texts[row["chat_id"]] = "做完了"
    runtime.sweep_once()
    check("收工回报还正常", "已收工" in runtime.notice_text("bot-1"))
    try:
        runtime.ask(wid, "收工之后还能问吗")
        check("收工后不许再提问", False)
    except WorkerError as exc:
        check("收工后不许再提问", exc.code == "not_running", exc.code)


# ---------------- MCP 工具面 ----------------
print("MCP")
from core.workers import mcp_server  # noqa: E402

os.environ["MULTIBOT_WORKER_DEPTH"] = "0"
names0 = {tool["name"] for tool in mcp_server.tools()}
os.environ["MULTIBOT_WORKER_DEPTH"] = "1"
names1 = {tool["name"] for tool in mcp_server.tools()}
check("对话回合能派活", "spawn_worker" in names0)
check("worker 回合看不到派活工具", "spawn_worker" not in names1)
check("worker 回合只有提问与报进展", names1 == {"worker_ask", "worker_note"}, str(sorted(names1)))
check("worker 不能停别人/合工作树", not ({"worker_stop", "worker_merge", "worker_prune"} & names1))
check("bot 能回答 worker 的提问", "worker_answer" in names0)
check("worker 拿不到 worker_answer", "worker_answer" not in names1)
check("worker 能提问与报进展", {"worker_ask", "worker_note"} <= names1)
check("bot 不需要提问工具（它是被问的一方）", "worker_ask" not in names0)
check("bot 能给别的 bot 发消息", {"bot_send", "bot_reply", "bot_inbox"} <= names0)
check("worker 拿不到 bot 之间的工具", not ({"bot_send", "bot_reply", "bot_inbox"} & names1))
_os_depth = os.environ.get("MULTIBOT_WORKER_DEPTH")
os.environ["MULTIBOT_WORKER_DEPTH"] = "1"
_blocked = mcp_server.handle_tool("bot_send", {"to": "质检", "body": "偷偷发一条"})
check("worker 硬调 bot_send 也被挡", _blocked.get("isError") is True, str(_blocked)[:160])
os.environ["MULTIBOT_WORKER_DEPTH"] = _os_depth or "0"

# worker 从合成 bot id 认出自己（它自己不知道 id）
saved = mcp_server.PARENT_BOT
mcp_server.PARENT_BOT = "bot-1~worker-abcd1234"
check("worker 从合成 id 认出自己", mcp_server._self_worker({}) == "worker-abcd1234")
check("显式给 id 优先", mcp_server._self_worker({"id": "worker-zzz"}) == "worker-zzz")
mcp_server.PARENT_BOT = saved

# 协议形状：initialize → tools/list
reply = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18"}})
check("initialize 回协议版本", reply["result"]["protocolVersion"] == "2025-06-18")
check("声明 tools 能力", "tools" in reply["result"]["capabilities"])
listing = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
check("tools/list 有 schema", all("inputSchema" in t for t in listing["result"]["tools"]))
os.environ["MULTIBOT_WORKER_DEPTH"] = "0"
blocked = mcp_server.handle_tool("spawn_worker", {"prompt": "x"})
check("没连后端时给可读错误", blocked.get("isError") is True, str(blocked)[:120])

print()
print("全部通过" if FAILS == 0 else f"{FAILS} 项失败")
sys.exit(0 if FAILS == 0 else 1)
