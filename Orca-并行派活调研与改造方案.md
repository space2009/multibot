# Orca 的并行派活是怎么做的，以及我们这层要怎么改

调研对象：本机 Orca 1.4.284（`C:\Users\14785\AppData\Local\Programs\orca`），闭源 Electron。
取证方式：读它自己的编排库 `%APPDATA%\orca\orchestration.db`（建表语句 + 真实数据）、`bot-items.sqlite`、`profile-state.db` 的 settings，以及 `app.asar` / `orcad-server.js` 里的 SQL 与字符串。**结论都来自库里的明文状态，不是猜 UI**。

---

## 一、一句话结论

Orca 不是"一个 Bot 自己 spawn 子 Bot"，而是**四层对象 + 一个消息总线**：

```
item（Bot 级任务，带验收标准）
  └─ run（一次协作的目标）
       └─ task（可并行的活，带 deps / parent）
            └─ dispatch（一次派给某个 worker 的执行，带 depth / 心跳 / 状态）
                 └─ worker（独立 git worktree + 独立终端里的一个 CLI 进程）
```

协调者 Bot 只做三件事：把 item 拆成 N 个 task、给每个 task 派一个 worker、收 `worker_done` 后汇总并往下一步走。
**所有中间状态都落库**，所以刷新、重启、换机器都能接着看——这就是"全程跟踪"的实现方式，不是靠提示词自觉。

---

## 二、真实证据：一次"写代码"的完整经过

`bot-items.sqlite` 里 item **#86「看盘独立项目：行情桥 + 看盘前端 + GUI 壳」**，`done_means` 写的是「M1–M6 完成，三栏看盘可用，联调验收通过」。它的事件流（原始时间戳换算）：

| 时刻(相对) | 事件 | 说明 |
|---|---|---|
| 0s | `made` | Bot 自己建 item，`status=planned`，带 description + done_means |
| +68s | `linked: dispatch:ctx_cbcc6031` | 派 worker 1 → 后端 |
| +77s | `linked: dispatch:ctx_20c8fcfd` | 派 worker 2 → 前端 |
| +87s | `linked: dispatch:ctx_122a2805` | 派 worker 3 → Rust GUI 壳 |
| +87s | `status: planned → working` | 三个 worker 已经在跑，item 转 working |
| +339s | `commented` | GUI 壳完成：`commit 9aa8d6e，分支 watch-gui，未 push` |
| +397s | `commented` | 前端完成：`commit 1674ec6，分支 watch-frontend` |
| +417s | `commented` | **协调者自己做的集成核验**：vendor 文件是 Lightweight Charts 4.2.3、暴露 `window.LightweightCharts` |
| +1031s | `commented` | 后端完成：`17 files committed, 27 tests pass`，分支 watch-backend |
| +1234s | `commented` + `status: working → needs_you` | 三分支合并进 main，pytest 27 全过、WS 握手冒烟通过；然后**停下来问人**：真机联调要人开 OpenD |
| +1280s | 人回答 → `status: needs_you → working`，`cause: answer` | 人一答，任务自动接着跑，不需要重新派活 |
| +1511s | `commented` | 真实 OpenD 联调完成，item 收尾 |

四个要点：

1. **三个 worker 在 19 秒内全部派出，且都在完成之前就已启动** —— 真并行，不是排队。
2. 每个 worker 有**自己的 git worktree 和分支**（`watch-backend` / `watch-frontend` / `watch-gui`），所以三个人同时改同一个仓库不会打架。worktree 建在仓库同级的嵌套目录下（settings 里 `workspaceDir=E:\myworkspace`、`nestWorkspaces=true`）。
3. **每个 worker 干完必须回一条 `worker_done` 消息**，正文写清 commit / 分支 / 测试结果。协调者把它转成 item 上的 `commented` 事件，人一眼能看全过程。
4. **该问人的时候停下**（`needs_you`），人答完立即续跑。整条链只主动打扰人一次。

---

## 三、Orca 靠哪些机制撑住这件事

### 1. 任务树与依赖

`tasks`：`id, run_id, parent_id, spec, status, deps(json), result, completed_at`。
`status ∈ pending / ready / dispatched / completed / failed / blocked`——**只有 `ready` 能被派**（代码里 `if s.status!==ready throw`），`deps` 没满足就一直是 pending。`result` 存的是结构化汇报（见下）。

### 2. dispatch = 一次执行，不是任务本身

`dispatch_contexts`：`task_id, assignee_handle, status, depth, creator_handle, dispatched_at, completed_at, last_heartbeat_at, progress_note, retry_of_dispatch_id, follow_up_of_dispatch_id, termination_reason, consumer_generation`。

