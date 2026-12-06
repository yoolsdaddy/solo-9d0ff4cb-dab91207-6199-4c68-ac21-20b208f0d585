/* 内网 DNS 解析演练台前端逻辑（原生 JS，无构建步骤） */
"use strict";

const BOOTSTRAP = JSON.parse(document.getElementById("bootstrap").textContent || "{}");

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const SRC_META = {
  upstream:            { label: "本次真实回源", cls: "badge-src" },
  cache:               { label: "命中缓存", cls: "badge-src-cache" },
  coalesced:           { label: "合并在途请求", cls: "badge-src-coal" },
  "upstream-failed":   { label: "回源失败", cls: "badge-rcode-fail" },
  "coalesced-failed":  { label: "共享在途失败", cls: "badge-rcode-fail" },
  "local-validation":  { label: "本地校验拦截", cls: "badge-rcode-fail" },
};

const KIND_META = {
  positive:   { label: "正缓存", cls: "kind-positive", desc: "有应答，按记录 TTL 过期" },
  "neg-name": { label: "名字级负缓存 NXDOMAIN", cls: "kind-neg-name", desc: "A 与 AAAA 共享，名字不存在" },
  "neg-type": { label: "类型级负缓存 NODATA", cls: "kind-neg-type", desc: "仅对当前 A/AAAA 类型有效" },
};

const OUTCOME_CLS = {
  positive: "positive", "neg-name": "neg-name", "neg-type": "neg-type",
  timeout: "timeout", error: "error", "internal-error": "internal-error",
  "dns-rcode": "dns-rcode", "coalesce-wait-timeout": "coalesce-wait-timeout",
};
const OUTCOME_LABEL = {
  positive: "有答复", "neg-name": "NXDOMAIN 负缓存", "neg-type": "NODATA 负缓存",
  timeout: "超时失败", error: "回源错误", "internal-error": "内部错误",
  "dns-rcode": "异常 rcode", "coalesce-wait-timeout": "合并等待超时",
};

/* ------------------------------- 通用工具 ------------------------------- */
let toastTimer = null;
function toast(msg, kind = "") {
  let el = $("#toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "toast";
    el.className = "toast";
    document.body.appendChild(el);
  }
  el.textContent = msg;
  el.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 3600);
}

