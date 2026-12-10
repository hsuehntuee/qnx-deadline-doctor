# SPDX-License-Identifier: MIT
"""Plain-text (ASCII only) report for the terminal."""

from __future__ import annotations

import textwrap

from ..analyzer import Analysis, BlameNode, JobAnalysis, owner_check_line, verdict
from ..model import TraceModel
from ..semantics import state_glyph
from .common import dominant_state, fmt_deadline_id, fmt_ms_rel, fmt_us, job_window, lane_threads

TIMELINE_COLS = 72
WRAP = 96


def render_text(an: Analysis, timeline_cols: int = TIMELINE_COLS, max_misses: int = 1) -> str:
    m = an.model
    out: list[str] = []
    w = out.append
    title = "Deadline Doctor - QNX deadline-miss analysis"
    w(title)
    w("=" * len(title))
    w(f"Trace    : {m.source}")
    if m.synthetic:
        w(f"           SYNTHETIC TRACE - {m.synthetic}")
    w(f"Span     : {(m.end_ns - m.start_ns) / 1e6:.3f} ms, {m.cpu_count} CPU(s), "
      f"{len(m.events)} events, {len([t for t in m.threads.values() if not t.is_idle])} threads, "
      f"{len(an.ipc.txns)} IPC transactions")
    if an.sidecar:
        trig = an.sidecar.get("trigger") or {}
        desc = f"trigger={trig.get('kind', '?')}"
        if trig.get("kind") == "miss":
            desc += (f" deadline={fmt_deadline_id(trig.get('deadline_id'))}"
                     f" elapsed={trig.get('elapsed_us')} us")
        w(f"Snapshot : seq {an.sidecar.get('seq')}  {desc}  time={an.sidecar.get('time')}")
    w("")

    if an.stats:
        w("Deadlines")
        rows = [("ID", "NAME", "THREAD", "BUDGET", "JOBS", "MISSES", "MEAN", "P99", "MAX")]
        for s in an.stats:
            d = s.deadline
            rows.append((fmt_deadline_id(d.id), d.name or "?", m.label(d.thread) if d.thread else "?",
                         fmt_us(d.budget_us) if d.budget_us is not None else "?",
                         str(s.jobs), str(s.misses), fmt_us(s.mean_us), fmt_us(s.p99_us),
                         fmt_us(s.max_us)))
        out.extend("  " + line for line in _table(rows))
        w("")

    w("VERDICT: " + verdict(an))
    owner = owner_check_line(an.mutex_owner_check())
    if owner:
        w("         " + owner)
    w("")

    shown = []
    if an.primary:
        shown.append(an.primary)
    for ja in an.misses:
        if len(shown) >= max_misses:
            break
        if ja not in shown:
            shown.append(ja)
    for i, ja in enumerate(shown):
        out.extend(render_job(an, ja, timeline_cols))
        w("")
    rest = [ja for ja in an.misses if ja not in shown]
    if rest:
        w(f"Other misses ({len(rest)}):")
        for ja in rest[:20]:
            top = ja.top
            w(f"  {fmt_ms_rel(m, ja.job.t_end):>12}  {ja.deadline.name or '?':<14} "
              f"{fmt_us(ja.job.elapsed_us):>9} / {fmt_us(ja.job.budget_us)}  "
              f"top: {top.kind + ' ' + fmt_us(top.blamed_us) if top else '-'}")
        if len(rest) > 20:
            w(f"  ... {len(rest) - 20} more (use --json)")
        w("")

    if an.warnings:
        w("Warnings:")
        for warn in an.warnings:
            w(f"  - {warn}")
        if m.parsed.unparsed_samples:
            w("  first unparsed lines:")
            for s in m.parsed.unparsed_samples[:4]:
                w(f"    {s}")
    return "\n".join(out).rstrip() + "\n"


def render_job(an: Analysis, ja: JobAnalysis, cols: int = TIMELINE_COLS) -> list[str]:
    m = an.model
    j = ja.job
    out: list[str] = []
    w = out.append
    tag = " (snapshot trigger)" if ja.is_trigger else ""
    head = f"MISS{tag}: {ja.deadline.name or '?'} on {m.label(ja.thread)}"
    if ja.priority is not None:
        head += f" prio {ja.priority}"
    w(head)
    w("-" * len(head))
    el = j.elapsed_us
    over = (el - j.budget_us) if (el is not None and j.budget_us is not None) else None
    w(f"  job window : {fmt_ms_rel(m, j.t_begin)} .. {fmt_ms_rel(m, j.t_end)}"
      + ("  (begin estimated from reported elapsed time)" if j.begin_estimated else ""))
    w(f"  elapsed    : {fmt_us(el)} vs budget {fmt_us(j.budget_us)}"
      + (f"  -> {fmt_us(over)} over" if over is not None else ""))
    w("")
    w("  Findings (ranked by blamed time)")
    if not ja.findings:
        w("    (none)")
    for i, f in enumerate(ja.findings, 1):
        w(f"   {i}. {f.kind:<22} {fmt_us(f.blamed_us):>9}  {f.pct:5.1f}% of job   confidence: {f.confidence}")
        for line in textwrap.wrap(f.explanation, WRAP - 7):
            w("      " + line)
        for ev in f.evidence:
            for k, line in enumerate(textwrap.wrap(ev, WRAP - 11)):
                w(("      * " if k == 0 else "        ") + line)
        for k, line in enumerate(textwrap.wrap("fix: " + f.fix_hint, WRAP - 7)):
            w("      " + line)
    w("")
    w("  Blame tree (where the job's time went)")
    total = ja.blame.ns or 1
    for line in _tree_lines(m, ja.blame, total):
        w("    " + line)
    w("")
    out.extend("  " + line for line in render_timeline(an, ja, cols))
    return out


