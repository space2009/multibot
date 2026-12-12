/* 多 Bot 协作系统 · 最小可用前端
   两栏：左侧 Bot 列表（新建/配置），右侧对话。
   数据只有三处：/ai/bots、/ai/agent-options、/ai/* 对话流。 */

const $ = (sel) => document.querySelector(sel);

const state = {
  bots: [],
  clis: [],
  missing: [],
  hasNpm: true,
  installing: null,
  currentId: null,
  running: false,
  streamAbort: null,
  editingId: null,
  // 按 cliId 缓存探测器结果：模型清单要 spawn 一次 CLI，不能每敲一下就探
  options: {},
  optionsAt: {},
};

/* ---------------- 工具 ---------------- */

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const type = res.headers.get("content-type") || "";
  if (!type.includes("application/json")) {
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res;
  }
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data.detail || data.reason || data.code || `HTTP ${res.status}`);
  }
  return data;
}

const post = (path, body) =>
  api(path, { method: "POST", body: JSON.stringify(body || {}) });

const initial = (name) => (String(name || "?").trim()[0] || "?").toUpperCase();

function scrollBottom() {
  const box = $("#messages");
  box.scrollTop = box.scrollHeight;
}

/* ---------------- Bot 列表 ---------------- */

async function loadClis(force = false) {
  const el = $("#cliSummary");
  try {
    const data = await api(force ? "/ai/cli/scan" : "/ai/cli", { method: force ? "POST" : "GET" });
    state.clis = data.clis || [];
    state.missing = data.missing || [];
    state.hasNpm = !!data.hasNpm;
    const ok = state.clis.filter((c) => c.ok);
    const missing = state.missing;
    el.textContent = ok.length
      ? `可用 CLI ${ok.length}` + (missing.length ? ` · 可装 ${missing.length}` : "")
      : missing.length
        ? `没有可用 CLI，可装 ${missing.length} 个`
        : "没有探测到可用的 CLI";
    el.title = [
      ...state.clis.map((c) => `${c.id} ${c.ok ? c.version : "不可用：" + (c.reason || "")}`),
      ...missing.map((m) => `${m.id} 未安装（可一键装）`),
    ].join("\n");
    if ($("#cliPanel").open) renderCliPanel();
  } catch (err) {
    el.textContent = `CLI 探测失败：${err.message}`;
  }
}

async function loadBots() {
  const data = await api("/ai/bots");
  state.bots = data.bots || [];
  renderBots();

  if (!state.bots.length) {
    state.currentId = null;
    renderHead();
    $("#messages").innerHTML = `<div class="empty">还没有 Bot，点左上角「+ 新建」。</div>`;
    return;
  }
  const stillThere = state.bots.some((b) => b.id === state.currentId);
  if (!stillThere) await selectBot(state.bots[0].id);
}

function renderBots() {
  const list = $("#botList");
  list.innerHTML = "";
  for (const bot of state.bots) {
    const li = document.createElement("li");
    li.className = "bot-item" + (bot.id === state.currentId ? " active" : "");
    li.dataset.id = bot.id;

    const dot = document.createElement("span");
    dot.className = "bot-dot" + (bot.enabled ? "" : " off");

    const avatar = document.createElement("div");
    avatar.className = "bot-avatar";
    avatar.textContent = initial(bot.name);

    const main = document.createElement("div");
    main.className = "bot-main";
    const name = document.createElement("div");
    name.className = "bot-name";
    name.textContent = bot.name;
    const meta = document.createElement("div");
    meta.className = "bot-meta";

    const cli = document.createElement("span");
    cli.className = "pill";
    cli.textContent = bot.cliId || "未绑 CLI";
    meta.append(cli);

    const lv = document.createElement("span");
    lv.className = "pill" + (bot.level === "act" ? " act" : "");
    lv.textContent = bot.level === "act" ? "执行" : "只读";
    meta.append(lv);

    if (!bot.enabled) {
      const off = document.createElement("span");
      off.className = "pill off";
      off.textContent = "停用";
      meta.append(off);
    }

    main.append(name, meta);
    li.append(dot, avatar, main);
    li.addEventListener("click", () => selectBot(bot.id));
    list.append(li);
  }
}

async function selectBot(botId) {
  state.currentId = botId;
  renderBots();
  renderHead();
  $("#messages").innerHTML = "";
  await Promise.all([loadOptions(), loadHistory(), resumeIfRunning()]);
}

function currentBot() {
  return state.bots.find((b) => b.id === state.currentId) || null;
}

function renderHead() {
  const bot = currentBot();
  if (!bot) {
    $("#whoName").textContent = "未选择 Bot";
    $("#whoRole").textContent = "";
    $("#btnEdit").disabled = true;
    $("#btnClear").disabled = true;
    return;
  }
  $("#whoName").textContent = bot.name;
  $("#whoRole").textContent = (bot.task || "").replace(/\s+/g, " ").slice(0, 160);
  $("#btnEdit").disabled = false;
  $("#btnClear").disabled = false;
  $("#selLevel").value = bot.level || "act";
}

/* ---------------- 模型 / 强度 ---------------- */

/* 探测结果按 CLI 缓存 60 秒：模型清单要 spawn 一次 CLI，来回切 Bot 不该反复探。
   换 CLI 或点「刷新」时 force=true 重探。 */
async function fetchOptions(cliId, { force = false } = {}) {
  const key = String(cliId || "");
  const fresh = Date.now() - (state.optionsAt[key] || 0) < 60000;
  if (!force && key && state.options[key] && fresh) return state.options[key];
  const q = key ? `cliId=${encodeURIComponent(key)}` : "";
  const data = await api(`/ai/agent-options?${q}`);
  state.options[key] = data;
  state.optionsAt[key] = Date.now();
  return data;
}

