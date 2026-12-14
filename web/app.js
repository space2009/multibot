/* 多 Bot 协作系统 · 前端
   两栏：左侧 Bot 列表（新建/配置/删除），右侧对话 + 任务板。
   数据只有三处：/ai/bots、/ai/agent-options、/ai/* 对话流。 */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.prototype.slice.call(document.querySelectorAll(sel));

const state = {
  bots: [],
  groups: [],
  clis: [],
  missing: [],
  hasNpm: true,
  installing: null,
  currentId: null,
  // 群聊选中时 currentId 为 null、currentGroupId 有值：两种会话互斥。
  currentGroupId: null,
  editingGroupId: null,
  running: false,
  // 是否黏底跟随：用户往上翻阅读就暂停，期间新消息不抢滚动位置，
  // 底部浮出圆形 ↓ 按钮，点回最新再恢复跟随。
  followLatest: true,
  streamAbort: null,
  editingId: null,
  menuBotId: null,
  history: [],
  // 按 cliId 缓存探测器结果：模型清单要 spawn 一次 CLI，不能每敲一下就探
  options: {},
  optionsAt: {},
};

/* ---------------- 弹簧曲线 ---------------- */

/* 阻尼弹簧多点采样成 linear()：真过冲、真回落，比 cubic-bezier 的"冲一下再停"像弹簧 */
function springCurve(k, c, dur, n) {
  const dt = dur / 1000 / n;
  const sub = 12;
  let x = 0;
  let v = 0;
  const out = [];
  for (let i = 0; i <= n; i++) {
    out.push(x);
    for (let s = 0; s < sub; s++) {
      // 目标为 1：ẍ = k(1-x) - cẋ，从静止起步才有真实过冲
      const a = k * (1 - x) - c * v;
      v += a * dt / sub;
      x += v * dt / sub;
    }
  }
  // 末点钉到 1：否则过渡结束瞬间会从 1.01x 弹回位，看得见一下「顿」
  out[out.length - 1] = 1;
  const seg = 100 / n;
  return (
    "linear(" +
    out.map((p, i) => `${+p.toFixed(4)} ${+(i * seg).toFixed(2)}%`).join(",") +
    ")"
  );
}
try {
  document.documentElement.style.setProperty("--e-spring", springCurve(190, 21, 460, 44));
} catch {
  /* 不支持 linear() 就保留 cubic-bezier 兜底 */
}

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

function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// 一个 Bot 一种颜色：按它在 Bot 列表里的位置取色板，10 个播完才循环。
const AV_COLORS = 10;

function botAvatarClass(bot) {
  const i = state.bots.findIndex((b) => b.id === bot?.id);
  return "av-" + ((Math.max(i, 0) % AV_COLORS) + 1);
}

// 距底部不超过这个距离算贴底跟随；翻上去超过它就暂停，不把人拽回去。
const SCROLL_FOLLOW_GAP = 48;

function messageBox() {
  return $("#messages");
}

function scrollBottom() {
  // 翻上去阅读期间，新消息 / 流式增量都不抢滚动位置。
  if (!state.followLatest) return;
  const box = messageBox();
  box.scrollTop = box.scrollHeight;
}

function atBottom() {
  const box = messageBox();
  const gap = box.scrollHeight - box.scrollTop - box.clientHeight;
  return gap <= SCROLL_FOLLOW_GAP;
}

function updateJumpLatest() {
  const btn = $("#jumpLatest");
  if (!btn) return;
  const hasMsg = messageBox().querySelector(".msg") !== null;
  btn.hidden = !hasMsg || state.followLatest;
}

function jumpToLatest() {
  const box = messageBox();
  box.scrollTop = box.scrollHeight;
  state.followLatest = true;
  updateJumpLatest();
}

function onMessagesScroll() {
  state.followLatest = atBottom();
  updateJumpLatest();
}

const EMPTY_ICON = `<svg width="26" height="26" viewBox="0 0 26 26" fill="none">
  <circle cx="8" cy="9" r="3" stroke="currentColor" stroke-width="1.2"/>
  <circle cx="18" cy="9" r="3" stroke="currentColor" stroke-width="1.2"/>
  <circle cx="13" cy="18" r="3" stroke="currentColor" stroke-width="1.2"/>
  <path d="M10.4 11.2l1.8 4.2M15.6 11.2l-1.8 4.2" stroke="currentColor" stroke-width="1.1" stroke-linecap="round"/>
</svg>`;

function emptyBlock(text) {
  return `<div class="empty">${EMPTY_ICON}<span>${escapeHtml(text)}</span></div>`;
}

/* ---------------- toast ---------------- */

const toastEl = $("#toast");
let toastTimer = null;

function hideToast() {
  toastEl.classList.remove("show");
}

function toast(msg, action) {
  toastEl.textContent = "";
  const span = document.createElement("span");
  span.textContent = msg;
  toastEl.append(span);
  if (action) {
    const btn = document.createElement("button");
    btn.textContent = action.label;
    btn.addEventListener("click", () => {
      action.fn();
      hideToast();
    });
    toastEl.append(btn);
  }
  toastEl.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(hideToast, action ? 5200 : 2200);
}

/* ---------------- 浮层定位 ---------------- */

let openPop = null;
let popOpenAt = 0;

function showPop(pop, anchor, side) {
  if (openPop && openPop !== pop) openPop.classList.remove("show");
  pop.dataset.side = side || "below";
  pop.classList.add("show");
  popOpenAt = Date.now();

  const r = pop.getBoundingClientRect();
  const ar = anchor.getBoundingClientRect ? anchor.getBoundingClientRect() : anchor;
  const pad = 10;
  let left = ar.left;
  let top = pop.dataset.side === "above" ? ar.top - r.height - 7 : ar.bottom + 7;

  if (left + r.width > innerWidth - pad) left = ar.right - r.width;
  left = Math.max(pad, Math.min(left, innerWidth - r.width - pad));
  if (top < pad) top = ar.bottom + 7;
  if (top + r.height > innerHeight - pad) top = ar.top - r.height - 7;

  pop.style.left = left + "px";
  pop.style.top = top + "px";
  pop.style.setProperty("--ox", ar.left + ar.width / 2 - left + "px");
  openPop = pop;
}

function hidePop() {
  if (openPop) {
    openPop.classList.remove("show");
    openPop = null;
  }
  $$(".chip.open").forEach((el) => el.classList.remove("open"));
}

function pointAnchor(x, y) {
  return { left: x, right: x, top: y, bottom: y, width: 0, height: 0 };
}

document.addEventListener(
  "mousedown",
  (e) => {
    if (Date.now() - popOpenAt < 240) return;
    if (!openPop) return;
    if (openPop.contains(e.target)) return;
    if (e.target.closest(".chip") || e.target.closest(".bot-more")) return;
    hidePop();
  },
  true
);

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  hidePop();
  const dlg = document.querySelector("dialog[open]");
  if (dlg) closeDlg(dlg);
});

/* ---------------- 弹窗进出场 ---------------- */

function openDlg(dlg) {
  if (!dlg || dlg.open) return;
  dlg.classList.remove("closing");
  dlg.showModal();
}

function closeDlg(dlg) {
  if (!dlg || !dlg.open) return;
  dlg.classList.add("closing");
  setTimeout(() => {
    dlg.classList.remove("closing");
    if (dlg.open) dlg.close();
  }, 180);
}

$$("dialog.editor").forEach((dlg) => {
  dlg.addEventListener("cancel", (e) => {
    e.preventDefault();
    closeDlg(dlg);
  });
  // 点遮罩关闭：dialog 本体之外的点击落在 dialog 元素上
  dlg.addEventListener("click", (e) => {
    if (e.target === dlg) closeDlg(dlg);
  });
  dlg.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeDlg(dlg));
  });
});

/* ---------------- 通用确认 ---------------- */

const confirmDialog = $("#confirmDialog");
let confirmHandler = null;

function askConfirm({ title, text, box, okLabel, danger = true }, onOk) {
  $("#confirmTitle").textContent = title || "确认";
  $("#confirmText").innerHTML = text || "";
  const boxEl = $("#confirmBox");
  if (box) {
    boxEl.textContent = box;
    boxEl.hidden = false;
  } else {
    boxEl.hidden = true;
    boxEl.textContent = "";
  }
  const ok = $("#confirmOk");
  ok.textContent = okLabel || "确定";
  ok.className = "btn " + (danger ? "danger" : "primary");
  confirmHandler = onOk || null;
  openDlg(confirmDialog);
  setTimeout(() => ok.focus(), 90);
}

$("#confirmCancel").addEventListener("click", () => closeDlg(confirmDialog));
$("#confirmOk").addEventListener("click", async () => {
  const fn = confirmHandler;
  confirmHandler = null;
  closeDlg(confirmDialog);
  if (fn) await fn();
});

/* ---------------- 主题 ---------------- */

const THEME_KEY = "multibot-theme";
const savedTheme = localStorage.getItem(THEME_KEY);
if (savedTheme === "dark" || savedTheme === "light") {
  document.documentElement.dataset.theme = savedTheme;
}

$("#btnTheme").addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme === "dark";
  const next = dark ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  localStorage.setItem(THEME_KEY, next);
  toast(dark ? "浅色" : "深色");
});

/* ---------------- Bot 列表 ---------------- */

async function loadClis(force = false) {
  const el = $("#cliSummary");
  const pip = $("#cliPip");
  try {
    const data = await api(force ? "/ai/cli/scan" : "/ai/cli", {
      method: force ? "POST" : "GET",
    });
    state.clis = data.clis || [];
    state.missing = data.missing || [];
    state.hasNpm = !!data.hasNpm;
    const ok = state.clis.filter((c) => c.ok);
    const missing = state.missing;
    el.textContent = ok.length
      ? `CLI ${ok.length} 就绪` + (missing.length ? ` · ${missing.length} 可装` : "")
      : missing.length
        ? `无可用 CLI · ${missing.length} 可装`
        : "没有探测到可用的 CLI";
    el.title = [
      ...state.clis.map((c) => `${c.id} ${c.ok ? c.version : "不可用：" + (c.reason || "")}`),
      ...missing.map((m) => `${m.id} 未安装（可一键装）`),
    ].join("\n");
    pip.className = ok.length ? "pip" : "pip warn";
    if ($("#cliPanel").open) renderCliPanel();
  } catch (err) {
    el.textContent = `CLI 探测失败：${err.message}`;
    pip.className = "pip warn";
  }
}

async function loadBots() {
  const data = await api("/ai/bots");
  state.bots = data.bots || [];
  renderBots();

  if (!state.bots.length) {
    state.currentId = null;
    renderHead();
    $("#messages").innerHTML = emptyBlock("还没有 Bot，点左上角 + 新建一个。");
    return;
  }
  const stillThere = state.bots.some((b) => b.id === state.currentId);
  // 正在看群聊时不要被"重载 Bot 列表"踢回某个 Bot。
  if (!stillThere && !currentGroup()) await selectBot(state.bots[0].id);
}

function renderBots() {
  const list = $("#botList");
  list.innerHTML = "";
  $("#botCount").textContent = state.bots.length;

  for (const bot of state.bots) {
    const li = document.createElement("li");
    li.className = "bot" + (bot.id === state.currentId ? " active" : "") + (bot.enabled ? "" : " off");
    li.dataset.id = bot.id;
    li.title = bot.name;

    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot.name);

    const txt = document.createElement("span");
    txt.className = "bot-txt";
    const name = document.createElement("span");
    name.className = "bot-n";
    name.textContent = bot.name;
    const meta = document.createElement("span");
    meta.className = "bot-s";
    const parts = [bot.cliId || "未绑 CLI", bot.level === "act" ? "执行" : "只读"];
    if (!bot.enabled) parts.push("停用");
    if (bot.id === state.currentId && state.running) parts.push("运行中");
    meta.textContent = parts.join(" · ");
    txt.append(name, meta);

    const more = document.createElement("button");
    more.className = "bot-more";
    more.title = "配置";
    more.innerHTML = `<svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor"><circle cx="2.6" cy="7" r="1.15"/><circle cx="7" cy="7" r="1.15"/><circle cx="11.4" cy="7" r="1.15"/></svg>`;

    li.append(av, txt, more);

    li.addEventListener("click", (e) => {
      if (e.target.closest(".bot-more")) return;
      selectBot(bot.id);
    });

    li.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      state.menuBotId = bot.id;
      selectBot(bot.id);
      showPop($("#botMenu"), pointAnchor(e.clientX, e.clientY));
    });

    more.addEventListener("click", (e) => {
      e.stopPropagation();
      e.preventDefault();
      state.menuBotId = bot.id;
      const same = openPop === $("#botMenu") && Date.now() - popOpenAt > 240;
      if (same) {
        hidePop();
        return;
      }
      showPop($("#botMenu"), more);
    });

    list.append(li);
  }
  renderGroups();
}