def _node_label(m: TraceModel, n: BlameNode) -> str:
    p = f" p{n.priority}" if n.priority is not None else ""
    if n.kind == "job":
        return f"job {m.label(n.thread)}{p}"
    if n.kind in ("self_execution", "server_execution"):
        return f"{n.kind} {m.short(n.thread)}{p}"
    if n.kind == "preempted_by":
        return f"preempted_by {m.label(n.thread)}{p}"
    if n.kind == "sem_wait":
        return f"sem_wait posted by {m.label(n.thread)}"
    if n.kind == "condvar_wait":
        return f"condvar_wait signalled by {m.label(n.thread)}"
    if n.kind == "blocked_on_mutex":
        return f"blocked_on_mutex held by {m.label(n.thread)}" + (f" [{n.state}]" if n.state != "MUTEX" else "")
    if n.kind in ("blocked_on_server", "send_wait"):
        return f"{n.kind} {m.label(n.thread)}"
    if n.kind == "queued_behind":
        return f"queued_behind {m.label(n.thread) if n.thread else 'earlier client'}"
    if n.kind == "interrupts":
        return f"interrupts {n.state or ''}".rstrip()
    if n.kind == "backlog":
        who = f" {m.short(n.thread)}" if n.thread is not None else ""
        return f"backlog: previous job late ({n.state}{who})"
    if n.kind == "release_latency":
        return "release_latency (waiting for the timer pulse)"
    if n.state:
        return f"{n.kind} [{n.state}]"
    return n.kind


def _tree_lines(m: TraceModel, root: BlameNode, total: int) -> list[str]:
    rows: list[tuple[str, BlameNode]] = []

    def rec(n: BlameNode, prefix: str, last: bool, top: bool) -> None:
        if top:
            rows.append((_node_label(m, n), n))
            child_prefix = ""
        else:
            rows.append((prefix + ("`- " if last else "+- ") + _node_label(m, n), n))
            child_prefix = prefix + ("   " if last else "|  ")
        kids = [c for c in n.children if c.ns >= 500]  # rows that would print as "0 us"
        for i, c in enumerate(kids):
            rec(c, child_prefix, i == len(kids) - 1, False)

    rec(root, "", True, True)
    width = min(max(len(r[0]) for r in rows) + 2, 70)
    lines = []
    for label, n in rows:
        dots = "." * max(2, width - len(label))
        lines.append(f"{label} {dots} {fmt_us(n.us):>9} {100.0 * n.ns / total:5.1f}%")
    return lines


def render_timeline(an: Analysis, ja: JobAnalysis, cols: int = TIMELINE_COLS) -> list[str]:
    m = an.model
    a, b = job_window(ja, m)
    if b <= a:
        return []
    lanes = lane_threads(ja, m, a, b)
    step = (b - a) / cols
    lines = [f"Timeline {fmt_ms_rel(m, a)} .. {fmt_ms_rel(m, b)}   (1 column = {step / 1000:.1f} us)"]
    labels = []
    for k in lanes:
        p = m.priority_at(k, ja.job.t_begin or a)
        labels.append(f"{m.label(k)}" + (f" p{p}" if p is not None else ""))
    lw = max([len(x) for x in labels] + [8])

    def col(t: int | None) -> int | None:
        if t is None or t < a or t > b:
            return None
        return min(cols - 1, int((t - a) / step))

    marker = [" "] * cols
    cb, ce = col(ja.job.t_begin), col(ja.job.t_end)
    if cb is not None:
        marker[cb] = "B"
    if ce is not None:
        marker[ce] = "X" if ja.job.missed else "E"
    if cb is not None and ja.job.budget_us is not None and ja.job.t_begin is not None:
        cdl = col(ja.job.t_begin + ja.job.budget_us * 1000)
        if cdl is not None and marker[cdl] == " ":
            marker[cdl] = "D"
    lines.append(" " * (lw + 1) + " " + "".join(marker) + " ")
    for k, label in zip(lanes, labels):
        row = []
        for c in range(cols):
            s = int(a + c * step)
            e = int(a + (c + 1) * step)
            row.append(state_glyph(dominant_state(m, k, s, e)))
        lines.append(f"{label:<{lw}} |{''.join(row)}|")
    lines.append("B job begin  D deadline (begin+budget)  X miss reported")
    lines.append("# running  - ready (preempted)  S send-blocked  R reply-blocked  "
                 ". receive/other wait  z sleep  M mutex/sem  ' ' no data")
    return lines


def _table(rows: list[tuple[str, ...]]) -> list[str]:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in rows]
