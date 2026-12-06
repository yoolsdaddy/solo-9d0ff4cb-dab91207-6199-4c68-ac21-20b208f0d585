"""
真实 DNS/UDP 回源客户端。

不使用任何 mock：每次回源都通过标准 socket 向 dnslib 权威源发送
真实的 DNS 查询报文（dnslib 负责编解码），并解析应答中的
A/AAAA 答复与 SOA 负 TTL。
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass, field

from dnslib import DNSRecord, QTYPE

QTYPE_NUM = {"A": QTYPE.A, "AAAA": QTYPE.AAAA}
QTYPE_NAME = {QTYPE.A: "A", QTYPE.AAAA: "AAAA", 6: "SOA"}

RCODE_NAME = {
    0: "NOERROR",
    1: "FORMERR",
    2: "SERVFAIL",
    3: "NXDOMAIN",
    4: "NOTIMP",
    5: "REFUSED",
}


class UpstreamError(Exception):
    """回源通用错误（网络不可达、报文解析失败等）。"""


class UpstreamTimeout(UpstreamError):
    """回源在规定时间内没有收到应答。"""


@dataclass
class Answer:
    qtype: str
    data: str
    ttl: int


@dataclass
class UpstreamResult:
    name: str
    qtype: str
    rcode: int
    rcode_name: str
    answers: list[Answer] = field(default_factory=list)
    # 否定应答中 SOA 的负缓存 TTL = min(SOA RR TTL, SOA minimum)
    negative_ttl: int | None = None
    elapsed_ms: float = 0.0
    raw_packet_size: int = 0


def _extract_negative_ttl(resp: DNSRecord) -> int | None:
    """从 authority 段的 SOA 提取 RFC 2308 风格负 TTL。"""
    for rr in getattr(resp, "auth", []) or []:
        if int(rr.rtype) == 6:  # SOA
            rdata = rr.rdata
            minimum = None
            # dnslib 的 SOA 把 5 个时间字段放在 times 元组里，末位是 minimum
            times = getattr(rdata, "times", None)
            if times and len(times) >= 5:
                minimum = int(times[4])
            if minimum is None:
                minimum = getattr(rdata, "minimum", None)
            try:
                return min(int(rr.ttl), int(minimum)) if minimum is not None else int(rr.ttl)
            except (TypeError, ValueError):
                return int(rr.ttl)
    return None


def query_dns(
    name: str,
    qtype: str,
    host: str,
    port: int,
    timeout: float = 2.0,
) -> UpstreamResult:
    """向权威源发起一次真实 DNS 查询。超时抛 UpstreamTimeout。"""
    qtype = qtype.upper()
    if qtype not in QTYPE_NUM:
        raise UpstreamError(f"不支持的查询类型: {qtype}（仅 A/AAAA）")
    qtype_num = QTYPE_NUM[qtype]

    try:
        # dnslib 的 DNSRecord.question 第二个参数接受类型名（'A'/'AAAA'）
        query = DNSRecord.question(name, qtype)
        wire = query.pack()
    except Exception as exc:  # 报文构造失败属于本地错误
        raise UpstreamError(f"DNS 报文构造失败: {exc}") from exc

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    started = time.perf_counter()
    try:
        try:
            sock.sendto(wire, (host, int(port)))
            packet, _peer = sock.recvfrom(65535)
        except (socket.timeout, TimeoutError) as exc:
            elapsed = (time.perf_counter() - started) * 1000.0
            raise UpstreamTimeout(
                f"权威源 {host}:{port} {name} {qtype} 应答超时（{timeout:.1f}s），"
                f"实际等待 {elapsed:.0f}ms"
            ) from exc
        except OSError as exc:
            raise UpstreamError(f"与权威源 {host}:{port} 通信失败: {exc}") from exc
    finally:
        sock.close()

    elapsed_ms = (time.perf_counter() - started) * 1000.0

    try:
        resp = DNSRecord.parse(packet)
    except Exception as exc:
        raise UpstreamError(f"权威源应答无法解析: {exc}") from exc

    rcode = int(resp.header.rcode)
    answers: list[Answer] = []
    for rr in getattr(resp, "rr", []) or []:
        if int(rr.rtype) == qtype_num:
            answers.append(
                Answer(
                    qtype=QTYPE_NAME.get(int(rr.rtype), qtype),
                    data=str(rr.rdata),
                    ttl=int(rr.ttl),
                )
            )

    return UpstreamResult(
        name=name,
        qtype=qtype,
        rcode=rcode,
        rcode_name=RCODE_NAME.get(rcode, f"RCODE_{rcode}"),
        answers=answers,
        negative_ttl=_extract_negative_ttl(resp),
        elapsed_ms=round(elapsed_ms, 2),
        raw_packet_size=len(packet),
    )
