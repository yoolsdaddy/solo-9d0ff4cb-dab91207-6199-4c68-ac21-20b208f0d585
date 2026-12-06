"""
Flask 演练页后端。

职责：
  * 托管单页演练界面（templates/index.html + static/）；
  * /api/query 接收查询，交给 resolver.Resolver 做缓存/负缓存/单飞，
    回源本身是 dns_client 发出的真实 DNS/UDP 报文；
  * /api/source/config 把“改 A/AAAA 记录与延迟”的配置代理到
    dnslib 权威源的 HTTP 控制接口（容器内 auth:8081）；
  * /api/cache、/api/stats 供页面展示负缓存剩余时间与回源次数/日志。

部署：Docker Compose 中用 gunicorn 单 worker + 多线程，保证缓存与单飞
在同一进程内共享；本地直跑 `python app.py` 时 threaded=True。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, render_template, request

from resolver import Resolver
from shortname import ShortnameInputError, parse_request, resolve_shortname

app = Flask(__name__)

AUTH_DNS_HOST = os.environ.get("AUTH_DNS_HOST", "127.0.0.1")
AUTH_DNS_PORT = int(os.environ.get("AUTH_DNS_PORT", "5353"))
AUTH_CTRL_URL = os.environ.get("AUTH_CTRL_URL", "http://127.0.0.1:8081").rstrip("/")
DNS_TIMEOUT = float(os.environ.get("DNS_TIMEOUT", "2.0"))
NEG_TTL_FALLBACK = float(os.environ.get("NEG_TTL_FALLBACK", "30"))

resolver = Resolver(
    dns_host=AUTH_DNS_HOST,
    dns_port=AUTH_DNS_PORT,
    timeout=DNS_TIMEOUT,
    neg_ttl_fallback=NEG_TTL_FALLBACK,
)


# ----------------------------------------------------------------- 工具函数
def _ctrl_request(method: str, path: str, payload: dict | None = None,
                  timeout: float = 5.0):
    """调用权威源控制 API，返回 (status_code, obj)。"""
    url = f"{AUTH_CTRL_URL}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        try:
            obj = json.loads(exc.read().decode("utf-8"))
        except Exception:
            obj = {"error": f"权威控制接口返回 HTTP {exc.code}"}
        return exc.code, obj
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return 502, {"error": f"无法连接权威源控制接口 {url}: {exc}"}


def _ctrl_health() -> bool:
    status, obj = _ctrl_request("GET", "/health", timeout=2.0)
    return status == 200 and bool(obj.get("ok"))


# --------------------------------------------------------------------- 页面
@app.get("/")
def index():
    bootstrap = {
        "auth_dns_endpoint": f"{AUTH_DNS_HOST}:{AUTH_DNS_PORT}/udp",
        "auth_ctrl_url": AUTH_CTRL_URL,
        "dns_timeout_s": DNS_TIMEOUT,
    }
    return render_template("index.html", bootstrap=bootstrap)


@app.get("/api/health")
def api_health():
    return jsonify({
        "ok": True,
        "service": "dns-drill-web",
        "auth_dns_endpoint": f"{AUTH_DNS_HOST}:{AUTH_DNS_PORT}/udp",
        "auth_ctrl_url": AUTH_CTRL_URL,
        "auth_ctrl_reachable": _ctrl_health(),
        "dns_timeout_s": DNS_TIMEOUT,
        "stats": resolver.stats(),
    })


# ------------------------------------------------------------- 权威源配置
@app.get("/api/source/config")
def get_source_config():
    status, obj = _ctrl_request("GET", "/config")
    return jsonify(obj), status


@app.put("/api/source/config")
def put_source_config():
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "请求体必须是 JSON 配置"}), 400
    status, obj = _ctrl_request("PUT", "/config", payload=payload)
    return jsonify(obj), status


@app.get("/api/source/defaults")
def get_source_defaults():
    status, obj = _ctrl_request("GET", "/defaults")
    return jsonify(obj), status


@app.get("/api/source/health")
def source_health():
    status, obj = _ctrl_request("GET", "/health")
    return jsonify(obj), status


# ------------------------------------------------------------------- 查询
@app.post("/api/query")
def api_query():
    data = request.get_json(silent=True) or {}
    name = data.get("name") or ""
    qtype = data.get("type") or "A"
    return jsonify(resolver.resolve(str(name), str(qtype)))


@app.post("/api/query/shortname")
def api_query_shortname():
    """短名解析：1 个短名 + 最多 4 个有序后缀 + 整轮时限（毫秒）。"""
    payload = request.get_json(silent=True)
    try:
        params = parse_request(payload)
    except ShortnameInputError as exc:
        return jsonify({
            "ok": False,
            "result": "invalid",
            "error": {"type": "bad_request", "message": str(exc)},
        }), 400
    result = resolve_shortname(
        resolver, params["short_name"], params["suffixes"], params["limit_ms"]
    )
    return jsonify(result)


@app.post("/api/query/burst")
def api_query_burst():
    """服务端并发扇出（便于 API 自测；页面默认用浏览器并发 fetch）。"""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "")
    qtype = str(data.get("type") or "A")
    try:
        n = int(data.get("concurrency", 5))
    except (TypeError, ValueError):
        return jsonify({"error": "concurrency 必须是整数"}), 400
    n = max(1, min(n, 32))

    before = resolver.stats()["upstream_attempts"]
    with ThreadPoolExecutor(max_workers=n, thread_name_prefix="burst") as pool:
        results = list(pool.map(lambda _i: resolver.resolve(name, qtype), range(n)))
    after = resolver.stats()
    return jsonify({
        "name": name,
        "qtype": qtype.upper(),
        "concurrency": n,
        "results": results,
        "upstream_attempts_before": before,
        "upstream_attempts_after": after["upstream_attempts"],
        "upstream_delta": after["upstream_attempts"] - before,
        "stats": after,
    })


# ------------------------------------------------------------------ 缓存/统计
@app.get("/api/cache")
def api_cache():
    return jsonify({"entries": resolver.cache_snapshot(), "stats": resolver.stats()})


@app.post("/api/cache/clear")
def api_cache_clear():
    resolver.clear_cache()
    return jsonify({"ok": True, "stats": resolver.stats()})


@app.get("/api/stats")
def api_stats():
    return jsonify({"stats": resolver.stats(), "log": resolver.log_snapshot(limit=120)})


@app.post("/api/stats/reset")
def api_stats_reset():
    return jsonify({"ok": True, "stats": resolver.reset_stats()})


@app.errorhandler(404)
def not_found(_exc):
    return jsonify({"error": "路径不存在"}), 404


@app.errorhandler(500)
def server_error(exc):
    return jsonify({"error": f"服务器内部错误: {exc}"}), 500


if __name__ == "__main__":
    port = int(os.environ.get("WEB_PORT", "8000"))
    # threaded=True：开发/本地自测用；容器内由 gunicorn gthread 多线程承载
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