/* ---------------- 群聊 ---------------- */

function currentGroup() {
  return state.groups.find((g) => g.id === state.currentGroupId) || null;
}

function botByName(name) {
  return state.bots.find((b) => b.name === name) || null;
}

function memberNames(group) {
  const names = (group?.members || [])
    .map((id) => (state.bots.find((b) => b.id === id) || {}).name)
    .filter(Boolean);
  return names.join("、");
}

function renderGroups() {
  const list = $("#groupList");
  if (!list) return;
  list.innerHTML = "";
  $("#groupCount").textContent = state.groups.length;

  for (const group of state.groups) {
    const li = document.createElement("li");
    li.className = "bot" + (group.id === state.currentGroupId ? " active" : "");
    li.dataset.id = group.id;
    li.title = group.name;

    const av = document.createElement("span");
    av.className = "av grp-av";
    av.innerHTML =
      '<svg width="14" height="14" viewBox="0 0 14 14" fill="none">' +
      '<circle cx="4.6" cy="5.2" r="1.9" stroke="currentColor" stroke-width="1.3"/>' +
      '<circle cx="9.4" cy="5.2" r="1.9" stroke="currentColor" stroke-width="1.3"/>' +
      '<path d="M2.2 11.4c.5-1.7 1.9-2.6 4-2.6M11.8 11.4c-.5-1.7-1.9-2.6-4-2.6" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>';

    const txt = document.createElement("span");
    txt.className = "bot-txt";
    const name = document.createElement("span");
    name.className = "bot-n";
    name.textContent = group.name;
    const meta = document.createElement("span");
    meta.className = "bot-s";
    const parts = [memberNames(group) || "没有成员"];
    if (group.id === state.currentGroupId && state.running) parts.push("运行中");
    meta.textContent = parts.join(" · ");
    txt.append(name, meta);

    const more = document.createElement("button");
    more.className = "bot-more";
    more.title = "群设置";
    more.innerHTML =
      '<svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor">' +
      '<circle cx="2.6" cy="7" r="1.15"/><circle cx="7" cy="7" r="1.15"/><circle cx="11.4" cy="7" r="1.15"/></svg>';

    li.append(av, txt, more);

    li.addEventListener("click", (e) => {
      if (e.target.closest(".bot-more")) return;
      selectGroup(group.id);
    });
    li.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      state.menuBotId = null;
      state.menuGroupId = group.id;
      selectGroup(group.id);
      showPop($("#groupMenu"), pointAnchor(e.clientX, e.clientY));
    });
    more.addEventListener("click", (e) => {
      e.stopPropagation();
      e.preventDefault();
      state.menuGroupId = group.id;
      const same = openPop === $("#groupMenu") && Date.now() - popOpenAt > 240;
      if (same) {
        hidePop();
        return;
      }
      showPop($("#groupMenu"), more);
    });

    list.append(li);
  }
}

async function loadGroups() {
  try {
    const data = await api("/ai/groups");
    state.groups = data.groups || [];
  } catch {
    state.groups = [];
  }
  renderGroups();
}

async function selectGroup(groupId) {
  state.currentGroupId = groupId;
  state.currentId = null;
  // 和切 Bot 一样：旧的流式气泡、状态条、历史、运行标记全部丢掉，避免串台。
  liveBubble = null;
  hideStatus();
  state.history = [];
  setRunning(false);
  renderBots();
  renderHead();
  $("#messages").innerHTML = "";
  state.followLatest = true;
  updateJumpLatest();
  capState.list = [];
  syncCapTab();
  await loadGroupMessages();
  await resumeGroupIfRunning();
}

async function loadGroupMessages() {
  const group = currentGroup();
  if (!group) return;
  const gid = group.id;
  liveBubble = null;
  try {
    const data = await api(`/ai/groups/messages?groupId=${encodeURIComponent(gid)}`);
    if (state.currentGroupId !== gid) return;
    const rows = data.messages || [];
    state.history = rows.map((row) => ({
      role: row.role,
      text: row.text,
      author: row.author,
    }));
    if (!rows.length) {
      $("#messages").innerHTML = emptyBlock(`「${group.name}」还没开过口，先抛个话题。`);
      updateJumpLatest();
      return;
    }
    $("#messages").innerHTML = "";
    for (const row of rows) {
      if (row.role === "user") {
        addMessage("user", row.text || "");
        continue;
      }
      const who =
        botByName(row.author) ||
        (row.author ? { id: row.botId || "", name: row.author } : null);
      addMessage("assistant", row.text || "", null, who);
    }
    scrollBottom();
    updateJumpLatest();
  } catch (err) {
    if (state.currentGroupId !== gid) return;
    $("#messages").innerHTML = `<div class="err">读取群记录失败：${err.message}</div>`;
  }
}

async function selectBot(botId) {
  state.currentId = botId;
  state.currentGroupId = null;
  // 切换先丢掉上一个 Bot 本轮留在前端的临时视图态：在写的回答气泡、状态条、
  // 历史数组和运行标记。否则上一个 Bot 未完成的历史请求 / 流式回调回来时，
  // 会写进新 Bot 的消息区（串台）。
  liveBubble = null;
  hideStatus();
  state.history = [];
  setRunning(false);
  renderBots();
  renderHead();
  $("#messages").innerHTML = "";
  // 换 Bot 重新贴底跟随，先藏回最新按钮。
  state.followLatest = true;
  updateJumpLatest();
  await Promise.all([loadOptions(), loadHistory(), resumeIfRunning(), loadCaps()]);
}

function currentBot() {
  return state.bots.find((b) => b.id === state.currentId) || null;
}

function menuBot() {
  return state.bots.find((b) => b.id === state.menuBotId) || null;
}

function renderHead() {
  const group = currentGroup();
  const bot = currentBot();
  const input = $("#input");
  // 群聊里没有"某一个 Bot 的模型/档位"，这一排 chip 收起来。
  const hideChips = Boolean(group);
  for (const id of ["#modelBtn", "#effortBtn", "#levelBtn"]) $(id).hidden = hideChips;

  if (group) {
    $("#whoName").textContent = group.name;
    $("#whoRole").textContent = "群聊 · " + (memberNames(group) || "没有成员");
    input.placeholder = `给「${group.name}」说点什么，@ 指定谁来答…`;
    syncChips();
    return;
  }
  if (!bot) {
    $("#whoName").textContent = "未选择 Bot";
    $("#whoRole").textContent = "";
    input.placeholder = "先建一个 Bot";
    syncChips();
    return;
  }
  $("#whoName").textContent = bot.name;
  $("#whoRole").textContent = (bot.task || "").replace(/\s+/g, " ").slice(0, 160);
  input.placeholder = `给 ${bot.name} 说点什么…`;
  $("#selLevel").value = bot.level || "act";
  syncChips();
}

/* ---------------- Bot 操作菜单 ---------------- */

