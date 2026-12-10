# SPDX-License-Identifier: MIT
"""``ddoc calibrate``: check a real trace against the parser's format assumptions.

The parser and the event table (:mod:`ddoc.semantics`) were written from documentation.
When the first real QNX 8.0 trace is available, this module answers, in one run, which
of the parser's format assumptions hold for it, and lists the event names the table does
not know yet.  Each check below names its assumption id (``A11`` ...).

Statuses: ``PASS`` (assumption holds), ``WARN`` (partly holds or looks suspicious),
``FAIL`` (does not hold: the analyzer will give wrong or empty results), ``N/A`` (the
trace has nothing to check it against, e.g. no interrupts were captured).
"""

from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass, field

from .analyzer import Analysis, analyze_path
from .semantics import (
    EV_CYCLE_BEGIN, EV_CYCLE_END, EV_MISS, EV_REGISTER, EV_SNAPSHOT, Kind, int_arg,
)

PASS, WARN, FAIL, NA = "PASS", "WARN", "FAIL", "N/A"
_ORDER = {FAIL: 0, WARN: 1, NA: 2, PASS: 3}


@dataclass
class Check:
    ids: str
    title: str
    status: str
    detail: str

    def to_dict(self) -> dict:
        return {"ids": self.ids, "title": self.title, "status": self.status, "detail": self.detail}


@dataclass
class Calibration:
    source: str
    checks: list[Check] = field(default_factory=list)
    histogram: list[tuple[str, str, str, int]] = field(default_factory=list)  # cls, name, kind, n
    unmapped: list[tuple[str, str, int]] = field(default_factory=list)
    unparsed_samples: list[str] = field(default_factory=list)
    user_samples: list[str] = field(default_factory=list)

    @property
    def worst(self) -> str:
        return min((c.status for c in self.checks), key=lambda s: _ORDER[s], default=PASS)

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "worst": self.worst,
            "checks": [c.to_dict() for c in self.checks],
            "histogram": [{"class": c, "event": n, "kind": k, "count": cnt}
                          for c, n, k, cnt in self.histogram],
            "unmapped": [{"class": c, "event": n, "count": cnt} for c, n, cnt in self.unmapped],
            "unparsed_samples": list(self.unparsed_samples),
            "user_event_samples": list(self.user_samples),
        }


def _pct(a: int, b: int) -> str:
    return f"{100.0 * a / b:.0f}%" if b else "-"


def calibrate_path(path: str | os.PathLike, sidecar: str | os.PathLike | None = None,
                   traceprinter: str | None = None) -> Calibration:
    return calibrate(analyze_path(path, sidecar=sidecar, traceprinter=traceprinter))


