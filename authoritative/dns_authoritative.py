"""
dnslib 本地权威 DNS 源（演练用）。

同一进程内提供两类服务：
  1. DNS/UDP 权威解析（默认 0.0.0.0:53，容器内）——真实 DNS 报文，支持 A/AAAA；
  2. HTTP 控制接口（默认 0.0.0.0:8081）——读取/修改 A、AAAA 记录与应答延迟、
     负缓存 TTL、记录 TTL。

语义：
  - 名字完全不在 records 中 -> NXDOMAIN，并携带 SOA（负 TTL = negative_ttl）；
    该否定是“名字级”的，A 与 AAAA 共用。
  - 名字存在但没有所请求类型的记录 -> NOERROR 空答案 + SOA（NODATA），
    否定是“类型级”的，只对该 qtype 有效。
  - 有匹配记录 -> NOERROR + 应答 RR（TTL = record_ttl）。
延迟在构造应答前 sleep，模拟权威源响应慢（用于超时演练）。
"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from dnslib import A, AAAA, QTYPE, RR, SOA, DNSRecord  # noqa: F401  (DNSRecord 由 server 内部使用)
from dnslib.server import BaseResolver, DNSServer

QTYPE_NAMES = {1: "A", 28: "AAAA", 6: "SOA"}

DEFAULT_CONFIG = {
    # 应答延迟（毫秒），作用于所有 DNS 查询
    "delay_ms": 0,
    # 否定应答（NXDOMAIN / NODATA）中 SOA 的 TTL，即解析端负缓存时长（秒）
    "negative_ttl": 10,
    # 正向 A/AAAA 记录 TTL（秒）
    "record_ttl": 60,
    # 权威区数据：域名(小写、不带尾点) -> 各类型记录
    # device.lan 故意不在其中，用于“名字不存在 -> NXDOMAIN 两类共享负缓存”演练
    "records": {
        "demo.lan": {
            "A": ["10.0.0.11"],
            "AAAA": ["fd00:10::11"],
        },
        "v4only.lan": {
            "A": ["10.0.0.21", "10.0.0.22"],
            "AAAA": [],
        },
        "v6only.lan": {
            "A": [],
            "AAAA": ["fd00:20::21"],
        },
        "timeout-demo.lan": {
            "A": ["10.99.0.9"],
            "AAAA": [],
        },
    },
}

LIMITS = {
    "delay_ms": (0, 10000),
    "negative_ttl": (1, 3600),
    "record_ttl": (1, 86400),
}

NAME_ALLOWED = set("abcdefghijklmnopqrstuvwxyz0123456789._-")


def normalize_name(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError("域名必须是字符串")
    n = name.strip().lower().rstrip(".")
    if not n:
        raise ValueError("域名不能为空")
    if len(n) > 253:
        raise ValueError(f"域名过长: {name!r}")
    for ch in n:
        if ch not in NAME_ALLOWED:
            raise ValueError(f"域名含非法字符 {ch!r}: {name!r}")
    labels = n.split(".")
    for label in labels:
        if not label or len(label) > 63:
            raise ValueError(f"域名标签长度非法: {name!r}")
    return n


def _check_ips(values, version: int, field: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError(f"{field} 必须是 IP 字符串数组")
    out: list[str] = []
    for v in values:
        if not isinstance(v, str):
            raise ValueError(f"{field} 中存在非字符串: {v!r}")
        ip = ipaddress.ip_address(v.strip())
        if ip.version != version:
            want = "IPv4" if version == 4 else "IPv6"
            raise ValueError(f"{field} 需要{want}地址，收到 {v!r}")
        out.append(str(ip))
    return out


def validate_config(raw: dict) -> dict:
    """校验并归一化配置；非法输入抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("配置必须是 JSON 对象")

    cfg = copy.deepcopy(DEFAULT_CONFIG)

    for key, (lo, hi) in LIMITS.items():
        if key in raw and raw[key] is not None:
            try:
                val = int(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"{key} 必须是整数")
            if not (lo <= val <= hi):
                raise ValueError(f"{key} 超出允许范围 [{lo}, {hi}]")
            cfg[key] = val

    records_raw = raw.get("records", {})
    if records_raw is None:
        records_raw = {}
    if not isinstance(records_raw, dict):
        raise ValueError("records 必须是对象")

    records: dict[str, dict[str, list[str]]] = {}
    for raw_name, rec in records_raw.items():
        name = normalize_name(raw_name)
        if not isinstance(rec, dict):
            raise ValueError(f"记录 {name} 必须是对象")
        a_list = _check_ips(rec.get("A", []), 4, f"{name}.A")
        aaaa_list = _check_ips(rec.get("AAAA", []), 6, f"{name}.AAAA")
        records[name] = {"A": a_list, "AAAA": aaaa_list}

    cfg["records"] = records
    return cfg


class ConfigStore:
    def __init__(self, initial: dict):
        self._cfg = validate_config(initial)
        self._lock = threading.RLock()

    def get(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._cfg)

    def update(self, raw: dict) -> dict:
        cfg = validate_config(raw)
        with self._lock:
            self._cfg = cfg
        return copy.deepcopy(cfg)

    def snapshot(self) -> dict:
        return self.get()


