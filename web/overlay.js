/* 创作节点浮层 + 闸门确认卡片。
   新形态：一个 Bot 装 dramakit skill 就能出片，不再有独立创作台页面。
   - 浮层：贴在编导对话右下角，读 GET /ai/studio/scan（后端扫盘，不查库）。
   - 卡片：编导在回复里写 〔卡片〕{...}，这里渲染成带「通过 / 打回」的块，
     点完 POST /ai/studio/card，后端写 epNN\state.json 的 gates 再叫一次编导。
   产物只看文件名并能在资源管理器里定位，不做预览。 */

(function () {
  const API = "/ai/studio";
  const POLL_MS = 5000;

  const state = {
    lib: "",
    projects: [],
    proj: null,
    ep: null,
    node: null,
    lastBot: null,
    folded: false,
    busy: false,
  };

  function $(sel, root) { return (root || document).querySelector(sel); }

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  async function req(path, opts = {}) {
    const o = { ...opts };
    o.headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    const res = await (window.MBAuth ? window.MBAuth.wrap(path, o) : fetch(path, o));
    const type = res.headers.get("content-type") || "";
    if (!type.includes("application/json")) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || data.reason || data.code || ("HTTP " + res.status));
    return data;
  }

  function botId() {
    return (window.MBView && window.MBView.botId && window.MBView.botId()) || "";
  }

  // ---------------------------------------------------------------- 拉数

  async function refresh() {
    const id = botId();
    const layer = $("#nodeLayer");
    if (!layer) return;
    if (!id) { layer.hidden = true; return; }
    if (state.busy) return;
    state.busy = true;
    try {
      const data = await req(`${API}/scan?botId=${encodeURIComponent(id)}`);
      state.lib = data.library || state.lib;
      state.projects = data.projects || [];
      pick();
      render();
    } catch (_err) {
      // 后端没起/没登录：浮层静默收起，别在对话上弹红条
      layer.hidden = true;
    } finally {
      state.busy = false;
      state.lastBot = id;
    }
  }

  function pick() {
    if (!state.projects.length) { state.proj = null; state.ep = null; return; }
    const keepProj = state.proj && state.projects.find((p) => p.dir === state.proj.dir);
    state.proj = keepProj || state.projects[0];
    const eps = state.proj.episodes || [];
    const keepEp = state.ep && eps.find((e) => e.dir === state.ep.dir);
    state.ep = keepEp || eps[eps.length - 1] || null;
    if (!state.ep) state.node = null;
  }

  // ---------------------------------------------------------------- 画

  function render() {
    const layer = $("#nodeLayer");
    if (!layer) return;
    if (!state.proj || !state.proj.episodes || !state.proj.episodes.length) {
      layer.hidden = true;
      return;
    }
    layer.hidden = false;
    layer.classList.toggle("folded", state.folded);

    $("#nodeProject").textContent = state.proj.name + (state.proj.product ? " · " + state.proj.product : "");
    const ep = state.ep;
    const done = ep ? ep.nodes.filter((n) => n.total > 0 && n.count >= n.total).length : 0;
    const gateTxt = ep ? gateSummary(ep.gates) : "";
    $("#nodeSub").textContent = ep
      ? `${ep.name} · ${ep.stage || "未开工"} · ${done}/${ep.nodes.length} 步齐${gateTxt ? " · " + gateTxt : ""}`
      : "";
    $("#nodeClose").textContent = state.folded ? "展开" : "收起";

    const eps = $("#nodeEpisodes");
    eps.innerHTML = "";
    for (const e of state.proj.episodes) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "node-ep" + (state.ep && e.dir === state.ep.dir ? " on" : "");
      b.textContent = e.name + (e.shots ? ` (${e.shots} 镜)` : "");
      b.onclick = (ev) => {
        ev.stopPropagation();
        state.ep = e;
        state.node = null;
        render();
      };
      eps.append(b);
    }

    const box = $("#nodeNodes");
    box.innerHTML = "";
    for (const n of (ep ? ep.nodes : [])) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "node-chip" + (n.total > 0 && n.count >= n.total ? " done" : " todo") +
        (state.node === n.key ? " on" : "");
      chip.innerHTML = `<span class="nm">${esc(n.name)}</span><span class="ct">${n.count}/${n.total}</span>`;
      chip.onclick = (ev) => {
        ev.stopPropagation();
        state.node = state.node === n.key ? null : n.key;
        render();
      };
      box.append(chip);
    }

    const files = $("#nodeFiles");
    const node = ep && state.node ? ep.nodes.find((n) => n.key === state.node) : null;
    if (!node) { files.hidden = true; files.innerHTML = ""; return; }
    files.hidden = false;
    files.innerHTML = `<h5>${esc(node.name)} 的产物 <span style="font-weight:400;color:var(--ink-3)">${esc(node.count)}/${esc(node.total)}</span></h5>`;
    if (!node.files || !node.files.length) {
      const p = document.createElement("div");
      p.className = "node-empty";
      p.textContent = "这一步还没有文件。";
      files.append(p);
      return;
    }
    for (const name of node.files) {
      const row = document.createElement("div");
      row.className = "node-file";
      const sp = document.createElement("span");
      sp.textContent = name;
      sp.title = name;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "定位";
      btn.onclick = (ev) => {
        ev.stopPropagation();
        reveal(node, name);
      };
      row.append(sp, btn);
      files.append(row);
    }
  }

  function gateSummary(gates) {
    const keys = ["G0", "G1", "G2", "G3"];
    const on = keys.filter((k) => gates && gates[k] && !gates[k].rejected);
    const bad = keys.filter((k) => gates && gates[k] && gates[k].rejected);
    let txt = on.length ? "过 " + on.join("/") : "";
    if (bad.length) txt += (txt ? " · " : "") + "打回 " + bad.join("/");
    return txt;
  }

  async function reveal(node, name) {
    if (!state.ep) return;
    const base = fileBase(node.key);
    if (!base) return;
    const abs = base + "\\" + name;
    const rel = state.lib && abs.startsWith(state.lib) ? abs.slice(state.lib.length + 1) : "";
    if (!rel) return;
    try {
      await req("/ai/library/reveal", { method: "POST", body: JSON.stringify({ rel }) });
    } catch (_e) { /* 定位失败不打扰对话 */ }
  }

  // 节点 → 文件落在哪一层。定妆是整部剧一份（cast.json / cast\），其余在本集目录下。
  function fileBase(key) {
    if (!state.ep) return "";
    if (key === "casting") return (state.proj && state.proj.dir) || "";
    const sub = {
      story: "", script: "", firstframe: "firstframe",
      visual: "media", subtitle: "sub", editor: "", qc: "",
    }[key];
    if (sub === undefined) return "";
    return sub ? state.ep.dir + "\\" + sub : state.ep.dir;
  }

  // ---------------------------------------------------------------- 确认卡片

  function mountCards(el, raw) {
    if (!el || !raw || String(raw).indexOf("〔卡片〕") < 0) return;
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
    const texts = [];
    while (walker.nextNode()) texts.push(walker.currentNode);
    for (const t of texts) {
      const m = /〔卡片〕\s*(\{[\s\S]{0,900}?\})/.exec(t.nodeValue || "");
      if (!m) continue;
      let meta = null;
      try { meta = JSON.parse(m[1]); } catch (_e) { continue; }
      const before = (t.nodeValue || "").slice(0, m.index);
      const after = (t.nodeValue || "").slice(m.index + m[0].length);
      const frag = document.createDocumentFragment();
      if (before.trim()) frag.append(document.createTextNode(before));
      frag.append(buildCard(meta));
      if (after.trim()) frag.append(document.createTextNode(after));
      t.parentNode.replaceChild(frag, t);
    }
  }

  function buildCard(meta) {
    const gate = String(meta.gate || "").toUpperCase();
    const dir = String(meta.dir || (state.ep && state.ep.dir) || "");
    const box = document.createElement("div");
    box.className = "gate-card";
    const head = document.createElement("div");
    head.className = "gc-head";
    head.innerHTML = `<b>闸门 ${esc(gate)} · ${esc(meta.title || "请确认")}</b><span>点完写进 state.json，编导会收到回执</span>`;
    box.append(head);
    if (meta.detail) {
      const d = document.createElement("div");
      d.className = "gc-detail";
      d.textContent = String(meta.detail);
      box.append(d);
    }
    if (dir) {
      const p = document.createElement("div");
      p.className = "gc-dir";
      p.textContent = dir;
      box.append(p);
    }
    const acts = document.createElement("div");
    acts.className = "gc-acts";
    const pass = document.createElement("button");
    pass.type = "button";
    pass.dataset.act = "pass";
    pass.textContent = "通过";
    const reject = document.createElement("button");
    reject.type = "button";
    reject.dataset.act = "reject";
    reject.textContent = "打回";
    acts.append(pass, reject);
    box.append(acts);

    async function send(action) {
      if (!dir) { box.append(note("这张卡没带目录，没法回写")); return; }
      if (!gate) { box.append(note("这张卡没带闸门号，没法回写")); return; }
      let reason = "";
      if (action === "reject") {
        reason = (window.prompt("打回理由（会一起给编导）：", "") || "").trim();
        if (!reason) return;
      }
      pass.disabled = true;
      reject.disabled = true;
      try {
        await req(`${API}/card`, {
          method: "POST",
          body: JSON.stringify({ dir, gate, action, reason }),
        });
        box.classList.add(action === "pass" ? "passed" : "rejected");
        acts.remove();
        box.append(note(action === "pass" ? "已通过，编导已收到。" : "已打回：" + reason));
        refresh();
      } catch (err) {
        pass.disabled = false;
        reject.disabled = false;
        box.append(note("回写失败：" + (err && err.message ? err.message : err)));
      }
    }

    pass.onclick = () => send("pass");
    reject.onclick = () => send("reject");
    return box;
  }

  function note(text) {
    const d = document.createElement("div");
    d.className = "gc-detail";
    d.textContent = text;
    return d;
  }

  // ---------------------------------------------------------------- 起

  function toggle() {
    state.folded = !state.folded;
    render();
  }

  function start() {
    const layer = $("#nodeLayer");
    if (!layer) return;
    const head = $("#nodeHead") || $(".node-head", layer);
    if (head) head.onclick = toggle;
    const close = $("#nodeClose");
    if (close) close.onclick = (ev) => { ev.stopPropagation(); toggle(); };
    setInterval(() => {
      if (document.hidden) return;
      refresh();
    }, POLL_MS);
    refresh();
  }

  window.MBNode = { refresh, mountCards, toggle };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