/* 一个模型下拉项：值一定是能原样传给 --model 的 id，显示用探测器给的名字。
   名字带说明（中转站把几个模型解析成同名、codebuddy 带倍率）时拼在后面。 */
function modelOptionText(item) {
  const label = String(item.label || item.name || item.id || "");
  const note = String(item.note || "");
  // note 已经出现在名字里（中转站把 resolvedModel 当名字）就别再拼一遍
  if (!note || note === item.id || label.includes(note)) return label;
  return `${label} · ${note}`;
}

function fillModelSelect(select, data, current) {
  const detected = String(data.detectedLabel || "");
  select.innerHTML = "";
  const head = document.createElement("option");
  head.value = "";
  head.textContent = detected ? `跟随 CLI 默认（${detected}）` : "跟随 CLI 默认";
  select.append(head);
  for (const item of data.modelOptions || []) {
    const opt = document.createElement("option");
    opt.value = item.id;
    opt.textContent = modelOptionText(item);
    opt.title = item.id === (item.note || "") ? "" : item.id;
    select.append(opt);
  }
  const custom = document.createElement("option");
  custom.value = "__custom__";
  custom.textContent = "自定义…";
  select.append(custom);
  if (current && !(data.modelOptions || []).some((m) => m.id === current)) {
    // 已保存的模型不在探测结果里（换了套餐/中转）也要能看到自己存的是什么
    const keep = document.createElement("option");
    keep.value = current;
    keep.textContent = `${current}（已保存，未在清单里）`;
    select.append(keep);
  }
  select.value = current || "";
}

/* 档位跟模型走：haiku 没有强度、opencode 把强度放在 model#variant 里，
   一律以探测器给这个模型的 efforts 为准；它没给就用该 CLI 的合集。 */
function effortsForModel(data, modelId) {
  const list = (data.modelOptions || []).find((m) => m.id === modelId);
  if (list && Array.isArray(list.efforts) && list.efforts.length) return list.efforts;
  if (list && Array.isArray(list.efforts)) return [];
  return data.efforts || [];
}

async function loadOptions() {
  const bot = currentBot();
  const selModel = $("#selModel");
  const selEffort = $("#selEffort");
  selModel.innerHTML = `<option value="">跟随 CLI 默认</option>`;
  selEffort.innerHTML = `<option value="">默认</option>`;
  $("#customModel").hidden = true;
  $("#customModel").value = "";
  if (!bot) return;

  try {
    const data = await fetchOptions(bot.cliId || "");
    state.options.bot = data;
    fillModelSelect(selModel, data, bot.defaultModel || "");
    fillEfforts(selEffort, effortsForModel(data, bot.defaultModel || ""));
    selEffort.value = bot.defaultEffort || "";
    $("#customModel").hidden = selModel.value !== "__custom__";
    $("#customModelWrap").hidden = selModel.value !== "__custom__";
    if (!data.cli) {
      $("#hint").textContent = "这个 Bot 还没绑 CLI，去「配置」里选一个。";
    } else if (!(data.modelOptions || []).length) {
      $("#hint").textContent = `${data.cli} 的模型清单没探到，可以手填一个模型名。`;
    }
  } catch (err) {
    $("#hint").textContent = `选项读取失败：${err.message}`;
  }
}

/* 强度下拉：填这个模型真实支持的档位，一项都没有就不提供（绝不硬塞 CLI 不认的档） */
function fillEfforts(select, efforts) {
  select.innerHTML = `<option value="">默认</option>`;
  for (const e of efforts || []) {
    const opt = document.createElement("option");
    opt.value = e;
    opt.textContent = e;
    select.append(opt);
  }
}

/* 当前真正要用的模型：选「自定义…」时取输入框里的名字 */
function pickedModel() {
  const value = $("#selModel").value;
  if (value === "__custom__") return $("#customModel").value.trim() || null;
  return value || null;
}

$("#selModel").addEventListener("change", (e) => {
  const custom = e.target.value === "__custom__";
  $("#customModelWrap").hidden = !custom;
  $("#customModel").hidden = !custom;
  if (custom) {
    $("#customModel").focus();
  }
  // 换了模型，档位跟着换：haiku 这类模型压根没有强度档，得清空而不是留在上一档
  const data = state.options.bot || {};
  fillEfforts($("#selEffort"), effortsForModel(data, e.target.value || ""));
});

/* ---------------- 附件 ---------------- */

let pendingAtts = [];
const MAX_ATTACH_BYTES = 10 * 1024 * 1024;

function buildAttachmentPreview(atts) {
  const box = document.createElement("div");
  box.className = "msg-atts";
  for (const a of atts) {
    if (a.kind === "image") {
      const img = document.createElement("img");
      img.src = `/ai/uploads/${a.id}`;
      img.alt = a.name || "图片";
      img.loading = "lazy";
      box.append(img);
    } else {
      const tag = document.createElement("span");
      tag.className = "msg-file";
      tag.textContent = a.name || "文本文件";
      box.append(tag);
    }
  }
  return box;
}