$("#botMenu").addEventListener("click", (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const bot = menuBot();
  if (!bot) return;

  if (item.dataset.act === "edit") {
    openEditor(bot, false);
  } else if (item.dataset.act === "rename") {
    openEditor(bot, true);
  } else if (item.dataset.act === "del") {
    askConfirm(
      {
        title: "删除 Bot",
        text: `确定删除「<b>${escapeHtml(bot.name)}</b>」吗？`,
        box: "它的家目录和对话记录会一起删掉，不能恢复。",
        okLabel: "删除",
      },
      async () => {
        try {
          const data = await post("/ai/bots/delete", { botId: bot.id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          if (state.currentId === bot.id) state.currentId = null;
          await loadBots();
          toast(`已删除「${bot.name}」`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }
});

/* ---------------- 群聊菜单 / 新建群聊 ---------------- */

$("#btnNewGroup").addEventListener("click", () => openGroupEditor(null));
$("#btnGroupCancel").addEventListener("click", () => closeDlg($("#groupEditor")));

$("#groupMenu").addEventListener("click", (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const group = state.groups.find((g) => g.id === state.menuGroupId) || null;
  if (!group) return;

  if (item.dataset.act === "edit") {
    openGroupEditor(group);
  } else if (item.dataset.act === "del") {
    askConfirm(
      {
        title: "删除群聊",
        text: `确定删除「<b>${escapeHtml(group.name)}</b>」吗？`,
        box: "这个群的对话记录和成员配置会一起删掉，Bot 本身不受影响。",
        okLabel: "删除",
      },
      async () => {
        try {
          const data = await post("/ai/groups/delete", { groupId: group.id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          if (state.currentGroupId === group.id) state.currentGroupId = null;
          await loadGroups();
          if (!state.currentGroupId) {
            if (state.bots.length) await selectBot(state.bots[0].id);
            else {
              renderHead();
              $("#messages").innerHTML = emptyBlock("还没有 Bot，点左上角 + 新建一个。");
            }
          }
          toast(`已删除群聊「${group.name}」`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }
});

function openGroupEditor(group) {
  state.editingGroupId = group ? group.id : null;
  $("#groupTitle").textContent = group ? "编辑群聊" : "新建群聊";
  $("#groupNote").textContent = "";
  $("#groupForm").elements.name.value = group ? group.name : "";

  const box = $("#groupMembers");
  box.innerHTML = "";
  // 只有"能干活"的 Bot 能进群：启用 + 绑了 CLI。
  const usable = state.bots.filter((b) => b.cliId && b.enabled !== false);
  const chosen = new Set(group ? group.members || [] : usable.slice(0, 2).map((b) => b.id));
  if (!usable.length) {
    box.innerHTML = '<div class="member-s">还没有能进群的 Bot：先去建一个并绑上 CLI。</div>';
  }
  for (const bot of usable) {
    const row = document.createElement("label");
    row.className = "member";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = bot.id;
    cb.checked = chosen.has(bot.id);
    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot.name);
    const n = document.createElement("span");
    n.className = "member-n";
    n.textContent = bot.name;
    const s = document.createElement("span");
    s.className = "member-s";
    s.textContent = bot.cliId;
    row.append(cb, av, n, s);
    box.append(row);
  }
  openDlg($("#groupEditor"));
}

$("#groupForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = ($("#groupForm").elements.name.value || "").trim();
  const members = $$("#groupMembers input:checked").map((el) => el.value);
  if (!name) {
    $("#groupNote").textContent = "群名必填";
    return;
  }
  if (!members.length) {
    $("#groupNote").textContent = "至少勾一个 Bot";
    return;
  }
  const editing = state.editingGroupId;
  try {
    const data = editing
      ? await post("/ai/groups/update", { groupId: editing, name, members })
      : await post("/ai/groups/create", { name, members });
    closeDlg($("#groupEditor"));
    await loadGroups();
    if (editing) {
      renderHead();
      toast("群聊已更新");
    } else {
      await selectGroup(data.group.id);
      toast(`群聊「${name}」建好了`);
    }
  } catch (err) {
    $("#groupNote").textContent = err.message;
  }
});

/* ---------------- 模型 / 强度 / 档位 ---------------- */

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

/* 一个模型下拉项：值一定是能原样传给 --model 的 id，显示用探测器给的名字。 */
function modelOptionText(item) {
  const label = String(item.label || item.name || item.id || "");
  const note = String(item.note || "");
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
    const keep = document.createElement("option");
    keep.value = current;
    keep.textContent = `${current}（已保存，未在清单里）`;
    select.append(keep);
  }
  select.value = current || "";
}

/* 档位跟模型走：haiku 没有强度、opencode 把强度放在 model#variant 里。 */
function effortsForModel(data, modelId) {
  const list = (data.modelOptions || []).find((m) => m.id === modelId);
  if (list && Array.isArray(list.efforts) && list.efforts.length) return list.efforts;
  if (list && Array.isArray(list.efforts)) return [];
  return data.efforts || [];
}

function fillEfforts(select, efforts) {
  select.innerHTML = `<option value="">默认</option>`;
  for (const e of efforts || []) {
    const opt = document.createElement("option");
    opt.value = e;
    opt.textContent = e;
    select.append(opt);
  }
}

async function loadOptions() {
  const bot = currentBot();
  const selModel = $("#selModel");
  const selEffort = $("#selEffort");
  selModel.innerHTML = `<option value="">跟随 CLI 默认</option>`;
  selEffort.innerHTML = `<option value="">默认</option>`;
  $("#customModel").value = "";
  $("#customModelWrap").hidden = true;
  if (!bot) {
    syncChips();
    return;
  }
  const botId = bot.id;

  try {
    const data = await fetchOptions(bot.cliId || "");
    if (state.currentId !== botId) return; // 等待期间已切走，旧选项不回填
    state.options.bot = data;
    fillModelSelect(selModel, data, bot.defaultModel || "");
    fillEfforts(selEffort, effortsForModel(data, bot.defaultModel || ""));
    selEffort.value = bot.defaultEffort || "";
    $("#customModelWrap").hidden = selModel.value !== "__custom__";
    if (!data.cli) {
      $("#hint").textContent = "这个 Bot 还没绑 CLI，去配置里选一个。";
    } else if (!(data.modelOptions || []).length) {
      $("#hint").textContent = `${data.cli} 的模型清单没探到，可以手填一个模型名。`;
    } else {
      $("#hint").textContent = "";
    }
    renderModelPop(data);
    syncChips();
  } catch (err) {
    if (state.currentId !== botId) return;
    $("#hint").textContent = `选项读取失败：${err.message}`;
    syncChips();
  }
}

/* 当前真正要用的模型：选「自定义…」时取输入框里的名字 */
function pickedModel() {
  const value = $("#selModel").value;
  if (value === "__custom__") return $("#customModel").value.trim() || null;
  return value || null;
}

/* chip 只做外观：文案与可用性全部跟着原生控件的值走 */
function syncChips() {
  const model = pickedModel();
  $("#chipModel").textContent = model || "默认模型";
  $("#modelBtn").title = model ? `这一轮用 ${model}` : "这一轮用 CLI 默认模型";

  const effortSelect = $("#selEffort");
  const effort = effortSelect.value;
  const hasEfforts = effortSelect.options.length > 1;
  $("#chipEffort").textContent = effort || (hasEfforts ? "默认强度" : "无强度档");
  $("#effortBtn").disabled = !hasEfforts;
  $("#effortBtn").title = hasEfforts ? "这一轮的推理强度" : "这个模型没有强度档";

  const level = $("#selLevel").value;
  $("#chipLevel").textContent = level === "read" ? "只读" : "执行";
  $("#levelBtn").title = level === "read" ? "只能看，不能改" : "可读写本机，能跑命令";
}

function renderModelPop(data) {
  const box = $("#modelOpts");
  box.innerHTML = "";
  const current = $("#selModel").value;
  const detected = String(data.detectedLabel || "");

  const add = (value, name, desc, on) => {
    const row = document.createElement("div");
    row.className = "opt" + (on ? " on" : "");
    row.dataset.v = value;
    const txt = document.createElement("div");
    txt.className = "opt-txt";
    const n = document.createElement("div");
    n.className = "opt-n";
    n.textContent = name;
    txt.append(n);
    if (desc) {
      const d = document.createElement("div");
      d.className = "opt-d";
      d.textContent = desc;
      txt.append(d);
    }
    const radio = document.createElement("span");
    radio.className = "radio";
    row.append(txt, radio);
    box.append(row);
  };

  add("", "跟随 CLI 默认", detected || "不指定，让 CLI 自己挑", current === "");

  for (const item of data.modelOptions || []) {
    add(
      item.id,
      String(item.label || item.name || item.id),
      item.note && item.note !== item.id ? String(item.note) : item.id,
      current === item.id
    );
  }

  $("#modelInput").value = $("#customModel").value || "";
}

$("#modelOpts").addEventListener("click", (e) => {
  const row = e.target.closest(".opt");
  if (!row) return;
  const select = $("#selModel");
  select.value = row.dataset.v;
  select.dispatchEvent(new Event("change"));
  hidePop();
  syncChips();
  toast(row.dataset.v ? `模型改为 ${row.dataset.v}` : "模型跟随 CLI 默认");
});

$("#modelInput").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const name = e.target.value.trim();
  if (!name) return;
  $("#customModel").value = name;
  const select = $("#selModel");
  select.value = "__custom__";
  select.dispatchEvent(new Event("change"));
  hidePop();
  syncChips();
  toast(`模型改为 ${name}`);
});

$("#selModel").addEventListener("change", (e) => {
  const custom = e.target.value === "__custom__";
  $("#customModelWrap").hidden = !custom;
  // 换了模型，档位跟着换：haiku 这类模型压根没有强度档，得清空而不是留在上一档
  const data = state.options.bot || {};
  fillEfforts($("#selEffort"), effortsForModel(data, e.target.value || ""));
  syncChips();
});

/* 强度浮层：直接照搬原生 select 的选项，保证两边永远一致 */
function renderEffortPop() {
  const box = $("#effortOpts");
  const select = $("#selEffort");
  box.innerHTML = "";
  for (const opt of Array.from(select.options)) {
    const row = document.createElement("div");
    row.className = "opt" + (opt.value === select.value ? " on" : "");
    row.dataset.v = opt.value;
    const txt = document.createElement("div");
    txt.className = "opt-txt";
    const n = document.createElement("div");
    n.className = "opt-n";
    n.textContent = opt.textContent || "默认";
    txt.append(n);
    if (opt.value) {
      const d = document.createElement("div");
      d.className = "opt-d";
      d.textContent = opt.value;
      txt.append(d);
    }
    const radio = document.createElement("span");
    radio.className = "radio";
    row.append(txt, radio);
    box.append(row);
  }
}

$("#effortOpts").addEventListener("click", (e) => {
  const row = e.target.closest(".opt");
  if (!row) return;
  const select = $("#selEffort");
  select.value = row.dataset.v || "";
  hidePop();
  syncChips();
  toast(select.value ? `强度改为 ${select.value}` : "强度用默认");
});

$("#levelOpts").addEventListener("click", async (e) => {
  const row = e.target.closest(".opt");
  if (!row) return;
  const value = row.dataset.v;
  const select = $("#selLevel");
  if (select.value === value) {
    hidePop();
    return;
  }
  select.value = value;
  hidePop();
  syncChips();
  const bot = currentBot();
  if (!bot) return;
  try {
    await post("/ai/bots", { ...bot, level: value });
    await loadBots();
    syncChips();
    toast(value === "read" ? "档位切到只读" : "档位切到执行");
  } catch (err) {
    $("#hint").textContent = err.message;
  }
});

function bindChip(btn, pop, render) {
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (btn.disabled) return;
    if (openPop === pop) {
      if (Date.now() - popOpenAt < 240) return;
      hidePop();
      return;
    }
    if (render) render();
    btn.classList.add("open");
    showPop(pop, btn, "above");
  });
}

bindChip($("#modelBtn"), $("#modelPop"), null);
bindChip($("#effortBtn"), $("#effortPop"), renderEffortPop);
bindChip($("#levelBtn"), $("#levelPop"), null);

/* 档位浮层打开时把当前值点亮 */
$("#levelBtn").addEventListener("click", () => {
  $$("#levelOpts .opt").forEach((row) => {
    row.classList.toggle("on", row.dataset.v === $("#selLevel").value);
  });
});

/* 原生 select 变了（比如保存 Bot 后回填）也要把 chip 拉齐 */
$("#selEffort").addEventListener("change", syncChips);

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
      syncSend();
    });
    chip.append(x);
    box.append(chip);
  }
  syncSend();
}

async function uploadFiles(files) {
  const bot = currentBot();
  for (const file of files) {
    if (!file) continue;
    const name =
      file.name ||
      (String(file.type || "").startsWith("image/")
        ? `截图-${Date.now()}.png`
        : "attachment.txt");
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

/* ---------------- Markdown 渲染（自写，先转义再拼标签） ---------------- */

const MD_PH = /\u0000(\d+)\u0000/g;


function mdCode(text, lang) {
  const cls = lang ? ` class="language-${lang}"` : "";
  return `<pre class="md-code"><code${cls}>${escapeHtml(text)}</code></pre>`;
}

/* 收集引用式链接定义与脚注定义，返回去掉定义行后的正文 */
function mdCollectDefs(lines, ctx) {
  const keep = [];
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const fn = line.match(/^ {0,3}\[\^([^\]]+)\]:\s*(.*)$/);
    if (fn) {
      const body = [fn[2]];
      while (i + 1 < lines.length && /^ {2,}\S/.test(lines[i + 1])) body.push(lines[++i].trim());
      ctx.fn[fn[1]] = body.join("\n");
      continue;
    }
    const ref = line.match(/^ {0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+["'(]([^"')]*)["')])?\s*$/);
    if (ref) {
      ctx.refs[ref[1].toLowerCase()] = { href: ref[2], title: ref[3] || "" };
      continue;
    }
    keep.push(line);
  }
  return keep;
}

function mdRender(src) {
  let whole = String(src ?? "").replace(/\r\n?/g, "\n");
  const wrapped = whole
    .trim()
    .match(/^(`{3,}|~{3,})\s*(?:md|markdown)\s*\n([\s\S]*?)\n?\1\s*$/i);
  if (wrapped) return mdRender(wrapped[2]);

  const ctx = { refs: Object.create(null), fn: Object.create(null), fnOrder: [] };
  const lines = mdCollectDefs(whole.split("\n"), ctx);
  let html = mdBlocks(lines, ctx);

  if (ctx.fnOrder.length) {
    const items = ctx.fnOrder
      .map((id, k) => {
        const back = `<a class="md-fn-back" href="#fnref-${k + 1}">↩</a>`;
        return `<li id="fn-${k + 1}">${mdInline(ctx.fn[id] || "", ctx)}${back}</li>`;
      })
      .join("");
    html += `<div class="md-footnotes"><ol>${items}</ol></div>`;
  }
  return html.trim();
}

function mdBlocks(lines, ctx) {
  const out = [];
  const n = lines.length;
  let i = 0;

  while (i < n) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    /* 围栏代码 */
    let m = line.match(/^\s{0,3}(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/);
    if (m) {
      const fence = m[1];
      const ch = fence[0];
      const lang = (m[2] || "").toLowerCase();
      const close = new RegExp("^\\s{0,3}" + ch + "{" + fence.length + ",}\\s*$");
      const buf = [];
      i++;
      while (i < n && !close.test(lines[i])) buf.push(lines[i++]);
      i++;
      out.push(mdCode(buf.join("\n"), lang));
      continue;
    }

    /* 分割线 */
    if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      out.push("<hr>");
      i++;
      continue;
    }

    /* Setext 标题：下一行是 === 或 --- */
    if (
      line.trim() &&
      !/^\s*\|/.test(line) &&
      i + 1 < n &&
      /^\s{0,3}(=+|-+)\s*$/.test(lines[i + 1])
    ) {
      const lv = lines[i + 1].trim()[0] === "=" ? 1 : 2;
      out.push(`<h${lv}>${mdInline(line.trim(), ctx)}</h${lv}>`);
      i += 2;
      continue;
    }

    /* ATX 标题 */
    m = line.match(/^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (m) {
      const lv = Math.min(m[1].length, 6);
      out.push(`<h${lv}>${mdInline(m[2], ctx)}</h${lv}>`);
      i++;
      continue;
    }

    /* 表格 */
    if (
      line.includes("|") &&
      i + 1 < n &&
      /^[\s|:-]*-[\s|:-]*$/.test(lines[i + 1]) &&
      lines[i + 1].includes("-")
    ) {
      const head = mdCells(line);
      const aligns = mdCells(lines[i + 1]).map((c) => {
        const l = c.startsWith(":");
        const r = c.endsWith(":");
        return l && r ? "center" : r ? "right" : l ? "left" : "";
      });
      i += 2;
      const rows = [];
      while (i < n && lines[i].includes("|") && lines[i].trim()) rows.push(mdCells(lines[i++]));
      const cell = (tag, text, k) =>
        `<${tag}${aligns[k] ? ` style="text-align:${aligns[k]}"` : ""}>${mdInline(text || "", ctx)}</${tag}>`;
      out.push(
        `<div class="md-table"><table><thead><tr>${head.map((c, k) => cell("th", c, k)).join("")}</tr></thead>` +
          `<tbody>${rows
            .map((r) => `<tr>${head.map((_, k) => cell("td", r[k], k)).join("")}</tr>`)
            .join("")}</tbody></table></div>`
      );
      continue;
    }

    /* 引用 */
    if (/^\s{0,3}>/.test(line)) {
      const buf = [];
      while (i < n) {
        const cur = lines[i];
        if (/^\s{0,3}>/.test(cur)) {
          buf.push(cur.replace(/^\s{0,3}>\s?/, ""));
          i++;
          continue;
        }
        if (!cur.trim()) break;
        if (/^\s{0,3}(#{1,6}\s|`{3,}|~{3,})/.test(cur)) break;
        if (/^\s*([-*+]|\d+[.)])\s+/.test(cur)) break;
        if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(cur)) break;
        if (
          cur.includes("|") &&
          i + 1 < n &&
          /^[\s|:-]*-[\s|:-]*$/.test(lines[i + 1]) &&
          lines[i + 1].includes("-")
        )
          break;
        buf.push(cur);
        i++;
      }
      out.push(`<blockquote>${mdBlocks(buf, ctx)}</blockquote>`);
      continue;
    }

    /* 列表 */
    if (/^\s*([-*+]|\d+[.)])\s+/.test(line)) {
      const res = mdList(lines, i, ctx);
      out.push(res[0]);
      i = res[1];
      continue;
    }

    /* 缩进代码块 */
    if (/^( {4}|\t)/.test(line)) {
      const buf = [];
      while (i < n && (/^( {4}|\t)/.test(lines[i]) || !lines[i].trim())) {
        if (!lines[i].trim() && i + 1 < n && !/^( {4}|\t)/.test(lines[i + 1])) break;
        buf.push(lines[i].replace(/^( {4}|\t)/, ""));
        i++;
      }
      out.push(mdCode(buf.join("\n"), ""));
      continue;
    }

    /* 段落 */
    const buf = [];
    while (i < n && lines[i].trim()) {
      const cur = lines[i];
      if (buf.length) {
        if (/^\s{0,3}(#{1,6}\s|>|`{3,}|~{3,})/.test(cur)) break;
        if (/^\s*([-*+]|\d+[.)])\s+/.test(cur)) break;
        if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(cur)) break;
        if (/^\s{0,3}(=+|-+)\s*$/.test(cur)) break;
        if (
          cur.includes("|") &&
          i + 1 < n &&
          /^[\s|:-]*-[\s|:-]*$/.test(lines[i + 1]) &&
          lines[i + 1].includes("-")
        )
          break;
      }
      buf.push(cur);
      i++;
    }
    out.push(`<p>${mdInline(buf.join("\n"), ctx)}</p>`);
  }

  return out.join("");
}

