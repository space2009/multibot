/* 人工确认卡片的通用渲染栈。
   任何 Bot 都能弹这一类卡（闸门、发邮件、删东西、花钱），这里只认字段，不认业务：
   - 数据来自 GET /ai/approvals?botId=，一卡一文件落后端，刷新、切会话都还在；
   - 位置在消息流末尾（#messages 里的最後一项），不盖在页面上 —— 人要一边看正文一边决定；
   - 状态只有「待点」和「已点」两种，已点变只读快照：一道竖线 + 动作 + 时间，不用彩色；
   - 要理由的动作就地展开一行输入，不用 window.prompt。

   归属：
   卡片属于「这个 Bot 的待决项」，不属于某条消息，所以不进气泡，只在对话末尾立一块。 */

(function () {
  const API = "/ai/approvals";
  const POLL_MS = 5000;

  const state = { botId: "", cards: [], settled: new Map(), busy: false };

  function $(sel, root) { return (root || document).querySelector(sel); }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  async function req(path, opts = {}) {
    const o = { ...opts };
    o.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    const res = await (window.MBAuth ? window.MBAuth.wrap(path, o) : fetch(path, o));
    const type = res.headers.get("content-type") || "";
    if (!type.includes("application/json")) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (!res.ok) {
      const d = data && data.detail;
      throw new Error((d && (d.reason || d.code)) || data.reason || data.detail || ("HTTP " + res.status));
    }
    return data;
  }

  function botId() {
    return (window.MBView && window.MBView.botId && window.MBView.botId()) || "";
  }

  function fmtTime(iso) {
    const s = String(iso || "");
    const m = /(\d{2}):(\d{2})/.exec(s.slice(11));
    return m ? m[1] + ":" + m[2] : s;
  }

  function actionLabel(card, id) {
    for (const a of card.actions || []) {
      if (String(a.id) === String(id)) return a.label || a.id;
    }
    return String(id || "");
  }

  // ---------------------------------------------------------------- 容器

  function ensureStack() {
    const msgs = $("#messages");
    if (!msgs) return null;
    let stack = $("#approvalStack");
    if (stack && stack.parentNode === msgs) {
      // 必须在末尾：历史重画会在它后面补消息
      if (msgs.lastElementChild !== stack) msgs.append(stack);
      return stack;
    }
    stack = el("div", "approval-stack");
    stack.id = "approvalStack";
    stack.hidden = true;
    msgs.append(stack);
    return stack;
  }

  function nearBottom(msgs) {
    if (!msgs) return true;
    return msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 90;
  }

  // ---------------------------------------------------------------- 拉数

  async function refresh() {
    const stack = ensureStack();
    if (!stack) return;
    const me = botId();
    if (!me) {
      stack.hidden = true;
      stack.innerHTML = "";
      state.cards = [];
      state.settled.clear();
      state.botId = "";
      return;
    }
    if (state.botId !== me) {
      // 换了 Bot：上一批「刚点过」的快照不再属于这里
      state.settled.clear();
      state.botId = me;
    }
    if (state.busy) return;
    state.busy = true;
    const stick = nearBottom($("#messages"));
    try {
      const data = await req(`${API}?botId=${encodeURIComponent(me)}`);
      const live = data.cards || [];
      const seen = new Set(live.map((c) => c.id));
      // 刚点过的卡后端已经不算「待点」了，但人还想看到自己刚做了什么：
      // 这一次会话里点过的卡留在原位显示成只读快照，换 Bot 或刷新页面才清。
      const merged = live.concat(
        [...state.settled.values()].filter((c) => !seen.has(c.id))
      );
      merged.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
      state.cards = merged;
      render();
      if (stick && !stack.hidden) {
        const msgs = $("#messages");
        if (msgs) msgs.scrollTop = msgs.scrollHeight;
      }
    } catch (_err) {
      // 后端没起 / 没登录：整块收起来，别在对话里挂一条错东西
      stack.hidden = true;
    } finally {
      state.busy = false;
    }
  }

  // ---------------------------------------------------------------- 画

  function render() {
    const stack = ensureStack();
    if (!stack) return;
    // 有人正在填理由就别重画，会把输入框吃掉
    if (stack.querySelector(".ap-reason")) return;
    stack.innerHTML = "";
    if (!state.cards.length) {
      stack.hidden = true;
      return;
    }
    stack.hidden = false;
    for (const card of state.cards) stack.append(buildCard(card));
  }

  function buildCard(card) {
    const done = String(card.state) === "decided";
    const box = el("div", "ap-card" + (done ? " done" : ""));

    const head = el("div", "ap-head");
    head.append(el("b", "ap-title", card.title || "确认"));
    box.append(head);

    if (card.detail) box.append(el("div", "ap-detail", String(card.detail)));

    const meta = [];
    const payload = card.payload || {};
    if (payload.dir) meta.push(String(payload.dir));
    if (payload.gate) meta.push("gate=" + String(payload.gate));
    if (meta.length) box.append(el("div", "ap-meta", meta.join(" · ")));

    if (done) {
      let text = actionLabel(card, card.action) + " · " + fmtTime(card.decided_at);
      if (card.reason) text += " · " + card.reason;
      box.append(el("div", "ap-done", text));
      // 回执没送到要一直挂着：重画一次就没了，人下次看还以为已经叫醒了。
      const notified = String(card.notified || "");
      if (notified.indexOf("failed:") === 0) {
        box.append(el("div", "ap-err", "回执没送到：" + notified.slice(7).trim()));
      }
      return box;
    }

    const acts = el("div", "ap-acts");
    for (const a of card.actions || []) {
      const b = el("button", "ap-btn" + (a.style === "primary" ? " primary" : ""), a.label || a.id);
      b.type = "button";
      b.onclick = () => {
        if (a.require_reason) openReason(box, card);
        else submit(box, card, a, "");
      };
      acts.append(b);
    }
    box.append(acts);
    return box;
  }

  function openReason(box, card) {
    if (box.querySelector(".ap-reason")) return;
    const act = (card.actions || []).find((a) => a.require_reason) || { id: "reject", label: "打回" };
    const wrap = el("div", "ap-reason");
    const ta = document.createElement("textarea");
    ta.rows = 2;
    ta.placeholder = "理由（会一起给它）";
    const ok = el("button", "ap-btn primary", "确认" + (act.label || ""));
    ok.type = "button";
    const cancel = el("button", "ap-btn", "取消");
    cancel.type = "button";
    ok.onclick = () => {
      const v = (ta.value || "").trim();
      if (!v) { ta.focus(); return; }
      submit(box, card, act, v);
    };
    cancel.onclick = () => wrap.remove();
    wrap.append(ta, ok, cancel);
    box.append(wrap);
    ta.focus();
  }

  async function submit(box, card, action, reason) {
    if (box.dataset.sending === "1") return;
    box.dataset.sending = "1";
    const btns = Array.prototype.slice.call(box.querySelectorAll("button"));
    btns.forEach((b) => { b.disabled = true; });
    const hint = el("div", "ap-hint", "正在回写…");
    box.append(hint);
    try {
      const data = await req(`${API}/${encodeURIComponent(card.id)}/decide`, {
        method: "POST",
        body: JSON.stringify({ action: action.id, reason: reason || "" }),
      });
      const done = (data && data.card) || {};
      const merged = { ...card, ...done };
      state.settled.set(merged.id, merged);
      const next = buildCard(merged);
      box.replaceWith(next);
      setTimeout(refresh, 300);
    } catch (err) {
      btns.forEach((b) => { b.disabled = false; });
      box.dataset.sending = "0";
      const msg = err && err.message ? err.message : String(err);
      if (hint.isConnected) {
        hint.className = "ap-err";
        hint.textContent = "没点上：" + msg;
      } else {
        box.append(el("div", "ap-err", "没点上：" + msg));
      }
    }
  }

  // ---------------------------------------------------------------- 起

  function start() {
    if (!$("#messages")) return;
    setInterval(() => {
      if (document.hidden) return;
      refresh();
    }, POLL_MS);
    refresh();
  }

  window.MBApproval = { refresh, start };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
