"""
演练用递归解析核心（进程内缓存 + 单飞）。

缓存语义（与需求逐条对应）：
  * 正向缓存：(name, A/AAAA) -> 答案，TTL 取应答 RR TTL。
  * 名字级负缓存 neg-name：仅当上游返回 NXDOMAIN 时写入，键只有 name，
    因此同一名字的 A 与 AAAA 共享同一条负缓存（两类查询都命中它）。
  * 类型级负缓存 neg-type：上游返回 NOERROR 但没有所请求类型的记录
    （NODATA）时写入，键为 (name, qtype)，否定只对该类型有效；
    另一类型若有记录仍可正常回源得到答案。
  * 负缓存过期时间在“写入瞬间”由 SOA TTL 确定（monotonic 时钟），
    之后即使权威源配置被修改（negative_ttl 变化或补了记录），
    本条缓存仍按原到期时间失效；过期后下一次查询才重新回源。
  * 单飞：同一 (name, qtype) 的并发未命中只允许一个 leader 真正发 DNS，
    其余请求等待同一个 Event 并复用结果；回源超时/失败不写缓存，
    在途请求共享本次失败，之后的新请求会重新发起回源（可重试）。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from dns_client import UpstreamError, UpstreamTimeout, query_dns

QTYPES = ("A", "AAAA")
RCODE_NAME = {0: "NOERROR", 2: "SERVFAIL", 3: "NXDOMAIN"}

# served_from 取值（响应字段）
SRC_UPSTREAM = "upstream"                 # 本请求是 leader，真实回源
SRC_CACHE = "cache"                       # 命中已完成的缓存
SRC_COALESCED = "coalesced"               # 加入在途请求并复用其成功结果
SRC_UPSTREAM_FAILED = "upstream-failed"  # leader 回源失败
SRC_COALESCED_FAILED = "coalesced-failed"  # 等待在途失败结果


def normalize_name(name: str) -> str:
    return (name or "").strip().lower().rstrip(".")


@dataclass
class Entry:
    kind: str                 # positive | neg-name | neg-type
    key: tuple[Any, ...]
    name: str
    qtype: str | None         # neg-name 为 None（跨类型共享）
    expires_at: float         # time.monotonic() 到期时刻
    ttl_original_s: int       # 写入时确定的原始 TTL（用于进度条）
    rcode: int
    answers: list[dict] = field(default_factory=list)
    neg_scope: str | None = None  # name | type | None

    def remaining_ms(self, now: float | None = None) -> float:
        if now is None:
            now = time.monotonic()
        return max(0.0, (self.expires_at - now) * 1000.0)

    def is_fresh(self, now: float | None = None) -> bool:
        if now is None:
            now = time.monotonic()
        return self.expires_at > now


class _Flight:
    """同一 (name, qtype) 的在途回源。"""

    __slots__ = ("event", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.error: dict | None = None


class Resolver:
    def __init__(
        self,
        dns_host: str,
        dns_port: int,
        timeout: float = 2.0,
        neg_ttl_fallback: float = 30.0,
        log_capacity: int = 300,
    ) -> None:
        self.dns_host = dns_host
        self.dns_port = int(dns_port)
        self.timeout = float(timeout)
        self.neg_ttl_fallback = float(neg_ttl_fallback)

        self._entries: dict[tuple[Any, ...], Entry] = {}
        self._flights: dict[tuple[str, str], _Flight] = {}
        self._lock = threading.RLock()

        # 回源计数（进程生命周期内累计；重置可清零）
        self.upstream_attempts = 0
        self.upstream_success = 0
        self.upstream_failures = 0

        self._log: deque[dict] = deque(maxlen=log_capacity)
        self._log_seq = 0

    # ------------------------------------------------------------------ 日志
    def _add_log(self, name: str, qtype: str, outcome: str, elapsed_ms: float,
                 detail: str = "", coalesced: bool = False) -> dict:
        with self._lock:
            self._log_seq += 1
            item = {
                "id": self._log_seq,
                "time": time.strftime("%H:%M:%S"),
                "epoch": round(time.time(), 3),
                "name": name,
                "qtype": qtype,
                "outcome": outcome,
                "elapsed_ms": round(elapsed_ms, 1),
                "detail": detail,
                "coalesced": coalesced,
            }
            self._log.append(item)
            return item

    def log_snapshot(self, limit: int = 100) -> list[dict]:
        with self._lock:
            items = list(self._log)
        items.reverse()
        return items[:limit]

    def reset_stats(self) -> dict:
        with self._lock:
            self.upstream_attempts = 0
            self.upstream_success = 0
            self.upstream_failures = 0
            self._log.clear()
            self._log_seq = 0
            return self.stats()

    # ------------------------------------------------------------------ 缓存
    def clear_cache(self) -> dict:
        with self._lock:
            self._entries.clear()
            # 注意：不清理 _flights，已在途的 leader 完成后仍会写回；
            # 演练中清缓存一般发生在没有在途请求时。
        return {"cleared": True, "cache_size": 0}

    def stats(self) -> dict:
        with self._lock:
            return {
                "upstream_attempts": self.upstream_attempts,
                "upstream_success": self.upstream_success,
                "upstream_failures": self.upstream_failures,
                "cache_size": len(self._entries),
                "in_flight": len(self._flights),
                "dns_endpoint": f"{self.dns_host}:{self.dns_port}/udp",
                "dns_timeout_s": self.timeout,
            }

    def cache_snapshot(self) -> list[dict]:
        now = time.monotonic()
        rows: list[dict] = []
        with self._lock:
            expired_keys = [k for k, e in self._entries.items() if not e.is_fresh(now)]
            for k in expired_keys:
                del self._entries[k]
            for e in self._entries.values():
                rows.append({
                    "key": self._key_label(e.key),
                    "kind": e.kind,
                    "name": e.name,
                    "qtype": e.qtype,
                    "rcode": e.rcode,
                    "rcode_name": RCODE_NAME.get(e.rcode, str(e.rcode)),
                    "negative_scope": e.neg_scope,
                    "ttl_original_s": e.ttl_original_s,
                    "remaining_ms": round(e.remaining_ms(now), 1),
                    "answers": e.answers,
                })
        order = {"neg-name": 0, "neg-type": 1, "positive": 2}
        rows.sort(key=lambda r: (order.get(r["kind"], 9), r["name"], r["qtype"] or ""))
        return rows

    @staticmethod
    def _key_label(key: tuple[Any, ...]) -> str:
        kind = key[0]
        if kind == "P":
            return f"POS {key[1]} {key[2]}"
        if kind == "NN":
            return f"NEG-NAME {key[1]} (A+AAAA)"
        if kind == "N":
            return f"NEG-TYPE {key[1]} {key[2]}"
        return str(key)

    def _lookup_locked(self, name: str, qtype: str, now: float) -> Entry | None:
        """按优先级查找新鲜缓存：正向 -> 名字级负 -> 类型级负。"""
        candidates = [
            ("P", name, qtype),
            ("NN", name),
            ("N", name, qtype),
        ]
        for key in candidates:
            entry = self._entries.get(key)
            if entry is None:
                continue
            if not entry.is_fresh(now):
                del self._entries[key]
                continue
            return entry
        return None

    def _store_response(self, name: str, qtype: str, result) -> Entry | None:
        """根据真实 DNS 应答写入对应缓存；SERVFAIL 等不缓存。"""
        now = time.monotonic()
        with self._lock:
            if result.rcode == 3:  # NXDOMAIN -> 名字级负缓存（A/AAAA 共享）
                ttl = int(result.negative_ttl or self.neg_ttl_fallback)
                entry = Entry(
                    kind="neg-name", key=("NN", name), name=name, qtype=None,
                    expires_at=now + ttl, ttl_original_s=ttl, rcode=3,
                    answers=[], neg_scope="name",
                )
                self._entries[entry.key] = entry
                # 名字已不存在：清掉该名字可能残留的类型级否定/正向条目
                for key in list(self._entries.keys()):
                    if key[0] in ("P", "N") and key[1] == name:
                        del self._entries[key]
                return entry

            if result.rcode == 0:
                matching = [a for a in result.answers if a.qtype == qtype]
                if matching:
                    ttl = min(int(a.ttl) for a in matching)
                    if ttl <= 0:
                        ttl = 60
                    answers = [
                        {"qtype": a.qtype, "data": a.data, "ttl": int(a.ttl)}
                        for a in matching
                    ]
                    entry = Entry(
                        kind="positive", key=("P", name, qtype), name=name, qtype=qtype,
                        expires_at=now + ttl, ttl_original_s=ttl, rcode=0,
                        answers=answers, neg_scope=None,
                    )
                    self._entries[entry.key] = entry
                    return entry

                # NOERROR 且无该类型答案 -> NODATA：仅对当前 qtype 的类型级否定
                ttl = int(result.negative_ttl or self.neg_ttl_fallback)
                entry = Entry(
                    kind="neg-type", key=("N", name, qtype), name=name, qtype=qtype,
                    expires_at=now + ttl, ttl_original_s=ttl, rcode=0,
                    answers=[], neg_scope="type",
                )
                self._entries[entry.key] = entry
                return entry

            # SERVFAIL / 其它 rcode：不写缓存，允许下次重试
            return None

    # ------------------------------------------------------------- 响应构造
    def _entry_payload(self, entry: Entry, name: str, qtype: str,
                       served_from: str, started_perf: float,
                       upstream_ms: float | None = None,
                       upstream_count: int | None = None) -> dict[str, Any]:
        elapsed_ms = (time.perf_counter() - started_perf) * 1000.0
        is_negative = entry.kind.startswith("neg")
        return {
            "ok": True,
            "name": name,
            "qtype": qtype,
            "rcode": entry.rcode,
            "rcode_name": RCODE_NAME.get(entry.rcode, f"RCODE_{entry.rcode}"),
            "answers": entry.answers,
            "served_from": served_from,
            "cache_kind": entry.kind,
            "negative": is_negative,
            "negative_scope": entry.neg_scope,
            "ttl_original_s": entry.ttl_original_s,
            "remaining_ms": round(entry.remaining_ms(), 1),
            "elapsed_ms": round(elapsed_ms, 2),
            "upstream_ms": round(upstream_ms, 2) if upstream_ms is not None else 0.0,
            "upstream_count": self.upstream_attempts if upstream_count is None else upstream_count,
            "upstream_invoked": served_from == SRC_UPSTREAM,
            "coalesced": served_from in (SRC_COALESCED, SRC_COALESCED_FAILED),
            "error": None,
        }

    def _failure_payload(self, name: str, qtype: str, served_from: str,
                        started_perf: float, error: dict,
                        upstream_ms: float = 0.0) -> dict[str, Any]:
        return {
            "ok": False,
            "name": name,
            "qtype": qtype,
            "rcode": None,
            "rcode_name": "UPSTREAM_FAILURE",
            "answers": [],
            "served_from": served_from,
            "cache_kind": None,
            "negative": False,
            "negative_scope": None,
            "ttl_original_s": None,
            "remaining_ms": None,
            "elapsed_ms": round((time.perf_counter() - started_perf) * 1000.0, 2),
            "upstream_ms": round(upstream_ms, 2),
            "upstream_count": self.upstream_attempts,
            "upstream_invoked": served_from == SRC_UPSTREAM_FAILED,
            "coalesced": served_from == SRC_COALESCED_FAILED,
            "error": error,
        }

    # ------------------------------------------------------------------ 入口
    def resolve(self, raw_name: str, raw_qtype: str) -> dict[str, Any]:
        name = normalize_name(raw_name)
        qtype = (raw_qtype or "A").strip().upper()
        if qtype not in QTYPES:
            return {
                "ok": False, "name": name, "qtype": qtype, "rcode": None,
                "rcode_name": "BAD_REQUEST", "answers": [],
                "served_from": "local-validation", "cache_kind": None,
                "negative": False, "negative_scope": None,
                "ttl_original_s": None, "remaining_ms": None, "elapsed_ms": 0.0,
                "upstream_ms": 0.0, "upstream_count": self.upstream_attempts,
                "upstream_invoked": False, "coalesced": False,
                "error": {"type": "bad_qtype", "message": f"仅支持 A/AAAA，收到 {raw_qtype!r}"},
            }
        if not name or len(name) > 253:
            return {
                "ok": False, "name": raw_name or "", "qtype": qtype, "rcode": None,
                "rcode_name": "BAD_REQUEST", "answers": [],
                "served_from": "local-validation", "cache_kind": None,
                "negative": False, "negative_scope": None,
                "ttl_original_s": None, "remaining_ms": None, "elapsed_ms": 0.0,
                "upstream_ms": 0.0, "upstream_count": self.upstream_attempts,
                "upstream_invoked": False, "coalesced": False,
                "error": {"type": "bad_name", "message": "域名不能为空或过长"},
            }

        started = time.perf_counter()
        now = time.monotonic()

        # 1) 缓存命中
        with self._lock:
            entry = self._lookup_locked(name, qtype, now)
            if entry is not None:
                return self._entry_payload(entry, name, qtype, SRC_CACHE, started)

            # 2) 单飞注册：第一个是 leader，其余等待同一 Flight
            fkey = (name, qtype)
            flight = self._flights.get(fkey)
            if flight is None:
                flight = _Flight()
                self._flights[fkey] = flight
                leader = True
            else:
                leader = False

        if not leader:
            return self._wait_flight(name, qtype, flight, started)

        return self._lead_upstream(name, qtype, flight, started)

    def _wait_flight(self, name: str, qtype: str, flight: _Flight,
                     started: float) -> dict[str, Any]:
        # 等待 leader；额外宽限，避免极端调度下永久挂起
        signaled = flight.event.wait(timeout=self.timeout + 10.0)
        if not signaled:
            err = {
                "type": "coalesce_wait_timeout",
                "message": "等待在途回源结果超时",
                "retryable": True,
            }
            self._add_log(name, qtype, "coalesce-wait-timeout",
                          (time.perf_counter() - started) * 1000.0, err["message"])
            return self._failure_payload(name, qtype, SRC_COALESCED_FAILED, started, err)

        if flight.error is not None:
            return self._failure_payload(
                name, qtype, SRC_COALESCED_FAILED, started, dict(flight.error)
            )

        # leader 已成功并写缓存：重新取条目，给出“合并”视角的剩余时间
        now = time.monotonic()
        with self._lock:
            entry = self._lookup_locked(name, qtype, now)
        if entry is None:
            # 理论上不会发生（成功必写条目）；保守按失败处理以便重试
            err = {"type": "internal", "message": "在途请求完成但缓存条目缺失", "retryable": True}
            return self._failure_payload(name, qtype, SRC_COALESCED_FAILED, started, err)
        return self._entry_payload(entry, name, qtype, SRC_COALESCED, started)

    def _lead_upstream(self, name: str, qtype: str, flight: _Flight,
                       started: float) -> dict[str, Any]:
        fkey = (name, qtype)
        with self._lock:
            self.upstream_attempts += 1
            attempt_no = self.upstream_attempts

        try:
            result = query_dns(
                name, qtype, self.dns_host, self.dns_port, self.timeout
            )
        except UpstreamTimeout as exc:
            err = {"type": "timeout", "message": str(exc), "retryable": True}
            with self._lock:
                self.upstream_failures += 1
                self._flights.pop(fkey, None)
            flight.error = err
            flight.event.set()
            self._add_log(name, qtype, "timeout",
                          (time.perf_counter() - started) * 1000.0, str(exc))
            return self._failure_payload(
                name, qtype, SRC_UPSTREAM_FAILED, started, err,
                upstream_ms=self.timeout * 1000.0,
            )
        except UpstreamError as exc:
            err = {"type": "upstream_error", "message": str(exc), "retryable": True}
            with self._lock:
                self.upstream_failures += 1
                self._flights.pop(fkey, None)
            flight.error = err
            flight.event.set()
            self._add_log(name, qtype, "error",
                          (time.perf_counter() - started) * 1000.0, str(exc))
            return self._failure_payload(
                name, qtype, SRC_UPSTREAM_FAILED, started, err
            )
        except Exception as exc:  # 防御：任何意外都不能拖垮工作线程
            err = {"type": "internal", "message": f"解析器内部错误: {exc}", "retryable": True}
            with self._lock:
                self.upstream_failures += 1
                self._flights.pop(fkey, None)
            flight.error = err
            flight.event.set()
            self._add_log(name, qtype, "internal-error",
                          (time.perf_counter() - started) * 1000.0, str(exc))
            return self._failure_payload(name, qtype, SRC_UPSTREAM_FAILED, started, err)

        # 成功拿到 DNS 应答
        entry = self._store_response(name, qtype, result)
        with self._lock:
            self.upstream_success += 1
            self._flights.pop(fkey, None)
        flight.event.set()

        if entry is None:
            # 非 NOERROR/NXDOMAIN（如 SERVFAIL）：不缓存，按失败上报、可重试
            err = {
                "type": "dns-rcode",
                "message": f"权威源返回 {result.rcode_name}（rcode={result.rcode}），未缓存",
                "retryable": True,
                "rcode": result.rcode,
            }
            self._add_log(name, qtype, result.rcode_name.lower(),
                          result.elapsed_ms, err["message"])
            return self._failure_payload(
                name, qtype, SRC_UPSTREAM_FAILED, started, err,
                upstream_ms=result.elapsed_ms,
            )

        outcome = {
            "positive": f"ANSWER {','.join(a.data for a in result.answers)}",
            "neg-name": f"NXDOMAIN ttl={entry.ttl_original_s}s (name-level shared)",
            "neg-type": f"NODATA ttl={entry.ttl_original_s}s (type-only)",
        }[entry.kind]
        self._add_log(name, qtype, entry.kind, result.elapsed_ms, outcome)
        return self._entry_payload(
            entry, name, qtype, SRC_UPSTREAM, started,
            upstream_ms=result.elapsed_ms, upstream_count=attempt_no,
        )
