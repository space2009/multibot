"""Bot 的家：一个 Bot 一个文件夹。

模型来自 Orca：

- 这个文件夹就是 CLI 的 cwd，人格与记忆以文件形式放在里面，CLI 自己读；
- ``CLAUDE.md`` 只做转发（``@AGENTS.md`` + ``@SOUL.md``），规则集中在 ``AGENTS.md``；
- skill 实体放 ``skills/``，再向各 CLI 的发现路径建链接，实现按 Bot 隔离。

为什么要独立的家而不是仓库根：CLI 的 skill 发现是按 cwd 走的，所有 Bot
共用一个 cwd 等于共用一份 skill；而且家放在仓库里，CLI 会顺着父目录把仓库的
配置也读进来，隔离就白做了。

红线：只写这个家自己的文件，不碰仓库、不碰别人的目录、不写密钥。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

# 家目录根的默认位置：放在用户目录下，和仓库分开（与 ~/.orca/bots 同构）。
HOME_ROOT_ENV = "MULTIBOT_HOME"
DEFAULT_HOME_ROOT = ".multibot"
HOME_DIRNAME = "bots"

# 各 CLI 认的 skill 目录（相对家目录）。缺一个，那个 CLI 的 Bot 就看不到自己的 skill。
SKILL_TARGET_DIRS = (".claude/skills", ".agents/skills")

_SOUL_TEMPLATE = """# {name}

{task}

## 怎么干活

- 结论先给，过程按需展开；不确定就说不确定，不要猜。
- 报数字必须带来源（端点名或文件路径）。
- 每次收尾把值得长期记住的事实写进 MEMORY.md，一行一条，带日期。
"""

_AGENTS_TEMPLATE = """# 契约

这个文件夹是你的家（也是 CLI 的 cwd）。

- `SOUL.md`：你是谁、怎么干活。只有主人要求时才改。
- `MEMORY.md`：你的记忆，一行一条，最新在前；长内容写 `memory/<主题>.md`。
- `skills/`：你的技能实体。`.claude/skills/` 与 `.agents/skills/` 里的是链接，不要在那里改。
- `bot.json`：Bot 的登记信息。

## 这个目录

- 这里是你的家，默认在这里起手：记忆、人设、技能都放在这。
- 它不是围墙。任务需要什么，就去本机任何路径读写文件、跑命令、管进程。
- 派活带了工作区时，这一轮就在那个目录里做。

## 事实

- 事实只来自三处：本轮对话、你亲手读到的文件与命令输出、主人明确贴给你的内容。
- 你自带的长期记忆、别的会话里见过的项目细节，都不是本轮的事实；跟这件事无关就别写进回答。
- 缺资料就说缺什么，不要拿别处的结论凑。

`AGENTS.md`、`CLAUDE.md`、`bot.json` 由程序生成，手改会被覆盖。
"""

_MEMORY_HEADER = """# Memory

一行一条事实，最新在前。长内容写 memory/<主题>.md。

