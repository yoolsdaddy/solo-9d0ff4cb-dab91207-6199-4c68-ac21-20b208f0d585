// 前端 DOM 冒烟测试：用 jsdom 加载真实模板与 app.js，
// fetch 桩转发到正在运行的本地 Flask（默认 http://127.0.0.1:8000）。
// 用法：node tests/jsdom_smoke.mjs
import fs from "node:fs";

const JSDOM_PATH = process.env.JSDOM_PATH || "/tmp/jsdom-smoke/node_modules/jsdom/lib/api.js";
const { JSDOM, VirtualConsole } = await import(JSDOM_PATH);

const BASE = process.env.SMOKE_BASE || "http://127.0.0.1:8000";
const HTML_PATH = "/workspace/web/templates/index.html";
const JS_PATH = "/workspace/web/static/app.js";

let failures = 0;
const ok = (name, cond, detail = "") => {
  console.log(`  [${cond ? "PASS" : "FAIL"}] ${name}${detail ? ` — ${detail}` : ""}`);
  if (!cond) failures += 1;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const template = fs.readFileSync(HTML_PATH, "utf8");
// 模板里的 Jinja 注入替换为真实 bootstrap JSON
const html = template.replace(
  /<script id="bootstrap" type="application\/json">[\s\S]*?<\/script>/,
  '<script id="bootstrap" type="application/json">{"auth_dns_endpoint":"127.0.0.1:5353/udp","auth_ctrl_url":"http://127.0.0.1:8081","dns_timeout_s":2.0}</script>'
);
const js = fs.readFileSync(JS_PATH, "utf8");

const vc = new VirtualConsole();
const pageErrors = [];
vc.on("jsdomError", (e) => pageErrors.push(`jsdomError: ${e.message}\n${e.stack || ""}`));

const dom = new JSDOM(html, {
  url: `${BASE}/`,
  runScripts: "outside-only",
  virtualConsole: vc,
});
const { window } = dom;
window.addEventListener("error", (e) => pageErrors.push(`window.error: ${e.message}`));

// 把页面内相对路径 fetch 转发到真实后端
window.fetch = (input, init) => {
  const url = new URL(typeof input === "string" ? input : input.url, BASE).toString();
  return globalThis.fetch(url, init);
};

try {
  window.eval(js);
} catch (e) {
  console.error("app.js 执行即报错：", e);
  process.exit(2);
}

const $ = (sel) => window.document.querySelector(sel);
const $$ = (sel) => Array.from(window.document.querySelectorAll(sel));

async function clickAndWait(selector, ms = 1200) {
  const el = $(selector);
  if (!el) throw new Error(`找不到元素 ${selector}`);
  el.click();
  await sleep(ms);
}

async function main() {
  await sleep(2500); // 等待首轮 health/config/cache/stats 轮询

  console.log("[smoke] 初始渲染");
  ok("权威源配置表格渲染 4 行默认记录", $$("#records-tbody .record-row").length === 4,
    `rows=${$$("#records-tbody .record-row").length}`);
  ok("统计卡片渲染 4 张", $$("#stat-cards .stat-card").length === 4);
  ok("Web 健康药丸变绿", $("#pill-web").textContent.includes("正常"), $("#pill-web").textContent);
  ok("权威源健康药丸可达", $("#pill-auth").textContent.includes("可达"), $("#pill-auth").textContent);
  ok("端点信息显示 DNS 与超时", $("#pill-endpoint").textContent.includes("5353"), $("#pill-endpoint").textContent);

  console.log("[smoke] 单次查询 demo.lan A（默认源有 A 记录）");
  await globalThis.fetch(`${BASE}/api/cache/clear`, { method: "POST" });
  $("#q-name").value = "demo.lan";
  await clickAndWait("#query-btn", 1500);
  let card = $("#result-area .result");
  ok("结果卡片已渲染", !!card);
  ok("结果包含真实答复 10.0.0.11", card?.textContent.includes("10.0.0.11"), card?.textContent.slice(0, 160));
  ok("结果标记为本次真实回源", card?.textContent.includes("本次真实回源"));
  ok("显示累计回源次数指标", card?.textContent.includes("累计回源次数"));

  console.log("[smoke] 并发 3 次全新不存在名字（DOM 内单飞）");
  const fresh = `uismoke${Date.now() % 100000}.lan`;
  $("#q-name").value = fresh;
  $("#burst-n").value = "3";
  await clickAndWait("#burst-btn", 2000);
  const summary = $("#burst-area .burst-summary");
  ok("并发汇总条已渲染", !!summary);
  ok("并发明细表 3 行", $$("#burst-area tbody tr").length === 3,
    `rows=${$$("#burst-area tbody tr").length}`);
  ok("汇总显示回源增量 Δ=1（单飞）", summary?.textContent.includes("Δ = 1"),
    summary?.textContent.replace(/\s+/g, " ").slice(0, 220));
  ok("汇总给出单飞通过结论", summary?.textContent.includes("只回源一次"));
  ok("主结果卡显示 NXDOMAIN", $("#result-area").textContent.includes("NXDOMAIN"));
  ok("并发结束后“处理中”指示已复位", $("#query-busy").textContent.trim() === "",
    JSON.stringify($("#query-busy").textContent.trim()));

  console.log("[smoke] 演练向导步骤 1-3（应用场景 -> 查询 -> 并发）");
  await clickAndWait('[data-wizard="init"]', 1500);
  ok("步骤1后配置表单出现 device 场景的 4 个演示名",
    ["demo.lan", "v4only.lan", "v6only.lan", "timeout-demo.lan"]
      .every((n) => $$("#records-tbody .r-name").some((i) => i.value === n)));
  ok("向导状态提示步骤 1 完成", $("#wizard-status").textContent.includes("步骤 1 完成"),
    $("#wizard-status").textContent.slice(0, 120));

  await clickAndWait('[data-wizard="query-a"]', 1500);
  card = $("#result-area .result");
  ok("步骤2 查询 device.lan 返回 NXDOMAIN 卡片", card?.textContent.includes("NXDOMAIN"),
    card?.textContent.slice(0, 120));
  ok("向导状态记录 NXDOMAIN 与名字级负缓存", $("#wizard-status").textContent.includes("名字级负缓存"),
    $("#wizard-status").textContent.slice(0, 160));

  await clickAndWait('[data-wizard="burst"]', 2500);
  const ws = $("#wizard-status").textContent;
  ok("步骤3 向导状态报告 Δ=1 与单飞通过", ws.includes("Δ=1") && ws.includes("单飞验证通过"),
    ws.slice(0, 220));
  ok("并发表为 6 行", $$("#burst-area tbody tr").length === 6,
    `rows=${$$("#burst-area tbody tr").length}`);

  console.log("[smoke] 演练向导步骤 4-5（补地址 -> 旧负缓存仍生效 -> 到期自动回源）");
  await clickAndWait('[data-wizard="add-record"]', 2500);
  let ws4 = $("#wizard-status").textContent;
  ok("步骤4 应用补录配置并观察到旧负缓存仍生效",
    ws4.includes("10.30.0.21") || ws4.includes("仍命中"), ws4.slice(0, 200));
  ok("步骤4 后结果卡仍是 NXDOMAIN 负缓存（源已改但缓存未重置）",
    $("#result-area").textContent.includes("NXDOMAIN"));

  $('[data-wizard="wait-expiry"]').click();
  const deadline = Date.now() + 26000;
  let ws5 = "";
  while (Date.now() < deadline) {
    await sleep(500);
    ws5 = $("#wizard-status").textContent;
    if (ws5.includes("✅") || ws5.includes("失败")) break;
  }
  ok("步骤5 等待原 TTL 到期后自动回源拿到 10.30.0.21",
    ws5.includes("✅") && ws5.includes("10.30.0.21"), ws5.replace(/\s+/g, " ").slice(0, 260));
  ok("步骤5 结果卡最终展示新地址", $("#result-area").textContent.includes("10.30.0.21"));

  console.log("[smoke] 页面运行期错误");
  await sleep(500);
  ok("jsdom 无未捕获脚本错误", pageErrors.length === 0,
    pageErrors.slice(0, 3).join(" | ").slice(0, 400));

  console.log(`\n=== jsdom smoke: ${failures === 0 ? "ALL PASS" : `${failures} FAILURES`} ===`);
  process.exit(failures === 0 ? 0 : 1);
}

main().catch((e) => {
  console.error("smoke harness 异常：", e);
  process.exit(2);
});