def calibrate(an: Analysis) -> Calibration:
    m = an.model
    pt = m.parsed
    ev = m.events
    cal = Calibration(source=m.source, unparsed_samples=list(pt.unparsed_samples))
    add = lambda ids, title, status, detail: cal.checks.append(Check(ids, title, status, detail))  # noqa: E731

    if m.synthetic:
        add("-", "trace origin", WARN,
            f"this is a SYNTHETIC trace ({m.synthetic}); it follows the assumptions by "
            "construction, so it cannot confirm them")

    # ---- line syntax -------------------------------------------------------
    total = pt.lines_total
    bad = pt.lines_unparsed
    if not ev:
        add("A6", "event lines recognised", FAIL,
            f"no event lines parsed out of {total} lines: the line regex in traceprinter.py "
            "does not match this output (see the unparsed samples below)")
    else:
        st = PASS if bad <= max(2, total // 200) else WARN
        add("A6", "event lines recognised", st,
            f"{len(ev)} events from {total} lines; {bad} line(s) not understood")
    add("A6/A7", "timestamp form", PASS if pt.timestamp_bits == 64 else WARN,
        "full-width timestamps (c:0x%016c, or QNX 8.0's wide t: form)" if pt.timestamp_bits == 64 else
        "32-bit t:0x%08c timestamps (unwrapped heuristically; prefer the -p format, A2)")
    add("A4", "cycle rate in header", PASS if pt.cycles_per_sec_from_header else FAIL,
        f"{m.cycles_per_sec} cycles/s" + ("" if pt.cycles_per_sec_from_header else
                                         " ASSUMED - no *CYCLES_PER_SEC* header key and no sidecar"))
    add("A5", "CPU count in header", PASS if "TRACE_CPU_NUM" in pt.header else WARN,
        f"{m.cpu_count} CPU(s)" + ("" if "TRACE_CPU_NUM" in pt.header else
                                    " (derived from the highest CPU number seen)"))

    # ---- histogram / table coverage ---------------------------------------
    hist = Counter((e.cls, e.name, e.kind.value) for e in ev)
    cal.histogram = sorted(((c, n, k, cnt) for (c, n, k), cnt in hist.items()), key=lambda r: -r[3])
    unm = Counter((e.cls, e.name) for e in ev if e.kind is Kind.OTHER)
    cal.unmapped = sorted(((c, n, cnt) for (c, n), cnt in unm.items()), key=lambda r: -r[2])
    classes = {e.cls.upper() for e in ev}
    for want in ("THREAD", "COMM", "KER_CALL"):
        if want not in classes:
            near = sorted(c for c in classes if c[:3] == want[:3])
            add("A11-A18", f"class {want} present", FAIL,
                f"no {want} events" + (f"; similar class names seen: {', '.join(near)}" if near else
                                       " - was the class enabled, or is it spelled differently?"))

    # ---- THREAD class -------------------------------------------------------
    ts = [e for e in ev if e.kind is Kind.THREAD_STATE]
    if ts:
        with_ids = sum(1 for e in ts if e.thread is not None)
        add("A11", "THREAD TH<STATE> events carry pid/tid", PASS if with_ids == len(ts) else FAIL,
            f"{len(ts)} state events, {_pct(with_ids, len(ts))} with pid+tid; states seen: "
            + ", ".join(sorted({e.sem.state or '?' for e in ts})))
        with_prio = sum(1 for e in ts if int_arg(e.args, "priority") is not None)
        add("A12", "wide-mode priority on thread events",
            PASS if with_prio >= 0.9 * len(ts) else (WARN if with_prio else FAIL),
            f"{_pct(with_prio, len(ts))} of state events have a priority"
            + ("" if with_prio else " - without priorities inversion cannot be told from preemption;"
               " check -w / _NTO_TRACE_SETALLCLASSESWIDE and the key name (ARG_ALIASES)"))
        running = sum(1 for e in ts if e.sem.state == "RUNNING")
        inferred = sum(1 for tl in m.timelines.values() for iv in tl.items if iv.inferred)
        st = PASS if running and inferred <= 0.05 * running else (WARN if running else FAIL)
        add("A13", "THRUNNING on every context switch", st,
            f"{running} THRUNNING events; {inferred} switch-outs had to be inferred "
            f"({_pct(inferred, running)})")
        idle = [th for th in m.threads.values() if th.is_idle]
        add("A14", "procnto idle threads (pid 1, prio 0)", PASS if idle else WARN,
            f"{len(idle)} idle thread(s) recognised" if idle else
            "no pid-1 priority-0 threads seen; idle time would be blamed as preemption")
        named = sum(1 for th in m.threads.values() if th.process)
        tnamed = sum(1 for th in m.threads.values() if th.name)
        add("A15", "process / thread names", PASS if named else WARN,
            f"{named}/{len(m.threads)} threads have a process name, {tnamed} a thread name")
    else:
        add("A11", "THREAD TH<STATE> events", FAIL, "no thread state events mapped")

    # ---- COMM / message passing --------------------------------------------
    kinds = Counter(e.kind for e in ev)
    sends, recvs = kinds[Kind.IPC_SEND], kinds[Kind.IPC_RECEIVE]
    replies = kinds[Kind.KCALL_REPLY] + kinds[Kind.IPC_REPLY]
    if sends or recvs or replies:
        sends_ctx = sum(1 for e in ev if e.kind is Kind.IPC_SEND and e.thread is not None)
        add("A16", "COMM SND_MESSAGE in client context", PASS if sends and sends_ctx == sends else WARN,
            f"{sends} send events, {_pct(sends_ctx, sends)} attributed to a running thread")
        add("A17", "COMM REC_MESSAGE in server context", PASS if recvs else WARN,
            f"{recvs} receive events")
        add("A18", "reply events", PASS if replies else WARN,
            f"{kinds[Kind.KCALL_REPLY]} KER_CALL reply + {kinds[Kind.IPC_REPLY]} COMM reply events")
        tx = an.ipc.txns
        done = sum(1 for x in tx if x.complete)
        superseded = sum(1 for x in tx if any("superseded" in n for n in x.notes))
        st = PASS if tx and done >= 0.6 * len(tx) and superseded <= 0.1 * len(tx) else WARN
        add("A16-A19", "MsgSend transactions reconstructed", st,
            f"{len(tx)} transactions, {done} complete ({_pct(done, len(tx))}), {superseded} superseded "
            "(rcvid reused before a reply: suggests the reply event is not being recognised)")
    else:
        add("A16-A18", "message-passing events", FAIL if kinds[Kind.KCALL_SEND] else NA,
            "no COMM send/receive/reply events mapped" +
            (" although MsgSend kernel calls were seen" if kinds[Kind.KCALL_SEND] else ""))

    # ---- interrupts ----------------------------------------------------------
    ie, ix = kinds[Kind.INT_ENTER], kinds[Kind.INT_EXIT]
    idel = kinds[Kind.INT_DELIVER]
    ists = [th for th in m.threads.values() if th.interrupt_thread]
    if ie or ix:
        add("A21", "INT_ENTR / INT_EXIT paired", PASS if abs(ie - ix) <= m.cpu_count else WARN,
            f"{ie} entries, {ix} exits")
    elif idel or ists:
        add("A21", "interrupts (QNX 8.0 interrupt threads)", PASS if ists else WARN,
            f"{idel} INT_DELIVER events; {len(ists)} interrupt thread(s): "
            + ", ".join(sorted({m.short(th.key) for th in ists})[:4])
            + " - their running time counts as INTERRUPT_LOAD")
    else:
        add("A21", "interrupt events", NA, "no INT_ENTR/INT_EXIT events (INTERRUPT_LOAD cannot be detected)")

    # ---- user events (libddoc contract) -------------------------------------
    ue = m.user_events
    cal.user_samples = [f"{e.cls}:{e.name} {e.args}" for e in ue[:6]]
    if not ue:
        add("A22-A24", "user events", FAIL,
            "no user events: either the workload did not use libddoc, the codes were rejected "
            "(check _NTO_TRACE_USERFIRST), or the class is spelled differently "
            "(USER_CLASS_PREFIXES); look for them in the unmapped list")
    else:
        codes = Counter(e.code for e in ue)
        ours = {c: codes[c] for c in (EV_CYCLE_BEGIN, EV_CYCLE_END, EV_MISS, EV_SNAPSHOT, EV_REGISTER)}
        nocode = codes[None]
        add("A22/A24", "simple user events decoded",
            PASS if ours[EV_CYCLE_BEGIN] and not nocode else (WARN if ours[EV_CYCLE_BEGIN] else FAIL),
            f"{len(ue)} user events; codes 900={ours[EV_CYCLE_BEGIN]} 901={ours[EV_CYCLE_END]} "
            f"902={ours[EV_MISS]} 903={ours[EV_SNAPSHOT]} 910={ours[EV_REGISTER]}; {nocode} without a code")
        sims = [e for e in ue if e.code in (EV_CYCLE_BEGIN, EV_CYCLE_END, EV_MISS)]
        good = sum(1 for e in sims if isinstance(e.args.get("d0"), int) and isinstance(e.args.get("d1"), int))
        if sims:
            add("A22", "d0/d1 integers on 900-902", PASS if good == len(sims) else FAIL,
                f"{_pct(good, len(sims))} of {len(sims)} events have both d0 and d1")
        regs = [e for e in ue if e.code == EV_REGISTER]
        if regs:
            ok = sum(1 for e in regs if "id=" in str(e.args.get("str", "")))
            add("A23/A25", "REGISTER string events", PASS if ok == len(regs) else FAIL,
                f"{ok}/{len(regs)} carry an 'id=' string; first: {str(regs[0].args.get('str', ''))[:70]!r}")
        else:
            add("A23/A25", "REGISTER string events", WARN,
                "no 910 events in the window: names/budgets come only from the sidecar or 900's d1")
        ctx = sum(1 for e in sims if e.thread is not None)
        if sims:
            add("A25", "user events attributed to the emitting thread",
                PASS if ctx == len(sims) else WARN, f"{_pct(ctx, len(sims))} of 900-902 events")

    # ---- end to end ----------------------------------------------------------
    jobs = an.jobs
    if jobs:
        paired = sum(1 for j in jobs if not j.begin_estimated and j.t_begin is not None)
        with_tl = sum(1 for j in jobs if j.thread is not None and len(m.timeline(j.thread)))
        add("A25", "jobs reconstructed (begin/end paired, thread has a timeline)",
            PASS if paired >= 0.9 * len(jobs) and with_tl == len(jobs) else WARN,
            f"{len(jobs)} jobs, {paired} with a traced begin, {with_tl} on a thread with state data; "
            f"{len(an.misses)} miss(es) analyzed")
    if an.sidecar is not None and isinstance((an.sidecar.get("trigger") or {}).get("end_cycles"), int):
        add("A26", "sidecar end_cycles matched a miss", PASS if an.primary and an.primary.is_trigger else WARN,
            "trigger miss located in the trace" if an.primary and an.primary.is_trigger else
            "no miss matched the sidecar trigger (time base mismatch, or the miss fell outside the ring)")
    if an.misses and all(f.kind == "UNCLASSIFIED" for ja in an.misses for f in ja.findings):
        add("-", "analysis produced findings", WARN, "every miss is UNCLASSIFIED: see the WARN/FAIL items above")

    cal.checks.sort(key=lambda c: _ORDER[c.status])
    return cal


def render_calibration(cal: Calibration, top: int = 25) -> str:
    out = [f"ddoc calibrate - {cal.source}", ""]
    w = max((len(c.ids) for c in cal.checks), default=4)
    for c in cal.checks:
        out.append(f"  [{c.status:<4}] {c.ids:<{w}}  {c.title}")
        out.append(f"         {'':<{w}}  {c.detail}")
    out.append("")
    if cal.unmapped:
        out.append(f"Event names not in semantics.py (top {min(top, len(cal.unmapped))} of {len(cal.unmapped)}):")
        for c, n, cnt in cal.unmapped[:top]:
            out.append(f"  {cnt:>7}  {c}:{n}")
        out.append("")
    if cal.user_samples:
        out.append("User events as parsed (first few):")
        out += [f"  {s}" for s in cal.user_samples]
        out.append("")
    if cal.unparsed_samples:
        out.append("Lines the parser did not understand (samples):")
        out += [f"  {s}" for s in cal.unparsed_samples]
        out.append("")
    out.append(f"Event histogram (top {min(top, len(cal.histogram))}):")
    for c, n, k, cnt in cal.histogram[:top]:
        out.append(f"  {cnt:>7}  {c + ':' + n:<34} -> {k}")
    out.append("")
    out.append(f"Overall: {cal.worst}.  Fixes go in "
               "semantics.py (names) or traceprinter.py (syntax).")
    return "\n".join(out) + "\n"
