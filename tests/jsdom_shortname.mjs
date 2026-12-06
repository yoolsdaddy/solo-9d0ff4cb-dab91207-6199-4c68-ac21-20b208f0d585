// 短名解析页面的 DOM 冒烟测试（jsdom，fetch 转发到真实 Flask + 真实 DNS 权威源）。
// 用法：BASE=http://127.0.0.1:8000 node tests/jsdom_shortname.mjs
import fs from "node:fs";

const JSDOM_PATH = process.env.JSDOM_PATH || "/tmp/jsdom-smoke/node_modules/jsdom/lib/api.js";
const { JSDOM, VirtualConsole } = await import(JSDOM_PATH);

const BASE = process.env.BASE || "http://127.0.0.1:8000";
const HTML_PATH = "/workspace/web/templates/index.html";
const JS_PATH = "/workspace/web/static/app.js";

let failures = 0;
const ok = (name, cond, detail = "") => {
  console.log(`  [${cond ? "PASS" : "FAIL"}] ${name}${detail ? ` — ${detail}` : ""}`);
  if (!cond) failures += 1;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const template = fs.readFileSync(HTML_PATH, "utf8");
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

async function clickAndWait(selector, ms = 1500) {
  const el = $(selector);
  if (!el) throw new Error(`找不到元素 ${selector}`);
  el.click();
  await sleep(ms);
}

async function setSource(records) {
  await globalThis.fetch(`${BASE}/api/source/config`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ delay_ms: 0, negative_ttl: 10, record_ttl: 60, records }),
  });
  await globalThis.fetch(`${BASE}/api/cache/clear`, { method: "POST" });
}

async function main() {
  await sleep(2200);

  console.log("[shortname] 演示按钮写入源 + 解析");
  const demoRecords = {
    "printer.lab.lan": { A: ["10.60.0.5"], AAAA: [] },
    "printer.shared.lan": { A: [], AAAA: ["fd00:60::5"] },
  };
  await setSource(demoRecords);
  $("#sn-name").value = "printer";
  $("#sn-suffixes").value = "lab.lan\nshared.lan";
  $("#sn-limit").value = "5000";
  await clickAndWait("#sn-btn", 2000);

  const banner = $("#shortname-result .sn-banner");
  ok("结果横幅已渲染", !!banner);
  ok("选中第一个存在候选 printer.lab.lan（只有 A）", banner?.textContent.includes("已选定全名：printer.lab.lan"),
    banner?.textContent.replace(/\s+/g, " ").slice(0, 120));
  ok("A 地址 10.60.0.5 展示", $("#shortname-result").textContent.includes("10.60.0.5"));
  ok("AAAA 展示为无地址（NODATA）而非借用后一个候选的 IPv6",
    $("#shortname-result").textContent.includes("AAAA · 无地址")
    && !$("#shortname-result").textContent.includes("fd00:60::5"));
  ok("候选明细表 1 行（只查了第一个候选）", $$("#shortname-result tbody tr").length === 1,
    `rows=${$$("#shortname-result tbody tr").length}`);
  ok("明细表显示 A 有地址、AAAA NODATA", $("#shortname-result tbody tr")?.textContent.includes("10.60.0.5")
    && $("#shortname-result tbody tr")?.textContent.includes("NODATA"));

  console.log("[shortname] 第一个后缀不存在 -> 跳过并选中第二个（AAAA only）");
  await setSource({
    "printer.shared.lan": { A: [], AAAA: ["fd00:60::5"] },
  });
  $("#sn-suffixes").value = "lab.lan\nshared.lan";
  await clickAndWait("#sn-btn", 2000);
  ok("选中 printer.shared.lan", $("#shortname-result").textContent.includes("已选定全名：printer.shared.lan"),
    $("#shortname-result .sn-banner-title")?.textContent);
  ok("AAAA 地址 fd00:60::5 展示", $("#shortname-result").textContent.includes("fd00:60::5"));
  ok("候选明细表 2 行（先跳过 NXDOMAIN 候选）", $$("#shortname-result tbody tr").length === 2,
    `rows=${$$("#shortname-result tbody tr").length}`);
  ok("第一个候选标记为跳过", $$("#shortname-result tbody tr")[0]?.textContent.includes("跳过"));

  console.log("[shortname] 前面的候选超时 -> 报卡住，不用后面的候选顶替");
  await globalThis.fetch(`${BASE}/api/source/config`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      delay_ms: 3000, negative_ttl: 10, record_ttl: 60,
      records: {
        "printer.slow.lan": { A: ["10.60.0.8"], AAAA: ["fd00:60::8"] },
        "printer.shared.lan": { A: [], AAAA: ["fd00:60::5"] },
      },
    }),
  });
  await globalThis.fetch(`${BASE}/api/cache/clear`, { method: "POST" });
  $("#sn-suffixes").value = "slow.lan\nshared.lan";
  $("#sn-limit").value = "8000";
  await clickAndWait("#sn-btn", 3500);
  ok("报卡在 printer.slow.lan", $("#shortname-result").textContent.includes("卡在候选：printer.slow.lan"),
    $("#shortname-result .sn-banner-title")?.textContent);
  ok("不展示后面候选的 IPv6 fd00:60::5", !$("#shortname-result").textContent.includes("fd00:60::5"));
  ok("明细表只有卡住的 1 行", $$("#shortname-result tbody tr").length === 1,
    `rows=${$$("#shortname-result tbody tr").length}`);

  console.log("[shortname] 全部 NXDOMAIN -> 未找到");
  await setSource({});
  $("#sn-suffixes").value = "lab.lan\nshared.lan\ncorp.lan";
  $("#sn-limit").value = "3000";
  await clickAndWait("#sn-btn", 2000);
  ok("横幅显示未找到", $("#shortname-result").textContent.includes("未找到：所有候选全名都不存在"),
    $("#shortname-result .sn-banner-title")?.textContent);
  ok("明细表 3 行，全部跳过", $$("#shortname-result tbody tr").length === 3,
    `rows=${$$("#shortname-result tbody tr").length}`);

  console.log("[shortname] 页面运行期错误");
  await sleep(400);
  ok("jsdom 无未捕获脚本错误", pageErrors.length === 0,
    pageErrors.slice(0, 3).join(" | ").slice(0, 400));

  console.log(`\n=== jsdom shortname smoke: ${failures === 0 ? "ALL PASS" : `${failures} FAILURES`} ===`);
  process.exit(failures === 0 ? 0 : 1);
}

main().catch((e) => {
  console.error("smoke harness 异常：", e);
  process.exit(2);
});