- `status ∈ pending / dispatched / completed / failed / circuit_broken`
- `depth`：协调者的 worker = 1，worker 自己的 worker = 2（本机 230 条全是 1，实际用法就是"一个协调者 + 一排平级 worker"，不玩深嵌套）
- `follow_up_of_dispatch_id`：31 条非空 —— **同一个 worker 干完一段还能接着派下一段**（不重启进程），这是"追问/返工"的载体
- `retry_of_dispatch_id`：重试链，继承原任务

### 3. worker 有独立的运行时与资源

`worker_dispatches`：`state ∈ starting / ready / start_unknown / failed / succeeded / stopping / stopped / abandoned`，`stage`（`accepted → … → settled`），还有 `worktree_id`、`agent_terminal_handle`（PTY 句柄）、`setup_state`、`effects`、`residual_resources`、`last_error`。
本机分布：`succeeded 152 / stopped 72 / failed 6`。

`worker_presence`：`presence ∈ working / resting / prompt / gone`（本机 176 / 39 / 0 / 6）——**界面上"这个 worker 正在干活"就是这个表**，不是推测。

`worker_terminal_resources`：worktree + 终端的归属与释放（`owned/transferred/released` × `not_requested/retained/released/auto_release`），外加 `worker_terminal_archives` 存 transcript 尾巴。也就是说**资源是显式记账的**，不靠"进程没了就当结束"。

### 4. 消息总线：worker 只能通过消息汇报

`messages`：`from_handle, to_handle, type, subject, body, payload, priority, thread_id, read, created_at`。
`type ∈ status / dispatch / worker_done / merge_ready / escalation / handoff / decision_gate / question / heartbeat`。
本机分布：`worker_done 155 / status 131 / escalation 61 / question 19 / handoff 7`。

`worker_done` 的 payload 落进 `task.result`，实样：

```json
{"provenance":"worker_report","outcome":"succeeded","messageId":"msg_5a35d31c9ec8",
 "reportedBy":"structworker_63605bcf-…","subject":"Worker A 完成：agent-runner 包与 shared-types V2 类型",
 "body":"…7 个 Conventional Commits，未触碰任何禁止目录。本包 55 个测试通过…",
 "completedBy":"structworker_63605bcf-…"}
```

`provenance` 是关键：`worker_report` = worker 自己报的；没有报告时系统按 `attempt_observation_facts` 推断（facet 取 `process_turn / worker_report / coordinator_ack / liveness / outcome`），推断出来的结果会被标成 `finished_unverified` **而不是 succeeded**。有兄弟 dispatch 还在跑时，非 `in_progress` 的结论会被降级成 `outcome_unknown`——**不允许"我先说我成了"**。

### 5. 提问与审批是独立对象，不是聊天里的一句话

`question_threads`：`dispatch_id, asker_handle, status(pending/answered/closed), answer_message_id, answer_body, taken_by`。本机 19 条，全部 answered，答案是真的决策（"选 A。任务板是一等页面，应进 NAV_ITEMS…"）。
`decision_gates`：`task_id, question, options(json), status(pending/resolved/timeout)`——需要审批的另一种闸门。
对应到 item 状态就是 `waiting / needs_you`，人答完 `cause: answer` 自动恢复。

### 6. 协调者 = 一个 Bot 会话，不是调度算法

`runs.coordinator_handle` / `run_coordinator_handles` 记录谁是这个 run 的协调者。协调者就是一个普通 Bot，它读 item 的 `done_means`，决定拆几个 task、派给谁，然后收消息做汇总。`coordinator_runs` 表（`spec, status, poll_interval_ms`）本机 0 行——说明 Orca 也没做"自动编排引擎"，编排判断交给模型，**系统只负责把状态和消息可靠地搬到它眼前**。

### 7. 没有并发上限

settings 里没有 worker 数上限，`app.asar` 里也搜不到 `maxConcurrent / maxWorkers`。一个 worker 一个终端，能开多少取决于机器。`resolveChildDispatchDepth(creator, maxDepth)` 只限制嵌套深度。

---

## 四、我们这层现在差在哪

对照 `E:\myworkspace\多bot协作系统` 现状（`core/tasks/store.py` + `scheduler.py`）：

| 缺口 | 现在是什么样 | 后果 |
|---|---|---|
| 没有 dispatch 对象 | `tasks` 上直接挂 `lease_owner/lease_until/generation`，一次运行没有独立身份 | 只能知道"任务在跑"，不知道"谁在跑、跑了第几次、跑在哪个工作区" |
| 没有消息总线 | `build_task_prompt` 把 children 的 `id/标题/stage/status` 拼进 prompt | 子任务干完，父任务拿不到产物正文，只能自己去猜 |
| 子任务完成不唤醒父任务 | `run()` 结束时只 `set_stage(review)`，父任务没人管 | 全部子任务 review 完，父任务仍停在 review 等人点——**这就是"不会跟到完成"的根因** |
| Bot 的 cwd 是家目录，且契约禁止 `cd` 出去 | `bot_home.py` 契约 + `build_task_prompt` 的边界约束 | "改 `E:\myworkspace\xxx`"这类任务落不了地；更没有 worktree 隔离，两个 worker 同时写同一仓库会互相踩 |

