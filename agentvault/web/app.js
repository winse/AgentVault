const state = {
  scanReport: null,
  selected: new Map(),
  lastPreflight: null,
  activeSessionId: null,
  expandedNodes: new Set(),
  treeInitialized: false,
  pollTimer: null,
};

function fmtBytes(bytes) {
  if (bytes === null || bytes === undefined) return "--";
  const sign = bytes < 0 ? "-" : "";
  let v = Math.abs(bytes);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let u = 0;
  while (v >= 1024 && u < units.length - 1) { v /= 1024; u++; }
  return `${sign}${u === 0 ? Math.round(v) : v.toFixed(2)} ${units[u]}`;
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 3600);
}

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.payload = data;
    throw err;
  }
  return data;
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "history") loadHistory();
    if (btn.dataset.tab === "archive") loadArchiveList();
  });
});

function stopScanPoll() {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

async function loadScan(force = false) {
  stopScanPoll();
  const incOpt = document.getElementById("chk-include-optional").checked;
  const tbody = document.getElementById("scanner-tbody");
  const badge = document.getElementById("platform-badge");

  if (!state.scanReport) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell"><span class="spinner"></span> 正在探测本地 AI Agent 存储目录...</td></tr>`;
  }

  try {
    const url = `/api/scan?include_optional=${incOpt}&progressive=true${force ? "&refresh=true" : ""}`;
    const report = await api(url);
    applyReport(report, !force);
    if (report.in_progress || report.stale) {
      scheduleScanPoll(0);
    }
  } catch (err) {
    const msg = err.message || "请求失败";
    if (state.scanReport) {
      showToast(`刷新失败：${msg}`);
    } else {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">扫描失败: ${esc(msg)}</td></tr>`;
      if (badge) badge.textContent = "检测环境失败";
    }
  }
}

function scheduleScanPoll(attempt) {
  stopScanPoll();
  if (attempt > 120) return;
  state.pollTimer = setTimeout(async () => {
    const incOpt = document.getElementById("chk-include-optional").checked;
    try {
      const report = await api(`/api/scan?include_optional=${incOpt}&progressive=true`);
      applyReport(report, true);
      if (report.in_progress || report.stale) {
        scheduleScanPoll(attempt + 1);
      }
    } catch (_) {
      scheduleScanPoll(attempt + 1);
    }
  }, 1500);
}

function applyReport(report, preserveSelection = false) {
  state.scanReport = report;
  if (!preserveSelection) {
    state.selected.clear();
  }
  if (!state.treeInitialized && Array.isArray(report.tools)) {
    report.tools.forEach((t) => {
      if (t.exists) state.expandedNodes.add(t.id);
    });
    state.treeInitialized = true;
  }
  updateSelectionUI();

  const badge = document.getElementById("platform-badge");
  const detected = report.tools.filter((t) => t.exists).length;
  const isScanning = Boolean(report.in_progress);
  const allStillLoading = isScanning && report.skeleton && report.total_logical_bytes === 0;

  document.getElementById("kpi-logical").textContent = allStillLoading ? "盘点中..." : fmtBytes(report.total_logical_bytes);
  document.getElementById("kpi-disk").textContent = allStillLoading ? "盘点中..." : fmtBytes(report.total_disk_bytes);
  const saved = Math.max(0, report.total_logical_bytes - report.total_disk_bytes);
  document.getElementById("kpi-saved-ntfs").textContent = allStillLoading
    ? "正在统计大目录占用..."
    : `当前压缩已省 ${fmtBytes(saved)}`;
  document.getElementById("kpi-reclaimable").textContent = allStillLoading
    ? "--"
    : fmtBytes(report.total_reclaimable_sqlite_bytes);
  document.getElementById("kpi-tools-count").textContent = `已检测到 ${detected} / ${report.tools.length} 个工具目录`;

  if (isScanning) {
    const doneCount = report.tools.filter((t) => t.exists && !t.scanning).length;
    badge.innerHTML = `<span class="spinner"></span> 正在盘点 (${doneCount}/${detected}) · ${esc(report.platform)}`;
    badge.title = "大目录已先展示，正在逐个盘点精确体积";
  } else if (report.stale) {
    const when = report.snapshot_saved_at ? new Date(report.snapshot_saved_at).toLocaleString() : "上次";
    badge.innerHTML = `<span class="spinner"></span> ${esc(report.platform)} · ${esc(when)} 快照 · 后台刷新中`;
    badge.title = "已先显示上次扫描结果，正在后台重新盘点";
  } else {
    badge.textContent = `${report.platform} · ${report.hostname}`;
    badge.title = report.duration_seconds ? `本次扫描耗时 ${report.duration_seconds}s` : "";
  }

  renderScannerTree(report.tools);
}