async function api(path, options = {}) {
  const opts = { headers: { "Accept": "application/json" }, ...options };
  if (opts.body && typeof opts.body !== "string") {
    opts.headers["Content-Type"] = "application/json; charset=utf-8";
    opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch(path, opts);
  let data = null;
  const text = await res.text();
  if (text) {
    try { data = JSON.parse(text); } catch { data = { error: text.slice(0, 300) }; }
  }
  if (!res.ok) {
    const err = new Error(data?.error || `HTTP ${res.status}`);
    err.data = data;
    err.status = res.status;
    throw err;
  }
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function fmtMs(ms) {
  if (ms == null) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
  return `${Math.round(ms)} ms`;
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

let busyCounter = 0;
function setBusy(on, text = "处理中…") {
  const el = $("#query-busy");
  if (!el) return;
  if (on) {
    busyCounter += 1;
    el.innerHTML = `<span class="spinner"></span> ${esc(text)}`;
  } else {
    busyCounter = Math.max(0, busyCounter - 1);
    if (busyCounter === 0) el.textContent = "";
  }
}

/* ------------------------------- 健康状态 ------------------------------- */
async function refreshHealth() {
  try {
    const h = await api("/api/health");
    const webPill = $("#pill-web");
    webPill.className = "pill pill-ok";
    webPill.textContent = "Flask Web 正常";
    const authPill = $("#pill-auth");
    if (h.auth_ctrl_reachable) {
      authPill.className = "pill pill-ok";
      authPill.textContent = "dnslib 权威源控制可达";
    } else {
      authPill.className = "pill pill-bad";
      authPill.textContent = "权威源控制不可达（配置可能无法下发）";
    }
    $("#pill-endpoint").textContent =
      `DNS ${h.auth_dns_endpoint} · 回源超时 ${h.dns_timeout_s}s`;
    $("#ctrl-url-tag").textContent = h.auth_ctrl_url;
  } catch (e) {
    const p = $("#pill-web");
    p.className = "pill pill-bad";
    p.textContent = "Web 后端不可达";
  }
}

/* ----------------------------- 权威源配置表单 ----------------------------- */
function addRecordRow(name = "", a = [], aaaa = []) {
  const tbody = $("#records-tbody");
  const tr = document.createElement("tr");
  tr.className = "record-row";
  tr.innerHTML = `
    <td><input class="r-name" type="text" value="${esc(name)}" placeholder="host.lan" spellcheck="false"></td>
    <td><input class="r-a" type="text" value="${esc(Array.isArray(a) ? a.join(", ") : a)}" placeholder="10.0.0.1, 10.0.0.2" spellcheck="false"></td>
    <td><input class="r-aaaa" type="text" value="${esc(Array.isArray(aaaa) ? aaaa.join(", ") : aaaa)}" placeholder="fd00::1" spellcheck="false"></td>
    <td><button type="button" class="row-del" title="删除该域名行" aria-label="删除">✕</button></td>`;
  tr.querySelector(".row-del").addEventListener("click", () => tr.remove());
  tbody.appendChild(tr);
  return tr;
}

function renderConfigForm(cfg) {
  $("#cfg-delay").value = cfg.delay_ms ?? 0;
  $("#cfg-neg-ttl").value = cfg.negative_ttl ?? 10;
  $("#cfg-rec-ttl").value = cfg.record_ttl ?? 60;
  const tbody = $("#records-tbody");
  tbody.innerHTML = "";
  const records = cfg.records || {};
  const names = Object.keys(records);
  if (names.length === 0) addRecordRow();
  for (const name of names.sort()) {
    const rec = records[name] || {};
    addRecordRow(name, rec.A || [], rec.AAAA || []);
  }
}

function splitIps(v) {
  return String(v || "").split(/[,，;；\s]+/).map((s) => s.trim()).filter(Boolean);
}

function collectConfig() {
  const records = {};
  $$("#records-tbody .record-row").forEach((tr) => {
    const name = tr.querySelector(".r-name").value.trim().toLowerCase().replace(/\.$/, "");
    if (!name) return;
    records[name] = {
      A: splitIps(tr.querySelector(".r-a").value),
      AAAA: splitIps(tr.querySelector(".r-aaaa").value),
    };
  });
  return {
    delay_ms: Number($("#cfg-delay").value),
    negative_ttl: Number($("#cfg-neg-ttl").value),
    record_ttl: Number($("#cfg-rec-ttl").value),
    records,
  };
}

function setConfigStatus(msg, kind = "") {
  const el = $("#config-status");
  el.className = `status-line ${kind}`;
  el.textContent = msg;
}

async function loadConfigForm() {
  try {
    const cfg = await api("/api/source/config");
    renderConfigForm(cfg);
    setConfigStatus(`已从权威源拉取当前配置：${Object.keys(cfg.records || {}).length} 个域名。`);
  } catch (e) {
    setConfigStatus(`拉取配置失败：${e.message}`, "err");
  }
}

async function applyConfigObject(cfg, successMsg) {
  const btn = $("#apply-config-btn");
  btn.disabled = true;
  setConfigStatus("正在把配置下发到 dnslib 权威源…");
  try {
    const r = await api("/api/source/config", { method: "PUT", body: cfg });
    renderConfigForm(r.config || cfg);
    const msg = successMsg ||
      `已应用：延迟 ${cfg.delay_ms}ms，负 TTL ${cfg.negative_ttl}s，记录 TTL ${cfg.record_ttl}s，${Object.keys(cfg.records || {}).length} 个域名。缓存未清空。`;
    setConfigStatus(msg, "ok");
    toast("权威源配置已更新", "ok");
    refreshHealth();
    return r.config || cfg;
  } catch (e) {
    setConfigStatus(`配置被权威源拒绝：${e.message}`, "err");
    toast(`配置应用失败：${e.message}`, "err");
    throw e;
  } finally {
    btn.disabled = false;
  }
}

/* ------------------------------- 查询渲染 ------------------------------- */
let currentType = "A";
$$("#type-seg .seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    currentType = btn.dataset.type;
    $$("#type-seg .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
  });
});

function rcodeBadge(r) {
  if (!r.ok) return `<span class="badge badge-rcode-fail">失败 · ${esc(r.error?.type || "error")}</span>`;
  if (r.rcode === 3) return `<span class="badge badge-rcode-nx">NXDOMAIN · rcode 3</span>`;
  if (r.rcode === 0 && r.answers.length === 0)
    return `<span class="badge badge-rcode-nodata">NOERROR 无记录 · NODATA</span>`;
  if (r.rcode === 0) return `<span class="badge badge-rcode-ok">NOERROR · rcode 0</span>`;
  return `<span class="badge badge-rcode-fail">${esc(r.rcode_name)} · rcode ${r.rcode}</span>`;
}

function sourceBadge(r) {
  const meta = SRC_META[r.served_from] || { label: r.served_from, cls: "badge-src" };
  return `<span class="badge ${meta.cls}">${esc(meta.label)}</span>`;
}

function scopeBadge(r) {
  if (r.negative_scope === "name")
    return `<span class="badge badge-scope-name">名字级负缓存 · A/AAAA 共享</span>`;
  if (r.negative_scope === "type")
    return `<span class="badge badge-scope-type">类型级负缓存 · 仅 ${esc(r.qtype)}</span>`;
  return "";
}

function ttlMetric(r) {
  if (r.remaining_ms == null) {
    return `<div class="metric"><div class="m-label">缓存剩余</div><div class="m-value">—</div><div class="m-sub">失败不缓存</div></div>`;
  }
  const deadline = Date.now() + r.remaining_ms;
  const total = (r.ttl_original_s || 1) * 1000;
  const isNeg = !!r.negative;
  return `
    <div class="metric ${isNeg ? "neg" : "accent"}">
      <div class="m-label">${isNeg ? "负缓存剩余时间" : "正缓存剩余时间"}</div>
      <div class="m-value" data-countdown data-deadline="${deadline}" data-total="${total}">
        ${(r.remaining_ms / 1000).toFixed(1)}s
      </div>
      <div class="m-sub">原始 TTL ${r.ttl_original_s}s${isNeg ? (r.negative_scope === "name" ? " · 名字级" : " · 类型级") : ""}</div>
    </div>`;
}

function answerBlock(r) {
  if (!r.ok) {
    const e = r.error || {};
    return `
      <div class="error-box">
        <b>本次回源失败：${esc(e.type || "error")}</b>
        ${esc(e.message || "未知错误")}<br>
        <span>该失败不会写入缓存，修正源或降低延迟后再次查询即可重试。</span>
      </div>`;
  }
  if (r.answers.length === 0) {
    const text = r.rcode === 3
      ? "权威源返回 NXDOMAIN：该名字不存在，已写入名字级负缓存（A 与 AAAA 共用）。"
      : `权威源返回 NOERROR 但没有 ${r.qtype} 记录（NODATA）：已写入仅对 ${r.qtype} 有效的类型级负缓存。`;
    return `<div class="answer-empty">∅ ${esc(text)}</div>`;
  }
  return `<div class="answer-list">${r.answers.map((a) => `
    <span class="answer-chip"><span class="atype">${esc(a.qtype || r.qtype)}</span>${esc(a.data)}<span style="color:#047857;font-weight:500">TTL ${a.ttl}s</span></span>
  `).join("")}</div>`;
}

function ttlBar(r) {
  if (r.remaining_ms == null || !r.ttl_original_s) return "";
  const deadline = Date.now() + r.remaining_ms;
  const total = r.ttl_original_s * 1000;
  const pct = Math.max(0, Math.min(100, (r.remaining_ms / total) * 100));
  return `
    <div class="neg-bar-wrap" data-ttl-block data-deadline="${deadline}" data-total="${total}">
      <div class="neg-bar-meta">
        <span>${r.negative ? "负缓存有效期（按写入时原 TTL 递减，改源不重置）" : "正缓存有效期"}</span>
        <span data-cd-text>${(r.remaining_ms / 1000).toFixed(1)}s / ${r.ttl_original_s}s</span>
      </div>
      <div class="bar ${r.negative ? "" : "pos"}"><i data-cd-bar style="width:${pct}%"></i></div>
    </div>`;
}

function resultCardHtml(r) {
  const countSub = r.upstream_invoked
    ? "本次为 leader，真实回源 +1"
    : r.coalesced
      ? "等待在途结果，未额外回源"
      : r.served_from === "cache"
        ? "命中缓存，未回源"
        : "未产生回源";
  return `
  <article class="result">
    <div class="result-head">
      <span class="result-title">${esc(r.name)} · ${esc(r.qtype)}</span>
      ${rcodeBadge(r)}
      ${sourceBadge(r)}
      ${scopeBadge(r)}
    </div>
    <div class="result-body">
      <div class="metrics">
        <div class="metric">
          <div class="m-label">答复</div>
          <div class="m-value" style="font-size:14px">${r.ok ? (r.answers.length ? `${r.answers.length} 条` : (r.rcode === 3 ? "NXDOMAIN" : "空 (NODATA)")) : "失败"}</div>
          <div class="m-sub">${r.ok ? esc(r.rcode_name) : esc(r.error?.type || "")}</div>
        </div>
        <div class="metric">
          <div class="m-label">本次总耗时</div>
          <div class="m-value">${fmtMs(r.elapsed_ms)}</div>
          <div class="m-sub">其中真实回源 ${fmtMs(r.upstream_ms)}</div>
        </div>
        <div class="metric">
          <div class="m-label">累计回源次数</div>
          <div class="m-value">#${r.upstream_count}</div>
          <div class="m-sub">${esc(countSub)}</div>
        </div>
        ${ttlMetric(r)}
      </div>
      ${answerBlock(r)}
      ${ttlBar(r)}
    </div>
  </article>`;
}

function renderResults(results) {
  $("#result-area").innerHTML = results.map(resultCardHtml).join("");
}

async function runQuery(name, type, { silent = false } = {}) {
  const qname = (name ?? $("#q-name").value).trim();
  const qtype = (type ?? currentType).toUpperCase();
  if (!qname) { toast("请输入域名", "err"); return null; }
  $("#q-name").value = qname;
  setBusy(true, `查询 ${qname} ${qtype}`);
  try {
    const r = await api("/api/query", { method: "POST", body: { name: qname, type: qtype } });
    renderResults([r]);
    if (!silent) {
      if (!r.ok) toast(`查询失败：${r.error?.message || r.error?.type}`, "err");
      else if (r.negative) toast(`${qname} ${qtype} 为否定应答（${r.negative_scope === "name" ? "名字级共享" : "类型级"}）`);
      else toast(`${qname} ${qtype} 得到 ${r.answers.length} 条答复`);
    }
    refreshStats();
    return r;
  } catch (e) {
    $("#result-area").innerHTML = resultCardHtml({
      ok: false, name: qname, qtype, served_from: "local-validation",
      error: { type: "http", message: e.message }, elapsed_ms: 0, upstream_ms: 0,
      upstream_count: 0, upstream_invoked: false, coalesced: false,
      rcode: null, rcode_name: "HTTP_ERROR", answers: [], negative: false,
      negative_scope: null, remaining_ms: null, ttl_original_s: null,
    });
    toast(`查询请求失败：${e.message}`, "err");
    return null;
  } finally {
    setBusy(false);
  }
}

/* ------------------------------- 并发查询 ------------------------------- */
function burstRowHtml(i, r) {
  const src = SRC_META[r.served_from] || { label: r.served_from, cls: "badge-src" };
  let rcodeCell;
  if (!r.ok) rcodeCell = `<span class="badge badge-rcode-fail">${esc(r.error?.type || "fail")}</span>`;
  else if (r.rcode === 3) rcodeCell = `<span class="badge badge-rcode-nx">NXDOMAIN</span>`;
  else if (r.answers.length === 0) rcodeCell = `<span class="badge badge-rcode-nodata">NODATA</span>`;
  else rcodeCell = `<span class="badge badge-rcode-ok">${r.answers.length} 条</span>`;
  const rem = r.remaining_ms == null ? "—" : `${(r.remaining_ms / 1000).toFixed(2)}s`;
  return `<tr>
    <td class="mono-cell">#${i + 1}</td>
    <td>${rcodeCell}</td>
    <td><span class="badge ${src.cls}">${esc(src.label)}</span></td>
    <td class="mono-cell">${fmtMs(r.elapsed_ms)}</td>
    <td class="mono-cell">${fmtMs(r.upstream_ms)}</td>
    <td class="mono-cell">${rem}</td>
    <td class="mono-cell">#${r.upstream_count}</td>
  </tr>`;
}

async function runBurst(n, opts = {}) {
  const name = ($("#q-name").value || "").trim();
  const type = currentType;
  if (!name) { toast("请输入域名", "err"); return null; }
  n = Math.max(2, Math.min(20, Number(n) || 6));
  $("#burst-n").value = n;
  setBusy(true, `并发 ${n} 次 ${name} ${type}`);

  try {
    let before = 0;
    try { before = (await api("/api/stats")).stats.upstream_attempts; } catch { /* ignore */ }

    const started = performance.now();
    const settled = await Promise.allSettled(
      Array.from({ length: n }, () =>
        api("/api/query", { method: "POST", body: { name, type } }))
    );
    const wallMs = performance.now() - started;
  const results = settled.map((s) => s.status === "fulfilled" ? s.value : {
    ok: false, name, qtype: type, served_from: "local-validation",
    error: { type: "http", message: s.reason?.message || "请求失败" },
    elapsed_ms: 0, upstream_ms: 0, upstream_count: 0, upstream_invoked: false,
    coalesced: false, rcode: null, answers: [], negative: false,
    negative_scope: null, remaining_ms: null, ttl_original_s: null,
  });

  const invoked = results.filter((r) => r.upstream_invoked).length;
  const coalesced = results.filter((r) => r.coalesced).length;
  const failed = results.filter((r) => !r.ok).length;
  const maxCount = Math.max(...results.map((r) => r.upstream_count || 0), before);
  const delta = Math.max(0, maxCount - before);
  const singleFlight = delta === 1 && n >= 2 && failed === 0;

  // 主结果卡展示其中一个成功应答（优先 leader）
  const leader = results.find((r) => r.upstream_invoked) || results[0];
  renderResults([leader]);

  $("#burst-area").innerHTML = `
    <div class="burst-summary">
      <span>并发 <span class="big">${n}</span> 次（浏览器真实 HTTP 并发，总墙钟 ${fmtMs(wallMs)}）</span>
      <span>回源增量 Δ = <span class="big">${delta}</span></span>
      <span>leader 回源 <span class="big">${invoked}</span></span>
      <span>合并 <span class="big">${coalesced}</span></span>
      <span>失败 <span class="big">${failed}</span></span>
      <span>${singleFlight ? "✅ 同名同类并发未命中只回源一次" : (delta === 0 ? "ℹ️ 全部命中缓存，零回源" : "⚠️ 回源次数多于 1（可能请求未完全同时到达或发生了失败重试）")}</span>
    </div>
    <div class="table-wrap" style="margin-top:10px">
      <table class="grid">
        <thead><tr><th>#</th><th>结果</th><th>来源</th><th>总耗时</th><th>回源耗时</th><th>负缓存剩余</th><th>回源计数</th></tr></thead>
        <tbody>${results.map((r, i) => burstRowHtml(i, r)).join("")}</tbody>
      </table>
    </div>`;

  refreshStats();
  if (opts.wizard) setWizardStatus(
    `步骤 3 完成：${n} 个并发请求，回源增量 Δ=${delta}（leader ${invoked}、合并 ${coalesced}、失败 ${failed}）。` +
    (singleFlight ? " 单飞验证通过：只回源一次。" : ""),
    singleFlight ? "ok" : "info"
  );
  return { results, delta, invoked, coalesced, failed };
  } finally {
    setBusy(false);
  }
}

async function runBoth() {
  const name = ($("#q-name").value || "").trim();
  if (!name) { toast("请输入域名", "err"); return; }
  setBusy(true, `同时查询 ${name} A + AAAA`);
  try {
    const [a, aaaa] = await Promise.all([
      api("/api/query", { method: "POST", body: { name, type: "A" } }),
      api("/api/query", { method: "POST", body: { name, type: "AAAA" } }),
    ]);
    renderResults([a, aaaa]);
    refreshStats();
  } catch (e) {
    toast(`A+AAAA 查询失败：${e.message}`, "err");
  } finally {
    setBusy(false);
  }
}

/* ----------------------------- 缓存表 & 统计 ----------------------------- */
function renderCache(entries) {
  const tbody = $("#cache-tbody");
  if (!entries.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty">缓存为空：发起一次查询后这里会出现正向/负向条目</td></tr>`;
    return;
  }
  tbody.innerHTML = entries.map((e) => {
    const meta = KIND_META[e.kind] || { label: e.kind, cls: "kind-none", desc: "" };
    const pct = e.ttl_original_s ? Math.max(0, Math.min(100, (e.remaining_ms / (e.ttl_original_s * 1000)) * 100)) : 0;
    const ans = e.answers?.length
      ? e.answers.map((a) => `<span class="answer-chip" style="padding:2px 8px;font-size:11.5px">${esc(a.data)}</span>`).join(" ")
      : (e.kind.startsWith("neg") ? `<span class="badge ${e.kind === "neg-name" ? "badge-scope-name" : "badge-scope-type"}">${e.rcode === 3 ? "NXDOMAIN" : "NODATA"}</span>` : "—");
    return `<tr>
      <td>
        <span class="kind-badge ${meta.cls}">${esc(meta.label)}</span>
        <div class="mono-cell" style="margin-top:3px">${esc(e.key)}</div>
      </td>
      <td class="mono-cell">${esc(e.name)}${e.qtype ? "" : ' <span class="hint-inline">(两类共用)</span>'}</td>
      <td>${ans}</td>
      <td>
        <span class="mini-bar ${e.kind === "positive" ? "pos" : ""}"><i style="width:${pct}%"></i></span>
        <span class="rem-text">${(e.remaining_ms / 1000).toFixed(1)}s / ${e.ttl_original_s}s</span>
      </td>
      <td class="hint-inline">${esc(meta.desc)}</td>
    </tr>`;
  }).join("");
}

async function refreshCache() {
  try {
    const data = await api("/api/cache");
    renderCache(data.entries || []);
    renderStatCards(data.stats || {});
  } catch { /* 轮询失败静默，下轮重试 */ }
}

function renderStatCards(s) {
  $("#stat-cards").innerHTML = `
    <div class="stat-card hl"><div class="s-label">回源总次数（真实 DNS）</div><div class="s-value">${s.upstream_attempts ?? 0}</div></div>
    <div class="stat-card ok"><div class="s-label">回源成功</div><div class="s-value">${s.upstream_success ?? 0}</div></div>
    <div class="stat-card fail"><div class="s-label">回源失败（超时/错误）</div><div class="s-value">${s.upstream_failures ?? 0}</div></div>
    <div class="stat-card"><div class="s-label">当前缓存条目 / 在途</div><div class="s-value">${s.cache_size ?? 0}<span style="font-size:13px;color:#64748b"> / ${s.in_flight ?? 0}</span></div></div>`;
}

function renderLog(log) {
  const tbody = $("#log-tbody");
  if (!log.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty">暂无回源记录</td></tr>`;
    return;
  }
  tbody.innerHTML = log.map((it) => {
    const cls = OUTCOME_CLS[it.outcome] || "";
    const label = OUTCOME_LABEL[it.outcome] || it.outcome;
    return `<tr>
      <td class="mono-cell">${esc(it.time)}</td>
      <td class="mono-cell">${esc(it.name)}</td>
      <td class="mono-cell">${esc(it.qtype)}</td>
      <td><span class="outcome ${cls}">${esc(label)}</span></td>
      <td class="mono-cell">${fmtMs(it.elapsed_ms)}</td>
      <td class="hint-inline">${esc(it.detail || "")}${it.coalesced ? "（合并请求）" : ""}</td>
    </tr>`;
  }).join("");
}

async function refreshStats() {
  try {
    const data = await api("/api/stats");
    renderStatCards(data.stats || {});
    renderLog(data.log || []);
  } catch { /* ignore */ }
}

/* ------------------------------ 短名解析 ------------------------------ */
const SN_STATUS_META = {
  address: { label: "有地址", cls: "badge-rcode-ok" },
  nodata: { label: "NODATA（该类缺记录）", cls: "badge-rcode-nodata" },
  nxdomain: { label: "NXDOMAIN", cls: "badge-rcode-nx" },
  timeout: { label: "超时", cls: "badge-rcode-fail" },
  error: { label: "回源错误", cls: "badge-rcode-fail" },
};

/* 网页演示：同一短名 printer 在两个后缀下分别只有 A / 只有 AAAA。 */
const SN_SCENARIO = {
  delay_ms: 0,
  negative_ttl: 10,
  record_ttl: 60,
  records: {
    "printer.lab.lan": { A: ["10.60.0.5"], AAAA: [] },
    "printer.shared.lan": { A: [], AAAA: ["fd00:60::5"] },
    "demo.lan": { A: ["10.0.0.11"], AAAA: ["fd00:10::11"] },
    "timeout-demo.lan": { A: ["10.99.0.9"], AAAA: [] },
  },
};

async function applyShortnameDemo() {
  const btn = $("#sn-demo-btn");
  btn.disabled = true;
  try {
    await api("/api/cache/clear", { method: "POST" });
    await applyConfigObject(
      JSON.parse(JSON.stringify(SN_SCENARIO)),
      "短名演示源已写入：printer.lab.lan 只有 A=10.60.0.5，printer.shared.lan 只有 AAAA=fd00:60::5；解析缓存已清空。"
    );
    $("#sn-name").value = "printer";
    $("#sn-suffixes").value = "lab.lan\nshared.lan";
    $("#sn-limit").value = "5000";
    toast("已写入短名演示源，点“按后缀顺序解析短名”查看结果", "ok");
  } catch (e) {
    toast(`写入演示源失败：${e.message}`, "err");
  } finally {
    btn.disabled = false;
  }
}

function snProbeCell(probe, qtype) {
  if (!probe) {
    return `<span class="badge badge-rcode-fail">无答复</span>`;
  }
  if (!probe.ok) {
    const kind = probe.synthetic ? "整轮时限内未返回" : (probe.error?.type || "error");
    const label = kind === "timeout" || probe.synthetic ? "超时" : `失败 · ${probe.error?.type || "error"}`;
    return `<span class="badge badge-rcode-fail">${esc(label)}</span>`;
  }
  if (probe.answers?.length) {
    return probe.answers.map((a) =>
      `<span class="answer-chip sn-chip"><span class="atype">${esc(a.qtype || qtype)}</span>${esc(a.data)}</span>`
    ).join(" ");
  }
  if (probe.rcode === 3) return `<span class="badge badge-rcode-nx">NXDOMAIN</span>`;
  return `<span class="badge badge-rcode-nodata">NODATA</span>`;
}

function snCandidateRow(c) {
  const statusMeta = {
    exists: { label: "确认存在", cls: "badge-rcode-ok" },
    absent: { label: "两类 NXDOMAIN · 跳过", cls: "badge-rcode-nx" },
    stuck: { label: "无法确认", cls: "badge-rcode-fail" },
  }[c.status];
  const typeBadges = ["A", "AAAA"].map((qt) => {
    const meta = SN_STATUS_META[c.type_status[qt]] || { label: c.type_status[qt], cls: "" };
    return `<span class="badge ${meta.cls}" title="${esc(qt)}">${esc(qt)} · ${esc(meta.label)}</span>`;
  }).join(" ");
  return `<tr>
    <td class="mono-cell">${c.index + 1}</td>
    <td class="mono-cell">${esc(c.name)}</td>
    <td><span class="badge ${statusMeta.cls}">${esc(statusMeta.label)}</span><div style="margin-top:4px;display:flex;gap:4px;flex-wrap:wrap">${typeBadges}</div></td>
    <td>${snProbeCell(c.probes.A, "A")}</td>
    <td>${snProbeCell(c.probes.AAAA, "AAAA")}</td>
  </tr>`;
}

function renderShortname(d) {
  const area = $("#shortname-result");
  const banner = {
    selected: { cls: "sn-banner-ok", title: `✅ 已选定全名：${d.selected_name}` },
    stuck: { cls: "sn-banner-stuck", title: `⛔ 卡在候选：${d.stuck_name}` },
    not_found: { cls: "sn-banner-miss", title: "∅ 未找到：所有候选全名都不存在" },
    invalid: { cls: "sn-banner-miss", title: "请求参数不合法" },
  }[d.result] || { cls: "", title: d.result };

  let detail = "";
  if (d.result === "selected") {
    const addr = d.addresses || {};
    const chips = [];
    for (const qt of ["A", "AAAA"]) {
      if (addr[qt]?.length) {
        chips.push(addr[qt].map((ip) =>
          `<span class="answer-chip" style="margin-right:6px"><span class="atype">${qt}</span>${esc(ip)}</span>`).join(""));
      } else {
        const to = (d.timed_out_types || []).includes(qt);
        chips.push(to
          ? `<span class="badge badge-rcode-fail">${qt} · 超时（时限内未返回）</span>`
          : `<span class="badge badge-rcode-nodata">${qt} · 无地址 (NODATA/NXDOMAIN)</span>`);
      }
    }
    detail = `
      <div class="sn-detail">
        <span class="hint-inline">该名地址（A 与 AAAA 均取自同一个全名）：</span>
        <div style="margin-top:6px">${chips.join("")}</div>
      </div>`;
  } else if (d.result === "stuck") {
    detail = `<div class="sn-detail"><span class="hint-inline">卡住原因：</span>${esc(({
      deadline: "整轮时限已到，前面的候选仍未确认存在",
      upstream_timeout: "该候选回源超时，无法确认是否存在",
      upstream_error: "该候选回源出错，无法确认是否存在",
    })[d.stuck_reason] || d.stuck_reason)}
      <div class="sn-warn">后面的候选即使有地址也不会顶替；请修复该后缀对应的权威源或放宽时限后重试。</div></div>`;
  }

  const checked = d.checked_candidates || [];
  const table = checked.length
    ? `<div class="table-wrap" style="margin-top:12px">
        <table class="grid">
          <thead><tr><th style="width:42px">顺序</th><th>候选全名</th><th style="width:150px">判定</th><th>A 答复</th><th>AAAA 答复</th></tr></thead>
          <tbody>${checked.map(snCandidateRow).join("")}</tbody>
        </table>
      </div>`
    : `<p class="hint">未发起任何候选查询。</p>`;

  area.innerHTML = `
    <div class="sn-banner ${banner.cls}">
      <div class="sn-banner-title">${esc(banner.title)}</div>
      <div class="hint-inline">${esc(d.message || "")}</div>
      <div class="sn-meta">整轮耗时 ${fmtMs(d.elapsed_ms)} · 时限 ${d.time_limit_ms}ms
        ${d.deadline_reached ? " · 已到时限" : ""} · 候选 ${(d.candidates || []).length} 个
        · 累计回源 #${d.upstream_count_after ?? "—"}</div>
    </div>
    ${detail}
    ${table}`;
  refreshStats();
}

function readShortnameForm() {
  const short = ($("#sn-name").value || "").trim();
  const suffixes = ($("#sn-suffixes").value || "")
    .split(/[\n,，;；]+/).map((s) => s.trim()).filter(Boolean);
  const limit = Number($("#sn-limit").value);
  if (!short) { toast("请输入短名", "err"); return null; }
  if (!suffixes.length) { toast("至少填 1 个后缀", "err"); return null; }
  if (suffixes.length > 4) { toast("后缀最多 4 个", "err"); return null; }
  return { short_name: short, suffixes, time_limit_ms: limit };
}

async function runShortname() {
  const body = readShortnameForm();
  if (!body) return null;
  const btn = $("#sn-btn");
  const busy = $("#sn-busy");
  btn.disabled = true;
  busy.innerHTML = `<span class="spinner"></span> 解析中…`;
  try {
    const d = await api("/api/query/shortname", { method: "POST", body });
    renderShortname(d);
    if (d.result === "selected") toast(`已选定 ${d.selected_name}`, "ok");
    else if (d.result === "stuck") toast(`卡在 ${d.stuck_name}，不能用后面的候选顶替`, "err");
    else toast("未找到匹配的候选全名", "err");
    return d;
  } catch (e) {
    renderShortname({ result: "invalid", ok: false, message: e.message, elapsed_ms: 0,
      time_limit_ms: body.time_limit_ms, candidates: body.suffixes.map((s) => `${body.short_name}.${s}`),
      checked_candidates: [], upstream_count_after: 0 });
    toast(`短名解析失败：${e.message}`, "err");
    return null;
  } finally {
    btn.disabled = false;
    busy.textContent = "";
  }
}

/* ------------------------------- 演练向导 ------------------------------- */const SCENARIO_INIT = {
  delay_ms: 250,
  negative_ttl: 8,
  record_ttl: 60,
  records: {
    "demo.lan": { A: ["10.0.0.11"], AAAA: ["fd00:10::11"] },
    "v4only.lan": { A: ["10.0.0.21", "10.0.0.22"], AAAA: [] },
    "v6only.lan": { A: [], AAAA: ["fd00:20::21"] },
    "timeout-demo.lan": { A: ["10.99.0.9"], AAAA: [] },
    // device.lan 故意缺失 => NXDOMAIN
  },
};

function setWizardStatus(msg, kind = "") {
  const el = $("#wizard-status");
  el.className = `wizard-status ${kind}`;
  el.textContent = msg;
}

function markStep(btn, state) {
  const li = btn.closest("li");
  if (!li) return;
  $$(".wizard-steps li").forEach((x) => x.classList.remove("active"));
  if (state === "active") li.classList.add("active");
  if (state === "done") li.classList.add("done");
}

async function wizardWaitExpiry() {
  const name = "device.lan";
  const type = "A";
  $("#q-name").value = name;
  currentType = type;
  $$("#type-seg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.type === type));

  setWizardStatus("步骤 5：每秒查询一次观察负缓存倒计时；未到期的查询全部命中缓存、不回源……", "info");
  let last = null;
  for (let i = 0; i < 18; i += 1) {
    const r = await runQuery(name, type, { silent: true });
    if (!r) { await sleep(1000); continue; }
    last = r;
    if (r.ok && r.answers.length > 0) {
      const viaUpstream = r.served_from === "upstream";
      setWizardStatus(
        `✅ 负缓存已到期，device.lan 现在解析到补录地址：${r.answers.map((a) => a.data).join(", ")}` +
        `（${viaUpstream ? "本次查询到期后真实回源" : "该地址已在到期后的查询中取回并缓存"}；累计回源 #${r.upstream_count}）。终端现在可以解析到新地址了。`, "ok");
      markStep(document.querySelector('[data-wizard="wait-expiry"]'), "done");
      toast("负缓存到期，device.lan 已解析到新地址", "ok");
      return;
    }
    if (r.negative) {
      setWizardStatus(
        `等待中：仍命中${r.negative_scope === "name" ? "名字级" : "类型级"}负缓存，剩余 ${(r.remaining_ms / 1000).toFixed(1)}s；本次未回源（计数 #${r.upstream_count}）。`,
        "info");
    } else if (r.ok && r.answers.length > 0 && r.served_from === "cache") {
      setWizardStatus(`等待中：命中正缓存（剩余 ${(r.remaining_ms / 1000).toFixed(1)}s）。`, "info");
    } else if (!r.ok) {
      setWizardStatus(`查询异常：${r.error?.message}`, "err");
    }
    await sleep(1000);
  }
  setWizardStatus(`等待超时未观察到到期回源（最后状态：${last ? last.served_from : "无响应"}）。可手动再点“查询一次”。`, "err");
}

async function wizardTimeout() {
  const cfg = JSON.parse(JSON.stringify(SCENARIO_INIT));
  cfg.delay_ms = 3000; // 大于 Web 端回源超时（见页头）
  markStep(document.querySelector('[data-wizard="timeout"]'), "active");
  try {
    await applyConfigObject(cfg, "超时演练配置已下发：全局延迟 3000ms（device 等记录保持）。");
  } catch { return; }
  $("#q-name").value = "timeout-demo.lan";
  currentType = "A";
  $$("#type-seg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.type === "A"));
  setWizardStatus("正在查询 timeout-demo.lan（权威源将延迟 3s，超过回源超时）……", "info");
  const r = await runQuery("timeout-demo.lan", "A");
  if (r && !r.ok && (r.error?.type === "timeout" || /超时|timed out/i.test(r.error?.message || ""))) {
    setWizardStatus(`✅ 如预期：回源超时报本次失败（${r.error.message}）。失败未写缓存、计数已 +1；点“恢复延迟 0 并重试”即可成功。`, "err");
  } else if (r && !r.ok) {
    setWizardStatus(`查询失败但不是超时：${r.error?.message}`, "err");
  }
}

async function wizardRetryTimeout() {
  const cfg = JSON.parse(JSON.stringify(SCENARIO_INIT));
  cfg.delay_ms = 0;
  try {
    await applyConfigObject(cfg, "延迟已恢复为 0ms。");
  } catch { return; }
  setWizardStatus("延迟已恢复，立即重试 timeout-demo.lan：", "info");
  const r = await runQuery("timeout-demo.lan", "A");
  if (r && r.ok && r.answers.length) {
    setWizardStatus(`✅ 重试成功：${r.answers.map((a) => a.data).join(", ")}（来源：${r.served_from}，累计回源 #${r.upstream_count}）。证明超时失败可重试。`, "ok");
  }
}

async function onWizard(step, btn) {
  try {
    if (step === "init") {
      markStep(btn, "active");
      await applyConfigObject(SCENARIO_INIT,
        "步骤 1 完成：权威源已写入初始数据，device.lan 不存在；负 TTL=8s、延迟=250ms。");
      $("#q-name").value = "device.lan";
      setWizardStatus("步骤 1 完成。接下来点“执行步骤 2”查询 device.lan 的 A 记录。", "ok");
    } else if (step === "query-a") {
      markStep(btn, "active");
      $("#q-name").value = "device.lan";
      currentType = "A";
      $$("#type-seg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.type === "A"));
      setWizardStatus("步骤 2：查询 device.lan A……", "info");
      const r = await runQuery("device.lan", "A");
      if (r && r.rcode === 3) {
        markStep(btn, "done");
        setWizardStatus(`步骤 2 完成：NXDOMAIN，名字级负缓存已写入，剩余约 ${(r.remaining_ms / 1000).toFixed(1)}s；A 与 AAAA 此后共用。`, "ok");
      }
    } else if (step === "burst") {
      markStep(btn, "active");
      $("#q-name").value = "device.lan";
      currentType = "A";
      $$("#type-seg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.type === "A"));
      // 步骤 2 已写入 device.lan 的负缓存；先清空，才能让本步骤演示“冷未命中并发单飞”
      setWizardStatus("步骤 3：先清空解析缓存构造冷未命中队列，再对 device.lan A 并发 6 次……", "info");
      await api("/api/cache/clear", { method: "POST" });
      const br = await runBurst(6, { wizard: true });
      markStep(btn, "done");
      if (br && br.delta === 1) toast("单飞验证：6 并发仅 1 次回源", "ok");
    } else if (step === "add-record") {
      markStep(btn, "active");
      const cfg = collectConfig();
      cfg.records["device.lan"] = { A: ["10.30.0.21"], AAAA: [] };
      // 保持演练节奏：若表单里延迟为空则回落 250
      if (!Number.isFinite(cfg.delay_ms)) cfg.delay_ms = 250;
      await applyConfigObject(cfg, "步骤 4：已在权威源为 device.lan 补 A=10.30.0.21（配置已更新，缓存未清空）。");
      setWizardStatus("步骤 4：立即再查一次，验证旧负缓存仍按原 TTL 生效……", "info");
      const r = await runQuery("device.lan", "A");
      if (r && r.negative) {
        markStep(btn, "done");
        setWizardStatus(`步骤 4 完成：源里已经有新地址，但本次仍命中${r.negative_scope === "name" ? "名字级" : "类型级"}负缓存（剩余 ${(r.remaining_ms / 1000).toFixed(1)}s，未回源）。点步骤 5 等待到期自动重查。`, "ok");
      } else if (r && r.ok && r.answers.length) {
        markStep(btn, "done");
        setWizardStatus(`步骤 4：源已补 A=10.30.0.21；操作间隙旧负缓存恰好到期，本次已回源取回 ${r.answers.map((a) => a.data).join(", ")}（正是“过期才重查”）。可点步骤 5 再观察一轮倒计时。`, "ok");
      }
    } else if (step === "wait-expiry") {
      markStep(btn, "active");
      await wizardWaitExpiry();
    } else if (step === "timeout") {
      await wizardTimeout();
    } else if (step === "retry-timeout") {
      await wizardRetryTimeout();
    }
  } catch (e) {
    setWizardStatus(`演练步骤失败：${e.message}`, "err");
    toast(`演练失败：${e.message}`, "err");
  }
}

/* ------------------------------- 全局倒计时 ------------------------------- */
setInterval(() => {
  const now = Date.now();
  $$("[data-countdown]").forEach((el) => {
    const deadline = Number(el.dataset.deadline);
    const total = Number(el.dataset.total || 1);
    const left = Math.max(0, deadline - now);
    if (el.tagName === "DIV") el.textContent = left > 0 ? `${(left / 1000).toFixed(1)}s` : "已到期";
  });
  $$("[data-ttl-block]").forEach((block) => {
    const deadline = Number(block.dataset.deadline);
    const total = Number(block.dataset.total || 1);
    const left = Math.max(0, deadline - now);
    const text = block.querySelector("[data-cd-text]");
    const bar = block.querySelector("[data-cd-bar]");
    if (text) text.textContent = left > 0 ? `${(left / 1000).toFixed(1)}s / ${(total / 1000).toFixed(0)}s` : "已到期 · 下次查询回源";
    if (bar) bar.style.width = `${Math.max(0, Math.min(100, (left / total) * 100))}%`;
  });
}, 200);

/* --------------------------------- 绑定 --------------------------------- */
$("#query-btn").addEventListener("click", () => runQuery());
$("#q-name").addEventListener("keydown", (e) => { if (e.key === "Enter") runQuery(); });
$("#sn-btn").addEventListener("click", runShortname);
$("#sn-demo-btn").addEventListener("click", applyShortnameDemo);
$("#sn-name").addEventListener("keydown", (e) => { if (e.key === "Enter") runShortname(); });
$("#burst-btn").addEventListener("click", () => runBurst(Number($("#burst-n").value)));
$("#both-btn").addEventListener("click", runBoth);

$("#add-row-btn").addEventListener("click", () => addRecordRow());
$("#apply-config-btn").addEventListener("click", () => applyConfigObject(collectConfig()));
$("#load-defaults-btn").addEventListener("click", async () => {
  try {
    const cfg = await api("/api/source/defaults");
    renderConfigForm(cfg);
    setConfigStatus("已载入内置示例（尚未应用，点“应用配置到权威源”生效）。");
  } catch (e) { toast(`载入示例失败：${e.message}`, "err"); }
});
$("#reload-config-btn").addEventListener("click", loadConfigForm);

$("#refresh-cache-btn").addEventListener("click", refreshCache);
$("#clear-cache-btn").addEventListener("click", async () => {
  try {
    await api("/api/cache/clear", { method: "POST" });
    toast("缓存已清空");
    refreshCache();
  } catch (e) { toast(`清空缓存失败：${e.message}`, "err"); }
});
$("#reset-stats-btn").addEventListener("click", async () => {
  try {
    await api("/api/stats/reset", { method: "POST" });
    toast("计数与日志已重置");
    refreshStats();
  } catch (e) { toast(`重置失败：${e.message}`, "err"); }
});

$$("[data-wizard]").forEach((btn) => {
  btn.addEventListener("click", () => onWizard(btn.dataset.wizard, btn));
});

/* -------------------------------- 启动轮询 -------------------------------- */
$("#ctrl-url-tag").textContent = BOOTSTRAP.auth_ctrl_url || "";
refreshHealth();
loadConfigForm();
refreshCache();
refreshStats();
setInterval(refreshCache, 1000);
setInterval(refreshStats, 1000);
setInterval(refreshHealth, 5000);
