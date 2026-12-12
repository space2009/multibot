-- 多 Bot 协作系统 · 迁移 001：任务层核心表
--
-- 库：data/tasks.db（SQLite，WAL + foreign_keys=ON），迁移由 core/migrations/*.sql 顺序执行。
-- 派活要树，所以 tasks 带 parent_task_id / depth / created_by；
-- task_steps 带 bot_id（这一步谁做的）。

CREATE TABLE IF NOT EXISTS tasks (
  id             TEXT PRIMARY KEY,            -- T-<8位十六进制>
  bot_id         TEXT NOT NULL,               -- 承接方：哪个 Bot 干
  bot_name       TEXT NOT NULL DEFAULT '',    -- 承接方名字快照（Bot 改名/删掉后仍可读）
  title          TEXT NOT NULL,
  goal           TEXT NOT NULL,               -- 注入这一回合的上下文
  stage          TEXT NOT NULL,               -- queued | running | review | done
  status         TEXT NOT NULL,               -- active | blocked | done | canceled
  blocked_code   TEXT,
  blocked_note   TEXT,
  payload        TEXT NOT NULL DEFAULT '{}',
  priority       INTEGER NOT NULL DEFAULT 100,
  generation     INTEGER NOT NULL DEFAULT 0,  -- 每次认领 +1，防双写
  lease_owner    TEXT,
  lease_until    TEXT,
  parent_task_id TEXT,                        -- 派活的来源；NULL = 人建的根任务
  depth          INTEGER NOT NULL DEFAULT 0,  -- 派活层数，超过 3 不再往下派
  created_by     TEXT NOT NULL DEFAULT 'human', -- human | <botId>
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  CHECK (status <> 'blocked' OR blocked_code IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_tasks_ready ON tasks(status, stage, priority);
CREATE INDEX IF NOT EXISTS idx_tasks_lease ON tasks(lease_until);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_task_id);

CREATE TABLE IF NOT EXISTS task_steps (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  seq         INTEGER NOT NULL,
  name        TEXT NOT NULL,
  bot_id      TEXT NOT NULL DEFAULT '',   -- 这一步是谁跑的
  status      TEXT NOT NULL,              -- pending | running | done | failed | skipped | canceled
  attempts    INTEGER NOT NULL DEFAULT 0,
  input       TEXT NOT NULL DEFAULT '{}',
  output      TEXT,
  error_code  TEXT,
  error_note  TEXT,
  started_at  TEXT,
  ended_at    TEXT,
  UNIQUE (task_id, seq)
);

CREATE TABLE IF NOT EXISTS task_artifacts (
  sha256      TEXT PRIMARY KEY,           -- 内容寻址，同内容只存一份
  task_id     TEXT NOT NULL,
  kind        TEXT NOT NULL,              -- answer | note | report | json
  path        TEXT NOT NULL,
  bytes       INTEGER NOT NULL,
  meta        TEXT NOT NULL DEFAULT '{}',
  created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_art_task ON task_artifacts(task_id, kind);

CREATE TABLE IF NOT EXISTS events (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id         TEXT,
  type            TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  payload         TEXT NOT NULL DEFAULT '{}',
  created_at      TEXT NOT NULL,
  consumed_at     TEXT,
  UNIQUE (idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_events_pending ON events(consumed_at, seq);

CREATE TABLE IF NOT EXISTS effects (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id     TEXT NOT NULL,
  step_seq    INTEGER NOT NULL,
  kind        TEXT NOT NULL,              -- spawn | assign | notify
  target      TEXT NOT NULL,              -- 例：spawn:<子任务 key>
  applied_at  TEXT NOT NULL,
  detail      TEXT NOT NULL DEFAULT '{}',
  UNIQUE (task_id, step_seq, kind, target)
);

CREATE TABLE IF NOT EXISTS capability_calls (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id     TEXT,
  name        TEXT NOT NULL,
  ok          INTEGER NOT NULL,
  code        TEXT,
  ms          INTEGER NOT NULL,
  params      TEXT NOT NULL,
  artifact    TEXT,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_turns (
  task_id    TEXT NOT NULL,
  turn_date  TEXT NOT NULL,              -- YYYY-MM-DD
  turns      INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (task_id, turn_date)
);

CREATE TABLE IF NOT EXISTS scheduler_state (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
  version    TEXT PRIMARY KEY,
  applied_at TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT OR IGNORE INTO schema_migrations(version) VALUES ('001');