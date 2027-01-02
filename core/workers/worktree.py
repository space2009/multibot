# -*- coding: utf-8 -*-
"""工作树：一个 worker 一个 git worktree，合并也归这里管。

为什么必须有这一层：并行派活是「几个 worker 同时改同一个仓库」。不隔离的话它们
在同一个目录里互相覆盖——A 刚写的文件被 B 的 reset 干掉，谁都说不清是谁改坏的。

目录放在仓库**同级**（``<repo>/../wt-<workerId>``），不进仓库：放进去会被 CLI
顺着父目录当成仓库的一部分读进来，也会被构建扫到。

分工（Orca 的口径）：
- 这里只提供**原语**：建/删、改了什么、合、回退；
- 合并的**顺序和冲突判断由 bot 决定**——它拿到 ``conflict`` 和冲突块后自己改文件、
  ``git add``、收尾；这里不做「智能合并」，也不把冲突甩给人。
- 合并后必须有验证：``merge`` 收 ``verify`` 命令，跑不过自动 ``merge --abort`` 回滚。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

__all__ = [
    "WorktreeError",
    "ensure",
    "remove",
    "drop_branch",
    "is_repo",
    "branch_for",
    "path_for",
    "head_branch",
    "changed_files",
    "diff_text",
    "dirty_files",
    "pending_files",
    "commit_all",
    "merge",
    "merge_abort",
    "prune",
]

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


class WorktreeError(RuntimeError):
    """工作区不合法，或 git 拒绝了这次操作。"""


def _git(args: list[str], *, cwd: str | Path, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git 跑不起来：{exc}") from exc


def _out(done: subprocess.CompletedProcess[str], fallback: str) -> str:
    return (done.stderr or done.stdout or fallback).strip()[:600]


def _check_id(worker_id: str) -> str:
    text = str(worker_id or "").strip()
    if not _SAFE_ID.match(text):
        raise WorktreeError(f"workerId 不能用作目录名：{worker_id!r}")
    return text


def is_repo(path: str | Path) -> bool:
    return (Path(path) / ".git").exists()


def branch_for(worker_id: str) -> str:
    return f"mb/{_check_id(worker_id)}"


def path_for(repo: str | Path, worker_id: str) -> Path:
    return Path(repo).resolve().parent / f"wt-{_check_id(worker_id)}"


def head_branch(repo: str | Path) -> str:
    done = _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo)
    name = done.stdout.strip()
    if done.returncode != 0 or not name:
        raise WorktreeError(_out(done, "读不到当前分支"))
    if name == "HEAD":
        raise WorktreeError("主工作区是游离 HEAD，先切回分支再合并")
    return name


def ensure(repo: str | Path, worker_id: str) -> tuple[Path, str]:
    """给这次执行准备隔离目录，返回 ``(目录, 分支)``；已经存在就复用。"""
    root = Path(str(repo or "").strip())
    if not root.is_dir():
        raise WorktreeError(f"仓库不存在：{root}")
    if not is_repo(root):
        raise WorktreeError(f"不是 git 仓库（没有 .git）：{root}")
    wid = _check_id(worker_id)
    path = path_for(root, wid)
    branch = branch_for(wid)
    if path.is_dir():
        return path, branch

    # 同一个 id 重跑时分支可能已经存在：先按已有分支接，接不上再新建。
    done = _git(["worktree", "add", str(path), branch], cwd=root)
    if done.returncode != 0:
        done = _git(["worktree", "add", "-b", branch, str(path)], cwd=root)
    if done.returncode != 0:
        raise WorktreeError(_out(done, "git worktree add 失败"))
    return path, branch


def remove(repo: str | Path, worker_id: str) -> dict[str, str]:
    """删掉隔离目录（不删分支：分支里是 worker 的提交，还要不要由 bot 定）。"""
    root = Path(str(repo or "").strip())
    path = path_for(root, worker_id)
    if not path.is_dir():
        return {"removed": "", "reason": "没有这个隔离目录"}
    done = _git(["worktree", "remove", "--force", str(path)], cwd=root)
    if done.returncode != 0:
        raise WorktreeError(_out(done, "git worktree remove 失败"))
    _git(["worktree", "prune"], cwd=root)
    return {"removed": str(path), "branch": branch_for(worker_id)}


def drop_branch(repo: str | Path, worker_id: str) -> dict[str, str]:
    """删掉 worker 的分支。

    只在「改动已经进了主分支」之后调：合并成功后分支就是一份重复的副本，留着的唯一
    用处是回看 diff 和重试合并，两者都发生在合并之前。``git branch -d`` 只删已并入
    当前分支的，没合的它会直接拒绝 —— 这道闸放在 git 手里，不靠调用方自觉。
    """
    root = Path(str(repo or "").strip())
    branch = branch_for(worker_id)
    done = _git(["branch", "-d", branch], cwd=root)
    if done.returncode != 0:
        return {"dropped": "", "reason": _out(done, f"{branch} 删不掉")}
    return {"dropped": branch}


def prune(repo: str | Path) -> str:
    """清掉 git 里已失效的工作树登记（目录被人手动删了的情况）。"""
    done = _git(["worktree", "prune"], cwd=repo)
    return (done.stdout or done.stderr or "").strip()[:200]


def changed_files(repo: str | Path, worker_id: str) -> list[dict[str, str]]:
    """这个 worker 相对主分支改了什么：``[{"state": "M", "path": "a.py"}]``。

    用 ``base...branch``（三点）：比的是「分支从主分支分出去之后」的净变化，
    中间主分支前进过多少都不算 worker 头上的。
    """
    base = head_branch(repo)
    done = _git(["diff", "--name-status", f"{base}...{branch_for(worker_id)}"], cwd=repo)
    if done.returncode != 0:
        raise WorktreeError(_out(done, "算差异失败"))
    rows: list[dict[str, str]] = []
    for line in done.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            rows.append({"state": parts[0].strip(), "path": parts[-1].strip()})
    return rows


def diff_text(repo: str | Path, worker_id: str, *, limit: int = 60_000) -> str:
    base = head_branch(repo)
    done = _git(["diff", f"{base}...{branch_for(worker_id)}"], cwd=repo)
    text = done.stdout or ""
    if done.returncode != 0:
        raise WorktreeError(_out(done, "取 diff 失败"))
    return text[:limit] + ("\n…（diff 已截断）" if len(text) > limit else "")


def pending_files(repo: str | Path, worker_id: str) -> list[str]:
    """这个 worker 工作树里还没提交的文件。

    为什么必须在乎：worker 干完只是「把文件写了」，它不会自己 commit。
    不落成提交，``base...branch`` 就看不见这些改动 —— 实测踩过：worker 说
    "我建了 done.txt"，diff 却是空的。
    """
    path = path_for(repo, worker_id)
    if not path.is_dir():
        return []
    done = _git(["status", "--porcelain"], cwd=path)
    if done.returncode != 0:
        return []
    rows: list[str] = []
    for line in done.stdout.splitlines():
        text = line[3:].strip()
        if " -> " in text:
            text = text.split(" -> ", 1)[1]
        rows.append(text.strip('"'))
    return rows


def commit_all(repo: str | Path, worker_id: str, *, message: str = "", timeout: float = 120.0) -> dict[str, Any]:
    """把 worker 工作树里的改动落成一个提交（幂等：没改动就什么都不做）。

    git 身份用 ``-c`` 临时给：worker 的仓库不一定配过 user.name，不能被这个卡住。
    """
    path = path_for(repo, worker_id)
    if not path.is_dir():
        return {"committed": False, "reason": "没有隔离目录"}
    added = _git(["add", "-A"], cwd=path)
    if added.returncode != 0:
        raise WorktreeError(_out(added, "git add 失败"))
    staged = _git(["diff", "--cached", "--name-only"], cwd=path)
    files = [line.strip() for line in (staged.stdout or "").splitlines() if line.strip()]
    if not files:
        return {"committed": False, "reason": "没有改动", "files": []}
    done = _git(
        [
            "-c", "user.name=multibot-worker",
            "-c", "user.email=worker@multibot.local",
            "commit", "-m", message or f"worker {worker_id} 的改动",
        ],
        cwd=path,
        timeout=timeout,
    )
    if done.returncode != 0:
        raise WorktreeError(_out(done, "git commit 失败"))
    sha = _git(["rev-parse", "--short", "HEAD"], cwd=path).stdout.strip()
    return {"committed": True, "commit": sha, "files": files}


def dirty_files(repo: str | Path) -> list[str]:
    """主工作区里未提交的文件（合并前要确认不踩到它们）。"""
    done = _git(["status", "--porcelain"], cwd=repo)
    if done.returncode != 0:
        return []
    rows: list[str] = []
    for line in done.stdout.splitlines():
        text = line[3:].strip()
        if " -> " in text:  # 重命名：取新名的路径
            text = text.split(" -> ", 1)[1]
        rows.append(text.strip('"'))
    return rows


def _merge_in_progress(repo: str | Path) -> bool:
    return (Path(repo) / ".git" / "MERGE_HEAD").exists()


def _conflict_blocks(repo: str | Path, files: list[str], *, budget: int = 12_000) -> str:
    """把冲突块摘出来给 bot 看：它要照着改，所以给人能直接读的原文。"""
    chunks: list[str] = []
    for name in files:
        path = Path(repo) / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        blocks: list[str] = []
        current: list[str] | None = None
        for line in text.splitlines():
            if line.startswith("<<<<<<<"):
                current = [line]
            elif current is not None:
                current.append(line)
                if line.startswith(">>>>>>>"):
                    blocks.append("\n".join(current))
                    current = None
        if not blocks:
            continue
        chunks.append(f"--- {name} ---\n" + "\n…\n".join(blocks[:3]))
        if sum(len(c) for c in chunks) > budget:
            chunks.append("…（冲突块太多，只列前面这些）")
            break
    return "\n\n".join(chunks)


def merge(
    repo: str | Path,
    worker_id: str,
    *,
    verify: str = "",
    commit: bool = True,
    verify_timeout: float = 900.0,
) -> dict[str, Any]:
    """把这个 worker 的分支合回主工作区。

    三步（和 Orca 一致）：能干净合就合 → 跑验证 → 验证过了才提交；
    任何一步不过都退回去，并把原因原样带回给 bot。

    冲突时不 abort：留下冲突标记让 bot 自己改（它有余地判断哪边对），
    改完用 ``git add`` + ``git commit`` 收尾，或者自己喊 abort。
    """
    root = Path(str(repo or "")).resolve()
    if not is_repo(root):
        raise WorktreeError(f"不是 git 仓库：{root}")
    if _merge_in_progress(root):
        raise WorktreeError("主工作区还有一次合并没收尾：先解决冲突提交，或调 merge_abort")

    branch = branch_for(worker_id)
    base = head_branch(root)

    touched = {row["path"] for row in changed_files(root, worker_id)}
    dirty = [name for name in dirty_files(root) if name in touched]
    if dirty:
        return {
            "state": "blocked",
            "reason": "主工作区里这些文件有未提交改动，先处理掉再合",
            "files": dirty,
        }

    done = _git(["merge", "--no-ff", "--no-commit", branch], cwd=root, timeout=300)
    if done.returncode != 0:
        conflicted = _git(["diff", "--name-only", "--diff-filter=U"], cwd=root).stdout.split()
        if not conflicted:
            # 不是冲突（比如分支不存在、not something we can merge）：直接报原文
            return {"state": "error", "reason": _out(done, "merge 失败")}
        return {
            "state": "conflict",
            "base": base,
            "files": conflicted,
            "conflicts": _conflict_blocks(root, conflicted),
            "hint": (
                "主工作区现在带着冲突标记（<<<<<<< / ======= / >>>>>>>）。"
                "直接改这些文件定稿，然后 git add -A 并 git commit 收尾；"
                "不想合了就用 merge_abort 退回合并前。"
            ),
        }

    verify_text = ""
    if verify.strip():
        try:
            ran = subprocess.run(
                verify,
                cwd=str(root),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=verify_timeout,
                creationflags=_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _git(["merge", "--abort"], cwd=root)
            return {"state": "verify_error", "reason": f"验证命令跑不起来：{exc}"}
        verify_text = ((ran.stdout or "") + (ran.stderr or ""))[-2000:]
        if ran.returncode != 0:
            _git(["merge", "--abort"], cwd=root)
            return {
                "state": "verify_failed",
                "reason": f"合并后验证没过（退出码 {ran.returncode}），已回滚到合并前",
                "output": verify_text,
            }

    if not commit:
        return {"state": "merged_uncommitted", "base": base, "verify": verify_text}

    done = _git(["commit", "-m", f"merge {branch}: worker 改动"], cwd=root, timeout=120)
    if done.returncode != 0:
        _git(["merge", "--abort"], cwd=root)
        return {"state": "error", "reason": _out(done, "提交合并失败，已回滚")}
    sha = _git(["rev-parse", "--short", "HEAD"], cwd=root).stdout.strip()
    return {"state": "merged", "base": base, "commit": sha, "verify": verify_text}


def merge_abort(repo: str | Path) -> dict[str, str]:
    root = Path(str(repo or "")).resolve()
    if not _merge_in_progress(root):
        return {"state": "clean", "reason": "没有进行中的合并"}
    done = _git(["merge", "--abort"], cwd=root)
    if done.returncode != 0:
        raise WorktreeError(_out(done, "merge --abort 失败"))
    return {"state": "aborted"}
