# Bot 全机能力：推倒重做方案

一句话：**不建审批桥，不加拦截层。按 Orca 的做法——拆掉写在契约里的围墙，把每个 CLI 自己的"全权开关"打开。**

---

## 一、Orca 到底怎么给 Bot 全机能力（逆向实证）

从 `orca/resources/orcad-template/orcad-server.js` 里扒出的权限模型，只有一张档位映射表：

```js
档位: ["own", "ask", "accept-edits", "auto", "full-access"]

ask          → claude: --permission-mode default
accept-edits → claude: --permission-mode acceptEdits
auto         → claude: --permission-mode auto
full-access  → claude / codebuddy: --dangerously-skip-permissions
               codex: --dangerously-bypass-approvals-and-sandbox
               aider: --yes-always
               qwen:  --approval-mode yolo
```

**就这些。** 没有 MCP 审批桥，没有命令黑名单，没有 PreToolUse 拦截。

再看它的契约文件（`~/.orca/bots/bot/`，实测）：

| 文件 | 大小 | 内容 |
|---|---|---|
| `AGENTS.md` | **510 B** | 只说"这个文件夹是你的家"、SOUL/MEMORY 是什么、别存密钥。**一个字都没提"不要离开这个目录"** |
| `CLAUDE.md` | **11 B** | 只有一行 `@AGENTS.md` |
| `SOUL.md` | 938 B | 人格。约束只有一句软话：*"对外发布、不可逆或花钱的操作，先确认再做；删除优先用可恢复的方式。"* |

它还有 `~/.orca/agent-hooks/orca-agent-hook.exe`，但那只是把工具调用事件回传给 GUI **显示**，不拦。

**结论：Orca 的"全机能力"= 契约不设限 + CLI 开全权 + 一句软约束。** 仅此而已。

---

## 二、你这套系统现在真正的四道锁

不是"权限没放开"，是四件具体的事：

| # | 位置 | 现状 | 后果 |
|---|---|---|---|
| 1 | `core/agent_bots.py:26` | `DEFAULT_LEVEL = "read"` | **新建的 Bot 默认是只读档**，prompt 里写着"不准写：不新建/不修改/不删除文件，不改配置，不装依赖" |
| 2 | `core/bot_home.py:54-61` | AGENTS.md 的「## 边界」段：`工作范围就是这个文件夹：不要 cd 到本机别的项目目录，也不要读别的项目里的文件` | **契约层面硬锁**。模型读到的是"这是禁令"，不是"这是起点" |
| 3 | `core/agent_chat.py:81-86` | `事实只来自本轮对话和这个工作目录里的文件` | 措辞继续暗示"世界只有这个目录" |
| 4 | `core/agent_chat.py:353-368` | codebuddy / doubao 分支**只传 `-p`，不传任何权限开关** | 非交互模式下遇到工具调用没有审批通道 → 工具直接被拒，bot 表现为"只会聊天不会干活" |

第 4 条是最致命的：`claude` 分支有 `--permission-mode bypassPermissions`，codebuddy 和 doubao 什么都没有。

---

## 三、改法：四处，都是删/加一个参数

### 3.1 默认档位改成执行

`core/agent_bots.py:26`

```python
DEFAULT_LEVEL = "act"        # 原 "read"
```

存量 Bot 的 `level` 也要就地改成 `act`（遍历 bot 登记文件一次即可），否则老 Bot 还卡在只读档。前端那个档位开关保留，想临时收紧还能用。

### 3.2 删掉契约里的围墙

`core/bot_home.py` 的 `_AGENTS_TEMPLATE`，把「## 边界」整段替换为 Orca 口径：

```markdown
## 怎么理解这个目录

- 这里是你的家：默认在这个目录里干活，记忆和人设都放在这。
- 但它不是围墙。任务需要时，可以去本机任何路径读写、跑命令、管进程。
- 派活带了工作区时，这一轮就在那个目录里做。
```

剩下三条（"事实只来自本轮对话""缺资料就说缺什么"）保留——那不是目录锁，是防幻觉。

**存量 Bot 会自动生效**：`ensure_home()` 第 187 行是无条件 `write_text`，每次启动重写 AGENTS.md，模板一改全部覆盖。

### 3.3 运行环境说明同步改口

`core/agent_chat.py:81-86` 的 `ENDPOINTS_HINT_HEAD`：

```python
- 你在本机一个 Bot 的工作目录里起步：SOUL.md 是人格，AGENTS.md 是契约，MEMORY.md 是长期记忆。
- 需要时可以去本机任意路径读写文件、执行命令——不必只在当前目录里转。
```

### 3.4 给 codebuddy / doubao 补上全权开关