function collectExpandableIds(tools) {
  const ids = [];
  function walk(node) {
    if (node.children && node.children.length > 0) {
      ids.push(node.id);
      node.children.forEach(walk);
    }
  }
  tools.forEach(walk);
  return ids;
}

function renderScannerTree(tools) {
  const tbody = document.getElementById("scanner-tbody");
  const rows = [];

  function pushNode(node, depth) {
    const hasChildren = Array.isArray(node.children) && node.children.length > 0;
    const isExpanded = state.expandedNodes.has(node.id);
    const isScanning = Boolean(node.scanning);
    const indentClass = depth === 1 ? "indent-1" : depth >= 2 ? "indent-2" : "";
    const rowClass = depth === 0 ? "tree-row-tool" : depth === 1 ? "tree-row-subdir" : "tree-row-file";
    const defaultStrat = node.is_sqlite && node.sqlite_health && node.sqlite_health.reclaimable_bytes > 0
      ? "sqlite_vacuum" : "ntfs_compress";
    const savedSel = state.selected.get(node.path);
    const currentStrat = savedSel ? savedSel.strategy : defaultStrat;

    const badges = [];
    if (!node.exists) badges.push(`<span class="badge badge-neutral">未检测到</span>`);
    if (node.ntfs_compressed) badges.push(`<span class="badge badge-green">NTFS 已压缩</span>`);
    if (node.is_sqlite && node.sqlite_health) {
      const h = node.sqlite_health;
      if (h.error) {
        badges.push(`<span class="badge badge-red">SQLite 诊断异常</span>`);
      } else {
        const pct = (h.reclaimable_ratio * 100).toFixed(1);
        badges.push(`<span class="badge badge-amber">SQLite 空闲页 ${fmtBytes(h.reclaimable_bytes)} (${pct}%)</span>`);
      }
    }
    if (node.notes) badges.push(`<span class="muted" style="font-size:11px;">${esc(node.notes)}</span>`);

    const strategySelect = node.exists ? `
      <select class="select strategy-sel" data-path="${esc(node.path)}">
        <option value="ntfs_compress" ${currentStrat === "ntfs_compress" ? "selected" : ""}>NTFS 透明压缩 (可逆)</option>
        ${node.is_sqlite ? `<option value="sqlite_vacuum" ${currentStrat === "sqlite_vacuum" ? "selected" : ""}>SQLite 原地 VACUUM</option>` : ""}
        ${node.ntfs_compressed ? `<option value="ntfs_decompress" ${currentStrat === "ntfs_decompress" ? "selected" : ""}>NTFS 解压还原</option>` : ""}
      </select>` : `<span class="muted">--</span>`;

    const toggleHtml = hasChildren
      ? `<button type="button" class="tree-toggle" data-node-id="${esc(node.id)}" title="${isExpanded ? "折叠" : "展开"}">${isExpanded ? "▾" : "▸"}</button>`
      : `<span class="tree-toggle-placeholder"></span>`;

    const countBadge = hasChildren && !isScanning
      ? `<span class="badge badge-neutral">${node.children.length} 项</span>`
      : "";

    const loadingBadge = isScanning
      ? `<span class="loading-pill"><span class="spinner"></span> 盘点中</span>`
      : "";

    const logicalText = !node.exists
      ? "--"
      : (isScanning && !node.logical_bytes ? `<span class="muted"><span class="spinner"></span></span>` : fmtBytes(node.logical_bytes));
    const diskText = !node.exists
      ? "--"
      : (isScanning && !node.disk_bytes ? `<span class="muted"><span class="spinner"></span></span>` : fmtBytes(node.disk_bytes));

    rows.push(`
      <tr class="${rowClass}" data-node-id="${esc(node.id)}">
        <td>
          ${node.exists ? `<input type="checkbox" class="row-chk" data-path="${esc(node.path)}" data-tool="${esc(node.tool_id)}" data-name="${esc(node.name)}" ${savedSel ? "checked" : ""} />` : ""}
        </td>
        <td class="${indentClass}">
          <div class="tree-cell">
            ${toggleHtml}
            <div class="node-name">
              <div class="node-title-line">
                <strong>${depth === 0 ? "📦 " : depth === 1 ? "📁 " : "📄 "}${esc(node.name)}</strong>
                ${countBadge}
                ${loadingBadge}
              </div>
              <span class="node-path">${esc(node.path)}</span>
            </div>
          </div>
        </td>
        <td class="size-cell">${logicalText}</td>
        <td class="size-cell">${diskText}</td>
        <td>${badges.join(" ")}</td>
        <td>${strategySelect}</td>
      </tr>
    `);

    if (hasChildren && isExpanded) {
      node.children.forEach((child) => pushNode(child, depth + 1));
    }
  }

  tools.forEach((t) => pushNode(t, 0));
  tbody.innerHTML = rows.join("") || `<tr><td colspan="6" class="empty-cell">无数据</td></tr>`;

  tbody.querySelectorAll(".tree-toggle").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const id = btn.dataset.nodeId;
      if (state.expandedNodes.has(id)) {
        state.expandedNodes.delete(id);
      } else {
        state.expandedNodes.add(id);
      }
      renderScannerTree(state.scanReport ? state.scanReport.tools : tools);
    });
  });

  tbody.querySelectorAll(".row-chk").forEach((chk) => {
    chk.addEventListener("change", () => {
      const p = chk.dataset.path;
      const sel = tbody.querySelector(`.strategy-sel[data-path="${CSS.escape(p)}"]`);
      if (chk.checked) {
        state.selected.set(p, {
          path: p,
          tool_id: chk.dataset.tool,
          name: chk.dataset.name,
          strategy: sel ? sel.value : "ntfs_compress",
        });
      } else {
        state.selected.delete(p);
      }
      updateSelectionUI();
    });
  });

  tbody.querySelectorAll(".strategy-sel").forEach((sel) => {
    sel.addEventListener("change", () => {
      const p = sel.dataset.path;
      if (state.selected.has(p)) {
        state.selected.get(p).strategy = sel.value;
      }
    });
  });
}