function mdList(lines, start, ctx) {
  const base = lines[start].match(/^(\s*)([-*+]|\d+[.)])\s+/);
  const baseIndent = base[1].replace(/\t/g, "    ").length;
  const ordered = /\d/.test(base[2]);
  const items = [];
  let i = start;

  while (i < lines.length) {
    const cur = lines[i];
    const mm = cur.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (!mm) break;
    const ind = mm[1].replace(/\t/g, "    ").length;
    if (ind < baseIndent) break;
    if (ind > baseIndent) break;
    if (/\d/.test(mm[2]) !== ordered) break;

    const contentIndent = baseIndent + mm[2].length + 1;
    const body = [mm[3]];
    i++;

    while (i < lines.length) {
      const c = lines[i];
      if (!c.trim()) {
        const next = lines[i + 1] || "";
        const nextInd = (next.match(/^(\s*)/)[1] || "").replace(/\t/g, "    ").length;
        const nextIsItem = /^(\s*)([-*+]|\d+[.)])\s+/.test(next);
        if (next.trim() && (nextInd > baseIndent || nextIsItem)) {
          body.push("");
          i++;
          continue;
        }
        break;
      }
      const cInd = (c.match(/^(\s*)/)[1] || "").replace(/\t/g, "    ").length;
      if (cInd >= contentIndent) {
        body.push(c.slice(Math.min(cInd - contentIndent, c.length)));
        i++;
        continue;
      }
      if (/^(\s*)([-*+]|\d+[.)])\s+/.test(c)) break;
      if (/^\s{0,3}(#{1,6}\s|>|`{3,}|~{3,})/.test(c)) break;
      if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(c)) break;
      body.push(c.trim());
      i++;
    }
    items.push(body);
  }

  const tag = ordered ? "ol" : "ul";
  const html = items
    .map((body) => {
      let text = body.join("\n");
      let check = "";
      const tm = text.match(/^\[([ xX])\]\s+([\s\S]*)$/);
      if (tm) {
        check = `<span class="md-check${tm[1].toLowerCase() === "x" ? " on" : ""}"></span>`;
        text = tm[2];
      }
      let inner = mdBlocks(text.split("\n"), ctx);
      const single = inner.match(/^<p>([\s\S]*)<\/p>$/);
      if (single) inner = single[1];
      return `<li${check ? ' class="md-task"' : ""}>${check}${inner}</li>`;
    })
    .join("");

  return [`<${tag}>${html}</${tag}>`, i];
}

