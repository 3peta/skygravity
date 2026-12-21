"""HTML/CSS/JS frontend template for the SkyGravity v0.3 6-Pane Live Research Board."""

from __future__ import annotations

BOARD_HTML = r"""<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="google" content="notranslate" />
  <title>SkyGravity v0.3 · 6-Pane Live Research Board</title>
  <style>
    :root {
      --bg: #050a14;
      --blue-standby-1: #0b2447;
      --blue-standby-2: #071733;
      --border: rgba(148, 163, 184, 0.24);
      --text: #f1f5f9;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: radial-gradient(circle at 50% 0%, #102042 0%, var(--bg) 70%);
      color: var(--text);
      font-family: "Noto Sans CJK JP", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    .app {
      width: 100%;
      height: 100%;
      display: grid;
      grid-template-rows: auto 1fr;
      padding: 8px;
      gap: 8px;
    }
    .hud {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: rgba(11, 20, 38, 0.95);
      border: 1px solid rgba(56, 189, 248, 0.36);
      border-radius: 12px;
      padding: 7px 12px;
      box-shadow: 0 8px 22px rgba(0, 0, 0, 0.45);
      min-width: 0;
    }
    .hud-left {
      display: flex;
      align-items: center;
      gap: 9px;
      min-width: 0;
      flex: 1;
    }
    .brand {
      font-size: 12px;
      font-weight: 900;
      color: #38bdf8;
      background: rgba(56, 189, 248, 0.14);
      border: 1px solid rgba(56, 189, 248, 0.45);
      padding: 3px 9px;
      border-radius: 8px;
      white-space: nowrap;
    }
    .query {
      font-size: 13px;
      font-weight: 700;
      color: #f8fafc;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .hud-right {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-shrink: 0;
    }
    .chip {
      font-size: 11.5px;
      font-weight: 800;
      padding: 3px 9px;
      border-radius: 999px;
      background: rgba(30, 41, 59, 0.95);
      border: 1px solid rgba(148, 163, 184, 0.28);
      color: #cbd5e1;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    .chip.running { border-color: #38bdf8; color: #7dd3fc; background: rgba(12, 74, 110, 0.35); }
    .chip.confirm { border-color: #f59e0b; color: #fcd34d; background: rgba(120, 53, 15, 0.45); }
    .chip.done    { border-color: #22c55e; color: #86efac; background: rgba(20, 83, 45, 0.45); }
    .layout-btn {
      border: 1px solid rgba(148, 163, 184, 0.32);
      background: #1e293b;
      color: #e2e8f0;
      font-size: 11px;
      font-weight: 800;
      padding: 3px 8px;
      border-radius: 8px;
      cursor: pointer;
    }
    .layout-btn:hover { background: #334155; }

    /* Responsive 6-pane grid: 2x3 for tall right-side panels, 3x2 for wide viewports */
    .grid {
      display: grid;
      gap: 8px;
      min-height: 0;
      grid-template-columns: repeat(3, 1fr);
      grid-template-rows: repeat(2, 1fr);
    }
    .grid.layout-2x3 {
      grid-template-columns: repeat(2, 1fr);
      grid-template-rows: repeat(3, 1fr);
    }
    @media (max-aspect-ratio: 6/5) {
      .grid.layout-auto {
        grid-template-columns: repeat(2, 1fr);
        grid-template-rows: repeat(3, 1fr);
      }
    }

    .slot {
      position: relative;
      border-radius: 13px;
      overflow: hidden;
      border: 1.5px solid var(--border);
      background: #091326;
      display: flex;
      flex-direction: column;
      min-height: 0;
      box-shadow: 0 10px 26px rgba(0, 0, 0, 0.42);
      transition: border-color 220ms ease, box-shadow 220ms ease;
    }
    .slot.is-active {
      border-color: var(--slot-color);
      box-shadow: 0 0 0 1px color-mix(in srgb, var(--slot-color) 35%, transparent), 0 10px 26px rgba(0, 0, 0, 0.5);
    }

    .slot-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 5px 10px;
      background: rgba(8, 15, 30, 0.96);
      border-bottom: 1px solid rgba(148, 163, 184, 0.16);
      z-index: 3;
      flex-shrink: 0;
    }
    .slot-title {
      display: flex;
      align-items: center;
      gap: 6px;
      min-width: 0;
      font-size: 12px;
      font-weight: 800;
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 999px;
      background: var(--slot-color);
      flex-shrink: 0;
    }
    .slot-site {
      font-size: 10.5px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .slot-status {
      font-size: 10.5px;
      font-weight: 800;
      padding: 2px 7px;
      border-radius: 999px;
      background: rgba(30, 41, 59, 0.9);
      color: #cbd5e1;
      white-space: nowrap;
      flex-shrink: 0;
    }

    .slot-stage {
      position: relative;
      flex: 1;
      min-height: 0;
      overflow: hidden;
    }

    /* ===== Calm Blue Standby Screen ===== */
    .standby-screen {
      position: absolute;
      inset: 0;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 8px;
      background:
        linear-gradient(rgba(56, 189, 248, 0.06) 1px, transparent 1px),
        linear-gradient(90deg, rgba(56, 189, 248, 0.06) 1px, transparent 1px),
        radial-gradient(circle at 50% 35%, #12366b 0%, var(--blue-standby-1) 48%, var(--blue-standby-2) 100%);
      background-size: 28px 28px, 28px 28px, 100% 100%;
      color: #bae6fd;
      text-align: center;
      padding: 12px;
    }
    .standby-code {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      font-weight: 800;
      letter-spacing: 0.14em;
      color: #7dd3fc;
      background: rgba(2, 132, 199, 0.22);
      border: 1px solid rgba(56, 189, 248, 0.42);
      padding: 4px 12px;
      border-radius: 999px;
    }
    .standby-sub {
      font-size: 12px;
      color: rgba(186, 230, 253, 0.72);
      font-weight: 600;
    }

    /* ===== Real Live Webpage Frame View ===== */
    .web-stage {
      position: absolute;
      inset: 0;
      background: #0f172a;
      display: none;
    }
    .web-stage.visible { display: block; }
    .web-img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      object-position: top left;
      display: block;
    }
    .web-hl {
      position: absolute;
      border: 2.5px solid var(--slot-color);
      background: color-mix(in srgb, var(--slot-color) 18%, transparent);
      border-radius: 6px;
      pointer-events: none;
      box-shadow: 0 0 14px color-mix(in srgb, var(--slot-color) 45%, transparent);
      transition: all 240ms cubic-bezier(0.22, 1, 0.36, 1);
      display: none;
    }

    /* ===== Lead Synthesis Report View ===== */
    .report-stage {
      position: absolute;
      inset: 0;
      display: none;
      flex-direction: column;
      padding: 9px 11px;
      gap: 6px;
      background: linear-gradient(180deg, #0d1629 0%, #09101f 100%);
      overflow: hidden;
    }
    .report-stage.visible { display: flex; }
    .rep-cards {
      display: flex;
      flex-direction: column;
      gap: 5px;
      flex: 1;
      min-height: 0;
      overflow: hidden;
    }
    .rep-card {
      display: flex;
      align-items: flex-start;
      gap: 6px;
      background: rgba(20, 31, 54, 0.92);
      border: 1px solid rgba(148, 163, 184, 0.18);
      border-left: 3.5px solid transparent;
      border-radius: 7px;
      padding: 5px 8px;
      font-size: 11.2px;
      line-height: 1.38;
      color: #f1f5f9;
    }
    .rep-tag {
      font-size: 10px;
      font-weight: 900;
      padding: 1px 6px;
      border-radius: 5px;
      color: #06101f;
      white-space: nowrap;
      margin-top: 1px;
    }
    .rep-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 10.5px;
      background: rgba(15, 23, 42, 0.92);
      border: 1px solid rgba(148, 163, 184, 0.2);
      border-radius: 7px;
      overflow: hidden;
    }
    .rep-table th, .rep-table td {
      padding: 3px 7px;
      border-bottom: 1px solid rgba(148, 163, 184, 0.12);
      text-align: left;
    }
    .rep-table th { background: rgba(30, 41, 59, 0.95); color: #94a3b8; font-weight: 800; }
    .rep-table td.hi { color: #7dd3fc; font-weight: 800; }
    .rep-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding-top: 5px;
      border-top: 1px solid rgba(148, 163, 184, 0.16);
      flex-shrink: 0;
    }
    .rep-hint { font-size: 11px; color: #94a3b8; font-weight: 700; }
    .rep-hint.waiting { color: #fcd34d; }
    .rep-hint.done    { color: #2dd4bf; }
    .rep-btn {
      border: 1px solid rgba(245, 158, 11, 0.65);
      background: linear-gradient(180deg, #d97706 0%, #b45309 100%);
      color: #fff;
      font-size: 11px;
      font-weight: 800;
      padding: 5px 10px;
      border-radius: 8px;
      white-space: nowrap;
    }
    .rep-btn.pulse { box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.45), 0 0 18px rgba(245, 158, 11, 0.55); }
    .rep-btn.done  { border-color: #2dd4bf; background: linear-gradient(180deg, #0d9488 0%, #0f766e 100%); box-shadow: none; }

    /* ===== Per-Slot AI Cursor + Tachikoma Thought Bubble ===== */
    .cursor-layer {
      position: absolute;
      inset: 0;
      pointer-events: none;
      z-index: 10;
      display: none;
    }
    .cursor-layer.visible { display: block; }
    .ai-cursor {
      position: absolute;
      left: 50%;
      top: 50%;
      transition: left 360ms cubic-bezier(0.22, 1, 0.36, 1), top 360ms cubic-bezier(0.22, 1, 0.36, 1);
      filter: drop-shadow(0 4px 10px rgba(0,0,0,0.6)) drop-shadow(0 0 9px color-mix(in srgb, var(--slot-color) 65%, transparent));
    }
    .ai-cursor svg {
      width: 34px;
      height: 34px;
      display: block;
      transform: translate(-5px, -4px);
      transition: transform 90ms ease;
    }
    .ai-cursor.clicking svg { transform: translate(-5px, -4px) scale(0.82); }
    .ai-tag {
      position: absolute;
      left: 22px;
      top: 22px;
      background: var(--slot-badge);
      color: #fff;
      font-size: 10.5px;
      font-weight: 800;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1.5px solid #fff;
      white-space: nowrap;
      box-shadow: 0 3px 10px rgba(0,0,0,0.45);
    }
    .ai-cursor.flip-left .ai-tag { left: auto; right: 12px; }
    .ai-cursor.flip-up .ai-tag   { top: -24px; }

    .ai-bubble {
      position: absolute;
      left: 20px;
      bottom: 38px;
      width: max-content;
      max-width: 240px;
      background: rgba(10, 16, 30, 0.96);
      color: #f8fafc;
      border: 1.8px solid var(--slot-color);
      border-radius: 13px 13px 13px 4px;
      padding: 5px 10px;
      font-size: 11.5px;
      font-weight: 700;
      line-height: 1.36;
      box-shadow: 0 6px 18px rgba(0,0,0,0.5), 0 0 12px color-mix(in srgb, var(--slot-color) 35%, transparent);
      opacity: 0;
      transform: scale(0.88) translateY(4px);
      transition: opacity 200ms ease, transform 220ms cubic-bezier(0.22, 1, 0.36, 1);
      white-space: normal;
    }
    .ai-bubble.show { opacity: 1; transform: scale(1) translateY(0); }
    .ai-cursor.flip-center .ai-bubble { left: 0; right: auto; transform: translateX(-50%) scale(0.92); border-radius: 13px; }
    .ai-cursor.flip-center .ai-bubble.show { transform: translateX(-50%) scale(1); }
    .ai-cursor.flip-left .ai-bubble { left: auto; right: 12px; border-radius: 13px 13px 4px 13px; }
    .ai-cursor.flip-down .ai-bubble { bottom: auto; top: 48px; border-radius: 4px 13px 13px 13px; }
    .ai-cursor.flip-center.flip-down .ai-bubble { border-radius: 13px; }
    .ai-cursor.flip-left.flip-down .ai-bubble { border-radius: 13px 4px 13px 13px; }
    .ai-cursor.flip-up .ai-bubble { bottom: 66px; top: auto; }

    .ripple {
      position: absolute;
      width: 14px;
      height: 14px;
      margin-left: -7px;
      margin-top: -7px;
      border-radius: 999px;
      border: 3px solid var(--slot-color);
      animation: burst 460ms cubic-bezier(0.16, 1, 0.3, 1) forwards;
    }
    @keyframes burst {
      0% { transform: scale(0.5); opacity: 1; }
      100% { transform: scale(4.4); opacity: 0; }
    }
  </style>
</head>
<body>
  <div class="app">
    <header class="hud">
      <div class="hud-left">
        <span class="brand">SkyGravity v0.3 · 6-Pane</span>
        <span id="hud-query" class="query">待機中 — 調査・検索リクエストが来ると自動で並列稼働します</span>
      </div>
      <div class="hud-right">
        <span id="hud-phase" class="chip">待機中 · 0/6</span>
        <span class="chip">物理カーソル占有: 0%</span>
        <span id="hud-clock" class="chip">00:00</span>
        <button id="layout-toggle" class="layout-btn" type="button" title="レイアウト切替">Auto</button>
      </div>
    </header>
    <main id="grid" class="grid layout-auto"></main>
  </div>

  <script>
    const grid = document.getElementById("grid");
    const slotEls = {};
    const lastClickSeq = {};
    const lastFrameSeq = {};
    let forcedLayout = null;
    let sessionState = null;

    function buildSlots() {
      grid.replaceChildren();
      for (let i = 1; i <= 6; i++) {
        const el = document.createElement("section");
        el.className = "slot";
        el.id = `slot-${i}`;
        el.innerHTML = `
          <div class="slot-head">
            <div class="slot-title">
              <span class="dot"></span>
              <span class="slot-label">Slot ${i}</span>
              <span class="slot-site"></span>
            </div>
            <span class="slot-status">STANDBY</span>
          </div>
          <div class="slot-stage">
            <div class="standby-screen">
              <div class="standby-code">SLOT 0${i} · STANDBY</div>
              <div class="standby-sub">待機中 · 並列タスク割当待ち</div>
            </div>
            <div class="web-stage">
              <img class="web-img" alt="Live webpage slot ${i}" />
              <div class="web-hl"></div>
            </div>
            <div class="report-stage">
              <div class="rep-cards"></div>
              <table class="rep-table" style="display:none"><thead></thead><tbody></tbody></table>
              <div class="rep-foot">
                <span class="rep-hint"></span>
                <span class="rep-btn">結果を保存・共有</span>
              </div>
            </div>
            <div class="cursor-layer">
              <div class="ai-cursor">
                <div class="ai-bubble"></div>
                <svg viewBox="0 0 36 36" fill="none">
                  <path d="M5 4L14.2 31.2L18.4 20.6L29 16.4L5 4Z"
                        fill="var(--slot-color)" stroke="#FFFFFF" stroke-width="2.6" stroke-linejoin="round" />
                </svg>
                <div class="ai-tag"></div>
              </div>
            </div>
          </div>
        `;
        grid.appendChild(el);
        slotEls[i] = el;
        lastClickSeq[i] = 0;
        lastFrameSeq[i] = 0;
      }
    }

    function applyLayout(layout) {
      grid.classList.remove("layout-auto", "layout-2x3", "layout-3x2");
      grid.classList.add(`layout-${layout}`);
      const btn = document.getElementById("layout-toggle");
      btn.textContent = layout === "auto" ? "Auto" : layout;
    }

    function renderState(data) {
      sessionState = data.session;
      document.getElementById("hud-query").textContent = data.session.query || "";
      const phaseEl = document.getElementById("hud-phase");
      phaseEl.textContent = `${data.session.phase_label} · ${data.active_count}/6`;
      phaseEl.className = `chip ${data.session.phase === "standby" ? "" : data.session.phase}`;
      if (!forcedLayout) {
        applyLayout(data.session.layout || "auto");
      }

      for (const s of data.slots) {
        const el = slotEls[s.id];
        if (!el) continue;
        el.style.setProperty("--slot-color", s.color);
        el.style.setProperty("--slot-badge", s.badge_bg);
        el.classList.toggle("is-active", s.mode !== "standby");
        el.dataset.mode = s.mode;

        el.querySelector(".slot-label").textContent = s.label;
        el.querySelector(".slot-site").textContent =
          s.mode === "web"
            ? (s.site_label || s.url)
            : (s.mode === "report" ? s.report.heading : "");
        el.querySelector(".slot-status").textContent = s.status;

        const standbyEl = el.querySelector(".standby-screen");
        const webEl = el.querySelector(".web-stage");
        const repEl = el.querySelector(".report-stage");
        const curLayer = el.querySelector(".cursor-layer");

        standbyEl.style.display = s.mode === "standby" ? "flex" : "none";
        webEl.classList.toggle("visible", s.mode === "web");
        repEl.classList.toggle("visible", s.mode === "report");
        curLayer.classList.toggle("visible", s.mode !== "standby");

        if (s.mode === "web") {
          if (s.frame_seq > 0 && s.frame_seq !== lastFrameSeq[s.id]) {
            lastFrameSeq[s.id] = s.frame_seq;
            el.querySelector(".web-img").src = `/api/slot/${s.id}/frame?seq=${s.frame_seq}`;
          }
          const hl = el.querySelector(".web-hl");
          if (s.highlight) {
            hl.style.display = "block";
            hl.style.left = `${s.highlight.x * 100}%`;
            hl.style.top = `${s.highlight.y * 100}%`;
            hl.style.width = `${s.highlight.w * 100}%`;
            hl.style.height = `${s.highlight.h * 100}%`;
          } else {
            hl.style.display = "none";
          }
        }

        if (s.mode === "report") {
          const cardsWrap = el.querySelector(".rep-cards");
          cardsWrap.replaceChildren();
          for (const c of s.report.cards) {
            const d = document.createElement("div");
            d.className = "rep-card";
            d.style.borderLeftColor = c.color || s.color;
            const tg = document.createElement("span");
            tg.className = "rep-tag";
            tg.style.background = c.color || s.color;
            tg.textContent = c.tag;
            const tx = document.createElement("span");
            tx.textContent = c.text;
            d.appendChild(tg);
            d.appendChild(tx);
            cardsWrap.appendChild(d);
          }
          const tbl = el.querySelector(".rep-table");
          if (s.report.table_rows && s.report.table_rows.length) {
            tbl.style.display = "table";
            const thead = tbl.querySelector("thead");
            const tbody = tbl.querySelector("tbody");
            thead.replaceChildren();
            tbody.replaceChildren();
            const htr = document.createElement("tr");
            for (const h of s.report.table_headers || []) {
              const th = document.createElement("th");
              th.textContent = h;
              htr.appendChild(th);
            }
            thead.appendChild(htr);
            for (const row of s.report.table_rows) {
              const tr = document.createElement("tr");
              row.forEach((cell, idx) => {
                const td = document.createElement("td");
                td.textContent = cell;
                if (idx === row.length - 1) td.className = "hi";
                tr.appendChild(td);
              });
              tbody.appendChild(tr);
            }
          } else {
            tbl.style.display = "none";
          }
          const hint = el.querySelector(".rep-hint");
          hint.textContent = s.report.hint || "";
          hint.className = `rep-hint ${s.report.confirm_state === "awaiting_confirm" ? "waiting" : (s.report.confirm_state === "done" ? "done" : "")}`;
          const btn = el.querySelector(".rep-btn");
          btn.textContent = s.report.confirm_state === "done" ? `${s.report.confirm_label} ✓` : s.report.confirm_label;
          btn.className = `rep-btn ${s.report.confirm_state === "awaiting_confirm" ? "pulse" : (s.report.confirm_state === "done" ? "done" : "")}`;
        }

        if (s.mode !== "standby") {
          const cur = el.querySelector(".ai-cursor");
          const xPct = (s.cursor.x || 0.5) * 100;
          const yPct = (s.cursor.y || 0.5) * 100;
          cur.style.left = `${xPct}%`;
          cur.style.top = `${yPct}%`;
          cur.classList.toggle("flip-left", xPct > 62);
          cur.classList.toggle("flip-center", xPct >= 34 && xPct <= 62);
          cur.classList.toggle("flip-up", yPct > 72);
          cur.classList.toggle("flip-down", yPct < 30);
          el.querySelector(".ai-tag").textContent = s.cursor.state === "confirm" ? "確認待ち · 承認が必要" : s.label;

          const bub = el.querySelector(".ai-bubble");
          if (s.thought_line) {
            bub.textContent = s.thought_line;
            bub.classList.add("show");
          } else {
            bub.classList.remove("show");
          }

          if (s.cursor.click_seq > lastClickSeq[s.id]) {
            lastClickSeq[s.id] = s.cursor.click_seq;
            cur.classList.add("clicking");
            setTimeout(() => cur.classList.remove("clicking"), 120);
            const rip = document.createElement("div");
            rip.className = "ripple";
            rip.style.left = `${xPct}%`;
            rip.style.top = `${yPct}%`;
            curLayer.appendChild(rip);
            setTimeout(() => rip.remove(), 480);
          }
        }
      }
    }

    document.getElementById("layout-toggle").addEventListener("click", () => {
      const order = ["auto", "2x3", "3x2"];
      const current = forcedLayout || (sessionState && sessionState.layout) || "auto";
      forcedLayout = order[(order.indexOf(current) + 1) % order.length];
      applyLayout(forcedLayout);
    });

    setInterval(() => {
      if (!sessionState || !sessionState.started_at) {
        document.getElementById("hud-clock").textContent = "00:00";
        return;
      }
      const end = sessionState.finished_at || (Date.now() / 1000);
      const sec = Math.max(0, Math.floor(end - sessionState.started_at));
      const mm = String(Math.floor(sec / 60)).padStart(2, "0");
      const ss = String(sec % 60).padStart(2, "0");
      document.getElementById("hud-clock").textContent = `${mm}:${ss}`;
    }, 250);

    buildSlots();
    fetch("/api/state").then(r => r.json()).then(renderState).catch(() => {});
    const es = new EventSource("/api/events");
    es.onmessage = (ev) => {
      try { renderState(JSON.parse(ev.data)); } catch (e) {}
    };
  </script>
</body>
</html>
"""

__all__ = ["BOARD_HTML"]