function updateSelectionUI() {
  const n = state.selected.size;
  document.getElementById("selected-summary").textContent = `已勾选 ${n} 项`;
  document.getElementById("btn-preflight").disabled = n === 0;
}

async function openPreflight() {
  const targets = Array.from(state.selected.values());
  if (!targets.length) return;
  try {
    const report = await api("/api/preflight", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ targets }),
    });
    state.lastPreflight = { report, targets };
    renderPreflightModal(report);
    document.getElementById("preflight-modal").classList.remove("hidden");
  } catch (err) {
    showToast(`预检失败: ${err.message}`);
  }
}

function renderPreflightModal(report) {
  const box = document.getElementById("preflight-content");
  const statusBanner = report.can_execute
    ? `<div class="badge badge-green">全部硬性条件已通过，允许执行</div>`
    : `<div class="badge badge-red">存在 ${report.blocker_count} 项阻断条件，禁止直接执行</div>`;

  const checksHtml = report.checks.map((c) => `
    <div class="check-row ${esc(c.severity)}">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>${esc(c.title)}</strong>
        <span class="badge ${c.severity === "ok" ? "badge-green" : c.severity === "warning" ? "badge-amber" : "badge-red"}">
          ${c.severity === "ok" ? "通过" : c.severity === "warning" ? "提示" : "阻断"}
        </span>
      </div>
      <div class="muted" style="font-size:12px;margin-top:4px;">${esc(c.detail)}</div>
    </div>
  `).join("");

  const effectsHtml = report.side_effects.map((s) => `
    <div class="side-effect-box">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>策略说明: ${esc(s.strategy)}</strong>
        <span class="badge ${s.reversible ? "badge-green" : "badge-amber"}">${esc(s.reversibility_label)}</span>
      </div>
      <div style="font-size:12px;margin-top:4px;">${esc(s.summary)}</div>
      <ul>${s.details.map((d) => `<li>${esc(d)}</li>`).join("")}</ul>
    </div>
  `).join("");

  box.innerHTML = `${statusBanner}<div>${checksHtml}</div><div>${effectsHtml}</div>`;
  document.getElementById("btn-run-exec").disabled = !report.can_execute;
}

