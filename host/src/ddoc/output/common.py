# SPDX-License-Identifier: MIT
"""Helpers shared by the renderers."""

from __future__ import annotations

from ..analyzer import JobAnalysis
from ..events import ThreadKey
from ..model import TraceModel
from ..remote import fmt_deadline_id  # re-exported for the renderers

__all__ = ["fmt_deadline_id", "fmt_us", "fmt_ms_rel", "job_window", "lane_threads", "dominant_state"]


def fmt_us(us: float | None) -> str:
    if us is None:
        return "?"
    if abs(us) >= 10_000:
        return f"{us / 1000:.2f} ms"
    return f"{us:.0f} us"


def fmt_ms_rel(model: TraceModel, t_ns: int | None) -> str:
    if t_ns is None:
        return "?"
    return f"+{(t_ns - model.start_ns) / 1e6:.3f} ms"


def job_window(ja: JobAnalysis, model: TraceModel, margin: float = 0.06) -> tuple[int, int]:
    """Display window around a job, with some context on both sides."""
    j = ja.job
    a = j.t_begin if j.t_begin is not None else j.t_end - 1_000_000
    b = j.t_end
    pad = max(int((b - a) * margin), 20_000)
    return max(model.start_ns, a - pad), min(model.end_ns, b + pad)


def lane_threads(ja: JobAnalysis, model: TraceModel, a: int, b: int, limit: int = 8) -> list[ThreadKey]:
    """Threads to show for a job: the job's thread, its dependency chain and culprits."""
    lanes: list[ThreadKey] = []
    for k in ([ja.thread] if ja.thread else []) + ja.chain:
        if k not in lanes and not model.thread(k).is_idle:
            lanes.append(k)
    # anybody else who ran on the CPU in the window (e.g. culprits merged away)
    busy: dict[ThreadKey, int] = {}
    for tl in model.cpu_runs.values():
        for r in tl.overlapping(a, b):
            if not model.thread(r.thread).is_idle:
                busy[r.thread] = busy.get(r.thread, 0) + min(r.end, b) - max(r.start, a)
    for k, _ in sorted(busy.items(), key=lambda kv: -kv[1]):
        if k not in lanes:
            lanes.append(k)
    return lanes[:limit]


def dominant_state(model: TraceModel, key: ThreadKey, a: int, b: int) -> str | None:
    best, best_ns = None, 0
    acc: dict[str, int] = {}
    for s, e, iv in model.timeline(key).clipped(a, b):
        if iv is None:
            continue
        acc[iv.state] = acc.get(iv.state, 0) + (e - s)
    for st, ns in acc.items():
        # RUNNING wins ties so short bursts stay visible
        if ns > best_ns or (ns == best_ns and st == "RUNNING"):
            best, best_ns = st, ns
    if "RUNNING" in acc and acc["RUNNING"] * 3 >= (b - a):
        return "RUNNING"
    return best