"""


def home_root(base: str | Path | None = None) -> Path:
    """家目录根。默认 ``~/.multibot/bots``，可用环境变量 ``MULTIBOT_HOME`` 换根。"""
    if base is not None:
        return Path(base) / HOME_DIRNAME
    env = os.environ.get(HOME_ROOT_ENV)
    root = Path(env) if env else (Path.home() / DEFAULT_HOME_ROOT)
    return root / HOME_DIRNAME


def folder_name(name: str, bot_id: str) -> str:
    """目录名用可读名（bot / kiro / mimo 那种），非法字符与空白折成 ``-``。

    可读名重复时，两个 Bot 会挤进同一个家；所以后缀挂上 botId 的尾段保证唯一。
    """
    text = re.sub(r'[\\/:*?"<>|\s]+', "-", str(name or "").strip()).strip("-")
    text = text or "bot"
    tail = _id_tail(bot_id)
    return f"{text}-{tail}" if tail else text


def _id_tail(bot_id: str) -> str:
    """id 尾段进目录名：只留字母数字。

    外部传进来的 id 若是 ``x/../..`` 这种，尾段的 ``/`` 和 ``..`` 会把家目录指到
    家根之外（甚至指向家根本身），所以在拼路径这一步就掐掉。
    """
    text = re.sub(r"[^A-Za-z0-9]", "", str(bot_id or ""))
    if text.startswith("bot"):
        text = text[3:]
    return text[-6:]


def home_path(base: str | Path | None, name: str, bot_id: str) -> Path:
    return home_root(base) / folder_name(name, bot_id)


def find_home(base: str | Path | None, bot_id: str) -> Path | None:
    """按 id 找回已有的家：目录名里的名字可以变，id 尾段不变。

    改名不该换家 —— 换了就等于把 SOUL.md / MEMORY.md / skills 全丢在旧目录里，
    新目录再给一份模板人格。这里以 ``bot.json`` 里的 id 为准，宁可目录名旧一点。
    """
    tail = _id_tail(bot_id)
    if not tail:
        return None
    root = home_root(base)
    if not root.is_dir():
        return None
    for item in root.iterdir():
        if not item.is_dir() or not item.name.endswith(f"-{tail}"):
            continue
        try:
            row = json.loads((item / "bot.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(row.get("id") or "") == str(bot_id):
            return item
    return None


def resolve_home(base: str | Path | None, name: str, bot_id: str) -> Path:
    """这个 Bot 的家：有旧的就用旧的，没有才按名字新建。"""
    return find_home(base, bot_id) or home_path(base, name, bot_id)


def _lexists(path: Path) -> bool:
    """链接断了也算存在：这里判断的是「这条线建过没有」。"""
    return os.path.lexists(str(path))


def _link(link: Path, target: Path) -> bool:
    """建一条指向 target 的链接（Windows 用目录联接，其它平台用符号链接）。"""
    if _lexists(link):
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                creationflags=flags,
                timeout=10,
            )
            return done.returncode == 0
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 权限不足时退化
        return False


def link_skills(home: Path, shared: Iterable[Path] = ()) -> list[str]:
    """把 skill 实体逐个接到各 CLI 的发现路径，返回本次新建的链接名。

    逐个接而不是整目录接：同一个 Bot 可以只对某个 CLI 暴露部分 skill。
    ``shared`` 是仓库级的公共 skill（``<repo>/.claude/skills/*``）：cwd 换成家之后
    CLI 不再从仓库根发现它们，必须显式接进来，否则公共 skill 对 Bot 全失效。
    """
    sources: dict[str, Path] = {}
    skills_dir = home / "skills"
    if skills_dir.is_dir():
        for item in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
            sources[item.name] = item
    for extra in shared:
        if extra.is_dir() and extra.name not in sources:
            sources[extra.name] = extra
    made: list[str] = []
    for name, src in sources.items():
        for rel in SKILL_TARGET_DIRS:
            if _link(home / rel / name, src):
                made.append(f"{rel}/{name}")
    return made


def _write_if_absent(path: Path, text: str) -> None:
    if not path.is_file():
        path.write_text(text, encoding="utf-8")


def ensure_home(
    *,
    base: str | Path | None,
    name: str,
    bot_id: str,
    agent: str | None = None,
    task: str | None = None,
    avatar: str | None = None,
    shared_skills: Iterable[Path] = (),
) -> Path:
    """建好（或补齐）一个 Bot 的家，返回路径。

    ``SOUL.md`` 与 ``MEMORY.md`` 只在缺失时写：它们是 Bot 自己的东西，
    重建不该覆盖已经改过的内容。契约类文件（AGENTS/CLAUDE/bot.json）每次重写。
    """
    home = resolve_home(base, name, bot_id)
    home.mkdir(parents=True, exist_ok=True)
    (home / "skills").mkdir(exist_ok=True)
    (home / "memory").mkdir(exist_ok=True)

    row: dict[str, Any] = {
        "id": bot_id,
        "name": name,
        "agent": agent or "",
        "avatar": avatar or "",
    }
    (home / "bot.json").write_text(
        json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    task_text = str(task or "").strip() or "你是一个助手：把交给你的事做完，拿不准就问，别猜。"
    _write_if_absent(home / "SOUL.md", _SOUL_TEMPLATE.format(name=name, task=task_text))
    _write_if_absent(home / "MEMORY.md", _MEMORY_HEADER)
    # AGENTS.md 带上 SOUL 正文：claude 靠 CLAUDE.md 的两个 @ 导入，opencode 系
    # 只读 AGENTS.md，不把人格写进这里，那边就只拿到一份空契约。
    soul = read_soul(home)
    (home / "AGENTS.md").write_text(f"{_AGENTS_TEMPLATE}\n{soul}\n", encoding="utf-8")
    # CLAUDE.md 只做转发：规则与人格分别在 AGENTS.md / SOUL.md，两份都要进来。
    (home / "CLAUDE.md").write_text("@AGENTS.md\n@SOUL.md\n", encoding="utf-8")

    link_skills(home, shared_skills)
    return home


def read_soul(home: str | Path) -> str:
    path = Path(home) / "SOUL.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_memory(home: str | Path, *, limit: int = 1500) -> str:
    """取记忆正文（超长只留最新的部分）：记忆是给自己看的，不该挤掉本轮问题。"""
    path = Path(home) / "MEMORY.md"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text if len(text) <= limit else "…" + text[-limit:]


def _is_dir_link(path: Path) -> bool:
    """目录联接/符号链接：Windows 的 junction 在 ``is_symlink()`` 上是 False。"""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction()) if callable(is_junction) else False


def _drop_links(path: Path) -> None:
    """先自上而下把链接拆掉，只拆链接本身，不跟进去删目标。"""
    for entry in list(os.scandir(path)):
        item = Path(entry.path)
        try:
            if _is_dir_link(item):
                if entry.is_dir(follow_symlinks=False):
                    os.rmdir(entry.path)  # 删目录链接本身，目标不动
                else:
                    os.unlink(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                _drop_links(item)
        except FileNotFoundError:  # pragma: no cover - 并发删掉了就算了
            continue


def remove_home(home: str | Path) -> bool:
    """删掉整个家（SOUL / MEMORY / skills 一起），返回是否删到了东西。

    必须先把链接拆掉再 rmtree：``skills/`` 里的目录联接指向仓库的公共 skill
    （家外），直接删目录会顺着联接把仓库里的 skill 一起清掉。
    删不掉（文件被占用等）就把异常往上抛，由调用方如实回报，别假装删了。
    """
    root = Path(home)
    if not _lexists(root):
        return False
    if not root.is_dir():
        raise OSError(f"不是目录：{root}")
    _drop_links(root)
    shutil.rmtree(root)
    return True


__all__ = [
    "DEFAULT_HOME_ROOT",
    "HOME_ROOT_ENV",
    "SKILL_TARGET_DIRS",
    "ensure_home",
    "find_home",
    "folder_name",
    "home_path",
    "home_root",
    "link_skills",
    "read_memory",
    "read_soul",
    "remove_home",
    "resolve_home",
]