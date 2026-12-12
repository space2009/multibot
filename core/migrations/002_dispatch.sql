-- 多 Bot 协作系统 · 迁移 002：派活（dispatch）、消息、提问
--
-- 这一版把「一个任务交给一个 Bot」扩成 Orca 那套四层：
--   run（一次协作）→ task（可并行的活）→ dispatch（一次执行）→ worker（一次 CLI 进程）
--
-- 为什么要独立 dispatch 表：任务会重跑（打回、失败重试、子任务到齐后汇总），
-- 每次重跑都是一次独立执行，带自己的 pid / 心跳 / 工作区 / 退出码。
-- 把这些塞进 tasks 就分不清「这次跑」和「这个任务」。

CREATE TABLE IF NOT EXISTS runs (
  id                  TEXT PRIMARY KEY,          -- R-<8位十六进制>
  objective           TEXT NOT NULL,             -- 一次协作要达成的目标（根任务的标题）
  coordinator_bot_id  TEXT NOT NULL,             -- 协调者：拆任务、收汇报、做汇总的那个 Bot
  status              TEXT NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'done', 'canceled')),
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS worker_dispatches (
  id            TEXT PRIMARY KEY,                -- D-<8位十六进制>
  run_id        TEXT NOT NULL,
  task_id       TEXT NOT NULL,
  bot_id        TEXT NOT NULL,
  attempt       INTEGER NOT NULL DEFAULT 1,      -- 这个任务第几次执行
  status        TEXT NOT NULL DEFAULT 'working'
                CHECK (status IN ('working', 'succeeded', 'failed', 'stopped')),
  depth         INTEGER NOT NULL DEFAULT 1,
  workspace     TEXT,                            -- 任务声明的工作区（可为空 = 跑在 Bot 家目录）
  worktree      TEXT,                            -- 这次执行的隔离目录
  branch        TEXT,                            -- 隔离分支
  pid           INTEGER,
  log_path      TEXT,                            -- 日志文件
  started_at    TEXT NOT NULL,
  heartbeat_at  TEXT,
  ended_at      TEXT,
  exit_code     INTEGER,
  last_error    TEXT,
  progress_note TEXT,
  result_sha256 TEXT,                            -- 指向 task_artifacts
  FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_dispatch_task ON worker_dispatches(task_id, started_at);
CREATE INDEX IF NOT EXISTS idx_dispatch_run ON worker_dispatches(run_id, started_at);
CREATE INDEX IF NOT EXISTS idx_dispatch_live ON worker_dispatches(status, heartbeat_at);

-- 消息总线：worker 只能通过消息汇报，协调者从消息里读结果。
CREATE TABLE IF NOT EXISTS task_messages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id      TEXT NOT NULL,
  task_id     TEXT NOT NULL,
  dispatch_id TEXT,
  type        TEXT NOT NULL
              CHECK (type IN ('worker_done', 'escalation', 'question', 'answer', 'status')),
  from_ref    TEXT NOT NULL,                     -- bot id 或 human
  to_ref      TEXT NOT NULL DEFAULT '',
  subject     TEXT NOT NULL DEFAULT '',
  body        TEXT NOT NULL DEFAULT '',
  payload     TEXT NOT NULL DEFAULT '{}',
  read        INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_task ON task_messages(task_id, id);
CREATE INDEX IF NOT EXISTS idx_msg_run ON task_messages(run_id, id);

-- 提问：worker 缺决策时停下来问，人答完自动续跑。
CREATE TABLE IF NOT EXISTS task_questions (
  id          TEXT PRIMARY KEY,                  -- Q-<8位十六进制>
  run_id      TEXT NOT NULL,
  task_id     TEXT NOT NULL,
  dispatch_id TEXT,
  question    TEXT NOT NULL,
  options     TEXT NOT NULL DEFAULT '[]',
  status      TEXT NOT NULL DEFAULT 'pending'
              CHECK (status IN ('pending', 'answered', 'timeout')),
  answer      TEXT,
  asked_at    TEXT NOT NULL,
  answered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_question_pending ON task_questions(status, task_id);

-- tasks 补四列：这次协作、干活目录、依赖、结构化汇报。
ALTER TABLE tasks ADD COLUMN run_id TEXT;
ALTER TABLE tasks ADD COLUMN workspace TEXT;
ALTER TABLE tasks ADD COLUMN deps TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN result TEXT;