function renderAttachments() {
  const box = $("#attachments");
  box.innerHTML = "";
  box.hidden = pendingAtts.length === 0;
  for (const a of pendingAtts) {
    const chip = document.createElement("span");
    chip.className = "attach-chip";
    chip.title = a.name;
    if (a.kind === "image") {
      const img = document.createElement("img");
      img.src = `/ai/uploads/${a.id}`;
      img.alt = "";
      chip.append(img);
    } else {
      const dot = document.createElement("span");
      dot.className = "attach-dot";
      dot.textContent = "文";
      chip.append(dot);
    }
    const name = document.createElement("span");
    name.className = "attach-name";
    name.textContent = a.name;
    chip.append(name);
    const x = document.createElement("button");
    x.type = "button";
    x.className = "attach-x";
    x.textContent = "×";
    x.title = "移除";
    x.addEventListener("click", () => {
      pendingAtts = pendingAtts.filter((p) => p.id !== a.id);
      renderAttachments();
    });
    chip.append(x);
    box.append(chip);
  }
}

async function uploadFiles(files) {
  const bot = currentBot();
  for (const file of files) {
    if (!file) continue;
    const name =
      file.name ||
      (String(file.type || "").startsWith("image/") ? `截图-${Date.now()}.png` : "attachment.txt");
    if (file.size > MAX_ATTACH_BYTES) {
      $("#hint").textContent = `${name} 超过 10MB，传不了`;
      continue;
    }
    try {
      const res = await fetch(
        `/ai/chat/upload?botId=${encodeURIComponent(bot?.id || "")}&name=${encodeURIComponent(name)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: file,
        }
      );
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.reason || `HTTP ${res.status}`);
      pendingAtts.push({ id: data.id, name: data.name, kind: data.kind, bytes: data.bytes });
      renderAttachments();
      $("#hint").textContent = "";
    } catch (err) {
      $("#hint").textContent = `上传失败：${err.message}`;
    }
  }
}

$("#fileInput").addEventListener("change", async (e) => {
  await uploadFiles(Array.from(e.target.files || []));
  e.target.value = ""; // 清掉，同一个文件还能再选一次
});

// 截图直接 Ctrl+V 贴进来：剪贴板里的图片不会被当文本塞进输入框。
$("#input").addEventListener("paste", (e) => {
  const items = Array.from((e.clipboardData && e.clipboardData.items) || []);
  const files = items
    .filter((item) => item.kind === "file")
    .map((item) => item.getAsFile())
    .filter(Boolean);
  if (!files.length) return;
  e.preventDefault();
  uploadFiles(files);
});

/* ---------------- 会话 ---------------- */

function addMessage(role, text, atts) {
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;

  const avatar = document.createElement("div");
  avatar.className = "msg-avatar";
  avatar.textContent = role === "user" ? "我" : initial(currentBot()?.name);

  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = text || "";
  if (atts && atts.length) bubble.append(buildAttachmentPreview(atts));

  wrap.append(avatar, bubble);
  $("#messages").append(wrap);
  scrollBottom();
  return bubble;
}

async function loadHistory() {
  const bot = currentBot();
  if (!bot) return;
  liveBubble = null;
  try {
    const data = await api(`/ai/sessions?botId=${encodeURIComponent(bot.id)}`);
    const rows = data.messages || [];
    if (!rows.length) {
      $("#messages").innerHTML = `<div class="empty">和 ${bot.name} 的第一句话，从这里开始。</div>`;
      return;
    }
    $("#messages").innerHTML = "";
    for (const row of rows) {
      addMessage(row.role === "user" ? "user" : "assistant", row.text || "", row.attachments || []);
    }
    scrollBottom();
  } catch (err) {
    $("#messages").innerHTML = `<div class="err">读取会话失败：${err.message}</div>`;
  }
}

/* ---------------- SSE ---------------- */

async function readStream(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      for (const line of chunk.split("\n")) {
        if (!line.startsWith("data: ")) continue;
        try {
          onEvent(JSON.parse(line.slice(6)));
        } catch {
          /* 半包/非 JSON 一律跳过 */
        }
      }
    }
  }
}

/* ---------------- 一轮对话 ---------------- */

function setRunning(on) {
  state.running = on;
  $("#btnStop").hidden = !on;
  $("#btnSend").disabled = on;
  $("#input").disabled = on;
}

let statusEl = null;
let liveBubble = null; // 本轮正在写的那条回答气泡：靠变量记住，不靠 DOM 选择器猜
function showStatus(text) {
  if (!statusEl) {
    statusEl = document.createElement("div");
    statusEl.className = "status";
    $("#messages").append(statusEl);
  }
  statusEl.innerHTML = `<span class="dots">${text}</span>`;
  scrollBottom();
}

function hideStatus() {
  if (statusEl) statusEl.remove();
  statusEl = null;
}

function handleEvent(ev) {
  switch (ev.type) {
    case "start":
      showStatus(`已启动 ${ev.cli || ""}`.trim());
      break;
    case "status":
      if (ev.text) showStatus(ev.text);
      break;
    case "delta": {
      hideStatus();
      if (!liveBubble) liveBubble = addMessage("assistant", "");
      liveBubble.textContent += ev.text || "";
      scrollBottom();
      break;
    }
    case "tool": {
      const chip = document.createElement("div");
      chip.className = "tool-chip";
      chip.textContent = `工具 · ${ev.name || ev.tool || "调用"}`;
      $("#messages").append(chip);
      scrollBottom();
      break;
    }
    case "error": {
      hideStatus();
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = ev.reason || "运行失败";
      $("#messages").append(box);
      scrollBottom();
      break;
    }
    case "done": {
      hideStatus();
      if (liveBubble && !liveBubble.textContent.trim() && ev.text) {
        liveBubble.textContent = ev.text;
      }
      liveBubble = null;
      scrollBottom();
      break;
    }
    default:
      break;
  }
}

async function send() {
  const bot = currentBot();
  const input = $("#input");
  const text = input.value.trim();
  if (!bot) return;
  if (!bot.cliId) {
    $("#hint").textContent = "这个 Bot 还没绑 CLI，先去「配置」里选一个。";
    return;
  }
  if (!text && !pendingAtts.length) return;
  if (state.running) return;

  const empty = $("#messages").querySelector(".empty");
  if (empty) empty.remove();

  const atts = pendingAtts.slice();
  addMessage("user", text, atts);
  liveBubble = null;
  input.value = "";
  pendingAtts = [];
  renderAttachments();
  setRunning(true);
  $("#hint").textContent = "";

  const controller = new AbortController();
  state.streamAbort = controller;

  try {
    const res = await fetch("/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        botId: bot.id,
        message: text,
        model: pickedModel(),
        effort: $("#selEffort").value || null,
        attachments: atts.map((a) => a.id),
      }),
      signal: controller.signal,
    });

    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.reason || data.code || `HTTP ${res.status}`);
    }
    await readStream(res, handleEvent);
  } catch (err) {
    if (err.name !== "AbortError") {
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = err.message;
      $("#messages").append(box);
    }
  } finally {
    hideStatus();
    setRunning(false);
    state.streamAbort = null;
  }
}

async function resumeIfRunning() {
  const bot = currentBot();
  if (!bot) return;
  try {
    const live = await api(`/ai/chat/live?botId=${encodeURIComponent(bot.id)}`);
    if (!live.running || !live.chatId) return;
    setRunning(true);
    showStatus("这一轮还在跑，正在接回…");
    const res = await fetch(
      `/ai/chat/stream?chatId=${encodeURIComponent(live.chatId)}&after=${live.lastSeq || 0}`
    );
    await readStream(res, handleEvent);
  } catch {
    /* 接不回就当没在跑 */
  } finally {
    hideStatus();
    setRunning(false);
  }
}

/* ---------------- 配置弹窗 ---------------- */

function fillEditor(bot) {
  state.editingId = bot ? bot.id : null;
  $("#editorTitle").textContent = bot ? "配置 Bot" : "新建 Bot";
  const form = $("#editorForm");
  form.name.value = bot?.name || "";
  form.task.value = bot?.task || "";
  form.defaultModel.value = bot?.defaultModel || "";
  form.level.value = bot?.level || "act";
  form.enabled.checked = bot ? Boolean(bot.enabled) : true;
  $("#btnDelete").hidden = !bot;
  $("#editorNote").textContent = "";

  const cliSelect = $("#edCli");
  cliSelect.innerHTML = `<option value="">（不绑，先只存配置）</option>`;
  for (const cli of state.clis) {
    const opt = document.createElement("option");
    opt.value = cli.id;
    opt.textContent = cli.ok ? `${cli.name} ${cli.version}` : `${cli.name}（不可用）`;
    opt.disabled = !cli.ok;
    cliSelect.append(opt);
  }
  cliSelect.value = bot?.cliId || "";

  // 编辑器里也按真实探测填：之前只读 state.clis 的静态声明，doubao 连强度档位都是空的。
  applyEditorOptions(bot?.cliId || "", bot?.defaultModel || "", bot?.defaultEffort || "");
}

async function applyEditorOptions(cliId, model, effort) {
  const datalist = $("#modelList");
  const effortSelect = $("#edEffort");
  datalist.innerHTML = "";
  fillEfforts(effortSelect, []);
  $("#editorNote").textContent = cliId ? "正在探测这个 CLI 的模型…" : "";
  if (!cliId) return;
  try {
    const data = await fetchOptions(cliId);
    for (const item of data.modelOptions || []) {
      const opt = document.createElement("option");
      opt.value = item.id;
      opt.label = modelOptionText(item);
      datalist.append(opt);
    }
    fillEfforts(effortSelect, effortsForModel(data, model));
    effortSelect.value = effort || "";
    const total = (data.modelOptions || []).length;
    $("#editorNote").textContent = total
      ? `探测到 ${total} 个模型（${data.source === "cli" ? "来自 CLI 实时清单" : "静态声明"}）`
      : "这个 CLI 的模型清单没探到，可以手填模型名";
  } catch (err) {
    $("#editorNote").textContent = `模型探测失败：${err.message}`;
  }
}

function fillEfforts(select, efforts) {
  select.innerHTML = `<option value="">默认</option>`;
  for (const e of efforts) {
    const opt = document.createElement("option");
    opt.value = e;
    opt.textContent = e;
    select.append(opt);
  }
}

$("#edCli").addEventListener("change", (e) => {
  // 换 CLI：模型和强度都跟着这个 CLI 重探，已填的模型名不再适用
  applyEditorOptions(e.target.value || "", "", "");
});

$("#edModel").addEventListener("change", (e) => {
  const cliId = $("#edCli").value || "";
  const data = state.options[cliId];
  if (data) fillEfforts($("#edEffort"), effortsForModel(data, e.target.value || ""));
});

$("#btnNew").addEventListener("click", () => {
  fillEditor(null);
  $("#editor").showModal();
});

$("#btnEdit").addEventListener("click", () => {
  const bot = currentBot();
  if (!bot) return;
  fillEditor(bot);
  $("#editor").showModal();
});

$("#btnCancel").addEventListener("click", () => $("#editor").close());

$("#editorForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = $("#editorForm");
  const payload = {
    name: form.name.value.trim(),
    task: form.task.value.trim(),
    cliId: form.cliId.value || null,
    level: form.level.value,
    defaultModel: form.defaultModel.value.trim(),
    defaultEffort: form.defaultEffort.value,
    enabled: form.enabled.checked,
  };
  if (state.editingId) payload.id = state.editingId;

  try {
    const data = await post("/ai/bots", payload);
    if (!data.ok) throw new Error(data.reason || "保存失败");
    $("#editor").close();
    state.currentId = data.bot.id;
    await loadBots();
    await selectBot(data.bot.id);
  } catch (err) {
    $("#editorNote").textContent = err.message;
  }
});

$("#btnDelete").addEventListener("click", async () => {
  const bot = currentBot();
  if (!bot) return;
  if (!confirm(`删掉「${bot.name}」的配置？它的家目录会留在磁盘上。`)) return;
  try {
    const data = await post("/ai/bots/delete", { botId: bot.id });
    if (!data.ok) throw new Error(data.reason || "删除失败");
    $("#editor").close();
    state.currentId = null;
    await loadBots();
  } catch (err) {
    $("#editorNote").textContent = err.message;
  }
});

/* ---------------- 头部与输入 ---------------- */

$("#selLevel").addEventListener("change", async () => {
  const bot = currentBot();
  if (!bot) return;
  try {
    await post("/ai/bots", { ...bot, level: $("#selLevel").value });
    await loadBots();
  } catch (err) {
    $("#hint").textContent = err.message;
  }
});

$("#btnClear").addEventListener("click", async () => {
  const bot = currentBot();
  if (!bot) return;
  if (!confirm(`清空和「${bot.name}」的对话记录？`)) return;
  try {
    await post("/ai/sessions/clear", { botId: bot.id });
    await selectBot(bot.id);
  } catch (err) {
    $("#hint").textContent = err.message;
  }
});

$("#btnStop").addEventListener("click", async () => {
  const bot = currentBot();
  if (!bot) return;
  try {
    await post("/ai/chat/abort", { botId: bot.id });
  } catch (err) {
    $("#hint").textContent = err.message;
  }
});

$("#composer").addEventListener("submit", (e) => {
  e.preventDefault();
  send();
});

$("#input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    send();
  }
});

$("#btnRescan").addEventListener("click", () => loadClis(true));

/* ---------------- CLI 管理：没装的可以一键装 ---------------- */

function renderCliPanel() {
  const rows = $("#cliRows");
  rows.innerHTML = "";
  const installed = state.clis.filter((c) => c.ok);
  const broken = state.clis.filter((c) => !c.ok);

  for (const cli of installed) {
    const row = document.createElement("div");
    row.className = "cli-row";
    row.innerHTML = `<div class="cli-row-main">
        <div class="cli-row-name">${escapeHtml(cli.name)}</div>
        <div class="cli-row-path" title="${escapeHtml(cli.path)}">${escapeHtml(cli.path)}</div>
      </div>`;
    const pill = document.createElement("span");
    pill.className = "pill";
    pill.textContent = cli.version || "未知版本";
    row.append(pill);
    rows.append(row);
  }

  for (const cli of broken) {
    const row = document.createElement("div");
    row.className = "cli-row";
    row.innerHTML = `<div class="cli-row-main">
        <div class="cli-row-name">${escapeHtml(cli.name)}</div>
        <div class="cli-row-path">装了但用不了：${escapeHtml(cli.reason || "未知原因")}</div>
      </div>`;
    const fix = document.createElement("button");
    fix.className = "btn tiny";
    fix.textContent = "重装";
    fix.addEventListener("click", () => startInstall(cli.id, ""));
    row.append(fix);
    rows.append(row);
  }

  for (const miss of state.missing) {
    const row = document.createElement("div");
    row.className = "cli-row missing";
    const main = document.createElement("div");
    main.className = "cli-row-main";
    main.innerHTML = `<div class="cli-row-name">${escapeHtml(miss.name)}</div>
      <div class="cli-row-path">未检测到${miss.bin && miss.bin.length ? "（可执行名 " + escapeHtml(miss.bin.join(" / ")) + "）" : ""}</div>`;

    const actions = document.createElement("div");
    actions.className = "cli-row-actions";
    let method = (miss.methods[0] || {}).id || "";
    if (miss.methods.length > 1) {
      const sel = document.createElement("select");
      sel.className = "cli-method";
      for (const m of miss.methods) {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        sel.append(opt);
      }
      sel.addEventListener("change", () => {
        method = sel.value;
      });
      actions.append(sel);
    }
    const btn = document.createElement("button");
    btn.className = "btn tiny primary";
    const busy = !!miss.installing || !!state.installing;
    btn.textContent = busy ? "安装中…" : "一键安装";
    btn.disabled = busy;
    btn.addEventListener("click", () => startInstall(miss.id, method));
    actions.append(btn);

    row.append(main, actions);
    rows.append(row);
  }

  const npmHint = state.hasNpm ? "" : " 本机没有 npm，npm 类安装会失败，先装 Node.js。";
  $("#cliPanelNote").textContent =
    `已装 ${installed.length} 个` +
    (state.missing.length ? `，可一键装 ${state.missing.length} 个。` : "，没有待安装项。") +
    npmHint;
}

async function startInstall(cliId, method) {
  if (state.installing) return;
  const log = $("#installLog");
  const body = $("#installLogBody");
  log.hidden = false;
  body.textContent = `准备安装 ${cliId}…`;
  $("#installLogTitle").textContent = `${cliId} · 准备中`;
  try {
    const job = await post(`/ai/cli/${encodeURIComponent(cliId)}/install`, { method });
    state.installing = job.id;
    renderCliPanel();
    await pollInstall(job);
  } catch (err) {
    body.textContent = `安装起不来：${err.message}`;
    $("#installLogTitle").textContent = `${cliId} · 失败`;
  } finally {
    state.installing = null;
    renderCliPanel();
  }
}

async function pollInstall(job) {
  const body = $("#installLogBody");
  const title = $("#installLogTitle");
  let lastCount = 0;
  for (;;) {
    let cur = job;
    try {
      cur = await api(`/ai/cli/install/${job.id}?tail=400`);
    } catch (err) {
      title.textContent = `${job.cliId} · 读取进度失败`;
      body.textContent += `\n[错误] ${err.message}`;
      return;
    }
    if (cur.lineCount !== lastCount) {
      body.textContent = cur.lines.join("\n");
      body.scrollTop = body.scrollHeight;
      lastCount = cur.lineCount;
    }
    title.textContent =
      `${job.cliId} · ` +
      (cur.state === "running" ? "安装中" : cur.state === "ok" ? "安装成功" : "安装失败");
    if (cur.state !== "running") {
      if (cur.state === "ok") {
        // 装完立刻重扫：新 CLI 会出现在左侧计数和 Bot 配置的下拉里。
        // 稍等一下——npm 刚写完的 .cmd 有时还被文件系统占着，扫早了会漏。
        await new Promise((r) => setTimeout(r, 1200));
        await loadClis(true);
      } else if (cur.error) {
        body.textContent += `\n\n[错误] ${cur.error}`;
      }
      return cur;
    }
    await new Promise((r) => setTimeout(r, 900));
  }
}

$("#btnCliPanel").addEventListener("click", async () => {
  $("#cliPanel").showModal();
  renderCliPanel();
  await loadClis();
  renderCliPanel();
});
$("#btnCliPanelClose").addEventListener("click", () => $("#cliPanel").close());
$("#btnCliRescan").addEventListener("click", async () => {
  $("#cliPanelNote").textContent = "正在重新检测…";
  await loadClis(true);
  renderCliPanel();
});
$("#btnInstallHide").addEventListener("click", () => {
  $("#installLog").hidden = true;
});

/* ---------------- 启动 ---------------- */

(async function boot() {
  await loadClis();
  await loadBots();
  if (!state.bots.length) {
    renderHead();
  }
})();
/* ---------------- 任务板 ---------------- */

function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const taskState = { list: [], open: new Set(), details: {}, tab: "chat", timer: null };

function switchTab(name) {
  taskState.tab = name;
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
  document.querySelectorAll(".tab").forEach((el) => {
    el.classList.toggle("active", el.dataset.tab === name);
  });
  const chatPane = $("#chatPane");
  const taskPane = $("#taskPane");
  chatPane.hidden = name !== "chat";
  taskPane.hidden = name !== "tasks";
  document.querySelector(".head-tools").hidden = name !== "chat";
  document.querySelector(".task-tools").hidden = name !== "tasks";
  if (name === "tasks") {
    loadTasks();
    if (!taskState.timer) taskState.timer = setInterval(loadTasks, 4000);
  } else if (taskState.timer) {
    clearInterval(taskState.timer);
    taskState.timer = null;
  }
}

document.querySelectorAll(".tab").forEach((el) => {
  el.addEventListener("click", () => switchTab(el.dataset.tab));
});

const STAGE_TEXT = {
  queued: "排队",
  running: "执行中",
  waiting: "等子任务",
  aggregating: "待汇总",
  review: "待复核",
  done: "完成",
};
const STATUS_TEXT = { active: "", blocked: "卡住", done: "", canceled: "已取消" };
const MSG_TEXT = {
  worker_done: "汇报",
  escalation: "上报",
  question: "提问",
  answer: "回答",
  status: "状态",
};

function ago(iso) {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const sec = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (sec < 60) return `${sec} 秒前`;
  if (sec < 3600) return `${Math.round(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.round(sec / 3600)} 小时前`;
  return `${Math.round(sec / 86400)} 天前`;
}

async function loadTasks() {
  try {
    const data = await api("/ai/tasks");
    taskState.list = data.tasks || [];
    renderTasks(data.counts || {});
  } catch (err) {
    $("#taskList").innerHTML = `<div class="err">读取任务失败：${err.message}</div>`;
  }
}

function countAll(nodes, pred) {
  let n = 0;
  for (const node of nodes) {
    if (pred(node)) n += 1;
    n += countAll(node.children || [], pred);
  }
  return n;
}

function renderTasks(counts) {
  const list = $("#taskList");
  const nodes = taskState.list;
  if (!nodes.length) {
    list.innerHTML = `<div class="empty">还没有任务。点右上角「+ 新任务」派一件活出去。</div>`;
    $("#taskCounts").textContent = "";
    $("#taskBadge").hidden = true;
    return;
  }
  list.innerHTML = "";
  const flat = [];
  for (const node of nodes) walk(node, 0);
  function walk(node, depth) {
    flat.push([node, depth]);
    for (const kid of node.children || []) walk(kid, depth + 1);
  }
  for (const [node, depth] of flat) list.append(taskCard(node, depth));

  const review = countAll(nodes, (n) => n.stage === "review");
  $("#taskCounts").innerHTML =
    `共 <b>${counts.active ?? 0}</b> 进行 · 待复核 <b>${review}</b> · 完成 <b>${counts.done ?? 0}</b> · ` +
    `卡住 <b>${counts.blocked ?? 0}</b>`;
  const badge = $("#taskBadge");
  badge.hidden = review === 0;
  badge.textContent = review;
}

function taskCard(node, depth) {
  const card = document.createElement("div");
  card.className = `task-card depth-${Math.min(depth, 2)}`;

  const head = document.createElement("div");
  head.className = "task-head";

  const stage = document.createElement("span");
  stage.className = `chip ${node.stage}`;
  stage.textContent = STAGE_TEXT[node.stage] || node.stage;
  head.append(stage);

  // 执行状态：谁在跑、跑第几次、心跳多久前。这一格就是"全程跟踪"的眼睛。
  if (node.dispatch) {
    const d = node.dispatch;
    const info = document.createElement("span");
    info.className = "chip";
    const live = d.status === "working";
    const beat = live ? ago(d.heartbeat_at) : "";
    info.innerHTML =
      `<span class="dot ${d.status}"></span>` +
      `${live ? "在跑" : d.status === "succeeded" ? "已收尾" : d.status === "failed" ? "失败" : "已停"}` +
      ` · 第 ${node.attempts || 1} 次` +
      (beat ? ` · 心跳 ${escapeHtml(beat)}` : "");
    info.title = d.worktree ? `工作区：${d.worktree}` : "";
    head.append(info);
  }

  // 有等人拍板的问题：必须一眼看到，否则任务就静静停在 waiting。
  if ((node.pendingQuestions || []).length) {
    const q = document.createElement("span");
    q.className = "chip";
    q.style.background = "#3b2a55";
    q.style.color = "#d6c4ff";
    q.textContent = `待回答 ${node.pendingQuestions.length}`;
    head.append(q);
  }

  // 只在「卡住 / 已取消」时贴状态，其它情况 stage 已经说清了
  if (node.status === "blocked" || node.status === "canceled") {
    const st = document.createElement("span");
    st.className = `chip ${node.status}`;
    st.textContent = STATUS_TEXT[node.status];
    st.title = node.blocked_note || "";
    head.append(st);
  }

  const title = document.createElement("div");
  title.className = "task-title";
  title.textContent = `${node.id} ${node.title}`;
  head.append(title);

  const goal = document.createElement("div");
  goal.className = "task-goal";
  goal.textContent = node.goal;
  head.append(goal);

  const who = document.createElement("span");
  who.className = "chip";
  who.textContent = node.bot_name || node.bot_id;
  head.append(who);

  card.append(head);

  const body = document.createElement("div");
  body.className = "task-body";
  body.hidden = !taskState.open.has(node.id);
  card.append(body);
  if (taskState.open.has(node.id)) fillBody(body, node);

  head.addEventListener("click", async () => {
    if (taskState.open.has(node.id)) {
      taskState.open.delete(node.id);
      body.hidden = true;
      return;
    }
    taskState.open.add(node.id);
    body.hidden = false;
    await fillBody(body, node);
  });

  return card;
}

async function fillBody(body, node) {
  body.innerHTML = `<h4>目标</h4><pre>${escapeHtml(node.goal)}</pre>`;

  if (node.workspace) {
    body.insertAdjacentHTML(
      "beforeend",
      `<h4>工作区</h4><pre>${escapeHtml(node.workspace)}</pre>`
    );
  }
  if ((node.deps || []).length) {
    body.insertAdjacentHTML(
      "beforeend",
      `<h4>依赖</h4><pre>${escapeHtml(node.deps.join("、"))}</pre>`
    );
  }
  if (node.blocked_note) {
    body.insertAdjacentHTML(
      "beforeend",
      `<h4>卡住原因（${escapeHtml(node.blocked_code || "")}）</h4><pre>${escapeHtml(node.blocked_note)}</pre>`
    );
  }

  // 结构化汇报：父任务 prompt 里拿到的就是这段摘要，人也看到同一份。
  if (node.result && node.result.summary) {
    const r = node.result;
    const meta = [r.outcome, r.provenance, r.branch ? `分支 ${r.branch}` : ""]
      .filter(Boolean)
      .join(" · ");
    body.insertAdjacentHTML(
      "beforeend",
      `<h4>这一轮的结论${meta ? "（" + escapeHtml(meta) + "）" : ""}</h4>` +
        `<pre>${escapeHtml(r.summary)}</pre>`
    );
  }

  // 提问：等人拍板。答了会自动接着跑，不需要重新派活。
  for (const q of node.pendingQuestions || []) {
    const box = document.createElement("div");
    box.className = "task-question";
    box.innerHTML =
      `<h4>需要你拍板</h4>` +
      `<div class="body">${escapeHtml(q.question)}</div>` +
      ((q.options || []).length
        ? `<div class="body" style="color:#8f8fb0">选项：${escapeHtml(q.options.join(" / "))}</div>`
        : "");
    const row = document.createElement("div");
    row.className = "row";
    const input = document.createElement("input");
    input.placeholder = "写下你的决定，回车提交";
    const btn = document.createElement("button");
    btn.className = "btn primary";
    btn.textContent = "回答";
    const submit = () => {
      const text = input.value.trim();
      if (!text) return;
      taskAction("/ai/tasks/answer", { questionId: q.id, answer: text });
    };
    btn.addEventListener("click", submit);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        submit();
      }
    });
    row.append(input, btn);
    box.append(row);
    body.append(box);
  }

  // 消息流水：worker 的汇报、上报、提问都在这里，协调者看的就是这些。
  try {
    const data = await api(`/ai/tasks/messages?taskId=${encodeURIComponent(node.id)}&limit=20`);
    const msgs = data.messages || [];
    if (msgs.length) {
      const wrap = document.createElement("div");
      wrap.innerHTML = "<h4>消息</h4>";
      for (const m of msgs.slice(-10)) {
        const item = document.createElement("div");
        item.className = "task-msg";
        item.innerHTML =
          `<div class="meta">${escapeHtml(MSG_TEXT[m.type] || m.type)} · ` +
          `${escapeHtml(m.from_ref)} → ${escapeHtml(m.to_ref || "-")} · ` +
          `${escapeHtml(ago(m.created_at))}</div>` +
          (m.subject ? `<div><b>${escapeHtml(m.subject)}</b></div>` : "") +
          (m.body ? `<div class="body">${escapeHtml(m.body)}</div>` : "");
        wrap.append(item);
      }
      body.append(wrap);
    }
  } catch (err) {
    body.insertAdjacentHTML("beforeend", `<div class="err">读消息失败：${escapeHtml(err.message)}</div>`);
  }

  // 子任务：各自的结论在父任务这一屏就能看完，不用一个个点进去。
  const kids = node.children || [];
  if (kids.length) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `<h4>子任务（${kids.length}）</h4>`;
    for (const kid of kids) {
      const item = document.createElement("div");
      item.className = "task-msg";
      const summary = (kid.result && kid.result.summary) || "（还没有结果）";
      item.innerHTML =
        `<div class="meta">${escapeHtml(kid.id)} · ${escapeHtml(STAGE_TEXT[kid.stage] || kid.stage)}` +
        `${kid.bot_name ? " · " + escapeHtml(kid.bot_name) : ""}</div>` +
        `<div><b>${escapeHtml(kid.title)}</b></div>` +
        `<div class="body">${escapeHtml(summary)}</div>`;
      wrap.append(item);
    }
    body.append(wrap);
  }

  const actions = document.createElement("div");
  actions.className = "task-actions";

  const add = (label, cls, handler) => {
    const btn = document.createElement("button");
    btn.className = `btn ${cls}`;
    btn.textContent = label;
    btn.addEventListener("click", handler);
    actions.append(btn);
  };

  if (node.stage === "queued" || node.stage === "aggregating" || node.status === "blocked") {
    add("开跑", "primary", () => taskAction("/ai/tasks/run", { taskId: node.id }));
  }
  if (node.stage === "review") {
    add("完成", "primary", () => taskAction("/ai/tasks/finish", { taskId: node.id }));
    add("打回重做", "ghost", () => {
      const note = prompt("打回的意见（会进下一轮 prompt）：", "");
      if (note === null) return;
      taskAction("/ai/tasks/send-back", { taskId: node.id, note });
    });
  }
  if (node.stage !== "done" && node.status !== "canceled") {
    add("取消", "danger ghost", () => taskAction("/ai/tasks/cancel", { taskId: node.id }));
  }
  if (node.workspace) {
    add("清理隔离目录", "ghost", () => {
      if (!confirm("删掉这个任务的隔离目录？分支会保留，里面是这次执行的提交。")) return;
      taskAction("/ai/tasks/worktree", { taskId: node.id });
    });
  }
  body.append(actions);

  try {
    const detail = await api(`/ai/tasks/detail?taskId=${encodeURIComponent(node.id)}`);
    if (detail.steps?.length) {
      const ul = document.createElement("div");
      ul.className = "task-steps";
      ul.innerHTML =
        "<h4>步骤</h4>" +
        detail.steps
          .map((s) => `#${s.seq} ${s.name || "turn"} · ${s.status} · ${s.bot_id || "-"}`)
          .join("<br>");
      body.insertBefore(ul, actions);
    }
    const latest = (detail.artifacts || []).slice(-1)[0];
    if (latest) {
      const art = await api(`/ai/tasks/artifact?sha=${encodeURIComponent(latest.sha256)}`);
      const text = (art.data && art.data.text) || "";
      const box = document.createElement("div");
      box.innerHTML = `<h4>本轮终稿</h4><pre>${escapeHtml(text)}</pre>`;
      body.insertBefore(box, actions);
    }
  } catch (err) {
    body.insertAdjacentHTML("beforeend", `<div class="err">读结果失败：${escapeHtml(err.message)}</div>`);
  }
}

async function taskAction(path, payload) {
  try {
    const data = await post(path, payload);
    if (!data.ok) throw new Error(data.reason || "操作失败");
    await loadTasks();
  } catch (err) {
    alert(err.message);
  }
}


/* 新任务弹窗 */

$("#btnNewTask").addEventListener("click", () => {
  const select = $("#taskBot");
  select.innerHTML = "";
  const usable = state.bots.filter((b) => b.cliId);
  for (const bot of usable) {
    const opt = document.createElement("option");
    opt.value = bot.id;
    opt.textContent = `${bot.name}（${bot.cliId}）`;
    select.append(opt);
  }
  if (state.currentId && usable.some((b) => b.id === state.currentId)) {
    select.value = state.currentId;
  }
  $("#taskNote").textContent = usable.length ? "" : "还没有绑了 CLI 的 Bot，先去建一个。";
  $("#taskEditor").showModal();
});

$("#btnTaskCancel").addEventListener("click", () => $("#taskEditor").close());

$("#taskForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = $("#taskForm");
  try {
    const data = await post("/ai/tasks", {
      botId: form.botId.value,
      title: form.title.value.trim(),
      goal: form.goal.value.trim(),
      workspace: (form.workspace.value || "").trim(),
      autoRun: form.autoRun.checked,
    });
    if (!data.ok) throw new Error(data.reason || "派活失败");
    $("#taskEditor").close();
    form.title.value = "";
    form.goal.value = "";
    form.workspace.value = "";
    await loadTasks();
  } catch (err) {
    $("#taskNote").textContent = err.message;
  }
});

$("#btnTaskRefresh").addEventListener("click", () => loadTasks());

/* 直接以 #tasks 打开时落在任务板 */
if (location.hash === "#tasks") switchTab("tasks");
window.addEventListener("hashchange", () => {
  const name = location.hash === "#tasks" ? "tasks" : "chat";
  if (name !== taskState.tab) switchTab(name);
});


