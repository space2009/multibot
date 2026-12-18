"""对话日志：只追加的事件流 + 文本尾巴 + 运行状态。

为什么不是「内存快照 + 前端 store」：切页面、刷新浏览器、换 Bot 三种情况
要共用同一条恢复路径。run 不挂在 UI 上，UI 只是按 seq 重放的订阅者 ——
口径见《AI对话五项问题-解决方案.md》§5。

三张表：

- ``journal_events``  一轮里的每个事件一行，主键 ``(chat_id, epoch, seq)``，只插入不改写；
- ``journal_text``    正文/推理的累积尾巴，重开时不必把上千条 delta 全重算；
- ``journal_state``   每轮一行：状态、最后序号、开始/最近活动时间，``status='running'``
  就是「还在跑的那条」。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCHEMA = """
create table if not exists journal_events (
  chat_id   text not null,
  epoch     text not null,
  seq       integer not null,
  kind      text not null,
  payload   text not null,
  saved_at  real not null,
  primary key (chat_id, epoch, seq)
);
create index if not exists journal_events_chat_seq on journal_events (chat_id, seq);

create table if not exists journal_text (
  chat_id    text not null,
  epoch      text not null,
  seg_no     integer not null default 0,
  role       text not null,
  text       text not null,
  saved_chars integer not null default 0,
  updated_at real not null,
  primary key (chat_id, epoch, seg_no)
);

