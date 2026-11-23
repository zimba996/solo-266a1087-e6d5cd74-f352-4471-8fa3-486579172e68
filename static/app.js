/* 暴雨新增积水核查页前端逻辑（原生 JS，无构建依赖） */
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const els = {
    error: $("#global-error"),
    ok: $("#global-ok"),
    bboxForm: $("#bbox-form"),
    bboxStatus: $("#bbox-status"),
    resultPending: $("#result-pending"),
    resultBody: $("#result-body"),
    summary: $("#summary"),
    matrixTable: $("#matrix-table"),
    detailPanel: $("#detail-panel"),
    detailTitle: $("#detail-title"),
    detailContent: $("#detail-content"),
    detailClose: $("#detail-close"),
  };

  let current = null;

  // 明细分批状态：同一时间只展开一个面积格。
  // fingerprint 来自矩阵结果，服务端据此拒绝过期游标。
  const detail = {
    key: null,
    title: "",
    fingerprint: null,
    expected: 0,   // 矩阵中该格的区块总数
    blocks: [],    // 已加载的区块
    cursor: null,  // 下一批起点（null 且未开始 => 从头）
    hasMore: false,
    started: false,
    loading: false,
    stale: false,
    seq: 0,        // 防止旧请求回包覆盖新展开的格
  };

  function flash(message, isError) {
    const el = isError ? els.error : els.ok;
    const other = isError ? els.ok : els.error;
    other.hidden = true;
    el.textContent = message;
    el.hidden = false;
    clearTimeout(flash._t);
    flash._t = setTimeout(() => { el.hidden = true; }, 6000);
  }

  async function api(url, options) {
    const resp = await fetch(url, options);
    let data;
    try {
      data = await resp.json();
    } catch (e) {
      throw new Error("服务器响应无法解析（HTTP " + resp.status + "）");
    }
    if (!resp.ok || data.ok === false) {
      const err = new Error(data.error || "请求失败（HTTP " + resp.status + "）");
      err.status = resp.status;
      err.stale = !!data.stale;
      throw err;
    }
    return data.state;
  }

  // 明细接口返回完整 payload（非统一的 state 包装）
  async function apiDetail(params) {
    const qs = new URLSearchParams(params);
    const resp = await fetch("/api/detail?" + qs.toString());
    let data;
    try {
      data = await resp.json();
    } catch (e) {
      throw new Error("服务器响应无法解析（HTTP " + resp.status + "）");
    }
    if (!resp.ok || data.ok === false) {
      const err = new Error(data.error || "请求失败（HTTP " + resp.status + "）");
      err.status = resp.status;
      err.stale = !!data.stale;
      throw err;
    }
    return data;
  }

  function statePillClass(s) {
    return { 1: "pill-water", 2: "pill-dry", 3: "pill-conflict", 4: "pill-missing" }[s] || "";
  }
  function stateLabel(s) {
    return current.result.state_labels[String(s)];
  }

  // ---- 渲染：核查范围 ----------------------------------------------------
  function renderBbox() {
    const b = current.bbox;
    if (b) {
      $("#bbox-xmin").value = b[0];
      $("#bbox-ymin").value = b[1];
      $("#bbox-xmax").value = b[2];
      $("#bbox-ymax").value = b[3];
      els.bboxStatus.textContent =
        `当前核查范围：(${b[0]}, ${b[1]}) → (${b[2]}, ${b[3]})，面积 ${(b[2] - b[0]) * (b[3] - b[1])} 平方米`;
    } else {
      els.bboxStatus.textContent = "尚未设定核查范围。";
    }
  }

  // ---- 渲染：上传状态与排除勾选 ------------------------------------------
  function renderPeriods() {
    ["pre", "post"].forEach((period) => {
      const statusBox = document.querySelector(`.upload-status[data-status="${period}"]`);
      const excludeBox = document.querySelector(`.frame-exclude[data-exclude="${period}"]`);
      const list = excludeBox.querySelector(".frame-list");
      const uploaded = current.uploaded[period];
      const records = current.records[period] || [];
      if (uploaded) {
        const name = current.filenames[period] || "";
        const excluded = new Set(current.exclusions[period] || []);
        const water = records.filter((r) => r.result === 1).length;
        const dry = records.filter((r) => r.result === 2).length;
        statusBox.innerHTML =
          `<span class="ok">已上传：${escapeHtml(name)}</span><br>` +
          `共 ${records.length} 条（积水 ${water} / 干地 ${dry}），` +
          `已排除 ${excluded.size} 张影像`;
        const frames = Array.from(new Set(records.map((r) => r.frame)));
        list.innerHTML = frames.map((f) => {
          const checked = excluded.has(f) ? "" : "checked";
          return `<label><input type="checkbox" data-period="${period}" data-frame="${escapeAttr(f)}" ${checked}> ${escapeHtml(f)}</label>`;
        }).join("");
        excludeBox.hidden = false;
      } else {
        statusBox.innerHTML = `<span class="fail">尚未上传</span>`;
        list.innerHTML = "";
        excludeBox.hidden = true;
      }
    });
  }

  // ---- 渲染：结果矩阵 ----------------------------------------------------
  function renderResult() {
    const result = current.result;
    if (!result) {
      els.resultPending.hidden = false;
      els.resultBody.hidden = true;
      if (detail.key && !detail.stale) {
        detail.stale = true;
        detail.hasMore = false;
      }
      return;
    }
    els.resultPending.hidden = true;
    els.resultBody.hidden = false;

    const totals = result.totals;
    let newWater = 0;
    result.matrix.flat().forEach((c) => { if (c.is_new_water) newWater += c.area; });

    els.summary.innerHTML =
      `<span class="chip">核查范围面积 <strong>${formatNum(totals.bbox_area)}</strong> m²</span>` +
      `<span class="chip new-water">其中新增积水 <strong>${formatNum(newWater)}</strong> m²` +
      `（灾后积水且灾前非积水）</span>` +
      `<span class="chip">剖分网格 <strong>${totals.grid_cells}</strong> 个 / 合并区块 <strong>${totals.block_count}</strong> 个</span>` +
      `<span class="chip">坐标边 x：${totals.x_edges} 条，y：${totals.y_edges} 条（仅取决于记录条数，与坐标跨度无关）</span>`;

    const labels = result.state_order.map((s) => result.state_labels[String(s)]);
    const thead = els.matrixTable.querySelector("thead");
    const tbody = els.matrixTable.querySelector("tbody");
    thead.innerHTML =
      `<tr><th>灾前 ＼ 灾后</th>` +
      labels.map((l) => `<th>${l}</th>`).join("") + `</tr>`;

    tbody.innerHTML = result.matrix.map((row, ri) => {
      const cells = row.map((cell) => {
        const key = `${cell.pre_state}-${cell.post_state}`;
        const clickable = cell.area > 0 ? "clickable" : "";
        const highlight = cell.is_new_water && cell.area > 0 ? "new-water" : "";
        const areaHtml = cell.area > 0
          ? `<div class="area">${formatNum(cell.area)}</div><div class="meta">${cell.block_count} 个区块</div>`
          : `<div class="area zero">0</div><div class="meta">—</div>`;
        const tag = cell.is_new_water && cell.area > 0 ? `<span class="tag">新增积水</span>` : "";
        return `<td class="cell ${clickable} ${highlight}" data-key="${key}"
                  data-count="${cell.block_count}"
                  data-title="${escapeAttr(cell.pre_label + " → " + cell.post_label)}">
                  ${areaHtml}${tag}</td>`;
      }).join("");
      return `<tr><th>${labels[ri]}</th>${cells}</tr>`;
    }).join("");

    $$("#matrix-table td.cell.clickable").forEach((td) => {
      td.addEventListener("click", () => openDetail(td.dataset.key, td.dataset.title, Number(td.dataset.count)));
    });

    // 结果已更新：若明细面板正开着，标记其依据的结果已过期。
    if (detail.key) markDetailStaleIfChanged();
  }

  function currentKeyId(key) {
    const [pre, post] = key.split("-");
    return { pre, post };
  }

  function findCell(key) {
    if (!current || !current.result) return null;
    const [pre, post] = key.split("-").map(Number);
    for (const row of current.result.matrix) {
      for (const cell of row) {
        if (cell.pre_state === pre && cell.post_state === post) return cell;
      }
    }
    return null;
  }

  function markDetailStaleIfChanged() {
    if (!detail.key || detail.stale) return;
    const cell = findCell(detail.key);
    if (!cell || cell.area <= 0) {
      // 该格在新结果中已不存在或为空：关闭并提示。
      detail.stale = true;
      renderDetail();
      return;
    }
    if (current.result.fingerprint !== detail.fingerprint) {
      detail.stale = true;
      renderDetail();
    }
  }

  function openDetail(key, title, expected) {
    // 点开即从头读取该格，不复用任何旧结果/旧游标。
    detail.seq += 1;  // 使任一在途请求作废
    detail.key = key;
    detail.title = title;
    detail.fingerprint = current.result.fingerprint;
    detail.expected = expected || 0;
    detail.blocks = [];
    detail.cursor = null;
    detail.hasMore = false;
    detail.started = false;
    detail.loading = false;
    detail.stale = false;
    els.detailPanel.hidden = false;
    renderDetail();
    loadNextDetailBatch();
    els.detailPanel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function loadNextDetailBatch() {
    if (detail.loading || detail.stale || (detail.started && !detail.hasMore)) return;
    const { pre, post } = currentKeyId(detail.key);
    const seq = detail.seq;
    detail.loading = true;
    renderDetail();
    const params = {
      pre,
      post,
      fingerprint: detail.fingerprint,
      limit: "100",
    };
    if (detail.cursor) params.cursor = JSON.stringify(detail.cursor);
    try {
      const page = await apiDetail(params);
      if (seq !== detail.seq) return;  // 期间已切到别的格
      detail.blocks = detail.blocks.concat(page.blocks || []);
      detail.cursor = page.next_cursor || null;
      detail.hasMore = !!page.has_more;
      detail.started = true;
    } catch (e) {
      if (seq !== detail.seq) return;
      if (e.stale) {
        // 结果已变：拒绝把过期明细拼到新矩阵上，提示重开该格。
        detail.stale = true;
        detail.hasMore = false;
        flash(e.message, true);
      } else {
        flash("明细加载失败：" + e.message, true);
      }
    } finally {
      if (seq === detail.seq) {
        detail.loading = false;
        renderDetail();
      }
    }
  }

  function renderDetail() {
    if (!detail.key) return;
    const el = els.detailContent;
    if (detail.stale) {
      els.detailTitle.textContent = `${detail.title}：区块明细`;
      el.innerHTML =
        `<div class="detail-stale">核查范围、CSV 或排除项已更新，当前明细基于旧结果，` +
        `已停止加载。请按新结果重新点击该面积格。</div>`;
      return;
    }
    const totalText = detail.expected
      ? `已加载 ${detail.blocks.length} / ${detail.expected} 个`
      : `已加载 ${detail.blocks.length} 个`;
    els.detailTitle.textContent = `${detail.title}：区块明细（${totalText}）`;

    const rows = detail.blocks.map((b, idx) => `
      <tr>
        <td>${idx + 1}</td>
        <td>(${b.xmin}, ${b.ymin}) → (${b.xmax}, ${b.ymax})</td>
        <td>${formatNum(b.area)}</td>
        <td>
          <span class="pill ${statePillClass(b.pre_state)}">${stateLabel(b.pre_state)}</span>
          <span class="frames">${b.pre_frames.length ? b.pre_frames.map(escapeHtml).join("、") : "（无覆盖）"}</span>
        </td>
        <td>
          <span class="pill ${statePillClass(b.post_state)}">${stateLabel(b.post_state)}</span>
          <span class="frames">${b.post_frames.length ? b.post_frames.map(escapeHtml).join("、") : "（无覆盖）"}</span>
        </td>
      </tr>`).join("");

    let footer = "";
    if (detail.loading) {
      footer = `<div class="detail-foot"><span class="loading">正在加载本批（最多 100 条）…</span></div>`;
    } else if (detail.hasMore) {
      footer = `<div class="detail-foot">
        <button type="button" class="btn btn-primary" id="detail-more">加载下一批（从停下的位置继续）</button>
      </div>`;
    } else if (detail.started) {
      footer = `<div class="detail-foot"><span class="hint">已加载全部 ${detail.blocks.length} 个区块。</span></div>`;
    }

    el.innerHTML = `
      <table class="blocks">
        <thead><tr>
          <th>#</th><th>区块矩形坐标（整数米）</th><th>面积 m²</th>
          <th>灾前最高优先级片号</th><th>灾后最高优先级片号</th>
        </tr></thead>
        <tbody>${rows}</tbody>
      </table>${footer}`;

    const more = $("#detail-more");
    if (more) more.addEventListener("click", loadNextDetailBatch);
  }

  function renderAll() {
    if (!current) return;
    renderBbox();
    renderPeriods();
    renderResult();
  }

  function formatNum(n) {
    return Number(n).toLocaleString("zh-CN");
  }
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function escapeAttr(s) { return escapeHtml(s); }

  // ---- 事件：设定核查范围 ------------------------------------------------
  els.bboxForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const payload = {
      xmin: $("#bbox-xmin").value,
      ymin: $("#bbox-ymin").value,
      xmax: $("#bbox-xmax").value,
      ymax: $("#bbox-ymax").value,
    };
    try {
      current = await api("/api/bbox", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      renderAll();
      flash("核查范围已设定。", false);
    } catch (e) {
      flash(e.message, true);
    }
  });

  // ---- 事件：上传两期 CSV ------------------------------------------------
  $$(".upload-form").forEach((form) => {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const period = form.dataset.period;
      const input = form.querySelector('input[type=file]');
      if (!input.files.length) {
        flash("请先选择 CSV 文件，当前结果已保留。", true);
        return;
      }
      const fd = new FormData();
      fd.append("file", input.files[0]);
      try {
        current = await api(`/api/upload/${period}`, { method: "POST", body: fd });
        renderAll();
        flash(`${period === "pre" ? "灾前" : "灾后"}期 CSV 上传成功。`, false);
        input.value = "";
      } catch (e) {
        // 失败后重新拉取状态，确认页面仍展示旧结果
        try { current = await api("/api/state"); renderAll(); } catch (_) {}
        flash(e.message, true);
      }
    });
  });

  // ---- 事件：排除/恢复影像（事件委托） ------------------------------------
  document.addEventListener("change", async (ev) => {
    const cb = ev.target;
    if (!(cb instanceof HTMLInputElement) || !cb.dataset.frame) return;
    const period = cb.dataset.period;
    const excludeBox = document.querySelector(`.frame-exclude[data-exclude="${period}"]`);
    const boxes = $$(`.frame-exclude[data-exclude="${period}"] input[type=checkbox]`);
    const excluded = boxes.filter((x) => !x.checked).map((x) => x.dataset.frame);
    try {
      current = await api("/api/exclusions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [period]: excluded, [period === "pre" ? "post" : "pre"]: current.exclusions[period === "pre" ? "post" : "pre"] || [] }),
      });
      renderAll();
      flash(excluded.length
        ? `已临时排除 ${excluded.length} 张影像，面积与明细已按剩余证据更新。`
        : "影像已恢复参与计算，结果已更新。", false);
    } catch (e) {
      flash(e.message, true);
      try { current = await api("/api/state"); renderAll(); } catch (_) {}
    }
  });

  els.detailClose.addEventListener("click", () => {
    detail.seq += 1;  // 关闭后使在途请求作废，避免回包再渲染
    els.detailPanel.hidden = true;
  });

  // ---- 初始化 ------------------------------------------------------------
  (async function init() {
    try {
      current = await api("/api/state");
      renderAll();
    } catch (e) {
      flash("初始化失败：" + e.message, true);
    }
  })();
})();