角色定位也要先说清（沿用上一轮的结论）：**Bot 是执行者身份，worker 是一次执行位**。现在我们把两者合成一个 `bot_id` 字段，所以要拆开。

---

## 五、改造方案

### 5.1 数据模型（新增迁移 `core/migrations/002_dispatch.sql`）

只加 4 张表 + 给 `tasks` 补 4 个字段，其余照旧：

```sql
-- 一次协作
CREATE TABLE runs (
  id TEXT PRIMARY KEY,              -- R-xxxxxxxx
  objective TEXT NOT NULL,          -- 人给的一句话目标
  coordinator_bot_id TEXT NOT NULL,
  status TEXT NOT NULL,             -- active | done | canceled
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

-- 一次执行（我们这边 worker = 一次 CLI 进程运行，不是常驻 PTY）
CREATE TABLE worker_dispatches (
  id TEXT PRIMARY KEY,              -- D-xxxxxxxx
  run_id TEXT NOT NULL, task_id TEXT NOT NULL, bot_id TEXT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL,             -- pending | working | succeeded | failed | stopped
  depth INTEGER NOT NULL DEFAULT 1,
  workspace TEXT, worktree TEXT, branch TEXT,   -- 工作区 / 隔离目录 / 分支
  pid INTEGER, log_path TEXT,
  started_at TEXT, heartbeat_at TEXT, ended_at TEXT,
  exit_code INTEGER, last_error TEXT, progress_note TEXT,
  result_sha256 TEXT                -- 指向 artifacts 里的终稿
);

-- 消息总线
CREATE TABLE task_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL, dispatch_id TEXT, task_id TEXT NOT NULL,
  type TEXT NOT NULL,               -- worker_done | escalation | question | answer | status
  from_ref TEXT NOT NULL, to_ref TEXT NOT NULL,
  subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL DEFAULT '',
  payload TEXT NOT NULL DEFAULT '{}', read INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

-- 提问（人答完自动续跑）
CREATE TABLE task_questions (
  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT NOT NULL,
  dispatch_id TEXT, question TEXT NOT NULL, options TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',   -- pending | answered | timeout
  answer TEXT, asked_at TEXT NOT NULL, answered_at TEXT
);

ALTER TABLE tasks ADD COLUMN run_id TEXT;
ALTER TABLE tasks ADD COLUMN workspace TEXT;      -- 任务要在哪个目录干活
ALTER TABLE tasks ADD COLUMN deps TEXT NOT NULL DEFAULT '[]';
ALTER TABLE tasks ADD COLUMN result TEXT;         -- 结构化汇报 JSON
```

`stage` 增加两个值：`waiting`（等人答问题）、`aggregating`（在汇总子任务）。`status` 不变。

### 5.2 派活契约（改 `build_task_prompt`）

三处改动，其余保持：

1. **子任务结果进 prompt**。现在只有 `id/标题/stage`；改成：子任务 settled 后给出 `id / 标题 / outcome / 结论摘要（前 600 字）/ 产物 sha256`。父任务被唤醒时能直接看到三段结果，才谈得上"汇总"。
2. **汇报格式成硬要求**。回合末尾必须给两段：
   ```
   ## 结论
   <一段话说清做完没做完、关键取舍>
   ## 产物
   <改了哪些文件 / commit / 分支>
   ```
   系统按这个切出 `result.summary`，不达标就标 `outcome_unverified`（照 Orca 的规则，不给人假象）。
3. **`task.spawn` 动作加 `workspace` 字段**，可选 `deps`。示例：
   ```
   <<AI_ACTION>>{"action":"task.spawn","payload":{"title":"...","goal":"...","bot":"架构师","workspace":"E:/myworkspace/xxx"}}<<END_ACTION>>
   ```

新增动作 `task.ask`：worker 缺决策时提问，任务进 `waiting`，不硬猜。

### 5.3 调度循环（改 `TaskScheduler`）

`tick()` 的可跑条件补两条：`deps` 全部 `done`，且**不在等子任务**。

`run(task_id)` 在现有骨架上加三步：