function mdCells(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

function mdInline(src, ctx) {
  const slots = [];
  const keep = (html) => {
    slots.push(html);
    return "\u0000" + (slots.length - 1) + "\u0000";
  };

  let s = escapeHtml(src);

  /* 反斜杠转义 */
  s = s.replace(/\\([\\`*_{}\[\]()#+\-.!~|>&])/g, (_, c) => keep(c));

  /* 行内代码（支持多反引号） */
  s = s.replace(/(`+)([^`]|[\s\S]*?[^`])\1(?!`)/g, (mm, tick, code) => {
    if (!String(code).trim()) return mm;
    return keep("<code>" + String(code).trim() + "</code>");
  });

  /* 图片 */
  s = s.replace(/!\[([^\]\n]*)\]\(\s*([^\s)]+)(?:\s+(?:&quot;|["'])([^&"'\)]*)(?:&quot;|["']))?\s*\)/g, (_, alt, url, title) =>
    keep(
      `<img src="${url}" alt="${alt}"${title ? ` title="${title}"` : ""} loading="lazy" decoding="async">`
    )
  );

  /* 行内链接 */
  s = s.replace(
    /\[([^\]\n]+)\]\(\s*([^\s)]+)(?:\s+(?:&quot;|["'])([^&"'\)]*)(?:&quot;|["']))?\s*\)/g,
    (_, text, url, title) =>
      keep(
        `<a href="${url}"${title ? ` title="${title}"` : ""} target="_blank" rel="noreferrer">${mdInline(text, ctx)}</a>`
      )
  );

  /* 引用式链接 [text][id] / [id] */
  s = s.replace(/\[([^\]\n]+)\]\[([^\]\n]*)\]/g, (mm, text, id) => {
    const def = ctx.refs[(id || text).toLowerCase()];
    if (!def) return mm;
    return keep(
      `<a href="${def.href}"${def.title ? ` title="${def.title}"` : ""} target="_blank" rel="noreferrer">${mdInline(text, ctx)}</a>`
    );
  });
  s = s.replace(/(^|[^!\\])\[([^\]\n^]+)\](?!\()/g, (mm, lead, text) => {
    const def = ctx.refs[text.toLowerCase()];
    if (!def) return mm;
    return lead + keep(
      `<a href="${def.href}"${def.title ? ` title="${def.title}"` : ""} target="_blank" rel="noreferrer">${mdInline(text, ctx)}</a>`
    );
  });

  /* 脚注引用 */
  s = s.replace(/\[\^([^\]]+)\]/g, (_, id) => {
    if (!ctx.fn[id]) return "";
    ctx.fnOrder.push(id);
    const k = ctx.fnOrder.length;
    return keep(`<sup class="md-fn"><a href="#fn-${k}" id="fnref-${k}">${k}</a></sup>`);
  });

  /* 自动链接 <url> */
  s = s.replace(/&lt;(https?:\/\/[^\s&]+|mailto:[^\s&]+)&gt;/g, (_, url) =>
    keep(
      `<a href="${url}" target="_blank" rel="noreferrer">${url.replace(/^mailto:/, "")}</a>`
    )
  );

  /* 裸链接 */
  s = s.replace(/(^|[\s>（(])(https?:\/\/[^\s<)）]+)/g, (_, lead, url) =>
    lead + keep(`<a href="${url}" target="_blank" rel="noreferrer">${url}</a>`)
  );

  /* 强调 */
  s = s.replace(/\*\*\*([^*\n]+)\*\*\*/g, "<strong><em>$1</em></strong>");
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^*\w])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  s = s.replace(/(^|[^\w])__([^_\n]+)__(?!\w)/g, "$1<strong>$2</strong>");
  s = s.replace(/(^|[^\w])_([^_\n]+)_(?!\w)/g, "$1<em>$2</em>");
  s = s.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");

  /* 换行（段内单个换行按软换行处理，行尾两空格或 \ 为硬换行） */
  s = s.replace(/ {2,}\n/g, "<br>").replace(/\\\n/g, "<br>").replace(/\n/g, "<br>");

  s = s.replace(MD_PH, (_, k) => slots[+k] ?? "");
  return s;
}

let mdQueue = new Set();
let mdFrame = 0;

function paintMd(el) {
  el.innerHTML = mdRender(el._raw || "");
  highlightIn(el);
}

/* 代码块上色：highlight.js 本地内置，离线可用 */
function highlightIn(root) {
  if (typeof hljs === "undefined") return;
  const blocks = root.querySelectorAll("pre.md-code code:not([data-hl])");
  blocks.forEach((code) => {
    code.dataset.hl = "1";
    const raw = code.textContent;
    if (raw.length > 40000) return;
    try {
      hljs.highlightElement(code);
    } catch {
      /* 高亮失败不影响正文 */
    }
  });
}

function setMd(el, raw) {
  el._raw = raw || "";
  paintMd(el);
}

function streamMd(el, chunk) {
  el._raw = (el._raw || "") + chunk;
  mdQueue.add(el);
  if (!mdFrame) {
    mdFrame = requestAnimationFrame(() => {
      mdFrame = 0;
      mdQueue.forEach((node) => {
        if (node.isConnected) paintMd(node);
      });
      mdQueue.clear();
      scrollBottom();
    });
  }
}

/* ---------------- 会话 ---------------- */

function addMessage(role, text, atts, who) {
  const wrap = document.createElement("div");
  wrap.className = role === "user" ? "msg me" : "msg ai";
  let textEl = null;

  if (role === "user") {
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = text || "";
    if (atts && atts.length) bubble.append(buildAttachmentPreview(atts));
    wrap.append(bubble);
  } else {
    // who：接力过来发言的另一个 Bot。不给就是当前这个会话的 Bot。
    const bot = who || currentBot();
    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot?.name);

    const body = document.createElement("div");
    body.className = "msg-body";
    const name = document.createElement("div");
    name.className = "msg-name";
    name.textContent = bot?.name || "Bot";

    textEl = document.createElement("div");
    textEl.className = "msg-text";
    setMd(textEl, text || "");

    body.append(name, textEl);
    if (atts && atts.length) body.append(buildAttachmentPreview(atts));
    wrap.append(av, body);
  }

  $("#messages").append(wrap);
  scrollBottom();
  updateJumpLatest();
  return textEl;
}

async function loadHistory() {
  const bot = currentBot();
  if (!bot) return;
  const botId = bot.id;
  liveBubble = null;
  try {
    const data = await api(`/ai/sessions?botId=${encodeURIComponent(botId)}`);
    if (state.currentId !== botId) return; // 等待期间已切走，旧历史不覆盖新视图
    const rows = data.messages || [];
    state.history = rows;
    if (!rows.length) {
      $("#messages").innerHTML = emptyBlock(`和 ${bot.name} 的第一句话，从这里开始。`);
      updateJumpLatest();
      return;
    }
    $("#messages").innerHTML = "";
    for (const row of rows) {
      // author 是接力过来发言的另一个 Bot；按名字找回它的身份拿头像配色。
      const who = row.author
        ? state.bots.find((b) => b.name === row.author) || { id: "", name: row.author }
        : null;
      addMessage(row.role === "user" ? "user" : "assistant", row.text || "", row.attachments || [], who);
    }
    scrollBottom();
    updateJumpLatest();
  } catch (err) {
    if (state.currentId !== botId) return;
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
  if (!on) {
    syncSend();
    renderBots();
  }
}

let statusEl = null;
let statusTimer = 0;
let statusBase = "";
let statusAt = 0;
let liveBubble = null; // 本轮正在写的那条回答：靠变量记住，不靠 DOM 选择器猜

function paintStatus() {
  if (!statusEl) return;
  const sec = Math.floor((Date.now() - statusAt) / 1000);
  statusEl.textContent = sec >= 2 ? `${statusBase} · ${sec}s` : statusBase;
}

function showStatus(text) {
  if (!statusEl) {
    statusEl = document.createElement("div");
    statusEl.className = "status";
    $("#messages").append(statusEl);
  }
  if (statusBase !== text) {
    statusBase = text;
    statusAt = Date.now();
  }
  paintStatus();
  if (!statusTimer) statusTimer = setInterval(paintStatus, 1000);
  scrollBottom();
}

function hideStatus() {
  if (statusTimer) {
    clearInterval(statusTimer);
    statusTimer = 0;
  }
  statusBase = "";
  if (statusEl) statusEl.remove();
  statusEl = null;
}

const TOOL_ICON = `<span class="tool-ico"><svg width="12" height="12" viewBox="0 0 12 12" fill="none"><path d="M3 4l2 2-2 2M6.6 8h2.4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg></span>`;

/* ---------------- 工具条：同名连续调用聚成一条 ×N ---------------- */
// 后端一次调用发两条事件（running → ok/error），同名连着的就地并进同一条，
// 不再一条事件一个块；点开才看逐条明细。
let toolGroups = [];

function resetToolGroups() {
  toolGroups = [];
}

function fmtToolMs(ms) {
  if (typeof ms !== "number" || ms < 0) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

function renderToolRows(g) {
  g.rows.innerHTML = "";
  g.items.forEach((item, i) => {
    const row = document.createElement("div");
    row.className = "tool-row";
    row.dataset.state = item.state;
    const idx = document.createElement("span");
    idx.className = "tool-row-i";
    idx.textContent = `#${i + 1}`;
    const sum = document.createElement("span");
    sum.className = "tool-row-s";
    sum.textContent = item.summary || g.name;
    const ms = document.createElement("span");
    ms.className = "tool-row-m";
    ms.textContent = item.state === "running" ? "…" : fmtToolMs(item.ms);
    row.append(idx, sum, ms);
    g.rows.append(row);
  });
}

function paintToolGroup(g) {
  let label = `工具 · ${g.name}`;
  if (g.items.length > 1) label += ` ×${g.items.length}`;
  if (g.pending > 0) {
    label += " · 运行中";
  } else {
    const total = g.items.reduce((sum, item) => sum + (item.ms || 0), 0);
    if (total) label += ` · ${fmtToolMs(total)}`;
  }
  g.el.querySelector(".tool-n").textContent = label;
  g.el.dataset.state = g.pending > 0 ? "running" : g.items.some((it) => it.state === "error") ? "error" : "ok";
  g.el.dataset.multi = g.items.length > 1 ? "true" : "false";
  if (g.open) renderToolRows(g);
}

function newToolGroup(name) {
  const el = document.createElement("div");
  el.className = "tool";
  el.dataset.state = "running";
  el.innerHTML = TOOL_ICON;
  const n = document.createElement("span");
  n.className = "tool-n";
  n.textContent = `工具 · ${name}`;
  el.append(n);

  const rows = document.createElement("div");
  rows.className = "tool-rows";
  rows.hidden = true;

  const g = { name, items: [], pending: 0, el, rows, open: false };
  el.addEventListener("click", () => {
    if (g.items.length < 2) return;
    g.open = !g.open;
    rows.hidden = !g.open;
    el.dataset.open = g.open ? "true" : "false";
    if (g.open) renderToolRows(g);
    scrollBottom();
  });

  $("#messages").append(el, rows);
  toolGroups.push(g);
  return g;
}

/** 把收尾事件并回还在跑的那条；配不上就返回 false。 */
function settleToolGroup(name, ev) {
  for (let i = toolGroups.length - 1; i >= 0; i -= 1) {
    const g = toolGroups[i];
    if (g.name !== name || g.pending < 1) continue;
    const item = [...g.items].reverse().find((it) => it.state === "running");
    if (!item) continue;
    item.state = ev.status === "error" ? "error" : "ok";
    item.ms = typeof ev.ms === "number" ? ev.ms : null;
    if (ev.summary) item.summary = ev.summary;
    g.pending -= 1;
    paintToolGroup(g);
    return true;
  }
  return false;
}

function handleEvent(ev) {
  switch (ev.type) {
    case "start":
      resetToolGroups();
      showStatus(`已启动 ${ev.cli || ""}`.trim());
      break;
    case "status":
      if (ev.text) showStatus(ev.text);
      break;
    case "handoff": {
      hideStatus();
      liveBubble = null;
      resetToolGroups();
      const relay = document.createElement("div");
      relay.className = "relay" + (ev.ok === false ? " relay-off" : "");
      relay.textContent =
        ev.ok === false
          ? `↳ 没转给 ${ev.botName || "它"}：${ev.reason || "它正忙"}`
          : `↳ 交给 ${ev.botName || "它"} 接着看`;
      $("#messages").append(relay);
      if (ev.ok !== false) showStatus(`${ev.botName || "它"} 正在看…`);
      scrollBottom();
      break;
    }
    case "delta": {
      hideStatus();
      if (ev.botId) {
        // 接力过来的另一个 Bot：单独一条气泡，不接在上一个 Bot 的正文后面。
        if (!liveBubble || liveBubble.dataset.bot !== ev.botId) {
          liveBubble = addMessage("assistant", "", null, {
            id: ev.botId,
            name: ev.botName || "Bot",
          });
          liveBubble.dataset.bot = ev.botId;
        }
      } else if (!liveBubble || liveBubble.dataset.bot) {
        liveBubble = addMessage("assistant", "");
      }
      streamMd(liveBubble, ev.text || "");
      break;
    }
    case "tool": {
      const name = ev.name || ev.tool || "调用";
      const status = ev.status || "running";
      if (status === "running") {
        // 正文已经流出来之后又是一批调用：另起一条，不并进上一批。
        const last = liveBubble ? null : toolGroups[toolGroups.length - 1];
        const g = last && last.name === name ? last : newToolGroup(name);
        g.items.push({ summary: ev.summary || "", ms: null, state: "running" });
        g.pending += 1;
        paintToolGroup(g);
      } else if (!settleToolGroup(name, ev)) {
        // 配不上的收尾事件（跨轮 / 重启续上）：单独落地，别吞掉。
        const g = newToolGroup(name);
        g.items.push({
          summary: ev.summary || "",
          ms: typeof ev.ms === "number" ? ev.ms : null,
          state: status === "error" ? "error" : "ok",
        });
        paintToolGroup(g);
      }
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
      if (liveBubble && !(liveBubble._raw || "").trim() && ev.text) {
        setMd(liveBubble, ev.text);
        scrollBottom();
      }
      liveBubble = null;
      scrollBottom();
      break;
    }
    /* ---- 群聊：这一轮叫了谁、谁在说、谁被跳过 ---- */
    case "group": {
      hideStatus();
      liveBubble = null;
      resetToolGroups();
      const names = (ev.queue || []).map((m) => m.name).join("、");
      const line = document.createElement("div");
      line.className = "relay";
      line.textContent = names ? `↳ 这一轮由 ${names} 接` : "↳ 这一轮没人接";
      $("#messages").append(line);
      scrollBottom();
      break;
    }
    case "member": {
      hideStatus();
      liveBubble = null;
      resetToolGroups();
      showStatus(`${ev.botName || "它"} 正在说…`);
      break;
    }
    case "skip": {
      hideStatus();
      const line = document.createElement("div");
      line.className = "relay relay-off";
      line.textContent = `↳ 跳过 ${ev.botName || "它"}：${ev.reason || "它正忙"}`;
      $("#messages").append(line);
      scrollBottom();
      break;
    }
    case "end": {
      hideStatus();
      liveBubble = null;
      resetToolGroups();
      break;
    }
    default:
      break;
  }
}

async function send() {
  if (state.currentGroupId) return sendGroup();
  const bot = currentBot();
  const input = $("#input");
  const text = input.value.trim();
  if (!bot) return;
  if (!bot.cliId) {
    $("#hint").textContent = "这个 Bot 还没绑 CLI，先去配置里选一个。";
    return;
  }
  if (!text && !pendingAtts.length) return;
  if (state.running) return;

  const botId = bot.id;
  const empty = $("#messages").querySelector(".empty");
  if (empty) empty.remove();

  const atts = pendingAtts.slice();
  addMessage("user", text, atts);
  state.history.push({ role: "user", text, attachments: atts });
  liveBubble = null;
  input.value = "";
  closeAt();
  autoGrow();
  pendingAtts = [];
  renderAttachments();
  setRunning(true);
  $("#hint").textContent = "";
  showStatus(`正在启动 ${bot.cliId}`);

  const controller = new AbortController();
  state.streamAbort = controller;
  let reply = "";
  let relayName = "";
  let relayReply = "";

  try {
    const res = await fetch("/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        botId: botId,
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
    await readStream(res, (ev) => {
      // 流回来时若已经切到别的 Bot，旧 Bot 的事件不再写当前视图、也不进历史。
      if (state.currentId !== botId) return;
      if (ev.type === "delta") {
        // 带 botId 的是接力过来的另一个 Bot，不能混进当前 Bot 的正文。
        if (ev.botId) {
          relayName = ev.botName || relayName;
          relayReply += ev.text || "";
        } else {
          reply += ev.text || "";
        }
      }
      handleEvent(ev);
    });
    if (reply && state.currentId === botId) {
      state.history.push({ role: "assistant", text: reply });
    }
    if (relayReply && state.currentId === botId) {
      state.history.push({ role: "assistant", author: relayName, text: relayReply });
    }
  } catch (err) {
    if (err.name !== "AbortError" && state.currentId === botId) {
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = err.message;
      $("#messages").append(box);
    }
  } finally {
    if (state.currentId === botId) {
      hideStatus();
      setRunning(false);
    }
    if (state.streamAbort === controller) state.streamAbort = null;
  }
}

/* ---------------- 群聊：一轮 ---------------- */

async function sendGroup() {
  const group = currentGroup();
  const input = $("#input");
  const text = input.value.trim();
  if (!group || !text) return;
  if (state.running) return;

  const gid = group.id;
  const empty = $("#messages").querySelector(".empty");
  if (empty) empty.remove();

  addMessage("user", text);
  state.history.push({ role: "user", text });
  liveBubble = null;
  input.value = "";
  closeAt();
  autoGrow();
  setRunning(true);
  $("#hint").textContent = "";
  showStatus("把话带到群里");

  const controller = new AbortController();
  state.streamAbort = controller;
  // 每个成员的回答单独攒一条历史：切换成员时把上一条落下来。
  let speaker = "";
  let said = "";
  const flush = () => {
    if (speaker && said.trim()) {
      state.history.push({ role: "assistant", author: speaker, text: said });
    }
    speaker = "";
    said = "";
  };

  try {
    const res = await fetch("/ai/groups/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ groupId: gid, message: text }),
      signal: controller.signal,
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.reason || data.code || `HTTP ${res.status}`);
    }
    await readStream(res, (ev) => {
      if (state.currentGroupId !== gid) return;
      if (ev.type === "member") {
        flush();
        speaker = ev.botName || "";
      } else if (ev.type === "delta" && ev.botId) {
        said += ev.text || "";
      }
      handleEvent(ev);
    });
    flush();
  } catch (err) {
    if (err.name !== "AbortError" && state.currentGroupId === gid) {
      const box = document.createElement("div");
      box.className = "err";
      box.textContent = err.message;
      $("#messages").append(box);
    }
  } finally {
    if (state.currentGroupId === gid) {
      hideStatus();
      setRunning(false);
    }
    if (state.streamAbort === controller) state.streamAbort = null;
  }
}

/* 群聊正在跑时切回来：每个成员是各自一条流，没法从中间接回，
   所以只轮询到跑完，再把这轮完整记录拉一遍。 */
async function resumeGroupIfRunning() {
  const group = currentGroup();
  if (!group) return;
  const gid = group.id;
  try {
    const live = await api(`/ai/groups/live?groupId=${encodeURIComponent(gid)}`);
    if (state.currentGroupId !== gid || !live.running) return;
    setRunning(true);
    showStatus("这个群还在跑，等这一轮说完…");
    while (state.currentGroupId === gid) {
      await new Promise((r) => setTimeout(r, 2000));
      if (state.currentGroupId !== gid) return;
      const now = await api(`/ai/groups/live?groupId=${encodeURIComponent(gid)}`);
      if (!now.running) break;
    }
    if (state.currentGroupId !== gid) return;
    hideStatus();
    await loadGroupMessages();
  } catch {
    /* 接不上就当没在跑 */
  } finally {
    if (state.currentGroupId === gid) {
      hideStatus();
      setRunning(false);
    }
  }
}

async function resumeIfRunning() {
  const bot = currentBot();
  if (!bot) return;
  const botId = bot.id;
  try {
    const live = await api(`/ai/chat/live?botId=${encodeURIComponent(botId)}`);
    if (state.currentId !== botId) return; // 等待期间已切走，不接回旧轮次
    if (!live.running || !live.chatId) return;
    setRunning(true);
    showStatus("这一轮还在跑，正在接回…");
    const res = await fetch(
      `/ai/chat/stream?chatId=${encodeURIComponent(live.chatId)}&after=${live.lastSeq || 0}`
    );
    await readStream(res, (ev) => {
      if (state.currentId !== botId) return;
      handleEvent(ev);
    });
  } catch {
    /* 接不回就当没在跑 */
  } finally {
    if (state.currentId === botId) {
      hideStatus();
      setRunning(false);
    }
  }
}

/* ---------------- 对话右键菜单 ---------------- */

function historyToMarkdown() {
  const group = currentGroup();
  const bot = currentBot();
  const fallback = group ? group.name : bot?.name || "Bot";
  const lines = [group ? `# 群聊「${group.name}」的对话` : `# 和 ${fallback} 的对话`, ""];
  for (const row of state.history) {
    // 群里的每条回答标它的发言人；私聊里接力过来的也标名字。
    const who = row.role === "user" ? "我" : row.author || fallback;
    lines.push(`**${who}**`, "");
    lines.push(String(row.text || "").trim() || "（无正文）", "");
    for (const a of row.attachments || []) {
      lines.push(`- 附件：${a.name || a.id}`);
    }
    if ((row.attachments || []).length) lines.push("");
  }
  return lines.join("\n");
}

$("#messages").addEventListener("scroll", onMessagesScroll);

$("#jumpLatest").addEventListener("click", jumpToLatest);

$("#messages").addEventListener("contextmenu", (e) => {
  e.preventDefault();
  showPop($("#convMenu"), pointAnchor(e.clientX, e.clientY));
});

$("#convMenu").addEventListener("click", async (e) => {
  const item = e.target.closest(".pop-item");
  if (!item) return;
  hidePop();
  const act = item.dataset.act;
  const group = currentGroup();
  const bot = currentBot();
  if (!bot && !group) return;
  const who = group ? group.name : bot?.name || "Bot";

  if (act === "copy") {
    const md = historyToMarkdown();
    if (!state.history.length) {
      toast("还没有对话可复制");
      return;
    }
    try {
      await navigator.clipboard.writeText(md);
      toast("已复制全部对话");
    } catch {
      toast("复制失败，浏览器没给剪贴板权限");
    }
    return;
  }

  if (act === "export") {
    if (!state.history.length) {
      toast("还没有对话可导出");
      return;
    }
    const blob = new Blob([historyToMarkdown()], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${who}-对话.md`;
    document.body.append(a);
    a.click();
    setTimeout(() => {
      URL.revokeObjectURL(a.href);
      a.remove();
    }, 500);
    toast("已导出 Markdown");
    return;
  }

  if (act === "clear") {
    askConfirm(
      {
        title: "清空对话",
        text: `确定清空和「<b>${escapeHtml(who)}</b>」的全部对话记录吗？`,
        box: "记录删掉后不能恢复。",
        okLabel: "清空",
      },
      async () => {
        try {
          if (group) {
            await post("/ai/groups/clear", { groupId: group.id });
            await selectGroup(group.id);
          } else {
            await post("/ai/sessions/clear", { botId: bot.id });
            await selectBot(bot.id);
          }
          toast("对话已清空");
        } catch (err) {
          toast(`清空失败：${err.message}`);
        }
      }
    );
  }
});

/* ---------------- 配置弹窗 ---------------- */

function fillEditor(bot) {
  state.editingId = bot ? bot.id : null;
  $("#editorTitle").textContent = bot ? "配置 Bot" : "新建 Bot";
  const f = $("#editorForm").elements;
  f.namedItem("name").value = bot?.name || "";
  f.namedItem("task").value = bot?.task || "";
  f.namedItem("defaultModel").value = bot?.defaultModel || "";
  f.namedItem("level").value = bot?.level || "act";
  f.namedItem("enabled").checked = bot ? Boolean(bot.enabled) : true;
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

  applyEditorOptions(bot?.cliId || "", bot?.defaultModel || "", bot?.defaultEffort || "");
  fillEditorCaps(bot ? bot.id : "");
}

function openEditor(bot, focusName) {
  fillEditor(bot);
  openDlg($("#editor"));
  setTimeout(() => {
    const name = $("#editorForm").elements.namedItem("name");
    name.focus();
    if (focusName && bot) name.select();
  }, 120);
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

$("#edCli").addEventListener("change", (e) => {
  // 换 CLI：模型和强度都跟着这个 CLI 重探，已填的模型名不再适用
  applyEditorOptions(e.target.value || "", "", "");
});

$("#edModel").addEventListener("change", (e) => {
  const cliId = $("#edCli").value || "";
  const data = state.options[cliId];
  if (data) fillEfforts($("#edEffort"), effortsForModel(data, e.target.value || ""));
});

$("#btnNew").addEventListener("click", () => openEditor(null, false));
$("#btnCancel").addEventListener("click", () => closeDlg($("#editor")));

$("#editorForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = $("#editorForm").elements;
  const payload = {
    name: f.namedItem("name").value.trim(),
    task: f.namedItem("task").value.trim(),
    cliId: f.namedItem("cliId").value || null,
    level: f.namedItem("level").value,
    defaultModel: f.namedItem("defaultModel").value.trim(),
    defaultEffort: f.namedItem("defaultEffort").value,
    enabled: f.namedItem("enabled").checked,
  };
  if (state.editingId) payload.id = state.editingId;

  try {
    const data = await post("/ai/bots", payload);
    if (!data.ok) throw new Error(data.reason || "保存失败");
    await saveEditorCaps(data.bot.id);
    closeDlg($("#editor"));
    state.currentId = data.bot.id;
    await loadBots();
    await selectBot(data.bot.id);
    toast(`已保存「${data.bot.name}」`);
  } catch (err) {
    $("#editorNote").textContent = err.message;
  }
});

$("#btnDelete").addEventListener("click", () => {
  const bot = currentBot();
  if (!bot) return;
  const id = bot.id;
  const name = bot.name;
  closeDlg($("#editor"));
  state.menuBotId = id;
  setTimeout(() => {
    askConfirm(
      {
        title: "删除 Bot",
        text: `确定删除「<b>${escapeHtml(name)}</b>」吗？`,
        box: "它的家目录和对话记录会一起删掉，不能恢复。",
        okLabel: "删除",
      },
      async () => {
        try {
          const data = await post("/ai/bots/delete", { botId: id });
          if (!data.ok) throw new Error(data.reason || "删除失败");
          state.currentId = null;
          await loadBots();
          toast(`已删除「${name}」`);
        } catch (err) {
          toast(`删除失败：${err.message}`);
        }
      }
    );
  }, 200);
});

/* ---------------- 输入区 ---------------- */

function syncSend() {
  const empty = !$("#input").value.trim() && !pendingAtts.length;
  $("#btnSend").classList.toggle("off", empty);
}

function autoGrow() {
  const input = $("#input");
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 150) + "px";
}

/* ---------------- @ 补全：输入 @ 弹出 Bot 列表 ---------------- */

const atPop = $("#atPop");
const atState = { open: false, items: [], index: 0, start: 0, end: 0 };

function atCandidates(query) {
  const group = currentGroup();
  const cur = currentBot();
  const q = String(query || "").toLowerCase();
  // 群聊里只列群成员（@ 非成员等于没 @，干脆不列）；私聊里排除自己。
  const pool = group
    ? state.bots.filter((b) => (group.members || []).includes(b.id))
    : state.bots.filter((b) => b.id !== cur?.id);
  return pool
    .filter((b) => b.enabled !== false && b.cliId && String(b.name || "").trim())
    .map((b) => {
      const name = String(b.name).toLowerCase();
      const rank = !q ? 0 : name.startsWith(q) ? 0 : name.includes(q) ? 1 : -1;
      return { bot: b, rank };
    })
    .filter((x) => x.rank >= 0)
    .sort((a, b) => a.rank - b.rank || String(a.bot.name).localeCompare(String(b.bot.name)))
    .slice(0, 6)
    .map((x) => x.bot);
}

function atQuery() {
  const el = $("#input");
  const pos = el.selectionStart ?? 0;
  // @ 前面必须是行首/空白/标点（"a@b" 这种不发），@ 到光标之间不许有空白
  const m = el.value.slice(0, pos).match(/(^|[\s\u00a0(（\[【,，、:：])@([^\s@]{0,20})$/);
  if (!m) return null;
  const query = m[2];
  return { query, start: pos - query.length - 1, end: pos };
}

function closeAt() {
  atState.open = false;
  atState.items = [];
  atState.index = 0;
  atPop.hidden = true;
  atPop.innerHTML = "";
}

function placeAtPop() {
  const r = $("#input").getBoundingClientRect();
  atPop.style.left = Math.round(r.left) + "px";
  atPop.style.bottom = Math.round(window.innerHeight - r.top + 8) + "px";
  atPop.style.width = Math.round(Math.max(200, Math.min(r.width, 320))) + "px";
}

function paintAt() {
  atPop.innerHTML = "";
  atState.items.forEach((bot, i) => {
    const row = document.createElement("div");
    row.className = "at-item" + (i === atState.index ? " on" : "");

    const av = document.createElement("span");
    av.className = "av " + botAvatarClass(bot);
    av.textContent = initial(bot.name);

    const name = document.createElement("span");
    name.className = "at-name";
    name.textContent = "@" + bot.name;

    const hint = document.createElement("span");
    hint.className = "at-hint";
    hint.textContent = bot.cliId || "";

    row.append(av, name, hint);
    row.addEventListener("mousedown", (e) => {
      e.preventDefault(); // 别让 textarea 失焦，否则选不中
      insertAt(bot);
    });
    atPop.append(row);
  });
  atPop.hidden = false;
  placeAtPop();
}

function refreshAt() {
  const q = atQuery();
  if (!q) return closeAt();
  const items = atCandidates(q.query);
  if (!items.length) return closeAt();
  atState.open = true;
  atState.items = items;
  atState.start = q.start;
  atState.end = q.end;
  atState.index = Math.min(atState.index, items.length - 1);
  paintAt();
}

function insertAt(bot) {
  const el = $("#input");
  const text = "@" + bot.name + " ";
  el.value = el.value.slice(0, atState.start) + text + el.value.slice(atState.end);
  const pos = atState.start + text.length;
  el.setSelectionRange(pos, pos);
  closeAt();
  el.focus();
  autoGrow();
  syncSend();
}

$("#input").addEventListener("input", refreshAt);
$("#input").addEventListener("compositionend", () => setTimeout(refreshAt, 0));
$("#input").addEventListener("blur", () => setTimeout(closeAt, 120));
window.addEventListener("resize", () => {
  if (atState.open) placeAtPop();
});
window.addEventListener("scroll", closeAt, true);

// 必须比下面那个「Enter 发送」的监听先跑，否则 Enter 会既选中又发送。
$("#input").addEventListener("keydown", (e) => {
  if (!atState.open) return;
  if (e.isComposing || e.keyCode === 229) return; // 输入法组词中，别抢键
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    e.stopImmediatePropagation();
    const n = atState.items.length;
    atState.index = (atState.index + (e.key === "ArrowDown" ? 1 : -1) + n) % n;
    paintAt();
    return;
  }
  if (e.key === "Enter" || e.key === "Tab") {
    e.preventDefault();
    e.stopImmediatePropagation();
    insertAt(atState.items[atState.index]);
    return;
  }
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopImmediatePropagation();
    closeAt();
  }
});

$("#input").addEventListener("input", () => {
  syncSend();
  autoGrow();
});

$("#btnStop").addEventListener("click", async () => {
  const group = currentGroup();
  if (group) {
    try {
      await post("/ai/groups/abort", { groupId: group.id });
    } catch (err) {
      $("#hint").textContent = err.message;
    }
    return;
  }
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

/* ---------------- 能力（商店 + 按 Bot 的配置与状态） ---------------- */

const capState = { list: [], runs: [], timer: null, busy: "", storeRows: [], store: null };

const CAP_RUN_LABEL = { running: "运行中", done: "完成", failed: "失败", canceled: "已取消" };

function tailPath(path, n = 2) {
  const parts = String(path || "").split(/[\\/]+/).filter(Boolean);
  return parts.length > n ? "…\\" + parts.slice(-n).join("\\") : String(path || "");
}

function fmtSize(bytes) {
  const n = Number(bytes) || 0;
  if (!n) return "";
  if (n < 1024 * 1024) return Math.round(n / 1024) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function enabledCaps() {
  return capState.list.filter((cap) => cap.enabled);
}

function syncSeg() {
  const tabs = $$(".tab").filter((el) => !el.hidden);
  const i = tabs.findIndex((el) => el.dataset.tab === taskState.tab);
  $("#seg").dataset.i = String(Math.max(0, i));
}

/* 只有勾了能力的 Bot 才有第三个页签；切到没勾的 Bot / 群聊就收起来 */
function syncCapTab() {
  const on = Boolean(currentBot()) && enabledCaps().length > 0;
  $("#tabCaps").hidden = !on;
  if (!on && taskState.tab === "caps") switchTab("chat");
  else syncSeg();
  $("#capCounts").textContent = enabledCaps().length ? `${enabledCaps().length} 个能力已启用` : "";
}

async function loadCaps() {
  const bot = currentBot();
  if (!bot) {
    capState.list = [];
    syncCapTab();
    return;
  }
  try {
    const data = await api(`/bots/${encodeURIComponent(bot.id)}/capabilities`);
    if (state.currentId !== bot.id) return;
    capState.list = data.capabilities || [];
  } catch (err) {
    capState.list = [];
  }
  syncCapTab();
  if (taskState.tab === "caps") renderCaps();
}

function capParamsHtml(cap) {
  const rows = (cap.params || [])
    .map((p) => {
      const key = String(p.key || "");
      const label = String(p.label || key);
      const val = cap.values && cap.values[key] !== undefined ? cap.values[key] : p.default ?? "";
      const type = String(p.type || "text");
      let field;
      if (type === "number") {
        field = `<input data-param="${escapeHtml(key)}" type="number" value="${escapeHtml(val)}" />`;
      } else if (type === "file") {
        // 清单/切点这类"给个文件"的参数，配一个系统选文件框，省得手抄路径
        field = `<input data-param="${escapeHtml(key)}" data-accept="${escapeHtml(p.accept || "")}" value="${escapeHtml(val)}" placeholder="留空或选一个文件" />
          <button type="button" class="btn tiny" data-act="pick-param" data-key="${escapeHtml(key)}">选择</button>`;
      } else if (type === "select" && Array.isArray(p.options)) {
        const opts = p.options
          .map((o) => {
            const v = typeof o === "object" ? o.value : o;
            const t = typeof o === "object" ? o.label || o.value : o;
            return `<option value="${escapeHtml(v)}"${String(v) === String(val) ? " selected" : ""}>${escapeHtml(t)}</option>`;
          })
          .join("");
        field = `<select data-param="${escapeHtml(key)}">${opts}</select>`;
      } else {
        field = `<input data-param="${escapeHtml(key)}" value="${escapeHtml(val)}" placeholder="${escapeHtml(p.placeholder || "")}" />`;
      }
      return `<div class="cap-row"><span class="cap-k">${escapeHtml(label)}</span>${field}</div>`;
    })
    .join("");
  return rows;
}

function capInputHtml(cap) {
  const first = (cap.inputs || [])[0];
  if (!first) return "";
  const key = String(first.key || "input");
  const accept = String(first.accept || "");
  return `<div class="cap-row">
      <span class="cap-k">${escapeHtml(first.label || "输入")}</span>
      <input data-input="${escapeHtml(key)}" data-accept="${escapeHtml(accept)}" placeholder="选一个文件，或直接填路径" />
      <button type="button" class="btn tiny" data-act="pick-input">选择</button>
    </div>`;
}

function capCard(cap) {
  const outText = cap.outDir ? tailPath(cap.outDir) : "未指定（用默认目录）";
  const ver = `v${escapeHtml(cap.version)}`;
  const deps = (cap.deps || []).map((d) => String(d.label || d.id || "")).filter(Boolean);
  return `<div class="cap-card" data-id="${escapeHtml(cap.id)}">
    <div class="cap-head">
      <span class="cap-name">${escapeHtml(cap.name)}</span>
      <span class="cap-ver">${ver}</span>
      <span class="cap-state" data-state>—</span>
      <span class="spacer"></span>
      <button type="button" class="btn tiny ghost" data-act="deps">检查依赖</button>
      <button type="button" class="btn tiny ghost" data-act="off">取消启用</button>
    </div>
    ${cap.summary ? `<p class="cap-sum">${escapeHtml(cap.summary)}</p>` : ""}
    ${capInputHtml(cap)}
    <div class="cap-row">
      <span class="cap-k">产物文件夹</span>
      <span class="cap-path" data-outpath title="${escapeHtml(cap.outDir || "")}">${escapeHtml(outText)}</span>
      <button type="button" class="btn tiny" data-act="pick-out">选择</button>
      <button type="button" class="btn tiny ghost" data-act="open-out">打开</button>
    </div>
    ${capParamsHtml(cap)}
    <div class="cap-actions">
      <button type="button" class="btn tiny primary" data-act="run">跑一次</button>
      <button type="button" class="btn tiny ghost" data-act="cancel" hidden>取消</button>
      <span class="cap-note" data-note>${deps.length ? "需要：" + escapeHtml(deps.join(" / ")) : ""}</span>
    </div>
  </div>`;
}

function renderCaps() {
  const box = $("#capList");
  const caps = enabledCaps();
  if (!caps.length) {
    box.innerHTML = `<div class="empty"><span>这只 Bot 还没启用能力。左下角「能力商店」装一个，再在 Bot 配置里勾上。</span></div>`;
    $("#capCounts").textContent = "";
    return;
  }
  box.innerHTML = caps.map(capCard).join("");
  $("#capCounts").textContent = `${caps.length} 个能力已启用`;
  for (const cap of caps) {
    const card = box.querySelector(`.cap-card[data-id="${cap.id}"]`);
    if (card && cap.lastRun) paintCapState(card, cap.lastRun);
  }
  refreshCapRuns();
}

function paintCapState(card, run) {
  const badge = card.querySelector("[data-state]");
  const note = card.querySelector("[data-note]");
  const cancel = card.querySelector('[data-act="cancel"]');
  if (!badge) return;
  if (!run) {
    badge.textContent = "—";
    badge.dataset.s = "";
    if (cancel) cancel.hidden = true;
    return;
  }
  const state = String(run.state || "");
  badge.textContent = CAP_RUN_LABEL[state] || state;
  badge.dataset.s = state;
  if (cancel) cancel.hidden = state !== "running";
  if (note) {
    const when = (run.endedAt || run.startedAt || "").replace("T", " ").slice(5);
    note.textContent =
      state === "running"
        ? `从 ${when} 开始跑`
        : `${when}${run.exitCode === null || run.exitCode === undefined ? "" : " · 退出码 " + run.exitCode}`;
  }
}

async function refreshCapRuns() {
  const bot = currentBot();
  if (!bot || taskState.tab !== "caps") return;
  try {
    const data = await api(`/capabilities/runs?botId=${encodeURIComponent(bot.id)}&limit=50`);
    if (state.currentId !== bot.id) return;
    capState.runs = data.runs || [];
  } catch (err) {
    return;
  }
  $$("#capList .cap-card").forEach((card) => {
    const run = capState.runs.find((r) => r.capId === card.dataset.id);
    if (run) paintCapState(card, run);
  });
}

function capOf(id) {
  return capState.list.find((c) => c.id === id) || null;
}

async function setCapEnabled(cap, enabled) {
  const bot = currentBot();
  if (!bot) return;
  try {
    await post(`/bots/${encodeURIComponent(bot.id)}/capabilities/${encodeURIComponent(cap.id)}`, { enabled });
    await loadCaps();
    toast(enabled ? `已给「${bot.name}」启用「${cap.name}」` : `已从「${bot.name}」摘掉「${cap.name}」`);
  } catch (err) {
    toast(`操作失败：${err.message}`);
  }
}

async function pickOutDir(cap, card) {
  const bot = currentBot();
  if (!bot) return;
  try {
    const picked = await post("/capabilities/pick-folder", { title: `选择「${cap.name}」的产物文件夹` });
    if (!picked.path) return;
    await post(`/bots/${encodeURIComponent(bot.id)}/capabilities/${encodeURIComponent(cap.id)}`, {
      outDir: picked.path,
    });
    cap.outDir = picked.path;
    const el = card.querySelector("[data-outpath]");
    if (el) {
      el.textContent = tailPath(picked.path);
      el.title = picked.path;
    }
    toast(`产物会落到 ${tailPath(picked.path, 3)}`);
  } catch (err) {
    toast(`选文件夹失败：${err.message}`);
  }
}

async function runCap(cap, card) {
  const bot = currentBot();
  if (!bot) return;
  const inputEl = card.querySelector("[data-input]");
  const values = {};
  for (const p of cap.params || []) {
    const el = card.querySelector(`[data-param="${p.key}"]`);
    if (!el) continue;
    values[p.key] = String(p.type || "text") === "number" ? Number(el.value) : el.value;
  }
  const note = card.querySelector("[data-note]");
  const btn = card.querySelector('[data-act="run"]');
  if (btn) btn.disabled = true;
  try {
    const data = await post("/capabilities/run", {
      botId: bot.id,
      capId: cap.id,
      input: inputEl ? inputEl.value.trim() : "",
      values,
    });
    paintCapState(card, data.run);
    if (note) note.textContent = "已启动，日志在这里看进度";
    toast(`「${cap.name}」跑起来了`);
  } catch (err) {
    if (note) note.textContent = err.message;
  } finally {
    if (btn) btn.disabled = false;
    refreshCapRuns();
  }
}

$("#capList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const card = btn.closest(".cap-card");
  const cap = capOf(card.dataset.id);
  if (!cap) return;
  const act = btn.dataset.act;
  const note = card.querySelector("[data-note]");
  if (act === "off") {
    await setCapEnabled(cap, false);
    return;
  }
  if (act === "pick-out") {
    await pickOutDir(cap, card);
    return;
  }
  if (act === "open-out") {
    if (!cap.outDir) {
      toast("还没指定产物文件夹，先点「选择」");
      return;
    }
    try {
      await post("/capabilities/open-folder", { path: cap.outDir });
    } catch (err) {
      toast(`打不开：${err.message}`);
    }
    return;
  }
  if (act === "pick-input") {
    const inputEl = card.querySelector("[data-input]");
    try {
      const picked = await post("/capabilities/pick-file", {
        title: `选择${(cap.inputs || [])[0]?.label || "输入文件"}`,
        accept: inputEl?.dataset.accept || "",
      });
      if (picked.path && inputEl) inputEl.value = picked.path;
    } catch (err) {
      toast(`选文件失败：${err.message}`);
    }
    return;
  }
  if (act === "pick-param") {
    const key = btn.dataset.key || "";
    const inputEl = card.querySelector(`[data-param="${key}"]`);
    try {
      const picked = await post("/capabilities/pick-file", {
        title: `选择${key}`,
        accept: inputEl?.dataset.accept || "",
      });
      if (picked.path && inputEl) inputEl.value = picked.path;
    } catch (err) {
      toast(`选文件失败：${err.message}`);
    }
    return;
  }
  if (act === "deps") {
    if (note) note.textContent = "检查中…";
    try {
      const data = await api(`/capabilities/deps?id=${encodeURIComponent(cap.id)}`);
      const rows = data.deps || [];
      if (note) {
        note.textContent = rows.length
          ? rows.map((d) => d.ok
              ? `✓ ${d.label || d.id}`
              : `✗ ${d.label || d.id}${d.detail ? " " + d.detail.split("\n")[0].slice(0, 80) : ""}${d.hint ? "（" + d.hint + "）" : ""}`).join("　")
          : "这个能力没声明依赖";
      }
    } catch (err) {
      if (note) note.textContent = err.message;
    }
    return;
  }
  if (act === "cancel") {
    const run = capState.runs.find((r) => r.capId === cap.id && r.state === "running");
    if (!run) return;
    try {
      await post(`/capabilities/runs/${encodeURIComponent(run.runId)}/cancel`, {});
      refreshCapRuns();
    } catch (err) {
      toast(`取消失败：${err.message}`);
    }
    return;
  }
  if (act === "run") await runCap(cap, card);
});

/* ---------------- 能力商店 ---------------- */

async function openCapStore() {
  openDlg($("#capStore"));
  await loadStore();
}

async function loadStore() {
  const note = $("#capStoreNote");
  note.textContent = "正在读取清单…";
  try {
    const data = await api("/capabilities/catalog");
    capState.store = data;
    capState.storeRows = data.capabilities || [];
    $("#capSrc").value = data.source || "";
    note.textContent = data.error
      ? data.error
      : capState.storeRows.length
        ? `共 ${capState.storeRows.length} 个能力 · 宿主 v${data.hostVersion}`
        : "清单里还没有能力";
    renderStore();
  } catch (err) {
    note.textContent = `读取失败：${err.message}`;
  }
}

function renderStore() {
  const box = $("#capStoreList");
  if (!capState.storeRows.length) {
    box.innerHTML = `<div class="empty"><span>没有可装的能力。先填商店源，再点「保存源」。</span></div>`;
    return;
  }
  box.innerHTML = capState.storeRows
    .map((row) => {
      const size = fmtSize(row.size);
      const ver = `v${escapeHtml(row.version)}`;
      let action;
      if (!row.installed) {
        action = `<button type="button" class="btn tiny primary" data-act="install">安装</button>`;
      } else if (row.update) {
        action = `<button type="button" class="btn tiny primary" data-act="install">更新到 ${ver}</button>
          <button type="button" class="btn tiny ghost" data-act="remove">卸载</button>`;
      } else {
        action = `<span class="cap-ins">已装 ${escapeHtml(row.installedVersion || row.version)}</span>
          <button type="button" class="btn tiny ghost" data-act="remove">卸载</button>`;
      }
      const meta = [ver, size, row.orphan ? "清单里没有（本地侧载）" : ""].filter(Boolean).join(" · ");
      return `<div class="cap-store-row" data-id="${escapeHtml(row.id)}">
        <div class="cap-store-main">
          <div class="cap-store-title">${escapeHtml(row.name)}<em>${meta}</em></div>
          <p class="cap-store-sum">${escapeHtml(row.summary || "（没写简介）")}</p>
        </div>
        <div class="cap-store-actions">${action}</div>
      </div>`;
    })
    .join("");
}

async function storeAction(id, act) {
  const row = capState.storeRows.find((r) => r.id === id);
  if (!row || capState.busy) return;
  const note = $("#capStoreNote");
  capState.busy = id;
  note.textContent = act === "install" ? `正在安装「${row.name}」…` : `正在卸载「${row.name}」…`;
  try {
    if (act === "install") {
      await post("/capabilities/install", { id });
      note.textContent = `「${row.name}」已${row.installed ? "更新" : "安装"}到 v${row.version}`;
    } else {
      await post("/capabilities/uninstall", { id });
      note.textContent = `「${row.name}」已卸载`;
    }
    await loadStore();
    await loadCaps();
    renderStore();
  } catch (err) {
    note.textContent = `${act === "install" ? "安装" : "卸载"}失败：${err.message}`;
  } finally {
    capState.busy = "";
  }
}

$("#capStoreList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const row = btn.closest(".cap-store-row");
  if (!row) return;
  const act = btn.dataset.act;
  if (act === "remove") {
    const item = capState.storeRows.find((r) => r.id === row.dataset.id);
    askConfirm(
      {
        title: "卸载能力",
        text: `确定卸载「<b>${escapeHtml(item?.name || row.dataset.id)}</b>」吗？`,
        box: "装在本机的这份会被删掉，所有 Bot 的勾选同时失效。",
        okLabel: "卸载",
      },
      () => storeAction(row.dataset.id, "remove"),
    );
    return;
  }
  await storeAction(row.dataset.id, act);
});

$("#capSrcSave").addEventListener("click", async () => {
  const source = $("#capSrc").value.trim();
  $("#capStoreNote").textContent = "正在读取清单…";
  try {
    await post("/capabilities/catalog", { source });
    await loadStore();
  } catch (err) {
    $("#capStoreNote").textContent = `保存失败：${err.message}`;
  }
});

$("#btnCaps").addEventListener("click", () => openCapStore());

/* ---------------- Bot 编辑里的能力多选 ---------------- */

async function fillEditorCaps(botId) {
  const box = $("#edCaps");
  box.innerHTML = `<span class="cap-hint">读取已安装能力…</span>`;
  try {
    const inst = (await api("/capabilities")).capabilities || [];
    state.capInstalled = inst.map((c) => c.id);
    const mine = botId
      ? ((await api(`/bots/${encodeURIComponent(botId)}/capabilities`)).capabilities || [])
      : [];
    const on = new Set(mine.filter((c) => c.enabled).map((c) => c.id));
    if (!inst.length) {
      box.innerHTML = `<span class="cap-hint">还没装任何能力。保存后点左下角「能力商店」装一个，再回来勾。</span>`;
      return;
    }
    box.innerHTML = inst
      .map(
        (c) => `<label class="cap-choice"><input type="checkbox" value="${escapeHtml(c.id)}"${on.has(c.id) ? " checked" : ""} />
          <span>${escapeHtml(c.name)}</span><em>v${escapeHtml(c.version)}</em></label>`,
      )
      .join("");
  } catch (err) {
    box.innerHTML = `<span class="cap-hint">读不到能力列表：${escapeHtml(err.message)}</span>`;
  }
}

async function saveEditorCaps(botId) {
  const boxes = $$("#edCaps input[type=checkbox]");
  if (!boxes.length) return;
  const on = new Set(boxes.filter((b) => b.checked).map((b) => b.value));
  for (const cid of state.capInstalled || []) {
    try {
      await post(`/bots/${encodeURIComponent(botId)}/capabilities/${encodeURIComponent(cid)}`, {
        enabled: on.has(cid),
      });
    } catch (err) {
      /* 单个能力失败不拦保存 */
    }
  }
}

/* ---------------- 页签 ---------------- */

const taskState = { list: [], open: new Set(), details: {}, tab: "chat", timer: null };

function switchTab(name) {
  taskState.tab = name;
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
  $$(".tab").forEach((el) => {
    const on = el.dataset.tab === name;
    el.classList.toggle("active", on);
  });
  $("#seg").dataset.i = name === "tasks" ? "1" : "0";
  $("#chatPane").hidden = name !== "chat";
  $("#taskPane").hidden = name !== "tasks";
  $("#capPane").hidden = name !== "caps";
  document.querySelector(".task-tools").hidden = name !== "tasks";
  if (name === "tasks") {
    loadTasks();
    if (!taskState.timer) taskState.timer = setInterval(loadTasks, 4000);
  } else if (taskState.timer) {
    clearInterval(taskState.timer);
    taskState.timer = null;
  }
  if (name === "caps") {
    renderCaps();
    if (!capState.timer) capState.timer = setInterval(refreshCapRuns, 4000);
  } else if (capState.timer) {
    clearInterval(capState.timer);
    capState.timer = null;
  }
  syncSeg();
}

$$(".tab").forEach((el) => {
  el.addEventListener("click", () => switchTab(el.dataset.tab));
});

/* ---------------- 任务板 ---------------- */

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
    list.innerHTML = `<div class="empty">${EMPTY_ICON}<span>还没有任务。点右上角「+ 新任务」派一件活出去。</span></div>`;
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
  stage.className = `chip-tag ${node.stage}`;
  stage.textContent = STAGE_TEXT[node.stage] || node.stage;
  head.append(stage);

  // 执行状态：谁在跑、跑第几次、心跳多久前。这一格就是"全程跟踪"的眼睛。
  if (node.dispatch) {
    const d = node.dispatch;
    const info = document.createElement("span");
    info.className = "chip-tag";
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
    q.className = "chip-tag ask";
    q.textContent = `待回答 ${node.pendingQuestions.length}`;
    head.append(q);
  }

  // 只在「卡住 / 已取消」时贴状态，其它情况 stage 已经说清了
  if (node.status === "blocked" || node.status === "canceled") {
    const st = document.createElement("span");
    st.className = `chip-tag ${node.status}`;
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
  who.className = "chip-tag";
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
        ? `<div class="body" style="color:var(--ink-3)">选项：${escapeHtml(q.options.join(" / "))}</div>`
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
    body.insertAdjacentHTML(
      "beforeend",
      `<div class="err">读消息失败：${escapeHtml(err.message)}</div>`
    );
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
      askConfirm(
        {
          title: "清理隔离目录",
          text: "删掉这个任务的隔离目录？",
          box: "分支会保留，里面是这次执行的提交。",
          okLabel: "清理",
        },
        () => taskAction("/ai/tasks/worktree", { taskId: node.id })
      );
    });
  }
  body.append(actions);

  try {
    const detail = await api(`/ai/tasks/detail?taskId=${encodeURIComponent(node.id)}`);
    if (detail.steps?.length) {
      const box = document.createElement("div");
      box.className = "task-steps";
      box.innerHTML =
        "<h4>步骤</h4>" +
        detail.steps
          .map((s) => `#${s.seq} ${s.name || "turn"} · ${s.status} · ${s.bot_id || "-"}`)
          .join("<br>");
      body.insertBefore(box, actions);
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
    body.insertAdjacentHTML(
      "beforeend",
      `<div class="err">读结果失败：${escapeHtml(err.message)}</div>`
    );
  }
}

async function taskAction(path, payload) {
  try {
    const data = await post(path, payload);
    if (!data.ok) throw new Error(data.reason || "操作失败");
    await loadTasks();
  } catch (err) {
    toast(err.message);
  }
}

/* ---------------- 新任务弹窗 ---------------- */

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
  if (!usable.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "（还没有可用的 Bot）";
    opt.disabled = true;
    opt.selected = true;
    select.append(opt);
  }
  $("#taskNote").textContent = usable.length ? "" : "还没有绑了 CLI 的 Bot，先去建一个。";
  openDlg($("#taskEditor"));
});

$("#btnTaskCancel").addEventListener("click", () => closeDlg($("#taskEditor")));

$("#taskForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = $("#taskForm").elements;
  try {
    const data = await post("/ai/tasks", {
      botId: f.namedItem("botId").value,
      title: f.namedItem("title").value.trim(),
      goal: f.namedItem("goal").value.trim(),
      workspace: (f.namedItem("workspace").value || "").trim(),
      autoRun: f.namedItem("autoRun").checked,
    });
    if (!data.ok) throw new Error(data.reason || "派活失败");
    closeDlg($("#taskEditor"));
    f.namedItem("title").value = "";
    f.namedItem("goal").value = "";
    f.namedItem("workspace").value = "";
    await loadTasks();
  } catch (err) {
    $("#taskNote").textContent = err.message;
  }
});

$("#btnTaskRefresh").addEventListener("click", () => loadTasks());

/* ---------------- CLI 管理 ---------------- */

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
    pill.className = "chip-tag";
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
  openDlg($("#cliPanel"));
  renderCliPanel();
  await loadClis();
  renderCliPanel();
});
$("#btnCliPanelClose").addEventListener("click", () => closeDlg($("#cliPanel")));
$("#btnCliRescan").addEventListener("click", async () => {
  $("#cliPanelNote").textContent = "正在重新检测…";
  await loadClis(true);
  renderCliPanel();
});
$("#btnInstallHide").addEventListener("click", () => {
  $("#installLog").hidden = true;
});

/* ---------------- 启动 ---------------- */

if (location.hash === "#tasks") switchTab("tasks");
window.addEventListener("hashchange", () => {
  const name = location.hash === "#tasks" ? "tasks" : "chat";
  if (name !== taskState.tab) switchTab(name);
});

(async function boot() {
  syncChips();
  syncSend();
  autoGrow();
  showVersion();
  // Bot 列表不等 CLI 探测：探测本机十几个 CLI 要几秒，等它首屏就白着。
  const clis = loadClis();
  await loadGroups();
  await loadBots();
  if (!state.bots.length) renderHead();
  await clis;
  renderBots();
  renderHead();
})();

/* 版本号 + 更新按钮都由桌面壳提供；浏览器里打开时整行收起来，不留空白条 */
async function showVersion() {
  const tauri = window.__TAURI__;
  try {
    const v = tauri?.app?.getVersion ? await tauri.app.getVersion() : "";
    if (v) $("#appVersion").textContent = "v" + v;
  } catch {
    /* 拿不到版本就当没有 */
  }
  setTimeout(() => {
    const row = document.querySelector(".side-foot-update");
    if (row) row.hidden = !$("#appVersion").textContent && $("#btnUpdate").hidden;
  }, 300);
}