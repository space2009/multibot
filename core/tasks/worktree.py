# -*- coding: utf-8 -*-
"""工作区隔离：一个任务一个 git worktree。

为什么必须有这一层：并行派活的场景是「三个 worker 同时改同一个仓库」。
不隔离的话它们会在同一个工作目录里互相覆盖——A 刚写的文件被 B 的 reset 干掉，
而且谁都说不清是谁改坏的。git worktree 让每个执行有独立的目录和分支：

    仓库 E:/myworkspace/交易
      ├─ (主工作区，人不在这里跑 worker)
      └─ ../wt-T-1a2b3c4d   分支 mb/T-1a2b3c4d

目录放在仓库**同级**（``<repo>/../wt-<taskId>``），不进仓库：放进去会被 CLI
顺着父目录当成仓库的一部分读进来，也会被 spark/构建扫到。

收工不删：留着给人 review 和合并；删是显式动作（``remove_worktree``）。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

__all__ = ["WorktreeError", "ensure_worktree", "remove_worktree", "branch_for", "worktree_path_for"]


class WorktreeError(RuntimeError):
    """工作区不合法，或 git 拒绝了这次操作。"""


_SAFE_TASK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def branch_for(task_id: str) -> str:
    return f"mb/{task_id}"


def worktree_path_for(workspace: str | Path, task_id: str) -> Path:
    repo = Path(workspace).resolve()
    return repo.parent / f"wt-{task_id}"


def _git(args: list[str], *, cwd: Path, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git 跑不起来：{exc}") from exc


def _is_git_repo(path: Path) -> bool:
    marker = path / ".git"
    return marker.exists()


def ensure_worktree(workspace: str | Path, task_id: str) -> tuple[Path, str]:
    """给这次执行准备隔离目录，返回 ``(目录, 分支)``。已经存在就复用。"""
    text = str(workspace or "").strip()
    if not text:
        raise WorktreeError("任务没给工作区，不该调用 ensure_worktree")
    repo = Path(text)
    if not repo.is_dir():
        raise WorktreeError(f"工作区不存在：{repo}")
    if not _SAFE_TASK.match(str(task_id)):
        raise WorktreeError(f"taskId 不能用作目录名：{task_id!r}")
    if not _is_git_repo(repo):
        raise WorktreeError(f"工作区不是 git 仓库（没有 .git）：{repo}")

    path = worktree_path_for(repo, task_id)
    branch = branch_for(task_id)
    if path.is_dir():
        return path, branch

    # 同一个 taskId 重跑时分支可能已经存在：先按已有分支接，接不上再新建。
    done = _git(["worktree", "add", str(path), branch], cwd=repo)
    if done.returncode != 0:
        done = _git(["worktree", "add", "-b", branch, str(path)], cwd=repo)
    if done.returncode != 0:
        raise WorktreeError((done.stderr or done.stdout or "git worktree add 失败").strip()[:400])
    return path, branch


def remove_worktree(workspace: str | Path, task_id: str) -> dict[str, str]:
    """删掉隔离目录（不删分支：分支里是这次执行的提交，可能还要人合并）。"""
    repo = Path(str(workspace or "").strip())
    path = worktree_path_for(repo, task_id)
    if not path.is_dir():
        return {"removed": "", "reason": "没有这个隔离目录"}
    done = _git(["worktree", "remove", "--force", str(path)], cwd=repo)
    if done.returncode != 0:
        raise WorktreeError((done.stderr or done.stdout or "git worktree remove 失败").strip()[:400])
    return {"removed": str(path), "branch": branch_for(task_id)}