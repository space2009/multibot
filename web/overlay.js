/* 创作节点条 + 闸门确认卡片。
   新形态：一个 Bot 装 dramakit skill 就能出片，没有独立创作台页面。
   - 节点条：贴在输入框正上方的一条，只有一行，读 GET /ai/studio/scan（后端扫盘）。
     样子是「剧名 · ep01 ｜ 剧本 - 分镜 - 定妆 - 首帧 - 画面 - 字幕 - 合成 - 成片」，
     每格前面一枚 13px 状态环：没开始只有浅底环，进行中按 count/total 走弧，满了变实心圆带白勾（SVG 画的，不是字符）；
     字色分三层——当前那格最重、已完成中等、未开始最淡，不用任何彩色。格与格之间是 CSS 画的短横。
   - 点节点往上弹窗（不是进二级）：文字显示内容、图片显示缩略图、视频直接能播，
     都走 GET /ai/studio/file（图片/视频靠 ?t= 带票，视频带 Range 能拖）。
   - 卡片：编导在正文里写 〔卡片〕{...}，渲染成带「通过 / 打回」的块，
     点完 POST /ai/studio/card，后端写 epNN\state.json 的 gates 再叫一次编导。 */

(function () {
  const API = "/ai/studio";
  const POLL_MS = 5000;
  const IMG = /\.(png|jpe?g|webp|gif|bmp)$/i;
  const VID = /\.(mp4|mov|webm|m4v)$/i;

  const state = {
    lib: "",
    projects: [],
    proj: null,
    ep: null,
    node: null,
    busy: false,
  };

  function $(sel, root) { return (root || document).querySelector(sel); }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function esc(v) {
    return String(v == null ? "" : v).replace(/[&<>"']/g, (c) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }

  const SVGNS = "http://www.w3.org/2000/svg";
  const R = 6.4;                       // 环半径，画布 16×16
  const C = 2 * Math.PI * R;           // 周长 ≈ 40.2，进度弧靠 dasharray 走

  function svg(tag, attrs) {
    const e = document.createElementNS(SVGNS, tag);
    Object.keys(attrs).forEach((k) => e.setAttribute(k, attrs[k]));
    return e;
  }

  // 一枚状态环：浅底环 → 按比例走的深色弧 → 满了变实心圆 + 白勾。
  // 三样都画好，靠 CSS 的 .filled 切换，不重建节点，进度变化就是弧长在动。
  function nodeMark(pct, done) {
    const m = svg("svg", { viewBox: "0 0 16 16", width: 13, height: 13, "aria-hidden": "true" });
    m.setAttribute("class", "ns-mark" + (done ? " filled" : ""));
    m.append(svg("circle", { class: "disc", cx: 8, cy: 8, r: R }));
    m.append(svg("circle", { class: "ring", cx: 8, cy: 8, r: R, fill: "none", "stroke-width": 1.7 }));
    m.append(svg("circle", {
      class: "arc", cx: 8, cy: 8, r: R, fill: "none", "stroke-width": 1.7,
      "stroke-linecap": "round", transform: "rotate(-90 8 8)",
      "stroke-dasharray": C.toFixed(2),
      "stroke-dashoffset": (C * (1 - Math.max(0, Math.min(100, pct)) / 100)).toFixed(2),
    }));
    m.append(svg("path", {
      class: "tick", d: "M5.1 8.2l1.9 1.9 3.9-4.3", fill: "none",
      "stroke-width": 1.8, "stroke-linecap": "round", "stroke-linejoin": "round",
    }));
    return m;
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

  // <img>/<video> 带不上请求头，票只能挂地址上（后端只对 GET 的 /ai/studio/file 认 ?t=）
  function fileUrl(rel) {
    const tok = window.MBAuth && window.MBAuth.token ? window.MBAuth.token() : "";
    const base = `${API}/file?rel=${encodeURIComponent(rel)}`;
    return tok ? base + "&t=" + encodeURIComponent(tok) : base;
  }

  function botId() {
    return (window.MBView && window.MBView.botId && window.MBView.botId()) || "";
  }

  // ---------------------------------------------------------------- 拉数

  async function refresh() {
    const strip = $("#nodeStrip");
    if (!strip) return;
    if (!botId()) { strip.hidden = true; closePop(); return; }
    if (state.busy) return;
    state.busy = true;
    try {
      const data = await req(`${API}/scan?botId=${encodeURIComponent(botId())}`);
      state.lib = data.library || state.lib;
      state.projects = data.projects || [];
      pick();
      render();
    } catch (_err) {
      // 后端没起/没登录：收起来，别在输入框上挂一条错东西
      strip.hidden = true;
      closePop();
    } finally {
      state.busy = false;
    }
  }

  function pick() {
    if (!state.projects.length) { state.proj = null; state.ep = null; state.node = null; return; }
    const keepProj = state.proj && state.projects.find((p) => p.dir === state.proj.dir);
    state.proj = keepProj || state.projects[0];
    const eps = state.proj.episodes || [];
    const keepEp = state.ep && eps.find((e) => e.dir === state.ep.dir);
    state.ep = keepEp || eps[eps.length - 1] || null;
    if (!state.ep) state.node = null;
  }

  // ---------------------------------------------------------------- 画条

  function render() {
    const strip = $("#nodeStrip");
    const rail = $("#nodeStripMain");
    if (!strip || !rail) return;
    const eps = (state.proj && state.proj.episodes) || [];
    if (!state.proj || !eps.length) { strip.hidden = true; rail.innerHTML = ""; hidePop(); return; }
    strip.hidden = false;
    rail.innerHTML = "";

    const i = eps.findIndex((e) => state.ep && e.dir === state.ep.dir);
    if (i > 0) rail.append(navBtn("‹", () => { shift(eps[i - 1]); }));
    rail.append(el("span", "ns-proj", `${state.proj.name} · ${state.ep.name}`));
    if (i >= 0 && i < eps.length - 1) rail.append(navBtn("›", () => { shift(eps[i + 1]); }));
    rail.append(el("span", "ns-sep"));

    // 第一个还没做完的格子算「当前」，字给最重；其余完成的中等、没开始的最淡
    const firstOpen = state.ep.nodes.findIndex((n) => !(n.total > 0 && n.count >= n.total));

    state.ep.nodes.forEach((n, idx) => {
      if (idx) rail.append(el("span", "ns-dash", "-"));
      const pct = n.total > 0 ? Math.round((n.count / n.total) * 100) : 0;
      const done = n.total > 0 && n.count >= n.total;
      const empty = !(n.count > 0);          // 一点产物都还没有：置灰、点不动
      const b = document.createElement("button");
      b.type = "button";
      b.className = "ns-chip"
        + (done ? " done" : "")
        + (idx === firstOpen ? " cur" : "")
        + (state.node === n.key ? " on" : "")
        + (empty ? " idle" : "");
      b.title = empty ? `${n.name}：还没有产物` : `${n.name}：${n.count}/${n.total}（点一下看产物）`;
      b.append(nodeMark(pct, done), document.createTextNode(n.name));
      if (empty) {
        b.disabled = true;
      } else {
        b.onclick = (ev) => {
          ev.stopPropagation();
          if (state.node === n.key) { closePop(); return; }
          state.node = n.key;
          render();
          openPop(n);
        };
      }
      rail.append(b);
    });

    // 弹窗跟着刷新（比如画面又出了两镜），但别在打字的时候抢焦点
    if (state.node) {
      const n = state.ep.nodes.find((x) => x.key === state.node);
      if (n) fillPop(n);
    }
  }

  function shift(ep) {
    state.ep = ep;
    state.node = null;
    closePop();
    render();
  }

  function navBtn(text, onclick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ns-back";
    b.textContent = text;
    b.onclick = (ev) => { ev.stopPropagation(); onclick(); };
    return b;
  }

  // ---------------------------------------------------------------- 产物弹窗

  function openPop(node) {
    const pop = $("#nodePop");
    if (!pop) return;
    pop.hidden = false;
    fillPop(node);
  }

  function hidePop() {
    const pop = $("#nodePop");
    if (pop) { pop.hidden = true; }
    const body = $("#nodePopBody");
    if (body) body.innerHTML = "";
  }

  function closePop() {
    hidePop();
    state.node = null;
    render();
  }

  function fillPop(node) {
    $("#nodePopTitle").textContent = node.name;
    $("#nodePopSub").textContent = `${node.count}/${node.total}`;
    const body = $("#nodePopBody");
    body.innerHTML = "";
    closeLight();

    // 分镜：把镜头列出来，不是把 script.json 原文糊上去
    if (node.key === "script" && node.shots && node.shots.length) { body.append(shotList(node.shots)); return; }
    // 定妆：角色卡（定妆图 + 名字 + 外形），不是 cast.json
    if (node.key === "casting" && node.chars && node.chars.length) { body.append(castList(node.chars)); return; }

    if (!node.files || !node.files.length) {
      body.append(el("div", "np-note", "这一步还没有文件。"));
      return;
    }

    const texts = node.files.filter((f) => !IMG.test(f) && !VID.test(f));
    const media = node.files.filter((f) => IMG.test(f) || VID.test(f));
    if (media.length) {
      const grid = el("div", "np-grid");
      if (node.key === "final" && media.length === 1) grid.classList.add("solo");
      for (const name of media) {
        const rel = relOf(node.key, name);
        const item = el("div", "np-item");
        if (IMG.test(name)) {
          const img = document.createElement("img");
          img.loading = "lazy";
          img.alt = name;
          img.src = fileUrl(rel);
          img.onclick = () => lightbox(img.src, name);
          item.append(img);
        } else {
          const v = document.createElement("video");
          v.controls = true;
          v.preload = "metadata";
          v.src = fileUrl(rel);
          item.append(v);
        }
        const cap = el("div", "np-name", name);
        cap.title = name + "（双击在资源管理器里定位）";
        cap.ondblclick = () => reveal(node.key, name);
        item.append(cap);
        grid.append(item);
      }
      body.append(grid);
    }
    if (texts.length) {
      const pre = el("pre", "np-text");
      pre.textContent = "读取中…";
      body.append(pre);
      loadText(node.key, texts[0]).then((txt) => {
        pre.textContent = txt || "（空文件）";
      }).catch((err) => {
        pre.textContent = "读不了：" + (err && err.message ? err.message : err);
      });
    }
  }

  // 分镜：一行一个镜头——镜号 / 场·时长·景别·角色 / 台词
  function shotList(shots) {
    const box = el("div", "np-shots");
    for (const s of shots) {
      const row = el("div", "np-shot");
      row.append(el("span", "np-sid", s.id || "—"));
      const meta = [s.scene, s.dur ? `${s.dur}s` : "", s.size, (s.chars || []).join("、")]
        .filter(Boolean).join(" · ");
      row.append(el("span", "np-smeta", meta || "—"));
      const line = el("span", "np-sline", s.line || "（无台词）");
      line.title = s.line || "";
      if (!s.line) line.classList.add("mute");
      row.append(line);
      box.append(row);
    }
    return box;
  }

  // 定妆：一张图一个角色，图能点开放大，下面挂名字和外形
  function castList(chars) {
    const box = el("div", "np-cast");
    for (const c of chars) {
      const card = el("div", "np-role");
      if (c.image) {
        const img = document.createElement("img");
        img.loading = "lazy";
        img.alt = c.name || "";
        img.src = fileUrl(c.image);
        img.onclick = () => lightbox(img.src, c.name || "");
        card.append(img);
      } else {
        card.append(el("div", "np-role-ph", "没有定妆图"));
      }
      card.append(el("div", "np-role-name", (c.name || "") + (c.locked ? " · 已锁" : "")));
      if (c.look) {
        const lk = el("div", "np-role-look", c.look);
        lk.title = c.look;
        card.append(lk);
      }
      box.append(card);
    }
    return box;
  }

  async function loadText(key, name) {
    const rel = relOf(key, name);
    const data = await req(`${API}/file?rel=${encodeURIComponent(rel)}`);
    return data.text || "";
  }

  // 大图挂到 body 上：弹窗自己有 overflow:hidden，挂在里面会被裁掉半张
  function lightbox(src, name) {
    closeLight();
    const back = el("div", "np-light");
    const img = document.createElement("img");
    img.src = src;
    img.alt = name;
    back.append(img);
    back.onclick = () => back.remove();
    document.body.append(back);
  }

  function closeLight() {
    document.querySelectorAll(".np-light").forEach((n) => n.remove());
  }

  // 节点 → 文件落在哪一层：定妆是整部剧一份，其余在本集目录下
  function fileBase(key) {
    if (!state.ep) return "";
    if (key === "casting") return (state.proj && state.proj.dir) || "";
    const sub = {
      story: "", script: "", editor: "", final: "",
      firstframe: "firstframe", visual: "media", subtitle: "sub",
    }[key];
    if (sub === undefined) return "";
    return sub ? state.ep.dir + "\\" + sub : state.ep.dir;
  }

  function relOf(key, name) {
    const base = fileBase(key);
    if (!base || !state.lib) return "";
    return base.slice(state.lib.length + 1) + "\\" + name;
  }

  async function reveal(key, name) {
    const rel = relOf(key, name);
    if (!rel) return;
    try {
      await req("/ai/library/reveal", { method: "POST", body: JSON.stringify({ rel }) });
    } catch (_e) { /* 定位失败不打扰对话 */ }
  }

  // ---------------------------------------------------------------- 确认卡片

  function mountCards(root, raw) {
    if (!root || !raw || String(raw).indexOf("〔卡片〕") < 0) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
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
    const box = el("div", "gate-card");
    const head = el("div", "gc-head");
    head.innerHTML = `<b>闸门 ${esc(gate)} · ${esc(meta.title || "请确认")}</b><span>点完写进 state.json，编导会收到回执</span>`;
    box.append(head);
    if (meta.detail) {
      const d = el("div", "gc-detail", "");
      d.textContent = String(meta.detail);
      box.append(d);
    }
    if (dir) box.append(el("div", "gc-dir", dir));

    const acts = el("div", "gc-acts");
    const pass = el("button", "", "通过");
    pass.type = "button";
    pass.dataset.act = "pass";
    const reject = el("button", "", "打回");
    reject.type = "button";
    reject.dataset.act = "reject";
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

  function note(text) { return el("div", "gc-detail", text); }

  // ---------------------------------------------------------------- 起

  // 输入框会长高（多行/附件），那条要一直贴着它的上沿：量实际高度写进变量。
  function trackComposer() {
    const composer = $("#composer");
    if (!composer) return;
    const put = () => {
      document.documentElement.style.setProperty("--composer-h", composer.offsetHeight + "px");
    };
    put();
    if (window.ResizeObserver) new ResizeObserver(put).observe(composer);
    else window.addEventListener("resize", put);
  }

  function start() {
    if (!$("#nodeStrip")) return;
    trackComposer();
    // 点条和弹窗以外的地方 → 收起弹窗（点节点本身不关，交给它自己切）
    document.addEventListener("click", (ev) => {
      const pop = $("#nodePop");
      if (!pop || pop.hidden) return;
      if (pop.contains(ev.target) || $("#nodeStrip").contains(ev.target)) return;
      closePop();
    });
    $("#nodePopClose").onclick = (ev) => { ev.stopPropagation(); closePop(); };
    setInterval(() => {
      if (document.hidden) return;
      refresh();
    }, POLL_MS);
    refresh();
  }

  window.MBNode = { refresh, mountCards };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
