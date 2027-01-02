/* 短剧创作台前端（剧集视图）。
 *
 * 定位：跟「资产库面板」并列的主区视图，不新增页签，不改任何既有渲染逻辑。
 * 打开时把 chatPane 收起；点回任何 Bot / 小组，chatPane 会重新显示 ——
 * 这里用一个 MutationObserver 盯它，一旦它回来就自动退出，避免"看着像点错了"。
 *
 * 这一层只做三件事，跟后端分工一致：
 *   1. 把文件里的真相（作业单、首帧、尝试台账、cast）画成一块板；
 *   2. 三道闸门必须人点，点完写回 project.json / cast.json / 资产账；
 *   3. 「继续抽」「首批 3 镜放行」「单镜打回」三个动作单独给按钮，别混在刷新里。
 */
(function () {
  "use strict";

  const API = "/ai/studio";
  const $s = (sel, root = document) => (root || document).querySelector(sel);
  const $$s = (sel, root = document) => Array.from((root || document).querySelectorAll(sel));
  const esc = (text) =>
    String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");

  const STAGE_KEYS = ["story", "script", "casting", "firstframe", "visual", "subtitle", "editor", "qc"];

  const state = {
    projects: [],
    project: null,        // 当前项目的 detail
    episodeId: "",
    board: null,
    shotId: "",
    story: null,          // 这一集的剧本（story.md）与其解析结果
    storyEditing: false,  // 剧本页是否在「改字」模式
    expanded: new Set(),
    timer: 0,
    busy: false,
    workers: [],
    workerOpen: new Set(),
  };

  // ---------------------------------------------------------------- 请求

  async function req(path, options) {
    if (typeof window.api === "function") return window.api(path, options || {});
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...(options || {}),
    });
    const type = res.headers.get("content-type") || "";
    if (!type.includes("application/json")) throw new Error("HTTP " + res.status);
    const data = await res.json();
    if (!res.ok) throw new Error(data.reason || data.detail || "HTTP " + res.status);
    return data;
  }
  const post = (path, body) => req(path, { method: "POST", body: JSON.stringify(body || {}) });

  function hint(text, isErr) {
    const box = $s("#studioHint");
    if (!box) return;
    box.textContent = text || "";
    box.classList.toggle("err", !!isErr);
  }

  function say(text) {
    if (typeof window.toast === "function") window.toast(text);
    hint(text);
  }

  // ---------------------------------------------------------------- 开关面板

  function pane() {
    return $s("#studioPane");
  }

  function isOpen() {
    const box = pane();
    return !!box && !box.hidden;
  }

  function openPane() {
    const chat = $s("#chatPane");
    const asset = $s("#assetPane");
    if (chat) chat.hidden = true;
    if (asset) asset.hidden = true;
    const box = pane();
    if (box) box.hidden = false;
    if (!state.timer) state.timer = window.setInterval(() => {
      if (isOpen() && state.episodeId) refreshBoard({ silent: true });
      if (isOpen()) loadWorkers();
    }, 6000);
  }

  function closePane() {
    const box = pane();
    if (!box || box.hidden) return;
    box.hidden = true;
    const chat = $s("#chatPane");
    if (chat) chat.hidden = false;
    if (state.timer) {
      window.clearInterval(state.timer);
      state.timer = 0;
    }
  }

  function watchChat() {
    const chat = $s("#chatPane");
    if (!chat) return;
    new MutationObserver(() => {
      if (!chat.hidden && isOpen()) closePane();
    }).observe(chat, { attributes: true, attributeFilter: ["hidden"] });
  }

  // ---------------------------------------------------------------- 侧栏

  async function loadProjects() {
    try {
      const data = await req(API + "/projects");
      state.projects = data.projects || [];
    } catch (err) {
      state.projects = [];
      hint("读剧集清单失败：" + err.message, true);
    }
    paintSidebar();
  }

  function stageIndex(key) {
    const idx = STAGE_KEYS.indexOf(String(key || ""));
    return idx < 0 ? (String(key) === "approved" ? STAGE_KEYS.length : 0) : idx;
  }

  function dotClass(idx, status) {
    if (String(status) === "approved") return "ok";
    if (idx >= 3) return "warn";
    return "";
  }

  function paintSidebar() {
    const list = $s("#studioList");
    if (!list) return;
    if (!state.projects.length) {
      list.innerHTML = '<li class="studio-ep"><span class="bot-txt"><span class="bot-s">还没有剧集</span></span></li>';
      return;
    }
    const out = [];
    for (const row of state.projects) {
      const expanded = state.expanded.has(row.id);
      const active = state.project && state.project.project && state.project.project.id === row.id;
      out.push(
        '<li class="bot' + (active ? " active" : "") + '" data-studio-project="' + esc(row.id) + '">' +
          '<span class="av av-2">剧</span>' +
          '<span class="bot-txt">' +
            '<span class="bot-n">' + esc(row.name) + "</span>" +
            '<span class="bot-s">' + esc(row.brand + " · " + row.product) + " · " + row.episodes + " 集</span>" +
          "</span>" +
        "</li>"
      );
      if (!expanded) continue;
      const detail = active ? state.project : null;
      const eps = (detail && detail.episodes) || [];
      if (!eps.length) {
        out.push('<li class="bot studio-ep"><span class="bot-txt"><span class="bot-s">这一部还没建集</span></span></li>');
        continue;
      }
      for (const ep of eps) {
        const idx = stageIndex(ep.status);
        const on = ep.id === state.episodeId;
        out.push(
          '<li class="bot studio-ep' + (on ? " active" : "") + '" data-studio-ep="' + esc(ep.id) + '"' +
            ' data-studio-project-of="' + esc(row.id) + '">' +
            '<span class="studio-dot ' + dotClass(idx, ep.status) + '"></span>' +
            '<span class="bot-txt">' +
              '<span class="bot-n">' + esc(ep.label) + " · " + esc(ep.title || "") + "</span>" +
              '<span class="bot-s">' + esc(ep.stageLabel || "未开工") + "</span>" +
            "</span>" +
          "</li>"
        );
      }
    }
    list.innerHTML = out.join("");
  }

  // ---------------------------------------------------------------- 项目

  async function openProject(projectId) {
    try {
      const data = await req(API + "/projects/" + encodeURIComponent(projectId));
      state.project = data;
      state.expanded.add(projectId);
      const first = (data.episodes || [])[0];
      if (first) {
        state.episodeId = state.episodeId && (data.episodes || []).some((e) => e.id === state.episodeId)
          ? state.episodeId
          : first.id;
      } else {
        state.episodeId = "";
      }
      openPane();
      paintSidebar();
      paintHeader();
      paintProgress();
      await loadWorkers();
      if (state.episodeId) await refreshBoard();
      else paintEmptyBoard();
    } catch (err) {
      hint("打开剧集失败：" + err.message, true);
    }
  }

  function paintHeader() {
    const box = $s("#studioTitle");
    const pip = $s("#studioPip");
    const p = (state.project && state.project.project) || null;
    if (!box) return;
    if (!p) {
      box.innerHTML = "<b>剧集</b><span>左侧选一部剧或新建一部</span>";
      if (pip) pip.textContent = "";
      return;
    }
    box.innerHTML =
      "<b>" + esc(p.name) + "</b>" +
      "<span>" + esc(p.brand + " · " + p.product + " · " + p.aspect + " · " + p.style) +
      " · 配方 " + esc(p.recipeId) + " v" + esc(p.recipeVersion) + "</span>";
    const warnings = ((state.project.crew || {}).warnings || []).length;
    if (pip) {
      const director = (state.project.crew || {}).director || {};
      if (!p.directorBotId) {
        pip.textContent = "没绑编导 · 派不出去";
        pip.classList.add("warn");
      } else if (warnings) {
        pip.textContent = "通道缺件 " + warnings + " 处";
        pip.classList.add("warn");
      } else {
        pip.textContent = "编导：" + (director.name || p.directorBotId);
        pip.classList.remove("warn");
      }
    }
  }

  function paintProgress() {
    const box = $s("#studioProgress");
    if (!box) return;
    const ep = (state.project && (state.project.episodes || []).find((e) => e.id === state.episodeId)) || null;
    const cur = stageIndex((state.board && state.board.episode && state.board.episode.status) || (ep && ep.status) || "");
    const labels = {
      story: "剧本", script: "立项·分镜", casting: "定妆", firstframe: "首帧", visual: "画面出镜",
      subtitle: "字幕", editor: "剪辑", qc: "质检·审片",
    };
    box.innerHTML = STAGE_KEYS.map((key, idx) => {
      const cls = idx < cur ? "done" : idx === cur ? "now" : "";
      return '<span class="studio-step ' + cls + '"><i></i>' + labels[key] + "</span>";
    }).join("");
  }

  // ---------------------------------------------------------------- 剧本

  async function loadStory(opts) {
    if (!state.episodeId) {
      state.story = null;
      paintStory();
      return;
    }
    try {
      const data = await req(API + "/episodes/" + encodeURIComponent(state.episodeId) + "/story");
      state.story = data;
      paintStory();
    } catch (err) {
      if (!opts || !opts.silent) hint("读剧本失败：" + err.message, true);
    }
  }

  // 按「S1 场景（约 12 秒）」把正文切成一堆场卡片
  function storyCards(text) {
    const out = [];
    let block = null;
    for (const raw of String(text || "").split("\n")) {
      const s = raw.trim();
      const m = s.match(/^\*{0,2}\s*S(\d+)\s*(.*?)（\s*约\s*(\d+)\s*秒\s*）/);
      if (m) {
        if (block) out.push(block);
        block = { no: m[1], title: m[2].replace(/\*+/g, "").trim(), sec: m[3], rows: [] };
        continue;
      }
      if (block) block.rows.push(raw);
    }
    if (block) out.push(block);
    return out;
  }

  function storyLine(row) {
    const t = String(row || "").trim();
    const isAct = t.startsWith("（") || t.startsWith("(");
    const html = esc(t).replace(/【产品】/g, '<mark class="studio-mark">产品</mark>');
    return '<p class="' + (isAct ? "studio-scene-act" : "studio-scene-line") + '">' + html + "</p>";
  }

  function paintStory() {
    const box = $s("#studioStory");
    if (!box) return;
    const st = state.story;
    if (!st || !state.episodeId) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    const meta = st.meta || {};
    const scenes = meta.scenes || [];
    const marks = meta.productMarks || [];
    const problems = (st.check && st.check.problems) || [];
    const head =
      '<div class="studio-story-head">' +
        "<b>剧本</b>" +
        "<span>" + scenes.length + " 场 · " + (meta.totalSec || 0) + " / " + (st.targetDurationS || 0) + " 秒 · " +
          (meta.lineCount || 0) + " 句台词</span>" +
        (marks.length
          ? '<span class="studio-story-marks">产品露出 ' + marks.length + " 次：" +
            marks.map((x) => "S" + esc(x.scene)).join(" / ") + "</span>"
          : '<span class="studio-story-marks none">还没有产品露出</span>') +
        (st.locked ? '<span class="studio-story-lock on">已锁</span>' : '<span class="studio-story-lock">未锁</span>') +
        '<button class="studio-act" type="button" data-story-edit>' +
          (state.storyEditing ? "取消改字" : "改字") + "</button>" +
      "</div>";

    let body;
    if (state.storyEditing) {
      body =
        '<textarea id="studioStoryEdit" class="studio-story-edit" spellcheck="false">' +
          esc(st.text || "") + "</textarea>" +
        '<div class="studio-story-foot">' +
          '<button class="studio-act on" type="button" data-story-save>保存</button>' +
          '<span class="studio-story-note">改了剧本 G0 会自动作废，得重新锁一遍。</span>' +
        "</div>";
    } else if (!scenes.length) {
      body =
        '<div class="studio-empty">这一集还没有剧本。点上方「写剧本」让编导按剧情概要写一份，' +
        '或者点「改字」自己写。</div>';
    } else {
      body =
        '<div class="studio-story-body">' +
          storyCards(st.text).map((c) =>
            '<article class="studio-scene">' +
              "<header><b>S" + esc(c.no) + "</b><span>" + esc(c.title) + "</span>" +
                "<em>约 " + esc(c.sec) + " 秒</em>" +
                '<button class="studio-act" type="button" data-scene-rework="S' + esc(c.no) + '">重写这场</button>' +
              "</header>" +
              c.rows.filter((r) => String(r).trim()).map(storyLine).join("") +
            "</article>").join("") +
        "</div>";
    }

    const foot = problems.length
      ? '<ul class="studio-story-todo">' + problems.map((p) => "<li>" + esc(p) + "</li>").join("") + "</ul>"
      : '<div class="studio-story-ok">三条硬条件都过了，可以点「锁剧本」。</div>';
    box.innerHTML = head + body + foot;
  }

  async function storySave() {
    const ta = $s("#studioStoryEdit");
    if (!ta || !state.episodeId) return;
    try {
      const res = await req(API + "/episodes/" + encodeURIComponent(state.episodeId) + "/story", {
        method: "PUT",
        body: JSON.stringify({ text: ta.value }),
      });
      state.story = res;
      state.storyEditing = false;
      paintStory();
      say("剧本已保存");
      refreshBoard({ silent: true });
    } catch (err) {
      hint("存剧本失败：" + err.message, true);
    }
  }

  async function storyDispatch(scene, note) {
    if (!state.episodeId) return;
    try {
      const res = await post(API + "/episodes/" + encodeURIComponent(state.episodeId) + "/story", {
        scene: scene || "",
        note: note || "",
      });
      say(scene ? "已让编导只重写 " + scene + " 这一场" : "已派编导写剧本");
      if (!res.started) hint("编导正在跑上一轮，这轮没派出去", true);
      refreshBoard({ silent: true });
    } catch (err) {
      hint("派不出去：" + err.message, true);
    }
  }

  function sceneReworkDialog(scene) {
    const meta = (state.story && state.story.meta) || {};
    const scenes = meta.scenes || [];
    if (!scenes.length) {
      hint("这一集还没有场次，先让编导写剧本。", true);
      return;
    }
    const options = scenes.map((s) => ({
      value: "S" + s.no,
      label: "S" + s.no + " " + (s.title || "") + "（约 " + s.sec + " 秒）",
    }));
    dialog("重写某一场", [
      {
        name: "scene", label: "重写哪一场", type: "select",
        value: scene || options[0].value, options,
      },
      {
        name: "note", label: "想让它怎么改（可不填）", type: "textarea",
        placeholder: "例如：这场太软，冲突再狠一点；或者产品出现得太晚",
        note: "只重写选中的这一场，其他场一字不动；编导出 2–3 版，你挑一版替换。",
      },
    ], (form) => storyDispatch(form.scene, form.note));
  }

  // ---------------------------------------------------------------- 集与板

  async function refreshBoard(opts) {
    if (!state.episodeId) return;
    try {
      const data = await req(API + "/episodes/" + encodeURIComponent(state.episodeId) + "/board");
      state.board = data;
      if (!state.shotId || !(data.shots || []).some((s) => s.id === state.shotId)) {
        state.shotId = (data.shots || []).length ? data.shots[0].id : "";
      }
      paintHeader();
      paintProgress();
      paintShots();
      paintPreview();
      paintCrew();
      loadStory({ silent: true });
      if (!opts || !opts.silent) hint("");
      paintSidebar();
    } catch (err) {
      if (!opts || !opts.silent) hint("读这一集失败：" + err.message, true);
    }
  }

  function paintEmptyBoard() {
    const shots = $s("#studioShots");
    if (shots) shots.innerHTML = '<div class="studio-empty">这一部还没有集。点右上角「新建一集」。</div>';
    const pv = $s("#studioPreview");
    if (pv) pv.innerHTML = "";
  }

  function shotRow(shot) {
    const ff = shot.firstframe || {};
    const media = shot.media || {};
    const dots =
      (ff.count ? '<span class="studio-dot ok"></span>' : '<span class="studio-dot"></span>') +
      (media.exists ? '<span class="studio-dot ok"></span>' : '<span class="studio-dot"></span>') +
      (shot.subtitle ? '<span class="studio-dot ok"></span>' : '<span class="studio-dot"></span>');
    const tries = shot.attempts
      ? shot.attempts + (shot.lastFail ? " · " + esc(shot.lastFail) : "")
      : "—";
    return (
      '<tr data-studio-shot="' + esc(shot.id) + '"' + (shot.id === state.shotId ? ' class="sel"' : "") + ">" +
        "<td><b>" + esc(shot.id) + "</b></td>" +
        '<td class="studio-shot-note">' + esc(shot.durS || "") + "s</td>" +
        '<td class="studio-shot-line">' + (shot.line ? esc(shot.line) : '<span class="studio-shot-note">无台词</span>') + "</td>" +
        "<td>" + dots + "</td>" +
        '<td class="studio-shot-note">' + tries + "</td>" +
      "</tr>"
    );
  }

  function paintShots() {
    const box = $s("#studioShots");
    if (!box) return;
    const shots = (state.board && state.board.shots) || [];
    if (!shots.length) {
      box.innerHTML = '<div class="studio-empty">还没有作业单。点「分镜」让编导写 script.json。</div>';
      return;
    }
    box.innerHTML =
      '<table class="studio-table"><thead><tr>' +
        "<th>镜头</th><th>时长</th><th>台词</th><th>首帧/片/字</th><th>尝试</th>" +
      "</tr></thead><tbody>" +
      shots.map(shotRow).join("") +
      "</tbody></table>";
  }

  function currentShot() {
    return ((state.board || {}).shots || []).find((s) => s.id === state.shotId) || null;
  }

  /* 拼装预览：配方常量块 + 素材绑定 + 静态槽 + 时序块。
     人在这里只做一件事——看着这段文本判断"这么写能不能拍出这一镜"，不手写提示词。 */
  function buildVideoPrompt(shot) {
    const r = (state.board && state.board.recipe) || {};
    const noVo = String(shot.speaker || "none") === "none";
    const block = noVo ? r.constBlockNoVo || r.constBlock || "" : r.constBlock || "";
    const v = shot.visual || {};
    const parts = [];
    if (block) parts.push(block);
    parts.push(noVo ? "图1 是首帧。" : "图1 是首帧。音频1 是 " + (shot.speaker || "角色") + " 的音色。");
    const scene = [v.size, v.camera, v.blocking, v.env, v.emotion].filter(Boolean).join("；");
    if (scene) parts.push(scene);
    const beats = (v.beats || [])
      .map((b) => (b.t ? b.t + "s：" : "") + (b.action || ""))
      .filter(Boolean)
      .join("\n");
    if (beats) parts.push(beats);
    if (!noVo && shot.line) parts.push("台词：「" + shot.line + "」");
    if (r.negative) parts.push(r.negative);
    return parts.join("\n\n");
  }

  function buildFirstframePrompt(shot) {
    const r = (state.board && state.board.recipe) || {};
    const v = shot.visual || {};
    const parts = [];
    if (r.constBlock) parts.push(r.constBlock);
    parts.push("图1 是 " + ((shot.chars || [])[0] || "角色") + " 的形象参考。");
    const scene = [v.size, v.camera, v.blocking, v.env, v.emotion].filter(Boolean).join("；");
    if (scene) parts.push(scene);
    if (r.imageConst) parts.push(r.imageConst);
    return parts.join("\n\n");
  }

  function paintPreview() {
    const box = $s("#studioPreview");
    if (!box) return;
    const shot = currentShot();
    if (!shot) {
      box.innerHTML = '<div class="studio-empty">左边选一条镜头。</div>';
      return;
    }
    const attempts = shot.attempts || 0;
    const maxTries = (((state.board.recipe || {}).thresholds || {}).max_attempts) || 2;
    const over = attempts >= maxTries;
    box.innerHTML =
      '<div class="studio-card">' +
        "<h4>台词 <span style=\"font-weight:400\">" + esc(shot.id) + " · " + esc(shot.durS || "") + "s · " +
          (String(shot.speaker) === "none" ? "无台词" : "说话人 " + esc(shot.speaker)) + "</span>" +
          '<span class="sp">' +
            '<button class="studio-act" data-studio-rework="' + esc(shot.id) + '">打回重做</button>' +
            '<button class="studio-act" data-studio-retry="' + esc(shot.id) + '">继续抽</button>' +
          "</span>" +
        "</h4>" +
        (shot.line ? '<div class="studio-line-big">' + esc(shot.line) + "</div>"
                   : '<div class="studio-shot-note">本镜无台词：只出画面与环境声。</div>') +
        '<div class="studio-shot-note" style="margin-top:6px">已尝试 ' + attempts + " 次（上限 " + maxTries + "）" +
          (over ? " · 再抽要填理由" : "") +
          (shot.lastFail ? " · 上次失败：" + esc(shot.lastFail) : "") +
        "</div>" +
      "</div>" +
      '<div class="studio-card">' +
        "<h4>视频 prompt（配方拼装结果，只读）</h4>" +
        '<pre class="studio-pre">' + esc(buildVideoPrompt(shot)) + "</pre>" +
      "</div>" +
      '<div class="studio-card">' +
        "<h4>首帧 prompt（角色工位用）</h4>" +
        '<pre class="studio-pre">' + esc(buildFirstframePrompt(shot)) + "</pre>" +
      "</div>" +
      '<div class="studio-card">' +
        "<h4>这一镜的文件</h4>" +
        '<dl class="studio-kv">' +
          "<dt>首帧</dt><dd>" + (shot.firstframe && shot.firstframe.count
            ? esc((shot.firstframe.files || []).join("、"))
            : '<span class="studio-shot-note">还没出</span>') + "</dd>" +
          "<dt>成片片段</dt><dd>" + (shot.media && shot.media.exists
            ? esc(Math.round((shot.media.bytes || 0) / 1024) + " KB")
            : '<span class="studio-shot-note">还没跑</span>') + "</dd>" +
          "<dt>字幕</dt><dd>" + (shot.subtitle ? "已出" : '<span class="studio-shot-note">还没出</span>') + "</dd>" +
        "</dl>" +
      "</div>";
  }

  function paintCrew() {
    const box = $s("#studioCrew");
    if (!box) return;
    const cast = ((state.board || {}).cast || {}).chars || [];
    const membersById = {};
    for (const m of ((state.project && state.project.crew && state.project.crew.members) || [])) {
      membersById[m.botId] = m;
    }
    const rows = state.workers
      .filter((w) => w.parent_bot_id && membersById[w.parent_bot_id])
      .map((w) => {
        const open = state.workerOpen.has(w.id);
        const age = Math.max(0, Math.round(Date.now() / 1000 - Number(w.started_at || w.created_at || 0)));
        return (
          '<div class="studio-worker" data-studio-worker="' + esc(w.id) + '">' +
            '<div class="hd">' +
              '<span class="studio-dot ' + (w.state === "running" || w.state === "starting" ? "warn" : "ok") + '"></span>' +
              "<b>" + esc(w.label || w.id) + "</b>" +
              '<span class="st">' + esc(w.state || "") + " · " + age + "s</span>" +
            "</div>" +
            (open ? '<pre data-studio-tail="' + esc(w.id) + '">读中…</pre>' : "") +
          "</div>"
        );
      });
    box.innerHTML =
      "<h4>角色卡</h4>" +
      '<div class="studio-cast">' +
        (cast.length
          ? cast.map((c) => '<span class="' + (c.locked ? "lock" : "") + '">' +
              esc(c.name || c.id) + (c.locked ? " 已定稿" : " 待定稿") + "</span>").join("")
          : '<span>还没有角色卡</span>') +
      "</div>" +
      "<h4>工位动态</h4>" +
      (rows.length ? rows.join("") : '<div class="studio-shot-note">这一刻没有在跑的 worker。</div>');
    if (state.workerOpen.size) {
      for (const id of state.workerOpen) loadTail(id);
    }
  }

  async function loadWorkers() {
    try {
      const data = await req("/ai/workers/gui/board?recent=20");
      state.workers = (data.workers || []).filter((w) => w.parent_bot_id);
    } catch (_) {
      state.workers = [];
    }
    paintCrew();
  }

  async function loadTail(workerId) {
    const box = $s('[data-studio-tail="' + workerId + '"]');
    if (!box) return;
    try {
      const data = await req("/ai/workers/gui/" + encodeURIComponent(workerId) + "/tail?chars=900");
      box.textContent = data.text || "（还没有输出）";
    } catch (err) {
      box.textContent = "读不到输出：" + err.message;
    }
  }

  // ---------------------------------------------------------------- 动作

  async function dispatchStage(stage) {
    if (!state.episodeId) return;
    if (state.busy) return;
    state.busy = true;
    hint("正在给编导派「" + stage + "」…");
    try {
      const res = await post(API + "/episodes/" + encodeURIComponent(state.episodeId) + "/dispatch", { stage });
      say("已派给编导：" + stage + (res.started ? "" : "（编导没起轮）"));
      await refreshBoard();
    } catch (err) {
      // 后端已经带「派不出去：」前缀，这里别再套一层，否则会显示成两遍
      hint(err.message, true);
    } finally {
      state.busy = false;
    }
  }

  async function gate(key) {
    const p = state.project && state.project.project;
    if (!p) return;
    const gateText =
      key === "G0"
        ? "锁剧本：之后编导才按这份剧本拆分镜。剧本要改，回来点「改字」再重锁一遍。"
        : key === "G1"
        ? "锁脚本后分镜与台词不再改（要改就回编导重出作业单）。"
        : key === "G2"
          ? "定妆定稿：把 cast.json 里的定妆图与音色按当前文件指纹锁死。换脸换声要重新过这一关。"
          : "过审入库：把这一集写进资产账并置 approved。";
    const ok = await askConfirm({
      title: key === "G0" ? "确认锁剧本" : key === "G1" ? "确认锁脚本" : key === "G2" ? "确认定妆定稿" : "确认过审入库",
      text: gateText,
      okLabel: "确认通过",
      danger: false,
    });
    if (!ok) return;
    try {
      const res = await post(API + "/gates/" + key, {
        projectId: p.id,
        episodeId: state.episodeId || "",
      });
      say(key + " 已通过");
      if (res.filmId) hint(key + " 已通过 · " + res.filmId + " · " + res.shots + " 镜 · " + res.duration + "s");
      await openProject(p.id);
    } catch (err) {
      hint(key + " 没过：" + err.message, true);
    }
  }

  async function release() {
    if (!state.episodeId) return;
    try {
      await post(API + "/episodes/" + encodeURIComponent(state.episodeId) + "/firstframe/release", {});
      say("首批 3 镜已放行，编导接着跑其余镜头");
      await refreshBoard();
    } catch (err) {
      hint("放行失败：" + err.message, true);
    }
  }

  // ---------------------------------------------------------------- 表单弹窗

  function dialog(title, fields, onSubmit) {
    const dlg = document.createElement("dialog");
    dlg.className = "studio-dlg";
    dlg.innerHTML =
      "<form method=\"dialog\">" +
        "<h3>" + esc(title) + "</h3>" +
        fields.map((f) => {
          if (f.type === "textarea") {
            return "<label>" + esc(f.label) +
              "<textarea name=\"" + esc(f.name) + "\" placeholder=\"" + esc(f.placeholder || "") + "\">" +
              esc(f.value || "") + "</textarea></label>";
          }
          if (f.type === "select") {
            return "<label>" + esc(f.label) + "<select name=\"" + esc(f.name) + "\">" +
              (f.options || []).map((o) =>
                '<option value="' + esc(o.value) + '"' + (o.value === f.value ? " selected" : "") + ">" +
                esc(o.label) + "</option>").join("") +
              "</select></label>";
          }
          return "<label>" + esc(f.label) +
            "<input name=\"" + esc(f.name) + "\" value=\"" + esc(f.value || "") +
            "\" placeholder=\"" + esc(f.placeholder || "") + "\" /></label>";
        }).join("") +
        (fields.some((f) => f.note) ? '<div class="note">' + esc(fields.find((f) => f.note).note) + "</div>" : "") +
        '<div class="foot">' +
          '<button type="button" class="studio-act" data-x>取消</button>' +
          '<button type="submit" class="studio-act on">确定</button>' +
        "</div>" +
      "</form>";
    document.body.appendChild(dlg);
    dlg.addEventListener("click", (e) => {
      if (e.target.closest("[data-x]")) dlg.close();
    });
    dlg.addEventListener("close", () => dlg.remove());
    $s("form", dlg).addEventListener("submit", (e) => {
      e.preventDefault();
      const data = {};
      for (const el of $$s("[name]", dlg)) data[el.name] = el.value;
      dlg.close();
      onSubmit(data);
    });
    dlg.showModal();
    return dlg;
  }

  async function crewOptions() {
    let crews = [];
    try {
      const data = await req("/ai/crews");
      crews = (data.crews || []).filter((c) => !c.presetId || c.presetId === "drama7");
      if (!crews.length) crews = data.crews || [];
    } catch (_) {
      crews = [];
    }
    return crews.map((c) => ({
      value: c.id,
      label: c.name + (c.presetId ? " · " + c.presetId : ""),
      name: c.name,
    }));
  }

  async function productOptions() {
    // 产品只从资产库里选：手打一个差一个字的名字会建出空目录，编导拿着看零张图。
    let rows = [];
    try {
      const data = await req("/ai/assets/products");
      rows = (data.rows || []).filter((r) => r.registered && r.dir);
    } catch (_) {
      rows = [];
    }
    return rows.map((r) => ({
      value: r.product_id,
      label: (r.brand_name ? r.brand_name + " · " : "") + r.name,
    }));
  }

  async function newProjectDialog() {
    const crews = await crewOptions();
    if (!crews.length) {
      // 剧集必须挂在小组上才派得出单，所以没有小组就先别建，免得又建出个空壳。
      hint("先去「小组」建一个 drama7 生产小组，回来再建剧集。", true);
      return;
    }
    const products = await productOptions();
    if (!products.length) {
      hint("资产库里还没有产品：先去「资产」建一个产品、把包装图放进去，回来再建剧集。", true);
      return;
    }
    dialog("新建剧集", [
      { name: "name", label: "剧名", placeholder: "例如：深夜茶馆" },
      {
        name: "productId", label: "产品（来自资产库）", type: "select", value: products[0].value,
        options: products,
      },
      {
        name: "synopsis", label: "剧情概要（怎么讲这个故事）", type: "textarea",
        placeholder: "一句话到一段话都行。例如：白月光装委屈泼我一身，我用这支祛斑霜当场拆穿她。",
        note: "只填这一栏就够开工：其余都有默认值（9:16、单集、60 秒、写实）。钩子不用你写，编导会交 3 句让你挑。产品只能从资产库选，编导拿着那个目录自己进去看包装图。剧集必须挂在一个有编导的小组上：派单、返工、首帧放行都发给那个编导。",
      },
      { name: "aspect", label: "画幅", type: "select", value: "9:16", options: [
        { value: "9:16", label: "9:16 竖屏" }, { value: "16:9", label: "16:9 横屏" }, { value: "1:1", label: "1:1 方图" },
      ] },
      { name: "style", label: "风格", value: "写实" },
      { name: "episodes", label: "先建几集", value: "1" },
      {
        name: "crewId", label: "承接小组（必选）", type: "select", value: crews[0].value,
        options: crews,
      },
    ], async (form) => {
      if (!form.crewId) {
        hint("得选一个承接小组，不选就建不了。", true);
        return;
      }
      if (!form.productId) {
        hint("得选一个产品，不选就建不了。", true);
        return;
      }
      try {
        const res = await post(API + "/projects", form);
        say("剧集已建：" + (res.project ? res.project.name : form.name));
        await loadProjects();
        if (res.project) await openProject(res.project.id);
      } catch (err) {
        hint("建剧失败：" + err.message, true);
      }
    });
  }

  async function bindCrewDialog() {
    const p = state.project && state.project.project;
    if (!p) return;
    const crews = await crewOptions();
    if (!crews.length) {
      hint("现在一个小组都没有，先去「小组」建 drama7 再来绑。", true);
      return;
    }
    dialog("改承接小组", [
      {
        name: "crewId", label: "换成哪个小组", type: "select", value: p.crewId || crews[0].value,
        options: crews,
      },
      {
        name: "_", label: "", value: "",
        note: "换组之后派单发给新组的编导，新组的 CREW.md 里会写上这一集在哪；已经出的首帧和画面不重跑。",
      },
    ], async (form) => {
      try {
        const res = await post(API + "/projects/" + encodeURIComponent(p.id) + "/crew", {
          crewId: form.crewId,
        });
        state.project = res;
        paintHeader();
        await loadWorkers();
        say("已改承接到 " + ((res.crew || {}).director ? res.crew.director.name : form.crewId));
      } catch (err) {
        hint("改承组失败：" + err.message, true);
      }
    });
  }

  async function deleteProject() {
    const p = state.project && state.project.project;
    if (!p) return;
    const ok = await askConfirm({
      title: "删掉这部剧",
      text: "只删空壳：目录里除 project.json / cast.json 之外还有任何文件（定妆图、首帧、成片、作业单）就不给删，会告诉你在哪。真删之前先自己把文件搬走。",
      okLabel: "确认删",
    });
    if (!ok) return;
    try {
      await req(API + "/projects/" + encodeURIComponent(p.id), { method: "DELETE" });
      state.project = null;
      state.episodeId = "";
      state.board = null;
      state.expanded.delete(p.id);
      await loadProjects();
      closePane();
      say("剧集已删：" + p.name);
    } catch (err) {
      hint("删不掉：" + err.message, true);
    }
  }

  function retryDialog(shotId) {
    dialog("继续抽 " + shotId, [
      { name: "reason", label: "为什么还要再抽一次", type: "textarea", placeholder: "必须写清：这次要改哪个字段、期望变成什么样" },
      {
        name: "field", label: "这次改哪个字段", type: "select", value: "beats", options: [
          { value: "beats", label: "动作 beats" },
          { value: "line", label: "台词 line（断句/拆镜）" },
          { value: "dur_s", label: "时长 dur_s" },
          { value: "blocking", label: "站位 blocking" },
          { value: "emotion", label: "情绪 emotion" },
          { value: "firstframe", label: "先换首帧，不重跑视频" },
        ],
      },
      { name: "_", label: "", value: "", note: "规矩：每次重跑只改一个字段；不改就再抽是白花钱。" },
    ], async (form) => {
      try {
        await post(API + "/shots/" + encodeURIComponent(shotId) + "/attempts", {
          episodeId: state.episodeId,
          reason: form.reason,
          field: form.field,
        });
        say(shotId + " 已登记继续抽");
        await refreshBoard();
      } catch (err) {
        hint("登记失败：" + err.message, true);
      }
    });
  }

  function reworkDialog(shotId) {
    dialog("打回 " + shotId, [
      {
        name: "stage", label: "打回哪个环节", type: "select", value: "visual", options: [
          { value: "firstframe", label: "角色工位 · 重出首帧" },
          { value: "visual", label: "画面工位 · 重跑这一镜" },
          { value: "subtitle", label: "字务工位 · 重出字幕" },
          { value: "editor", label: "剪辑工位 · 重合成" },
        ],
      },
      { name: "note", label: "问题是什么", type: "textarea", placeholder: "例如：第三镜脸不像，或台词被念成了别人的" },
    ], async (form) => {
      try {
        await post(API + "/shots/" + encodeURIComponent(shotId) + "/rework", {
          episodeId: state.episodeId,
          stage: form.stage,
          note: form.note,
        });
        say(shotId + " 已打回 " + form.stage);
        await refreshBoard();
      } catch (err) {
        hint("打回失败：" + err.message, true);
      }
    });
  }

  async function newEpisode() {
    const p = state.project && state.project.project;
    if (!p) return;
    try {
      const res = await post(API + "/projects/" + encodeURIComponent(p.id) + "/episodes", {});
      say("已建 " + (res.episode ? res.episode.label : "新一集"));
      await openProject(p.id);
      if (res.episode) {
        state.episodeId = res.episode.id;
        await refreshBoard();
        paintSidebar();
      }
    } catch (err) {
      hint("建集失败：" + err.message, true);
    }
  }

  // ---------------------------------------------------------------- 事件

  function bind() {
    const list = $s("#studioList");
    if (list) {
      list.addEventListener("click", (e) => {
        const epEl = e.target.closest("[data-studio-ep]");
        if (epEl) {
          state.episodeId = epEl.getAttribute("data-studio-ep");
          const pid = epEl.getAttribute("data-studio-project-of");
          if (state.project && state.project.project && state.project.project.id === pid) {
            openPane();
            paintSidebar();
            paintProgress();
            state.shotId = "";
            refreshBoard();
          } else {
            openProject(pid);
          }
          return;
        }
        const prEl = e.target.closest("[data-studio-project]");
        if (prEl) openProject(prEl.getAttribute("data-studio-project"));
      });
    }

    const add = $s("#btnNewStudio");
    if (add) add.addEventListener("click", (e) => { e.preventDefault(); newProjectDialog(); });

    const back = $s("#studioBack");
    if (back) back.addEventListener("click", () => closePane());

    const g1 = $s("#studioG1");
    if (g1) g1.addEventListener("click", () => gate("G1"));
    const g2 = $s("#studioG2");
    if (g2) g2.addEventListener("click", () => gate("G2"));
    const g3 = $s("#studioG3");
    if (g3) g3.addEventListener("click", () => gate("G3"));
    const rel = $s("#studioReload");
    if (rel) rel.addEventListener("click", () => { loadProjects(); refreshBoard(); loadWorkers(); });

    const bindBtn = $s("#studioBindCrew");
    if (bindBtn) bindBtn.addEventListener("click", bindCrewDialog);
    const delBtn = $s("#studioDeleteProject");
    if (delBtn) delBtn.addEventListener("click", deleteProject);

    // 分镜行 / 中栏按钮 / worker 展开：统一在面板上做事件委托
    const body = pane();
    if (body) {
      body.addEventListener("click", (e) => {
        const retry = e.target.closest("[data-studio-retry]");
        if (retry) { retryDialog(retry.getAttribute("data-studio-retry")); return; }
        const re = e.target.closest("[data-studio-rework]");
        if (re) { reworkDialog(re.getAttribute("data-studio-rework")); return; }
        const w = e.target.closest("[data-studio-worker]");
        if (w) {
          const id = w.getAttribute("data-studio-worker");
          if (state.workerOpen.has(id)) state.workerOpen.delete(id);
          else state.workerOpen.add(id);
          paintCrew();
          return;
        }
        const row = e.target.closest("[data-studio-shot]");
        if (row) {
          state.shotId = row.getAttribute("data-studio-shot");
          paintShots();
          paintPreview();
        }
      });
    }

    // 阶段按钮：只有当前集在，才按"下一步/重派"两个含义工作
    const stageMap = { story: "#studioStageStory", script: "#studioStageScript", casting: "#studioStageCasting" };
    for (const [stage, sel] of Object.entries(stageMap)) {
      const el = $s(sel);
      if (el) el.addEventListener("click", () => dispatchStage(stage));
    }
    // 剧本页：改字 / 保存 / 单场重写（委托，重绘也不用重绑）
    const storyBox = $s("#studioStory");
    if (storyBox) {
      storyBox.addEventListener("click", (e) => {
        if (e.target.closest("[data-story-edit]")) {
          state.storyEditing = !state.storyEditing;
          paintStory();
          return;
        }
        if (e.target.closest("[data-story-save]")) {
          storySave();
          return;
        }
        const one = e.target.closest("[data-scene-rework]");
        if (one) sceneReworkDialog(one.getAttribute("data-scene-rework"));
      });
    }
    const g0 = $s("#studioG0");
    if (g0) g0.addEventListener("click", () => gate("G0"));
    // 单集操作条（首帧放行 / 画面 / 字幕 / 剪辑 / 质检 / 新一集）
    for (const stage of ["firstframe", "visual", "subtitle", "editor", "qc"]) {
      const el = $s("[data-studio-dispatch=\"" + stage + "\"]");
      if (el) el.addEventListener("click", () => dispatchStage(stage));
    }
    const relBtn = $s("#studioRelease");
    if (relBtn) relBtn.addEventListener("click", release);
    const epBtn = $s("#studioNewEp");
    if (epBtn) epBtn.addEventListener("click", newEpisode);

    watchChat();
  }

  async function boot() {
    if (!$s("#studioPane")) return;
    bind();
    await loadProjects();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }

  window.MBStudio = { open: openProject, close: closePane, reload: loadProjects, state };
})();