create table if not exists journal_state (
  chat_id    text primary key,
  epoch      text not null,
  bot_id     text not null,
  cli_id     text not null default '',
  model      text not null default '',
  effort     text not null default '',
  status     text not null,
  reason     text not null default '',
  -- 这一轮的提问：刷新/切页面回来后，用户的这句话不能凭空消失。
  prompt     text not null default '',
  last_seq   integer not null default 0,
  started_at real not null,
  last_activity_at real not null,
  elapsed_ms integer not null default 0
);
create index if not exists journal_state_bot on journal_state (bot_id, started_at);
"""

# 正文尾巴不设长度上限地长下去没意义：恢复只为了接上最后一段可见文字。
_TEXT_TAIL_CHARS = 200_000

# 每个 Bot 留多少轮日志；再老的按时间清，不按容量清。
_KEEP_CHATS_PER_BOT = 200


class ChatJournal:
    """SQLite 里的一本对话流水账。线程安全（FastAPI 写端点跑在线程池）。"""

    def __init__(self, path: Path, *, epoch: str | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # epoch = 本次后端启动的标识。重启后旧 seq 与新 seq 不混号（Orca 的 incarnation）。
        self.epoch = epoch or f"e{int(time.time() * 1000)}"
        self._counter = 0
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("pragma journal_mode=wal")
            self._conn.execute("pragma synchronous=normal")
            self._conn.executescript(_SCHEMA)
            # 老库补列：日志是用来恢复的，不能因为加了字段就要求删库。
            cols = {
                str(row["name"])
                for row in self._conn.execute("pragma table_info(journal_state)").fetchall()
            }
            if "prompt" not in cols:
                self._conn.execute("alter table journal_state add column prompt text not null default ''")
            text_cols = {
                str(row["name"])
                for row in self._conn.execute("pragma table_info(journal_text)").fetchall()
            }
            if "seg_no" not in text_cols:
                self._rebuild_text_table()
            self._conn.commit()

    def _rebuild_text_table(self) -> None:
        """正文尾巴从「按 role 合并」改成「按段号合并」。

        老表一个 role 一行，接力过来的 Bot 说的话会和主人的正文糊成一段，
        说话先后也就丢了。journal_text 只是恢复用的缓存，重建不动 events/state。
        """
        self._conn.executescript(
            """
            alter table journal_text rename to journal_text_old;
            create table journal_text (
              chat_id     text not null,
              epoch       text not null,
              seg_no      integer not null default 0,
              role        text not null,
              text        text not null,
              saved_chars integer not null default 0,
              updated_at  real not null,
              primary key (chat_id, epoch, seg_no)
            );
            insert into journal_text (chat_id, epoch, seg_no, role, text, saved_chars, updated_at)
              select chat_id, epoch,
                     row_number() over (partition by chat_id, epoch order by rowid) - 1,
                     role, text, saved_chars, updated_at
                from journal_text_old;
            drop table journal_text_old;
            """
        )
        logger.info("journal_text 已按段号重建（老正文保留为独立段）")

    # ---------- 写 ----------

    def begin(
        self,
        *,
        bot_id: str,
        cli_id: str = "",
        model: str = "",
        effort: str = "",
        prompt: str = "",
    ) -> str:
        """开一轮，返回 chatId。

        同一 Bot 上一轮还 running 的会被标成 aborted —— 正常路径走不到这里：
        ``AgentChatService.start`` 先用 ``is_running`` 挡了一道（BotBusy）。留着
        是兜底：孤儿轮次不能永远占着 running 把后来的对话全拦死。
        """
        now = time.time()
        with self._lock:
            self._counter += 1
            # 同一毫秒内连开两轮（定时任务 + 手动）也不能撞主键。
            chat_id = f"chat-{int(now * 1000)}-{self._counter}-{bot_id.rsplit('-', 1)[-1][:6]}"
            self._conn.execute(
                "update journal_state set status='aborted', reason='被新一轮顶掉', last_activity_at=?"
                " where bot_id=? and status='running'",
                (now, bot_id),
            )
            self._conn.execute(
                "insert into journal_state"
                " (chat_id, epoch, bot_id, cli_id, model, effort, status, reason, prompt, last_seq, started_at, last_activity_at)"
                " values (?, ?, ?, ?, ?, ?, 'running', '', ?, 0, ?, ?)",
                (chat_id, self.epoch, bot_id, cli_id, model, effort, prompt[:20_000], now, now),
            )
            self._conn.commit()
        self._prune(bot_id)
        return chat_id

    def append(self, chat_id: str, kind: str, payload: dict[str, Any]) -> int:
        """追加一个事件，返回它的 seq。正文/推理顺手累进尾巴表。"""
        now = time.time()
        body = json.dumps(payload, ensure_ascii=False, default=str)
        with self._lock:
            row = self._conn.execute(
                "select last_seq, epoch from journal_state where chat_id=?", (chat_id,)
            ).fetchone()
            if row is None:
                return 0
            seq = int(row["last_seq"]) + 1
            epoch = str(row["epoch"])
            self._conn.execute(
                "insert into journal_events (chat_id, epoch, seq, kind, payload, saved_at)"
                " values (?, ?, ?, ?, ?, ?)",
                (chat_id, epoch, seq, kind, body, now),
            )
            self._conn.execute(
                "update journal_state set last_seq=?, last_activity_at=? where chat_id=?",
                (seq, now, chat_id),
            )
            role = ""
            if kind == "delta":
                # 接力过来的成员各占一个 role：重连时按 botId 还原成几条气泡，
                # 不能把几个 Bot 说的话糊成一段（归属丢了就再也补不回来）。
                who = str(payload.get("botId") or "")
                role = f"assistant:{who}" if who else "assistant"
            elif kind == "reasoning":
                role = "reasoning"
            if role:
                text = str(payload.get("text") or "")
                if text:
                    seg_no = self._next_seg(chat_id, epoch, role)
                    self._append_text(chat_id, epoch, seg_no, role, text, now)
            self._conn.commit()
        return seq

    def _next_seg(self, chat_id: str, epoch: str, role: str) -> int:
        """这一段接在同一段后面，还是另起一段。

        只有「同一个人接着说」才续写；换人（或从正文换到推理）就新开一段 ——
        段号是重连还原气泡顺序的唯一依据，按 role 合并会把 A/B 交错说成 A、B。
        """
        last = self._conn.execute(
            "select seg_no, role from journal_text where chat_id=? and epoch=?"
            " order by seg_no desc limit 1",
            (chat_id, epoch),
        ).fetchone()
        if last is not None and str(last["role"]) == role:
            return int(last["seg_no"])
        return (int(last["seg_no"]) + 1) if last is not None else 1

    def _append_text(
        self, chat_id: str, epoch: str, seg_no: int, role: str, text: str, now: float
    ) -> None:
        current = self._conn.execute(
            "select text from journal_text where chat_id=? and epoch=? and seg_no=?",
            (chat_id, epoch, seg_no),
        ).fetchone()
        merged = (str(current["text"]) if current else "") + text
        if len(merged) > _TEXT_TAIL_CHARS:
            merged = merged[-_TEXT_TAIL_CHARS:]
        self._conn.execute(
            "insert into journal_text (chat_id, epoch, seg_no, role, text, saved_chars, updated_at)"
            " values (?, ?, ?, ?, ?, ?, ?)"
            " on conflict(chat_id, epoch, seg_no) do update set"
            " role=excluded.role, text=excluded.text,"
            " saved_chars=excluded.saved_chars, updated_at=excluded.updated_at",
            (chat_id, epoch, seg_no, role, merged, len(merged), now),
        )

    def finish(
        self,
        chat_id: str,
        *,
        status: str,
        reason: str = "",
        elapsed_ms: int = 0,
    ) -> None:
        """收尾。只有还在 running 的才改，重复调用不会覆盖第一次的结论。"""
        self.finish_if_running(chat_id, status=status, reason=reason, elapsed_ms=elapsed_ms)

    def finish_if_running(
        self,
        chat_id: str,
        *,
        status: str,
        reason: str = "",
        elapsed_ms: int = 0,
    ) -> bool:
        """一条 update 落定状态，**不读不抛**。

        收尾发生在 ``finally`` 里，那里再抛异常就等于「说好的收尾没做」，
        这一轮会永远停在 running。所以这里把 sqlite 的失败吞掉、只记日志。
        """
        try:
            with self._lock:
                cursor = self._conn.execute(
                    "update journal_state set status=?, reason=?, last_activity_at=?, elapsed_ms=?"
                    " where chat_id=? and status='running'",
                    (status, str(reason)[:500], time.time(), int(elapsed_ms), chat_id),
                )
                self._conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error:
            logger.warning("收尾写失败 chat=%s status=%s", chat_id, status, exc_info=True)
            return False

    def sweep_stale(self, *, reason: str = "后端重启，上一轮已无执行者") -> int:
        """把**别的**实例留下的 running 行标成 stalled。

        新进程里不可能有旧进程的 task，这些行只可能是尸体；不标掉，前端会一直
        以为它还在跑，发新消息也被拦。
        """
        try:
            with self._lock:
                cursor = self._conn.execute(
                    "update journal_state set status='stalled', reason=?, last_activity_at=?"
                    " where status='running' and epoch<>?",
                    (reason, time.time(), self.epoch),
                )
                self._conn.commit()
                return cursor.rowcount
        except sqlite3.Error:
            logger.warning("清理旧 epoch 的 running 行失败", exc_info=True)
            return 0

    def running_of_bot(self, bot_id: str) -> list[dict[str, Any]]:
        """这个 Bot 所有 running 的轮次（理论上最多一条，按列表返回方便兜底）。"""
        with self._lock:
            rows = self._conn.execute(
                "select * from journal_state where bot_id=? and status='running'"
                " order by started_at desc",
                (bot_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def pid_of(self, chat_id: str) -> int | None:
        """这一轮的 start 事件里记的 CLI 进程号；没有就 None。

        换过实例之后，内存里的 Proc 早没了，能杀孤儿的线索只剩这条。
        """
        with self._lock:
            row = self._conn.execute(
                "select payload from journal_events where chat_id=? and kind='start'"
                " order by seq asc limit 1",
                (chat_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload"]))
        except (json.JSONDecodeError, TypeError):
            return None
        pid = payload.get("pid") if isinstance(payload, dict) else None
        try:
            return int(pid) if pid else None
        except (TypeError, ValueError):
            return None

    # ---------- 读 ----------

    def state(self, chat_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from journal_state where chat_id=?", (chat_id,)
            ).fetchone()
        return dict(row) if row else None

    def live(self, bot_id: str) -> dict[str, Any] | None:
        """这个 Bot 还在跑的那一轮；没有就 None。"""
        with self._lock:
            row = self._conn.execute(
                "select * from journal_state where bot_id=? and status='running'"
                " order by started_at desc limit 1",
                (bot_id,),
            ).fetchone()
        return dict(row) if row else None

    def events(self, chat_id: str, *, after: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "select seq, epoch, kind, payload, saved_at from journal_events"
                " where chat_id=? and seq>? order by seq asc limit ?",
                (chat_id, int(after), int(limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except json.JSONDecodeError:
                payload = {"type": row["kind"], "raw": row["payload"]}
            if not isinstance(payload, dict):
                payload = {"type": row["kind"], "value": payload}
            payload.setdefault("type", row["kind"])
            payload["seq"] = int(row["seq"])
            out.append(payload)
        return out

    def text_tail(self, chat_id: str) -> dict[str, Any]:
        """这一轮已经吐出来的正文/推理尾巴（重开时一次补齐）。

        ``segments`` 按写下来的先后排，每段带 botId：接力链上的成员各说各的，
        重连之后才还原得回原来那几条气泡。一条接力链是线性的，所以按首次落库
        的先后排就是原来说话的先后。

        正文和 ``lastSeq`` 必须在同一个锁里读：分开读的话，两次查询之间又写进来的
        delta 既不在正文里、又会被 lastSeq 跳过，那一截字在界面上就永远丢了。
        """
        with self._lock:
            rows = self._conn.execute(
                "select role, text from journal_text where chat_id=? order by seg_no", (chat_id,)
            ).fetchall()
            seq_row = self._conn.execute(
                "select last_seq from journal_state where chat_id=?", (chat_id,)
            ).fetchone()
        out: dict[str, Any] = {}
        if seq_row is not None:
            out["lastSeq"] = int(seq_row["last_seq"] or 0)
        segments: list[dict[str, str]] = []
        body: list[str] = []
        head: list[str] = []
        for row in rows:
            role = str(row["role"])
            text = str(row["text"])
            if role == "reasoning":
                head.append(text)
            elif role == "assistant" or role.startswith("assistant:"):
                bot_id = role.split(":", 1)[1] if ":" in role else ""
                segments.append({"botId": bot_id, "text": text})
                body.append(text)
        if segments:
            out["segments"] = segments
            out["assistant"] = "".join(body)
        if head:
            out["reasoning"] = "".join(head)
        return out

    def last_chat(self, bot_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from journal_state where bot_id=? order by started_at desc limit 1",
                (bot_id,),
            ).fetchone()
        return dict(row) if row else None

    def clear_bot(self, bot_id: str) -> int:
        """清空某个 Bot 的日志（清空对话时一起清，否则重开又冒出来）。"""
        with self._lock:
            ids = [
                str(row["chat_id"])
                for row in self._conn.execute(
                    "select chat_id from journal_state where bot_id=?", (bot_id,)
                ).fetchall()
            ]
            for chat_id in ids:
                self._conn.execute("delete from journal_events where chat_id=?", (chat_id,))
                self._conn.execute("delete from journal_text where chat_id=?", (chat_id,))
            self._conn.execute("delete from journal_state where bot_id=?", (bot_id,))
            self._conn.commit()
        return len(ids)

    def _prune(self, bot_id: str) -> None:
        """每个 Bot 只留最近 200 轮：清的是旧记录，不是「容量上限」。

        额度按**父 Bot** 算，不是按 bot_id 字面值算：worker 的 bot_id 是
        ``父id~worker-xxxx``，每派一次活就是一个新 id、只有一轮，按 id 精确
        匹配的话它永远掉不进保留窗口，日志就无界长下去。所以父 Bot 和它派
        出去的所有 worker 共用同一份额度，谁更老谁先被顶掉。
        """
        root = str(bot_id).split("~", 1)[0]
        with self._lock:
            rows = self._conn.execute(
                "select chat_id from journal_state where bot_id=? or bot_id like ?"
                " order by started_at desc",
                (root, f"{root}~worker-%"),
            ).fetchall()
            stale = [str(row["chat_id"]) for row in rows[_KEEP_CHATS_PER_BOT:]]
            for chat_id in stale:
                self._conn.execute("delete from journal_events where chat_id=?", (chat_id,))
                self._conn.execute("delete from journal_text where chat_id=?", (chat_id,))
                self._conn.execute("delete from journal_state where chat_id=?", (chat_id,))
            if stale:
                self._conn.commit()


__all__ = ["ChatJournal"]