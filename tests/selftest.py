#!/usr/bin/env python3
"""
DNS 演练台端到端自测（仅用标准库访问 HTTP；直连 DNS 检查可选使用 dnslib）。

用法：
  BASE_URL=http://127.0.0.1:8000 \
  AUTH_DNS_HOST=127.0.0.1 AUTH_DNS_PORT=5353 \
  PYTHONPATH=/workspace/.pylibs python3 tests/selftest.py

前提：authoritative/dns_authoritative.py 与 web/app.py 已在本地启动。
脚本会通过 /api/source/config 改写权威源配置，因此请使用独立的本地实例。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
AUTH_HOST = os.environ.get("AUTH_DNS_HOST", "127.0.0.1")
AUTH_PORT = int(os.environ.get("AUTH_DNS_PORT", "5353"))

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        FAILURES.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name} — {detail}")


def http(method: str, path: str, body=None, timeout: float = 30.0):
    url = BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"error": raw}


def q(name: str, qtype: str = "A", timeout: float = 30.0) -> dict:
    _st, obj = http("POST", "/api/query", {"name": name, "type": qtype}, timeout=timeout)
    return obj


def stats() -> dict:
    _s, obj = http("GET", "/api/stats")
    return obj["stats"]


def cache_entries() -> list[dict]:
    _s, obj = http("GET", "/api/cache")
    return obj["entries"]


def put_config(cfg: dict) -> dict:
    st, obj = http("PUT", "/api/source/config", cfg)
    assert st == 200, f"配置下发失败 HTTP {st}: {obj}"
    return obj["config"]


def parallel_queries(name: str, qtype: str, n: int, barrier: threading.Barrier | None = None):
    def one(_i):
        if barrier is not None:
            barrier.wait(timeout=10)
        return q(name, qtype, timeout=30)
    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(one, range(n)))


def wait_health(deadline_s: float = 40.0) -> None:
    t0 = time.time()
    last = ""
    while time.time() - t0 < deadline_s:
        try:
            st, h = http("GET", "/api/health", timeout=3)
            if st == 200 and h.get("ok"):
                print(f"[setup] Web 健康检查通过：{h.get('auth_dns_endpoint')} "
                      f"ctrl_reachable={h.get('auth_ctrl_reachable')} timeout={h.get('dns_timeout_s')}s")
                return
            last = str(h)
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"Web 未就绪: {last}")


def main() -> int:
    print(f"=== selftest against {BASE} ===")
    wait_health()

    run = str(int(time.time()))[-6:]
    nx = f"nx-{run}.lan"
    nx_burst = f"nxburst-{run}.lan"
    v4 = f"v4only-{run}.lan"
    nd_burst = f"ndburst-{run}.lan"
    both = f"both-{run}.lan"
    mut = f"mut-{run}.lan"
    to = f"to-{run}.lan"
    to_burst = f"toburst-{run}.lan"
    api_burst = f"apiburst-{run}.lan"
    direct = f"direct-{run}.lan"
    direct_miss = f"directmiss-{run}.lan"

    def base_records():
        return {
            v4: {"A": ["10.44.0.21", "10.44.0.22"], "AAAA": []},
            nd_burst: {"A": ["10.45.0.31"], "AAAA": []},
            both: {"A": ["10.77.0.11", "10.77.0.12"], "AAAA": ["fd00:77::11"]},
            to: {"A": ["10.99.0.9"], "AAAA": []},
            to_burst: {"A": ["10.99.0.10"], "AAAA": []},
            api_burst: {"A": ["10.80.0.41"], "AAAA": []},
            direct: {"A": ["10.88.0.1"], "AAAA": ["fd00:88::1"]},
        }

    base_cfg = {"delay_ms": 0, "negative_ttl": 3, "record_ttl": 60,
                "records": base_records()}
    put_config(base_cfg)
    st, cfg_back = http("GET", "/api/source/config")
    check("配置代理 GET/PUT 生效", st == 200 and cfg_back["records"].get(both, {}).get("A") == ["10.77.0.11", "10.77.0.12"])

    # 页面与静态资源（首页是 HTML，直接用 urllib 取原文）
    with urllib.request.urlopen(BASE + "/", timeout=5) as resp:
        html_text = resp.read().decode("utf-8")
    check("首页 HTML 200 且含演练标题与各面板", resp.status == 200
          and "DNS 解析演练台" in html_text
          and all(k in html_text for k in ("/static/app.js", "records-tbody", "burst-btn", "cache-tbody", "log-tbody")))
    with urllib.request.urlopen(BASE + "/static/app.js", timeout=5) as resp:
        js = resp.read().decode("utf-8")
    check("静态 app.js 可访问且含并发逻辑", resp.status == 200 and "runBurst" in js)
    with urllib.request.urlopen(BASE + "/static/styles.css", timeout=5) as resp:
        css = resp.read().decode("utf-8")
    check("静态 styles.css 可访问", resp.status == 200 and ".result" in css)

    # ---------- T1 正向查询走真实 DNS + 正缓存 ----------
    print("\n[T1] 正向 A/AAAA 与正缓存")
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    r = q(both, "A")
    check("A 查询成功且答复正确", r.get("ok") and r.get("rcode") == 0
          and {a["data"] for a in r["answers"]} == {"10.77.0.11", "10.77.0.12"},
          json.dumps(r, ensure_ascii=False)[:300])
    check("首次查询来源为真实回源", r.get("served_from") == "upstream" and r.get("upstream_invoked") is True,
          f"served_from={r.get('served_from')}")
    check("回源计数=1", r.get("upstream_count") == 1, f"count={r.get('upstream_count')}")
    check("回源耗时字段为真实 UDP 往返（>0ms）", isinstance(r.get("upstream_ms"), (int, float)) and r["upstream_ms"] >= 0)
    r2 = q(both, "A")
    check("第二次同名 A 命中正缓存且计数不增", r2.get("served_from") == "cache"
          and r2.get("upstream_count") == 1 and r2.get("remaining_ms", 0) > 50000,
          f"src={r2.get('served_from')} rem={r2.get('remaining_ms')}")
    raaaa = q(both, "AAAA")
    check("AAAA 独立回源并返回 IPv6", raaaa.get("ok") and raaaa["answers"]
          and raaaa["answers"][0]["data"] == "fd00:77::11" and raaaa.get("upstream_count") == 2,
          json.dumps(raaaa, ensure_ascii=False)[:240])

    # ---------- T2 NXDOMAIN 名字级负缓存，A/AAAA 共享 ----------
    print("\n[T2] NXDOMAIN 名字级负缓存跨类型共享")
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    rA = q(nx, "A")
    check("不存在名字 A 查询返回 NXDOMAIN", rA.get("ok") and rA.get("rcode") == 3
          and rA.get("negative") is True and rA.get("negative_scope") == "name",
          json.dumps(rA, ensure_ascii=False)[:300])
    check("名字级负缓存剩余 TTL 接近配置 3s", 1500 < rA.get("remaining_ms", 0) <= 3050,
          f"remaining={rA.get('remaining_ms')}")
    check("首次 NXDOMAIN 回源计数=1", rA.get("upstream_count") == 1)
    rAaaa = q(nx, "AAAA")
    check("同名 AAAA 共用名字级负缓存（不回源）",
          rAaaa.get("served_from") == "cache" and rAaaa.get("cache_kind") == "neg-name"
          and rAaaa.get("negative_scope") == "name" and rAaaa.get("upstream_count") == 1,
          f"src={rAaaa.get('served_from')} kind={rAaaa.get('cache_kind')} count={rAaaa.get('upstream_count')}")
    check("AAAA 看到的剩余时间不大于 A 首次（单调递减）",
          rAaaa.get("remaining_ms", 0) <= rA.get("remaining_ms", 0) + 200,
          f"A={rA.get('remaining_ms')} AAAA={rAaaa.get('remaining_ms')}")
    entries = cache_entries()
    nx_entries = [e for e in entries if e["name"] == nx]
    check("缓存中该名字只有一条 neg-name 条目",
          len(nx_entries) == 1 and nx_entries[0]["kind"] == "neg-name"
          and nx_entries[0]["key"].startswith("NEG-NAME"),
          json.dumps(nx_entries, ensure_ascii=False)[:300])

    # ---------- T3 同名同类并发未命中只回源一次（NXDOMAIN + 延迟） ----------
    print("\n[T3] 同名同类并发单飞（NXDOMAIN，延迟 400ms，6 并发）")
    cfg_delay = dict(base_cfg)
    cfg_delay["delay_ms"] = 400
    put_config(cfg_delay)
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    barrier = threading.Barrier(6)
    t0 = time.time()
    rs = parallel_queries(nx_burst, "A", 6, barrier)
    wall = (time.time() - t0) * 1000
    check("6 个并发请求全部成功返回 NXDOMAIN",
          all(r.get("ok") and r.get("rcode") == 3 for r in rs),
          json.dumps([(r.get("rcode"), r.get("error")) for r in rs], ensure_ascii=False)[:300])
    invoked = sum(1 for r in rs if r.get("upstream_invoked"))
    coalesced = sum(1 for r in rs if r.get("coalesced"))
    check("恰好 1 个 leader 真实回源", invoked == 1, f"invoked={invoked}")
    check("其余 5 个请求合并到在途结果", coalesced == 5, f"coalesced={coalesced}")
    stt = stats()
    check("统计回源总次数增量=1", stt["upstream_attempts"] == 1, f"stats={stt}")
    check("并发墙钟接近单次延迟（而非 6 次串行）", wall < 1500, f"wall={wall:.0f}ms")
    r_after = q(nx_burst, "AAAA")
    check("并发结束后 AAAA 直接命中共享的名字级负缓存",
          r_after.get("cache_kind") == "neg-name" and r_after.get("upstream_count") == 1,
          f"kind={r_after.get('cache_kind')} count={r_after.get('upstream_count')}")

    # ---------- T4 NODATA 类型级否定只对该类型有效 ----------
    print("\n[T4] 仅缺某类记录 -> 类型级负缓存")
    cfg0 = dict(base_cfg)
    cfg0["delay_ms"] = 0
    put_config(cfg0)
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    r_aaaa = q(v4, "AAAA")
    check("v4only 的 AAAA 返回 NOERROR 空答案",
          r_aaaa.get("ok") and r_aaaa.get("rcode") == 0 and r_aaaa["answers"] == []
          and r_aaaa.get("negative_scope") == "type" and r_aaaa.get("cache_kind") == "neg-type",
          json.dumps(r_aaaa, ensure_ascii=False)[:300])
    check("类型级负缓存剩余接近 3s", 1500 < r_aaaa.get("remaining_ms", 0) <= 3050,
          f"rem={r_aaaa.get('remaining_ms')}")
    r_aaaa2 = q(v4, "AAAA")
    check("再次 AAAA 命中类型级负缓存，计数仍=1",
          r_aaaa2.get("served_from") == "cache" and r_aaaa2.get("upstream_count") == 1)
    r_a = q(v4, "A")
    check("同一名字的 A 不受 AAAA 类型否定影响，正常回源得到 IPv4",
          r_a.get("served_from") == "upstream" and r_a.get("answers")
          and {a["data"] for a in r_a["answers"]} == {"10.44.0.21", "10.44.0.22"}
          and r_a.get("upstream_count") == 2,
          json.dumps(r_a, ensure_ascii=False)[:260])
    entries = cache_entries()
    kinds = {(e["name"], e["qtype"], e["kind"]) for e in entries if e["name"] == v4}
    check("缓存同时存在 NEG-TYPE(AAAA) 与 POS(A)",
          (v4, "AAAA", "neg-type") in kinds and (v4, "A", "positive") in kinds,
          str(kinds))

    print("  [T4b] NODATA 并发单飞（5 并发 AAAA，延迟 300ms）")
    cfg_d300 = dict(base_cfg)
    cfg_d300["delay_ms"] = 300
    put_config(cfg_d300)
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    barrier = threading.Barrier(5)
    rs = parallel_queries(nd_burst, "AAAA", 5, barrier)
    check("5 个并发 NODATA 全部返回类型级否定",
          all(r.get("negative") and r.get("negative_scope") == "type" for r in rs),
          json.dumps([r.get("cache_kind") for r in rs]))
    check("NODATA 并发只回源一次",
          sum(1 for r in rs if r.get("upstream_invoked")) == 1
          and stats()["upstream_attempts"] == 1,
          f"invoked={sum(1 for r in rs if r.get('upstream_invoked'))}")
    put_config(cfg0)

    # ---------- T5 改源后负缓存按原 TTL 到期，过期才重查 ----------
    print("\n[T5] 修改权威源（补记录 + 改负 TTL）不重置旧负缓存")
    cfg_mut_old = {"delay_ms": 0, "negative_ttl": 2, "record_ttl": 60,
                   "records": base_records()}  # 不含 mut -> NXDOMAIN
    put_config(cfg_mut_old)
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    r1 = q(mut, "A")
    check("初始 mut 不存在 -> NXDOMAIN", r1.get("rcode") == 3 and r1.get("negative_scope") == "name",
          json.dumps(r1, ensure_ascii=False)[:240])
    rem1 = r1.get("remaining_ms", 0)
    check("原负 TTL=2s，剩余在合理区间", 1200 < rem1 <= 2050, f"rem1={rem1}")

    cfg_mut_new = json.loads(json.dumps(cfg_mut_old))
    cfg_mut_new["negative_ttl"] = 60  # 源的新负 TTL 改成 60
    cfg_mut_new["records"][mut] = {"A": ["10.20.7.77"], "AAAA": []}  # 补上设备地址
    put_config(cfg_mut_new)

    r2 = q(mut, "A")
    check("改源后立刻查询仍命中旧名字级负缓存（不回源）",
          r2.get("served_from") == "cache" and r2.get("cache_kind") == "neg-name"
          and r2.get("rcode") == 3 and r2.get("upstream_count") == 1,
          f"src={r2.get('served_from')} kind={r2.get('cache_kind')} count={r2.get('upstream_count')}")
    rem2 = r2.get("remaining_ms", 0)
    check("剩余时间沿用原 2s 有效期（未被新 60s TTL 重置）",
          rem2 < 5000 and rem2 <= rem1 + 400, f"rem1={rem1:.0f} rem2={rem2:.0f}")
    r3 = q(mut, "AAAA")
    check("改源后 AAAA 同样仍被旧名字级负缓存覆盖",
          r3.get("cache_kind") == "neg-name" and r3.get("upstream_count") == 1)

    print("  …等待原负缓存到期（2.6s）")
    time.sleep(2.6)
    r4 = q(mut, "A")
    check("过期后重新回源并拿到补录的新地址 10.20.7.77",
          r4.get("served_from") == "upstream" and r4.get("ok")
          and any(a["data"] == "10.20.7.77" for a in r4.get("answers", []))
          and r4.get("upstream_count") == 2,
          json.dumps(r4, ensure_ascii=False)[:300])

    # ---------- T6 回源超时本次失败、不缓存、可重试；失败也单飞 ----------
    print("\n[T6] 回源超时失败 / 不写缓存 / 下次可重试 / 失败单飞")
    cfg_slow = json.loads(json.dumps(base_cfg))
    cfg_slow["delay_ms"] = 3000  # > Web DNS_TIMEOUT(2.0s)
    put_config(cfg_slow)
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    t0 = time.time()
    rto = q(to, "A", timeout=30)
    dt = (time.time() - t0) * 1000
    check("超时查询返回 ok=false 且错误类型 timeout",
          rto.get("ok") is False and (rto.get("error") or {}).get("type") == "timeout",
          json.dumps(rto, ensure_ascii=False)[:300])
    check("超时在约 2s 触发（而非等到 3s 延迟结束）", 1500 <= dt < 2800, f"wall={dt:.0f}ms")
    check("超时计一次回源尝试且失败计数=1",
          rto.get("upstream_invoked") is True and stats()["upstream_attempts"] == 1
          and stats()["upstream_failures"] == 1, f"r={rto.get('upstream_count')} stats={stats()}")
    check("超时失败不写缓存", all(e["name"] != to for e in cache_entries()))

    print("  [T6b] 超时场景 4 并发（失败也应单飞）")
    barrier = threading.Barrier(4)
    rs = parallel_queries(to_burst, "A", 4, barrier)
    check("4 个并发均收到失败结果", all(r.get("ok") is False for r in rs),
          json.dumps([r.get("error", {}).get("type") for r in rs]))
    check("超时并发只发起 1 次回源（leader），3 个合并失败",
          sum(1 for r in rs if r.get("upstream_invoked")) == 1
          and sum(1 for r in rs if r.get("coalesced")) == 3
          and stats()["upstream_attempts"] == 2 and stats()["upstream_failures"] == 2,
          f"stats={stats()} invoked={sum(1 for r in rs if r.get('upstream_invoked'))}")

    put_config(cfg0)  # delay=0 恢复
    r_retry = q(to, "A")
    check("延迟恢复后重试成功（超时后可重试）",
          r_retry.get("ok") and r_retry.get("served_from") == "upstream"
          and any(a["data"] == "10.99.0.9" for a in r_retry.get("answers", []))
          and r_retry.get("upstream_count") == 3,
          json.dumps(r_retry, ensure_ascii=False)[:260])

    # ---------- T7 服务端 burst API + 缓存清空/统计重置 ----------
    print("\n[T7] /api/query/burst 与管理接口")
    http("POST", "/api/cache/clear")
    st, burst = http("POST", "/api/query/burst", {"name": api_burst, "type": "A", "concurrency": 5})
    check("burst 接口 200 且返回 5 条结果", st == 200 and burst.get("concurrency") == 5
          and len(burst.get("results", [])) == 5, str(burst)[:200])
    check("服务端并发扇出同样只回源一次", burst.get("upstream_delta") == 1,
          f"delta={burst.get('upstream_delta')}")
    st, cleared = http("POST", "/api/cache/clear")
    check("清空缓存接口", st == 200 and cleared.get("ok") is True and cache_entries() == [])
    st, reset = http("POST", "/api/stats/reset")
    check("重置统计接口归零", st == 200 and reset.get("stats", {}).get("upstream_attempts") == 0)
    st, h = http("GET", "/api/health")
    check("health 仍报告权威控制可达", st == 200 and h.get("auth_ctrl_reachable") is True)

    # ---------- T9 短名解析：有序后缀选第一个确认存在的全名 ----------
    print("\n[T9] 短名解析 /api/query/shortname")


    def sn(body: dict, timeout: float = 30.0):
        st, obj = http("POST", "/api/query/shortname", body, timeout=timeout)
        return st, obj

    sn_suffixes = [f"lab-{run}.lan", f"shared-{run}.lan", f"corp-{run}.lan"]
    sn_cfg = {
        "delay_ms": 0, "negative_ttl": 3, "record_ttl": 60,
        "records": {
            # 同一短名：lab 后缀只有 A，shared 后缀只有 AAAA（题目要演示的情形）
            f"printer.{sn_suffixes[0]}": {"A": ["10.60.0.5"], "AAAA": []},
            f"printer.{sn_suffixes[1]}": {"A": [], "AAAA": ["fd00:60::5"]},
        },
    }
    put_config(sn_cfg)
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")

    st, r = sn({"short_name": "printer", "suffixes": sn_suffixes[:2], "time_limit_ms": 5000})
    check("短名接口 200 且结果为 selected",
          st == 200 and r.get("result") == "selected" and r.get("found") is True,
          json.dumps(r, ensure_ascii=False)[:220])
    check("按后缀顺序选中第一个存在的全名（仅 A 的那个）",
          r.get("selected_name") == f"printer.{sn_suffixes[0]}"
          and r.get("selected_index") == 0,
          f"selected={r.get('selected_name')} idx={r.get('selected_index')}")
    check("A 与 AAAA 都取自选中的全名：A 有地址、AAAA 无地址",
          r.get("addresses", {}).get("A") == ["10.60.0.5"]
          and r.get("addresses", {}).get("AAAA") == [],
          str(r.get("addresses")))
    check("未借用第二个后缀的 IPv6",
          not any("fd00:60::5" in (a.get("data") or "")
                  for qt in ("A", "AAAA") for a in (r["answers"][qt].get("answers") or [])))
    check("只查了选中候选一个（未继续查后面的后缀）",
          len(r.get("checked_candidates", [])) == 1,
          str([c["name"] for c in r.get("checked_candidates", [])]))
    check("选中候选的 A=address、AAAA=nodata 判定",
          r["checked_candidates"][0]["type_status"] == {"A": "address", "AAAA": "nodata"},
          str(r["checked_candidates"][0]["type_status"]))

    # 第一个后缀不存在 -> 跳过 -> 选中第二个（只有 AAAA）
    put_config({"delay_ms": 0, "negative_ttl": 3, "record_ttl": 60,
                "records": {f"printer.{sn_suffixes[1]}": {"A": [], "AAAA": ["fd00:60::5"]}}})
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    st, r2 = sn({"short_name": "printer", "suffixes": sn_suffixes[:2], "time_limit_ms": 5000})
    check("第一个后缀两类都 NXDOMAIN 时跳过，选中第二个全名",
          r2.get("result") == "selected"
          and r2.get("selected_name") == f"printer.{sn_suffixes[1]}"
          and r2.get("checked_candidates")[0]["status"] == "absent",
          json.dumps(r2.get("checked_candidates"), ensure_ascii=False)[:200])
    check("选中第二个后 A 无地址、AAAA 有地址",
          r2.get("addresses", {}).get("A") == []
          and r2.get("addresses", {}).get("AAAA") == ["fd00:60::5"],
          str(r2.get("addresses")))

    # 全部不存在 -> 未找到
    put_config({"delay_ms": 0, "negative_ttl": 3, "record_ttl": 60, "records": {}})
    http("POST", "/api/cache/clear")
    st, r3 = sn({"short_name": "printer", "suffixes": sn_suffixes, "time_limit_ms": 3000})
    check("所有候选都 NXDOMAIN 时返回 not_found",
          r3.get("result") == "not_found" and r3.get("found") is False
          and r3.get("selected_name") is None,
          json.dumps(r3, ensure_ascii=False)[:200])
    check("未找到时列出全部 3 个候选为 absent",
          [c["status"] for c in r3["checked_candidates"]] == ["absent", "absent", "absent"],
          str([c["status"] for c in r3["checked_candidates"]]))

    # 前面的候选卡住：超时，后面有地址也不能顶替
    put_config({"delay_ms": 3000, "negative_ttl": 3, "record_ttl": 60,
                "records": {f"printer.{sn_suffixes[1]}": {"A": [], "AAAA": ["fd00:60::5"]}}})
    http("POST", "/api/cache/clear")
    st, r4 = sn({"short_name": "printer", "suffixes": sn_suffixes[:2], "time_limit_ms": 8000},
                timeout=30)
    check("第一个候选回源超时 -> result=stuck 且报出卡住的全名",
          r4.get("result") == "stuck"
          and r4.get("stuck_name") == f"printer.{sn_suffixes[0]}"
          and r4.get("stuck_reason") == "upstream_timeout"
          and r4.get("selected_name") is None,
          json.dumps({k: r4.get(k) for k in ("result", "stuck_name", "stuck_reason")},
                     ensure_ascii=False))
    check("卡住时不检查后面的候选、绝不顶替",
          len(r4["checked_candidates"]) == 1
          and r4["checked_candidates"][0]["status"] == "stuck"
          and not any("fd00:60::5" in json.dumps(c, ensure_ascii=False)
                      for c in r4["checked_candidates"]),
          str([c["name"] for c in r4["checked_candidates"]]))

    # 时限到达但 A 已答地址、AAAA 仍在途 -> 选定该名，AAAA 标超时
    late = f"late-{run}.lan"
    put_config({"delay_ms": 0, "negative_ttl": 3, "record_ttl": 60,
                "records": {f"printer.{late}": {"A": ["10.61.0.1"], "AAAA": ["fd00:61::1"]}}})
    http("POST", "/api/cache/clear")
    http("POST", "/api/stats/reset")
    q(f"printer.{late}", "A")  # 先把 A 放进正缓存
    put_config({"delay_ms": 3000, "negative_ttl": 3, "record_ttl": 60,
                "records": {f"printer.{late}": {"A": ["10.61.0.1"], "AAAA": ["fd00:61::1"]}}})
    st, r_late = sn({"short_name": "printer", "suffixes": [late], "time_limit_ms": 500})
    check("时限到达但 A 已命中地址 -> 仍选定该全名并返回已收到的答复",
          r_late.get("result") == "selected"
          and r_late.get("selected_name") == f"printer.{late}"
          and r_late.get("addresses", {}).get("A") == ["10.61.0.1"],
          json.dumps({k: r_late.get(k) for k in ("result", "selected_name", "addresses")},
                     ensure_ascii=False))
    check("未返回的 AAAA 被标记为超时（合成答复，不冒充真实回源）",
          r_late.get("timed_out_types") == ["AAAA"]
          and r_late["answers"]["AAAA"].get("synthetic") is True
          and r_late["answers"]["AAAA"]["error"]["type"] == "timeout",
          json.dumps(r_late.get("answers", {}).get("AAAA", {}).get("error"),
                     ensure_ascii=False))

    http("POST", "/api/cache/clear")
    put_config({"delay_ms": 3000, "negative_ttl": 3, "record_ttl": 60,
                "records": {f"printer.{late}": {"A": ["10.61.0.1"], "AAAA": ["fd00:61::1"]}}})
    st, r5 = sn({"short_name": "printer", "suffixes": [late], "time_limit_ms": 500},
                timeout=30)
    check("整轮时限先于回源答复到达、尚无类型确认存在时按卡住（deadline）上报",
          r5.get("result") == "stuck" and r5.get("stuck_reason") == "deadline"
          and r5.get("stuck_name") == f"printer.{late}"
          and r5.get("deadline_reached") is True
          and r5.get("elapsed_ms", 9999) < 1500,
          json.dumps({k: r5.get(k) for k in ("result", "stuck_reason", "stuck_name",
                                             "deadline_reached", "elapsed_ms")},
                     ensure_ascii=False))

    # 参数校验
    st, bad = sn({"short_name": "printer", "suffixes": ["a.lan"], "time_limit_ms": 10})
    check("time_limit_ms 过小返回 400", st == 400 and bad.get("result") == "invalid", str(bad)[:160])
    st, bad2 = sn({"short_name": "printer", "suffixes": ["a.lan", "b.lan", "c.lan", "d.lan", "e.lan"],
                   "time_limit_ms": 5000})
    check("后缀超过 4 个返回 400", st == 400 and bad2.get("result") == "invalid", str(bad2)[:160])
    st, bad3 = sn({"short_name": "", "suffixes": ["a.lan"], "time_limit_ms": 5000})
    check("空短名返回 400", st == 400 and bad3.get("result") == "invalid", str(bad3)[:160])

    put_config(cfg0)
    http("POST", "/api/cache/clear")

    # ---------- T8 绕过 HTTP，直连权威 DNS 端口验证真实报文 ----------
    print("\n[T8] 直连权威 DNS 端口的真实 DNS 报文检查")
    try:
        from dns_client import query_dns  # noqa: E402  (PYTHONPATH 含 web 与 .pylibs)
    except Exception:
        try:
            sys.path.insert(0, "/workspace/web")
            from dns_client import query_dns  # type: ignore
        except Exception as exc:  # noqa: BLE001
            print(f"  [SKIP] 无法导入 dns_client/dnslib 做直连检查: {exc}")
        else:
            _direct_checks(direct, direct_miss, query_dns)
    else:
        _direct_checks(direct, direct_miss, query_dns)

    print(f"\n=== 结果：PASS={PASS} FAIL={FAIL} ===")
    if FAIL:
        print("失败项：")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("全部自测通过 ✅")
    return 0


def _direct_checks(direct: str, direct_miss: str, query_dns) -> None:
    try:
        r = query_dns(direct, "A", AUTH_HOST, AUTH_PORT, timeout=3.0)
        check("直连权威源 A 查询返回配置地址", r.rcode == 0
              and [a.data for a in r.answers] == ["10.88.0.1"],
              f"rcode={r.rcode} answers={[a.data for a in r.answers]}")
        r6 = query_dns(direct, "AAAA", AUTH_HOST, AUTH_PORT, timeout=3.0)
        check("直连权威源 AAAA 查询返回 IPv6", r6.rcode == 0
              and [a.data for a in r6.answers] == ["fd00:88::1"],
              f"answers={[a.data for a in r6.answers]}")
        rm = query_dns(direct_miss, "A", AUTH_HOST, AUTH_PORT, timeout=3.0)
        check("直连权威源不存在名字返回 NXDOMAIN 且带 SOA 负 TTL",
              rm.rcode == 3 and rm.negative_ttl == 3,
              f"rcode={rm.rcode} neg_ttl={rm.negative_ttl}")
    except Exception as exc:  # noqa: BLE001
        check("直连权威源 DNS 检查", False, repr(exc))


if __name__ == "__main__":
    sys.exit(main())