async function runOptimization(dryRun) {
  if (!state.lastPreflight) return;
  try {
    const diff = await api("/api/optimize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ targets: state.lastPreflight.targets, dry_run: dryRun }),
    });
    document.getElementById("preflight-modal").classList.add("hidden");
    renderDiffBanner(diff);
    showToast(dryRun ? "Dry-Run 演练完成" : `优化完成，共节省 ${fmtBytes(diff.total_saved_disk_bytes)}`);
    await loadScan(true);
  } catch (err) {
    showToast(`执行失败: ${err.message}`);
  }
}

function renderDiffBanner(diff) {
  const el = document.getElementById("latest-diff-banner");
  el.classList.remove("hidden");
  el.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
      <strong>${diff.dry_run ? "🧪 演练报告" : "✅ 原地优化完成"} (${esc(diff.operation_id)})</strong>
      <span>处理前占用: <strong>${fmtBytes(diff.total_before_disk_bytes)}</strong> → 处理后占用: <strong>${fmtBytes(diff.total_after_disk_bytes)}</strong> · 节省 <strong class="accent-green">${fmtBytes(diff.total_saved_disk_bytes)} (${diff.total_saved_percent}%)</strong> · 耗时 ${diff.total_duration_seconds}s</span>
    </div>
  `;
}

async function loadHistory() {
  const container = document.getElementById("history-list");
  try {
    const data = await api("/api/history?limit=30");
    if (!data.items.length) {
      container.innerHTML = `<div class="card empty-cell">暂无优化对比记录</div>`;
      return;
    }
    container.innerHTML = data.items.map((op) => {
      const canUndo = !op.dry_run && op.items.some((i) => i.strategy === "ntfs_compress" && i.status === "success" && !i.undone);
      return `
        <div class="card history-card">
          <div class="history-head">
            <div>
              <strong>${esc(op.operation_id)}</strong>
              <span class="muted" style="margin-left:8px;font-size:12px;">${esc(op.created_at)}</span>
              ${op.dry_run ? `<span class="badge badge-neutral" style="margin-left:6px;">Dry-Run</span>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:12px;">
              <span>节省 <strong class="accent-green">${fmtBytes(op.total_saved_disk_bytes)} (${op.total_saved_percent}%)</strong> · ${op.total_duration_seconds}s</span>
              ${canUndo ? `<button class="btn btn-secondary btn-undo" data-op="${esc(op.operation_id)}">一键撤销（解压）</button>` : ""}
            </div>
          </div>
          <div class="table-wrap">
            <table class="tree-table">
              <thead><tr><th>目标路径</th><th>策略</th><th>处理前占用</th><th>处理后占用</th><th>节省</th><th>状态</th></tr></thead>
              <tbody>
                ${op.items.map((it) => `
                  <tr>
                    <td class="node-path">${esc(it.path)}</td>
                    <td>${esc(it.strategy)}</td>
                    <td>${fmtBytes(it.before_disk_bytes)}</td>
                    <td>${fmtBytes(it.after_disk_bytes)}</td>
                    <td>${fmtBytes(it.saved_disk_bytes)} (${it.saved_percent}%)</td>
                    <td>${esc(it.status)}${it.undone ? " (已撤销)" : ""}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        </div>
      `;
    }).join("");

    container.querySelectorAll(".btn-undo").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api("/api/undo", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ operation_id: btn.dataset.op }),
          });
          showToast("已执行 NTFS 解压还原");
          loadHistory();
          loadScan(true);
        } catch (err) {
          showToast(`撤销失败: ${err.message}`);
        }
      });
    });
  } catch (err) {
    container.innerHTML = `<div class="card empty-cell">加载历史失败: ${esc(err.message)}</div>`;
  }
}

async function loadArchiveStats() {
  try {
    const s = await api("/api/archive/stats");
    document.getElementById("kpi-archive").textContent = `${s.session_count} 会话 · ${s.content_compression_ratio}:1`;
    document.getElementById("kpi-archive-sub").textContent =
      `原始 ${fmtBytes(s.total_raw_bytes)} → 压缩 ${fmtBytes(s.total_compressed_bytes)} (${s.codec})`;
  } catch (_e) {}
}

async function triggerSync() {
  const note = document.getElementById("sync-status");
  note.textContent = "正在增量同步四大工具历史对话到归档库...";
  try {
    const res = await api("/api/archive/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    note.textContent = `同步完成：检查 ${res.sources_checked} 个源文件，跳过未变更 ${res.sources_skipped_unchanged} 个，更新 ${res.sessions_upserted} 个会话（${res.messages_upserted} 条消息），耗时 ${res.duration_seconds}s。`;
    showToast(`归档增量同步完成，更新 ${res.sessions_upserted} 个会话`);
    await loadArchiveStats();
    await loadArchiveList();
  } catch (err) {
    note.textContent = `同步失败: ${err.message}`;
  }
}

async function loadArchiveList() {
  const q = document.getElementById("search-input").value.trim();
  const tool = document.getElementById("filter-tool").value;
  const role = document.getElementById("filter-role").value;
  const sort = document.getElementById("sort-sessions").value;
  const useRegex = document.getElementById("chk-regex").checked;

  const listEl = document.getElementById("archive-items");
  const titleEl = document.getElementById("archive-list-title");
  const countEl = document.getElementById("archive-list-count");

  try {
    if (q) {
      titleEl.textContent = "跨工具全文检索命中";
      const params = new URLSearchParams({ q, regex: String(useRegex) });
      if (tool) params.set("tool_id", tool);
      if (role) params.set("role", role);
      const data = await api(`/api/archive/search?${params}`);
      countEl.textContent = data.total;
      if (!data.items.length) {
        listEl.innerHTML = `<div class="empty-cell">${data.error ? esc(data.error) : "未找到匹配消息"}</div>`;
        return;
      }
      listEl.innerHTML = data.items.map((hit) => `
        <div class="archive-item" data-sid="${esc(hit.session_id)}">
          <div class="archive-item-title">${esc(hit.session_title)}</div>
          <div class="archive-item-meta">
            <span class="badge badge-blue">${esc(hit.tool_id)}</span>
            <span class="badge badge-neutral">${esc(hit.role)}</span>
            <span>${esc((hit.timestamp || "").slice(0, 19))}</span>
          </div>
          <div class="snippet">${hit.snippet}</div>
        </div>
      `).join("");
    } else {
      titleEl.textContent = "历史会话列表";
      const params = new URLSearchParams({ sort_by: sort });
      if (tool) params.set("tool_id", tool);
      const data = await api(`/api/archive/sessions?${params}`);
      countEl.textContent = data.total;
      if (!data.items.length) {
        listEl.innerHTML = `<div class="empty-cell">归档库暂无会话，请点击“增量同步归档”</div>`;
        return;
      }
      listEl.innerHTML = data.items.map((s) => `
        <div class="archive-item" data-sid="${esc(s.session_id)}">
          <div class="archive-item-title">${esc(s.title)}</div>
          <div class="archive-item-meta">
            <span class="badge badge-blue">${esc(s.tool_id)}</span>
            <span>${s.message_count} 条消息</span>
            <span>${fmtBytes(s.raw_bytes)}</span>
            <span>${esc((s.updated_at || "").slice(0, 10))}</span>
          </div>
          <div class="node-path">${esc(s.project_path)}</div>
        </div>
      `).join("");
    }

    listEl.querySelectorAll(".archive-item").forEach((el) => {
      el.addEventListener("click", () => {
        listEl.querySelectorAll(".archive-item").forEach((x) => x.classList.remove("active"));
        el.classList.add("active");
        openSession(el.dataset.sid);
      });
    });
  } catch (err) {
    listEl.innerHTML = `<div class="empty-cell">查询失败: ${esc(err.message)}</div>`;
  }
}

async function openSession(sessionId) {
  state.activeSessionId = sessionId;
  const bodyEl = document.getElementById("reader-body");
  bodyEl.innerHTML = `<div class="empty-cell"><span class="spinner"></span> 正在解压消息上下文...</div>`;
  try {
    const detail = await api(`/api/archive/session?id=${encodeURIComponent(sessionId)}`);
    document.getElementById("reader-title").textContent = detail.title;
    document.getElementById("reader-meta").textContent =
      `${detail.tool_id} · ${detail.project_path} · ${detail.message_count} 条消息 · 原始 ${fmtBytes(detail.raw_bytes)}`;
    document.getElementById("btn-export-md").disabled = false;

    bodyEl.innerHTML = detail.messages.map((m) => `
      <div class="msg-card">
        <div class="msg-head">
          <span class="badge ${m.role === "user" ? "badge-blue" : m.role === "assistant" ? "badge-green" : "badge-amber"}">${esc(m.role.toUpperCase())}</span>
          <span class="muted">${esc((m.timestamp || "").slice(0, 19))}</span>
        </div>
        <pre class="msg-content">${esc(m.content)}</pre>
      </div>
    `).join("");
  } catch (err) {
    bodyEl.innerHTML = `<div class="empty-cell">加载会话失败: ${esc(err.message)}</div>`;
  }
}

document.getElementById("btn-rescan").addEventListener("click", () => loadScan(true));
document.getElementById("chk-include-optional").addEventListener("change", () => {
  state.treeInitialized = false;
  loadScan(false);
});
document.getElementById("btn-expand-all").addEventListener("click", () => {
  if (!state.scanReport) return;
  collectExpandableIds(state.scanReport.tools).forEach((id) => state.expandedNodes.add(id));
  renderScannerTree(state.scanReport.tools);
});
document.getElementById("btn-collapse-all").addEventListener("click", () => {
  if (!state.scanReport) return;
  state.expandedNodes.clear();
  renderScannerTree(state.scanReport.tools);
});
document.getElementById("btn-clear-sel").addEventListener("click", () => {
  state.selected.clear();
  document.querySelectorAll(".row-chk").forEach((c) => (c.checked = false));
  updateSelectionUI();
});
document.getElementById("btn-preflight").addEventListener("click", openPreflight);
document.getElementById("btn-close-modal").addEventListener("click", () => document.getElementById("preflight-modal").classList.add("hidden"));
document.getElementById("btn-cancel-modal").addEventListener("click", () => document.getElementById("preflight-modal").classList.add("hidden"));
document.getElementById("btn-run-dry").addEventListener("click", () => runOptimization(true));
document.getElementById("btn-run-exec").addEventListener("click", () => runOptimization(false));
document.getElementById("btn-refresh-history").addEventListener("click", loadHistory);
document.getElementById("btn-sync-top").addEventListener("click", triggerSync);
document.getElementById("btn-search").addEventListener("click", loadArchiveList);
document.getElementById("search-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadArchiveList();
});
document.getElementById("btn-export-md").addEventListener("click", () => {
  if (!state.activeSessionId) return;
  window.open(`/api/archive/export?id=${encodeURIComponent(state.activeSessionId)}`, "_blank");
});

loadScan();
loadArchiveStats();