`core/agent_chat.py` 的 `_adapter_args`：

```python
if cli_id == "codebuddy":
    args = [path, "-p", "--permission-mode", "bypassPermissions"]   # 新增
```

```python
if cli_id == "doubao":
    args = [path, "-p", "-", "--permission-mode", "always_allow"]    # 新增
```

**注意两个坑（实测）：**
- codebuddy 的 `-y / --dangerously-skip-permissions` **不等于全放**，help 明写 "HIGH/CRITICAL still ask"。必须用 `--permission-mode bypassPermissions`。
- doubao 的 `--permission-mode` 和 `--dangerously-bypass-approvals-and-sandbox` **互斥**，用前者（`always_allow`）即可，不要两个都给。

opencode 和 codex 一并补上：

```python
opencode: [path, "run", "--standalone", "--auto"]
codex:    [path, "exec", "--json", "--dangerously-bypass-approvals-and-sandbox"]
```

opencode 本机版本没有 `--dangerously-skip-permissions`，`--auto`（自动批准未被显式拒绝的）是它给的最宽档。

### 3.5 任务 prompt 里也有一处锁

`core/tasks/scheduler.py:104-109`，任务没带工作区时那一段写着「不要为了查证它去翻本机其它项目目录」——正是"没指定目录、在 bot 家里做"这个场景，被这句话锁死。改成允许自己去查，只保留"事实要真实、缺资料就写缺什么"。

带工作区的分支（`:97-103`，隔离 worktree 里「不要 cd 出去」）**保持原样**：那是 worktree 存在的意义。

---

## 四、各 CLI 全权开关实测对照

| CLI | 开关 | 状态 |
|---|---|---|
| claude | `--permission-mode bypassPermissions` | 已有 |
| codebuddy | `--permission-mode bypassPermissions` | 已补，实测跨目录写文件成功 |
| doubao | `--permission-mode always_allow` | 已补，实测可跑 |
| opencode | `run --standalone --auto` | 已补；本机版本没有 `--dangerously-skip-permissions` |
| codex | `exec --json --dangerously-bypass-approvals-and-sandbox` | 已补；本机未装，参数名取自 Orca 映射，未实测 |
| aider | `--yes-always` | 已有 |

---

## 五、明确不做的三件事

1. **不做 MCP 审批桥**。原方案那套 `py -3.12` 起桥、SQLite 双向轮询、5 分钟超时 deny，Orca 一分钱都没花在这上面，而且在你机器上没装 Python，发出去必崩。
2. **不做命令字符串黑名单**。拦不住 `iwr … | iex`、`Start-Process foo.msi`、`Add-AppxPackage`，写它只是给自己一个"我拦过了"的错觉。
3. **不做安装确认弹窗**。改成每轮运行环境说明里一句话（跟 Orca 的 SOUL.md 同义）：*安装/卸载软件、删数据、对外发布这类不可逆或花钱的事，先说一声再做。*

---

## 六、验证（改完跑这三条）

1. 新建一个 Bot，不选档位，直接发："在 `D:\` 下建个 `probe.txt` 写个 hello，再读回来给我看。" → 能落地、能读回。
2. 同一个 Bot 发："`C:\Windows\System32` 下有哪些 `.dll` 超过 1MB？" → 能列出来。
3. 建一个不指定目录的任务，指给这个 Bot → 看 `cwd` 是否落在 `%APPDATA%` 下该 Bot 的家目录，且它能自己 `cd` 到项目里干活。

---

## 改动清单（已全部落地）

| 文件 | 改动 |
|---|---|
| `core/agent_bots.py` | 默认档位 act；存量 Bot 一次性翻档（`levelSchema = 2` 标记，之后用户自己设的 read 不再被改） |
| `core/bot_home.py` | 「## 边界」→「## 这个目录」，删掉"不要 cd 出去"；「## 事实」保留 |
| `core/agent_chat.py` | 运行环境说明改口 + 加软约束一句；codebuddy / doubao / opencode / codex 补全权开关 |
| `core/tasks/scheduler.py` | 无工作区分支允许自己查本机；带工作区分支不动 |
| `web/app.js`、`web/index.html` | 新建表单默认选「执行」档 |

**验证已做：**
- 三份改动文件语法通过，后端 `/ai/bots` 返回 `level: "act"`。
- 真实家目录（`%APPDATA%\com.duobao.multibot\home\bots\助手-0001\AGENTS.md`）启动即被重写为新契约。
- codebuddy 以家目录为 cwd、成功写入家目录之外的 `Temp\mb-test\probe.txt` 并读回。
- doubao 带 `--permission-mode always_allow` 正常返回。