- 起跑前 `open_dispatch()`：写 dispatch 行（`attempt+1`、`workspace`、`worktree`、`branch`、`pid`、`started_at`），`tasks` 对应 dispatch 置 `working`。
- 跑的过程中每 20 秒写 `heartbeat_at`（复用现有的 `CHAT_HEARTBEAT_SEC` 通道）。
- 收工时 `close_dispatch()`：写 `exit_code / ended_at / status`，把终稿存 artifacts 并把 `sha256` 写回 dispatch，同时写 `task.result`：

  ```json
  {"provenance":"worker_report","outcome":"succeeded","dispatchId":"D-…","summary":"…","artifact":"…"}
  ```
  并发一条 `worker_done` 消息（`from=bot_id, to=run.coordinator_bot_id`）。

- 新增 `on_child_settled(child_task_id)`：某个子任务落定后，数它父任务下的兄弟；**全部 settled 时把父任务 `stage` 打回 `queued`，payload 打 `aggregate=true`**。下一回合 prompt 就是"汇总这几个结果、给最终答复"。这是补上"不会跟踪到完成"的唯一关键改动。
- 父任务 `stage=review` 时保持现状（人点完成）——**不自动替人验收**。

### 5.4 工作区与 worktree

新增 `core/tasks/worktree.py`，一个函数：

```
ensure_worktree(workspace, task_id) -> (path, branch)
# git -C <workspace> worktree add <workspace>/../wt-<task_id> -b mb/<task_id>
```

- 任务带 `workspace` 才建 worktree；不带（纯写作/分析任务）就用 Bot 家目录，行为和现在一样。
- worker 的 cwd 指向 worktree，`build_task_prompt` 第 59 行的"不要翻本机其它项目目录"边界同步改成"只在这个工作区内改"。
- 收工不删 worktree（留着给人 review 和合并），任务 `done` 时由人决定删还是并。**不做自动合并到 main。**

### 5.5 UI（改 `web/app.js` 任务页签）

- 任务卡右侧：`stage` 徽标旁加 dispatch 状态点 + 心跳（"12 秒前"）+ attempt 次数。
- 任务卡展开：三个区块 —— 子任务结果摘要、消息流水（`worker_done / escalation / question`）、提问与回答（`pending` 时可答）。
- 树形缩进保留现状；子任务全 settled 但父任务还在 review 时，父任务卡显示"待汇总"。

---

## 六、分期与验收

### 一期（最小可用闭环，必须一次做完）

表 + dispatch 生命周期 + `worker_done` 落 `result` + 子任务到齐唤醒父任务 + prompt 带子任务结果。UI 加 dispatch 状态与消息流水。

验收 A（并行）：给助手一个"改 A 项目三件事"的任务 → 产生 3 个子任务 → 3 个 CLI 进程**同时在跑**（库里 3 条 dispatch 的 `[started_at, ended_at]` 区间重叠），三条消息带不同 commit。
验收 B（到齐汇总）：3 个子任务 settled 后 60 秒内，父任务自动起一轮汇总，prompt 里能看到 3 段结果摘要，父任务产物包含合并结论。
验收 C（不回归）：单人任务照旧，不起 worktree 也能跑完到 review。

### 二期

`task.ask` + `waiting` 阶段 + 人答续跑；`deps` 串行；`follow_up`（同一任务返工不新建）。

验收 D：worker 提问 → 任务 `waiting` → UI 上作答 → 同一任务续跑 → review，**不新建任务**。
验收 E：一个子任务失败，父任务不被卡死，汇总时标注 partial。

### 三期

worktree 隔离 + workspace 绑定 + 任务 done 后的 worktree 清理入口。

验收 F：两个子任务同时改同一仓库，`git worktree list` 显示两个隔离目录、两个 `mb/` 分支，各自的 `git status` 互不污染。

工作量：一期 ~600 行，二期 ~350 行，三期 ~250 行（含 UI）。

---

## 七、不做清单（明确抄不了 / 不值得抄）

- **联邦与远程**（`federated_dispatches` / `remote_*` / `peer_*`，本机全 0 行）：多机协作，我们没有第二台机器。
- **PTY 复用与 transcript 归档**（`worker_terminal_resources` / `worker_terminal_archives`）：我们是每回合起一个 CLI 子进程，没有常驻终端可复用。`follow_up` 用"同任务新 attempt"实现，效果等价。
- **decision_gates 审批闸门**：先用 `task.ask` 覆盖，不单独做审批流。
- **circuit_broken 熔断**：本机 230 条里 0 次触发，等真出问题再说。
- **自动合并/自动验收**：合并与验收留给人。

---

## 八、需要你拍一下的两件

1. **worktree 隔离是否进一期**。它是"多 worker 并行改同一仓库"的前提，但如果你近期的活都是分析/写文档，一期可以先只做"拆解 + 跟踪 + 汇总"，worktree 放三期，一期一天能跑起来。
2. **并发数**。现在 `max_concurrent=2`。Orca 不设上限（一个 worker 一个终端）；我们是每个 worker 一个 CLI 进程，机器扛得住的话建议调到 4–6。