class AuthoritativeResolver(BaseResolver):
    """dnslib 权威解析器：所有应答都由本进程直接构造。"""

    SOA_MNAME = "ns1.drill.local."
    SOA_RNAME = "admin.drill.local."

    def __init__(self, store: ConfigStore):
        self.store = store

    def _soa_rr(self, qname: str, neg_ttl: int) -> RR:
        # times = (serial, refresh, retry, expire, minimum)
        soa = SOA(
            self.SOA_MNAME,
            self.SOA_RNAME,
            (2026120501, 3600, 900, 1209600, neg_ttl),
        )
        return RR(qname + ".", QTYPE.SOA, ttl=neg_ttl, rdata=soa)

    def resolve(self, request, handler):  # noqa: D401 - dnslib 回调签名
        cfg = self.store.snapshot()
        delay_ms = int(cfg["delay_ms"])
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

        q = request.q
        qname = normalize_name(str(q.qname))
        qtype_num = int(q.qtype)
        qtype_name = QTYPE_NAMES.get(qtype_num, str(qtype_num))

        reply = request.reply()
        records = cfg["records"]
        neg_ttl = int(cfg["negative_ttl"])
        rec_ttl = int(cfg["record_ttl"])

        rec = records.get(qname)

        # 1) 名字不存在 -> NXDOMAIN + SOA（名字级负缓存，A/AAAA 共用）
        if rec is None:
            reply.header.rcode = 3  # RCODE.NXDOMAIN
            reply.add_auth(self._soa_rr(qname, neg_ttl))
            print(
                f"[auth-dns] {time.strftime('%Y-%m-%d %H:%M:%S')} "
                f"NXDOMAIN {qname} {qtype_name} ttl={neg_ttl} delay={delay_ms}ms",
                flush=True,
            )
            return reply

        # 2) 名字存在，按请求类型给出记录或 NODATA
        if qtype_num == QTYPE.A:
            ips = rec.get("A", [])
            for ip in ips:
                reply.add_answer(RR(qname + ".", QTYPE.A, ttl=rec_ttl, rdata=A(ip)))
            if not ips:
                # NOERROR 无答案 + SOA：类型级否定，仅 A 受影响
                reply.add_auth(self._soa_rr(qname, neg_ttl))
                outcome = "NODATA(A-empty)"
            else:
                outcome = f"A={','.join(ips)}"
        elif qtype_num == QTYPE.AAAA:
            ips = rec.get("AAAA", [])
            for ip in ips:
                reply.add_answer(RR(qname + ".", QTYPE.AAAA, ttl=rec_ttl, rdata=AAAA(ip)))
            if not ips:
                reply.add_auth(self._soa_rr(qname, neg_ttl))
                outcome = "NODATA(AAAA-empty)"
            else:
                outcome = f"AAAA={','.join(ips)}"
        else:
            # 演练只涉及 A/AAAA；其它类型返回带 SOA 的空 NOERROR
            reply.add_auth(self._soa_rr(qname, neg_ttl))
            outcome = f"UNSUPPORTED-QTYPE={qtype_name}"

        print(
            f"[auth-dns] {time.strftime('%Y-%m-%d %H:%M:%S')} "
            f"NOERROR {qname} {qtype_name} {outcome} ttl={rec_ttl} negttl={neg_ttl} "
            f"delay={delay_ms}ms",
            flush=True,
        )
        return reply


def make_control_server(store: ConfigStore, host: str, port: int) -> ThreadingHTTPServer:
    class ControlHandler(BaseHTTPRequestHandler):
        server_version = "dns-drill-auth-control/1.0"

        def _send_json(self, status: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path == "/health":
                cfg = store.get()
                self._send_json(200, {
                    "ok": True,
                    "service": "authoritative-dns",
                    "names": len(cfg["records"]),
                    "delay_ms": cfg["delay_ms"],
                })
            elif path == "/config":
                self._send_json(200, store.get())
            elif path == "/defaults":
                self._send_json(200, DEFAULT_CONFIG)
            else:
                self._send_json(404, {"error": f"未知路径: {path}"})

        def do_PUT(self):  # noqa: N802
            self._handle_update()

        def do_POST(self):  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/config", "/config/update"):
                self._handle_update()
            else:
                self._send_json(404, {"error": f"未知路径: {path}"})

        def _handle_update(self):
            try:
                data = self._read_json()
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._send_json(400, {"error": f"请求体不是合法 JSON: {exc}"})
                return
            try:
                cfg = store.update(data)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            print(
                f"[auth-ctrl] config updated: names={len(cfg['records'])} "
                f"delay_ms={cfg['delay_ms']} negative_ttl={cfg['negative_ttl']} "
                f"record_ttl={cfg['record_ttl']}",
                flush=True,
            )
            self._send_json(200, {"ok": True, "config": cfg})

        def log_message(self, fmt, *args):  # 静默默认访问日志，保留我们自己的打印
            return

    httpd = ThreadingHTTPServer((host, port), ControlHandler)
    httpd.daemon_threads = True
    return httpd


def main() -> None:
    dns_host = os.environ.get("DNS_HOST", "0.0.0.0")
    dns_port = int(os.environ.get("DNS_PORT", "53"))
    ctrl_host = os.environ.get("CTRL_HOST", "0.0.0.0")
    ctrl_port = int(os.environ.get("CTRL_PORT", "8081"))

    store = ConfigStore(DEFAULT_CONFIG)
    resolver = AuthoritativeResolver(store)

    dns_server = DNSServer(resolver, address=dns_host, port=dns_port)
    dns_server.start_thread()
    print(f"[auth] dnslib authoritative DNS listening on {dns_host}:{dns_port}/udp", flush=True)

    ctrl_server = make_control_server(store, ctrl_host, ctrl_port)
    ctrl_thread = threading.Thread(target=ctrl_server.serve_forever, name="auth-ctrl", daemon=True)
    ctrl_thread.start()
    print(f"[auth] control API listening on http://{ctrl_host}:{ctrl_port}", flush=True)
    print("[auth] endpoints: GET /config | PUT /config | GET /defaults | GET /health", flush=True)

    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("[auth] shutting down", flush=True)
        ctrl_server.shutdown()
        dns_server.stop()


if __name__ == "__main__":
    main()
