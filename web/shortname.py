"""短名解析（终端先找本实验区，再找共享区）。

链路：输入 1 个短名 + 最多 4 个有序后缀 + 整轮时限；按后缀顺序生成候选全名，
对每个候选同时用现有 Resolver 查 A 与 AAAA（沿用现有缓存、负缓存与单飞语义，
回源仍是真实 DNS/UDP）。

判定：
  * 任一类型有地址或返回 NODATA（NOERROR 空答案）=> 该全名存在。
  * 两类都返回 NXDOMAIN => 该候选不存在，按顺序跳过，继续下一个后缀。
  * 任一类型超时/回源错误（无法判定存在性）=> 前面的候选“卡住”，立刻停止：
    返回卡住的全名，绝不用后面已有地址的候选顶替。
  * 选中第一个确认存在的全名；A 与 AAAA 都取自这一个全名，不跨候选拼接。
  * 全部候选都确认不存在 => 未找到。
  * 整轮时限到时：
      - 若已有一个类型确认该候选存在，则选定该全名，返回已收到的答复；
        尚未返回的类型用合成答复标记为 timeout（synthetic=True）。
      - 若还没有候选确认存在，则卡在正在查的候选（时限原因）。
    解析沿用 Resolver 既有超时；整轮时限只限制本接口等待多久，到点后不再发起
    新的候选探测（已在途的单类回源仍会完成并按现有语义写缓存）。

本模块不改动 resolver.py，只消费 Resolver.resolve(name, qtype) 的返回值。
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any

MAX_SUFFIXES = 4
MIN_TIME_LIMIT_MS = 50
MAX_TIME_LIMIT_MS = 60_000
DEFAULT_TIME_LIMIT_MS = 5_000

# 与权威源一致的基础域名字符约束（生成的名字仍会交给 Resolver 校验）
ALLOWED_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789._-")

EXISTS_STATUSES = ("address", "nodata")


class ShortnameInputError(ValueError):
    """短名解析请求参数不合法。"""


def _normalize_fragment(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ShortnameInputError(f"{field} 必须是字符串")
    text = value.strip().lower().strip(".")
    if not text:
        raise ShortnameInputError(f"{field} 不能为空")
    if len(text) > 253:
        raise ShortnameInputError(f"{field} 过长（最多 253 个字符）")
    for ch in text:
        if ch not in ALLOWED_CHARS:
            raise ShortnameInputError(
                f"{field} 含非法字符 {ch!r}（允许 a-z 0-9 . _ -）"
            )
    for label in text.split("."):
        if not label:
            raise ShortnameInputError(f"{field} 含空标签: {value!r}")
        if len(label) > 63:
            raise ShortnameInputError(f"{field} 的标签 {label!r} 超过 63 个字符")
    return text


def parse_request(payload: dict) -> dict:
    """校验并归一化 /api/query/shortname 的请求体。"""
    if not isinstance(payload, dict):
        raise ShortnameInputError("请求体必须是 JSON 对象")

    short = _normalize_fragment(payload.get("short_name"), "short_name")

    suffixes_raw = payload.get("suffixes")
    if not isinstance(suffixes_raw, list):
        raise ShortnameInputError("suffixes 必须是字符串数组（按优先级有序）")
    if len(suffixes_raw) < 1:
        raise ShortnameInputError("suffixes 至少要有 1 个后缀")
    if len(suffixes_raw) > MAX_SUFFIXES:
        raise ShortnameInputError(f"suffixes 最多 {MAX_SUFFIXES} 个（收到 {len(suffixes_raw)} 个）")
    suffixes = [_normalize_fragment(s, f"suffixes[{i}]") for i, s in enumerate(suffixes_raw)]

    limit_raw = payload.get("time_limit_ms", DEFAULT_TIME_LIMIT_MS)
    if isinstance(limit_raw, bool) or limit_raw is None:
        raise ShortnameInputError("time_limit_ms 必须是整数毫秒")
    try:
        limit_ms = int(limit_raw)
    except (TypeError, ValueError):
        raise ShortnameInputError("time_limit_ms 必须是整数毫秒") from None
    if limit_ms < MIN_TIME_LIMIT_MS or limit_ms > MAX_TIME_LIMIT_MS:
        raise ShortnameInputError(
            f"time_limit_ms 超出范围 [{MIN_TIME_LIMIT_MS}, {MAX_TIME_LIMIT_MS}]"
        )

    return {
        "short_name": short,
        "suffixes": suffixes,
        "limit_ms": limit_ms,
        "candidates": [f"{short}.{suffix}" for suffix in suffixes],
    }


# --------------------------------------------------------------- 单类结果判定
def classify(response: dict | None) -> str:
    """把一个 Resolver 答复归为 address / nodata / nxdomain / timeout / error。

    * address：有该类型的地址记录 -> 确认名字存在
    * nodata：NOERROR 但无该类型记录 -> 同样确认名字存在（只是缺这一类）
    * nxdomain：rcode=3 -> 该类判定名字不存在
    * timeout / error：无法判定名字是否存在
    """
    if response is None:
        return "timeout"  # 到时限仍未收到答复
    if not response.get("ok"):
        err_type = (response.get("error") or {}).get("type")
        return "timeout" if err_type == "timeout" else "error"
    if response.get("answers"):
        return "address"
    if response.get("rcode") == 3:
        return "nxdomain"
    if response.get("rcode") == 0:
        return "nodata"
    return "error"


def _synthetic_timeout(name: str, qtype: str, elapsed_ms: float,
                       upstream_count: int, cause: str) -> dict:
    """到整轮时限时，为尚未返回的类型构造超时答复（不写缓存、不冒充真实回源）。"""
    message = (
        f"{name} {qtype} 在整轮时限内未返回答复"
        if cause == "deadline"
        else f"{name} {qtype} 到整轮时限仍未返回答复"
    )
    return {
        "ok": False,
        "name": name,
        "qtype": qtype,
        "rcode": None,
        "rcode_name": "TIMEOUT",
        "answers": [],
        "served_from": "deadline",
        "cache_kind": None,
        "negative": False,
        "negative_scope": None,
        "ttl_original_s": None,
        "remaining_ms": None,
        "elapsed_ms": round(elapsed_ms, 2),
        "upstream_ms": 0.0,
        "upstream_count": upstream_count,
        "upstream_invoked": False,
        "coalesced": False,
        "synthetic": True,
        "error": {"type": "timeout", "message": message, "retryable": True},
    }


# --------------------------------------------------------------- 候选并发探测
def _probe_candidates(resolver, candidates: list[str], deadline: float,
                      result_q: queue.Queue, control_q: queue.Queue) -> None:
    """后台线程：按后缀顺序逐个候选并发查 A/AAAA；结果经队列交给请求线程。

    每查完一个候选都要等请求线程在 control_q 里放 "next" 才继续下一个，
    这样一旦前端线程已选定/卡住/到点，就不会再有后续候选的真实回源，
    避免残留的在途请求影响这之后的其他查询。
    """
    for index, name in enumerate(candidates):
        if index > 0:
            try:
                action = control_q.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return
            if action != "next":
                return

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result_q.put({
                "event": "stalled",
                "index": index,
                "name": name,
                "reason": "deadline",
                "probes": {},
            })
            return

        probes: dict[str, dict | None] = {}
        replies = queue.Queue()
        started = time.monotonic()

        def ask(qtype: str) -> None:
            try:
                response = resolver.resolve(name, qtype)
            except Exception as exc:  # 防御：解析器意外异常也按错误上报
                response = {
                    "ok": False, "name": name, "qtype": qtype, "rcode": None,
                    "rcode_name": "INTERNAL_ERROR", "answers": [],
                    "served_from": "local-validation", "cache_kind": None,
                    "negative": False, "negative_scope": None,
                    "ttl_original_s": None, "remaining_ms": None,
                    "elapsed_ms": 0.0, "upstream_ms": 0.0,
                    "upstream_count": 0, "upstream_invoked": False,
                    "coalesced": False,
                    "error": {"type": "internal", "message": f"解析器内部错误: {exc}"},
                }
            replies.put((qtype, response))

        threads = [
            threading.Thread(target=ask, args=(qt,), daemon=True,
                             name=f"shortname-{name}-{qt}")
            for qt in ("A", "AAAA")
        ]
        for t in threads:
            t.start()

        pending = {"A", "AAAA"}
        deadline_hit = False

        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                deadline_hit = True
                break
            try:
                qtype, response = replies.get(timeout=remaining)
            except queue.Empty:
                deadline_hit = True
                break
            pending.discard(qtype)
            probes[qtype] = response

        if deadline_hit and pending:
            result_q.put({
                "event": "partial",
                "index": index,
                "name": name,
                "probes": probes,
                "missing": sorted(pending),
                "waited_ms": (time.monotonic() - started) * 1000.0,
            })
            return

        result_q.put({
            "event": "candidate",
            "index": index,
            "name": name,
            "probes": probes,
        })

    result_q.put({"event": "done"})


# ------------------------------------------------------------------- 主流程
def resolve_shortname(resolver, short_name: str, suffixes: list[str],
                      limit_ms: int) -> dict:
    """按后缀顺序解析短名，返回完整的选名结果与已查候选答复。"""
    started = time.monotonic()
    deadline = started + limit_ms / 1000.0
    candidates = [f"{short_name}.{suffix}" for suffix in suffixes]

    result_q: queue.Queue = queue.Queue()
    control_q: queue.Queue = queue.Queue()
    worker = threading.Thread(
        target=_probe_candidates,
        args=(resolver, candidates, deadline, result_q, control_q),
        daemon=True,
        name="shortname-worker",
    )
    worker.start()

    checked: list[dict] = []
    selected: dict | None = None
    stuck: dict | None = None
    deadline_hit = False
    next_index = 0  # 下一个尚未收到结果的候选下标（工作线程严格按顺序推进）
    # 给工作线程一个很短的交接宽限，避免“主循环先到点、partial 事件还在队列里”的竞态；
    # 整轮实际耗时最多比 limit_ms 多这几十毫秒。
    HANDOFF_GRACE_S = 0.15

    while True:
        wait_until = deadline if not deadline_hit else deadline + HANDOFF_GRACE_S
        remaining = wait_until - time.monotonic()
        if deadline_hit and remaining <= 0:
            break
        try:
            event = result_q.get(timeout=max(0.0, remaining) if not deadline_hit else remaining)
        except queue.Empty:
            deadline_hit = True
            continue

        if event["event"] == "stalled":
            stuck = {
                "name": event["name"],
                "index": event["index"],
                "reason": event["reason"],
                "probes": {},
            }
            next_index = event["index"] + 1
            break

        if event["event"] == "done":
            break

        if event["event"] == "partial":
            deadline_hit = True

        name = event["name"]
        index = event["index"]
        probes = event["probes"]
        missing = event.get("missing", [])
        waited_ms = event.get("waited_ms", (time.monotonic() - started) * 1000.0)

        reply = dict(probes)
        for qtype in missing:
            reply[qtype] = _synthetic_timeout(
                name, qtype, waited_ms, resolver.stats()["upstream_attempts"],
                "candidate_deadline",
            )

        statuses = {qt: classify(probes.get(qt)) for qt in ("A", "AAAA")}
        exists = any(st in EXISTS_STATUSES for st in statuses.values())
        absent = all(st == "nxdomain" for st in statuses.values())
        blocked = not exists and not absent

        record = {
            "name": name,
            "index": index,
            "status": "exists" if exists else ("absent" if absent else "stuck"),
            "exists_confirmed": exists,
            "type_status": statuses,
            "probes": {qt: reply[qt] for qt in ("A", "AAAA")},
        }
        checked.append(record)
        next_index = index + 1

        if exists:
            # 已选定全名：没回的类型（到时限仍未回或该类回源超时）都标为超时
            timed_out = sorted(
                set(missing) | {qt for qt, st in statuses.items() if st == "timeout"}
            )
            selected = {"name": name, "index": index, "probes": reply,
                        "statuses": statuses, "timed_out": timed_out,
                        "deadline_hit": deadline_hit}
            break

        if blocked:
            reason = "deadline" if deadline_hit else (
                "upstream_timeout"
                if any(st == "timeout" for st in statuses.values())
                else "upstream_error"
            )
            stuck = {"name": name, "index": index, "reason": reason,
                     "probes": reply, "statuses": statuses}
            break

        # absent：两类都 NXDOMAIN，让后台线程继续查下一个后缀
        control_q.put("next")
        continue

    if deadline_hit and stuck is None and selected is None and next_index < len(candidates):
        # 主循环到点且未收到工作线程的最后事件：按工作线程顺序推断正在查的候选
        name = candidates[next_index]
        record = {
            "name": name,
            "index": next_index,
            "status": "stuck",
            "exists_confirmed": False,
            "type_status": {"A": "timeout", "AAAA": "timeout"},
            "probes": {
                qt: _synthetic_timeout(name, qt, limit_ms,
                                       resolver.stats()["upstream_attempts"],
                                       "deadline")
                for qt in ("A", "AAAA")
            },
        }
        checked.append(record)
        stuck = {"name": name, "index": next_index, "reason": "deadline",
                 "probes": record["probes"], "statuses": record["type_status"]}


    elapsed_ms = (time.monotonic() - started) * 1000.0
    upstream_after = resolver.stats()["upstream_attempts"]

    base = {
        "ok": True,
        "short_name": short_name,
        "suffixes": suffixes,
        "candidates": candidates,
        "time_limit_ms": limit_ms,
        "elapsed_ms": round(elapsed_ms, 2),
        "deadline_reached": deadline_hit,
        "checked_candidates": checked,
        "upstream_count_after": upstream_after,
    }

    if selected is not None:
        answers = selected["probes"]
        address_map = {
            qt: [a["data"] for a in (answers[qt].get("answers") or [])
                 if a.get("qtype") == qt]
            for qt in ("A", "AAAA")
        }
        missing = selected["timed_out"]
        return {
            **base,
            "result": "selected",
            "found": True,
            "selected_name": selected["name"],
            "selected_index": selected["index"],
            "answers": {qt: answers[qt] for qt in ("A", "AAAA")},
            "addresses": address_map,
            "timed_out_types": missing,
            "stuck_name": None,
            "stuck_reason": None,
            "message": (
                f"按后缀顺序选中 {selected['name']}"
                + (f"；{', '.join(missing)} 未在时限内返回，已标记为超时。"
                   if missing else "。")
            ),
        }

    if stuck is not None:
        reason_text = {
            "deadline": "整轮时限已到，该候选尚未确认存在",
            "upstream_timeout": "该候选的回源超时，无法确认是否存在",
            "upstream_error": "该候选回源出错，无法确认是否存在",
        }[stuck["reason"]]
        return {
            **base,
            "result": "stuck",
            "found": False,
            "selected_name": None,
            "selected_index": None,
            "answers": {"A": stuck["probes"].get("A"),
                        "AAAA": stuck["probes"].get("AAAA")},
            "addresses": {"A": [], "AAAA": []},
            "timed_out_types": [],
            "stuck_name": stuck["name"],
            "stuck_index": stuck["index"],
            "stuck_reason": stuck["reason"],
            "message": (
                f"卡在候选 {stuck['name']}（第 {stuck['index'] + 1} 个后缀）："
                f"{reason_text}；不会用后面的候选顶替。"
            ),
        }

    return {
        **base,
        "result": "not_found",
        "found": False,
        "selected_name": None,
        "selected_index": None,
        "answers": {"A": None, "AAAA": None},
        "addresses": {"A": [], "AAAA": []},
        "timed_out_types": [],
        "stuck_name": None,
        "stuck_reason": None,
        "message": (
            f"未找到：{len(candidates)} 个候选全名的 A 与 AAAA 都返回 NXDOMAIN"
            f"（{', '.join(candidates)}）。"
        ),
    }
