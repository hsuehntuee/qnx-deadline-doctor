# SPDX-License-Identifier: MIT
"""Root-cause analysis of deadline misses.

Pipeline::

    TraceModel (thread states)  +  IpcIndex (MsgSend transactions)
        -> jobs from ddoc user events (900 begin / 901 end / 902 miss / 903 snapshot / 910 register)
        -> for each missed job: blame tree over [t_begin, t_end] (recursive, depth <= 4)
        -> findings (PREEMPTION, PRIORITY_INVERSION, HEAD_OF_LINE_BLOCKING,
                     SYNC_CONTENTION, INTERRUPT_LOAD, SELF_EXECUTION), ranked by blamed time

Every nanosecond of the job window ends up in exactly one leaf of the blame tree, so
the tree always sums to the job's elapsed time and every finding can say how much of
the miss it explains.
"""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .events import Event, ThreadKey
from .ipc import IpcIndex, reconstruct
from .model import TraceModel
from .semantics import (
    EV_CYCLE_BEGIN, EV_CYCLE_END, EV_MISS, EV_REGISTER, EV_RELEASE, EV_SNAPSHOT, SYNC_STATES,
)
from .traceprinter import load_parsed

MAX_DEPTH = 4
#: sync states whose waker is the lock owner / poster (condvar and join wake-ups are not)
LOCK_STATES = frozenset({"MUTEX"})
# A semaphore has no owner either: the waker is whoever posted it (sem_wait nodes).
SEM_STATES = frozenset({"SEM"})
# A condvar wait ends when another thread signals it: that thread is what the waiter
# really waits for (and, unlike a mutex owner, the kernel cannot boost it).
CONDVAR_STATES = frozenset({"CONDVAR"})
MAX_ANALYZED_MISSES = 50
#: Kernel cross-check of a blocked_on_mutex wait (the waker vs the owner word of the
#: waiter's SYNC_MUTEX_LOCK call): same thread / another thread / no owner field in the
#: trace (narrow mode, synthetic, lock call before the snapshot) / owner word names no
#: single known thread.
OWNER_CHECKS = ("confirmed", "differs", "unavailable", "unresolved")

# finding kinds
PREEMPTION = "PREEMPTION"
PRIORITY_INVERSION = "PRIORITY_INVERSION"
HEAD_OF_LINE_BLOCKING = "HEAD_OF_LINE_BLOCKING"
SYNC_CONTENTION = "SYNC_CONTENTION"
INTERRUPT_LOAD = "INTERRUPT_LOAD"
SELF_EXECUTION = "SELF_EXECUTION"
SLOW_SERVER = "SLOW_SERVER"
RELEASE_LATENCY = "RELEASE_LATENCY"
UNCLASSIFIED = "UNCLASSIFIED"
FINDING_KINDS = (PREEMPTION, PRIORITY_INVERSION, HEAD_OF_LINE_BLOCKING, SYNC_CONTENTION,
                 INTERRUPT_LOAD, SELF_EXECUTION, SLOW_SERVER, RELEASE_LATENCY, UNCLASSIFIED)
#: Kinds caused by another thread competing for the CPU or a server (as opposed to the
#: job's own code, its server's own code, or the platform's timer/interrupt latency).
INTERFERENCE_KINDS = (PREEMPTION, PRIORITY_INVERSION, HEAD_OF_LINE_BLOCKING, SYNC_CONTENTION)

#: Blame tree node kinds and their meaning (also used by the reports' legends).
NODE_KINDS: dict[str, str] = {
    "job": "the deadline job window",
    "self_execution": "the measured thread itself was running",
    "release_latency": "released (per libddoc) but its timer pulse / wake-up had not arrived yet",
    "backlog": "released while the previous (late) job was still running; charged to that job's cause",
    "server_execution": "a server the job depends on was running",
    "preempted_by": "runnable (READY) while another thread ran on the CPU",
    "blocked_on_server": "REPLY-blocked: waiting for a server to finish the request",
    "queued_behind": "SEND-blocked: the server was busy with another client's request",
    "send_wait": "SEND-blocked: the server had not received the message yet",
    "sync_wait": "blocked on a mutex / semaphore / condvar / join",
    "blocked_on_mutex": "blocked on a mutex / semaphore held (posted) by another thread",
    "condvar_wait": "blocked on a condition variable until another thread signalled it",
    "sem_wait": "blocked on a semaphore until another thread posted it",
    "interrupts": "CPU time spent in interrupt handlers",
    "other_wait": "blocked in some other state",
    "unaccounted": "runnable but no running thread recorded on the CPU",
    "unknown": "no state information in the trace for this time",
    "unresolved": "dependency chain too deep or cyclic",
}


# --------------------------------------------------------------------------- data classes
@dataclass
class Deadline:
    id: int
    name: str | None = None
    budget_us: int | None = None
    thread: ThreadKey | None = None


@dataclass
class Job:
    deadline_id: int
    thread: ThreadKey | None
    t_begin: int | None
    t_end: int
    end_cycles: int
    budget_us: int | None
    reported_elapsed_us: int | None
    missed: bool
    begin_estimated: bool = False
    #: time of the CYCLE_BEGIN event; later than t_begin when the job was released earlier
    t_started: int | None = None
    #: end of the previous job of the same deadline on the same thread (overrun backlog)
    t_prev_end: int | None = None

    @property
    def elapsed_ns(self) -> int | None:
        if self.t_begin is None:
            return None
        return self.t_end - self.t_begin

    @property
    def elapsed_us(self) -> float | None:
        if self.t_begin is not None:
            return (self.t_end - self.t_begin) / 1000.0
        return float(self.reported_elapsed_us) if self.reported_elapsed_us is not None else None


@dataclass
class BlameNode:
    kind: str
    ns: int = 0
    thread: ThreadKey | None = None
    priority: int | None = None
    state: str | None = None
    depth: int = 0
    victim: ThreadKey | None = None
    victim_priority: int | None = None
    children: list["BlameNode"] = field(default_factory=list)
    #: blocked_on_mutex only: (waiter, wait start ns) -> (owner check, thread the kernel's
    #: owner word names or None); one entry per wait, so merged nodes do not double count
    owner_waits: dict = field(default_factory=dict)

    @property
    def us(self) -> float:
        return self.ns / 1000.0

    def key(self) -> tuple:
        return (self.kind, self.thread, self.state, self.victim if self.kind == "preempted_by" else None)

    def total(self) -> int:
        if self.children:
            self.ns = sum(c.total() for c in self.children)
        return self.ns

    def add(self, node: "BlameNode") -> None:
        """Add a child, merging with an existing child of the same identity."""
        if node.ns <= 0 and not node.children:
            return
        for c in self.children:
            if c.key() == node.key():
                c.owner_waits.update(node.owner_waits)
                if node.children:
                    for g in node.children:
                        c.add(g)
                else:
                    c.ns += node.ns
                if node.priority is not None:
                    c.priority = node.priority if c.priority is None else max(c.priority, node.priority)
                return
        self.children.append(node)

    def sort(self) -> None:
        self.children.sort(key=lambda c: -c.ns)
        for c in self.children:
            c.sort()

    def walk(self, path: tuple = ()):
        yield self, path
        for c in self.children:
            yield from c.walk(path + (self,))

    def to_dict(self, model: TraceModel) -> dict:
        d: dict = {"kind": self.kind, "us": round(self.us, 3)}
        if self.thread is not None:
            d["thread"] = model.label(self.thread)
        if self.priority is not None:
            d["priority"] = self.priority
        if self.state:
            d["state"] = self.state
        if self.victim is not None:
            d["victim"] = model.label(self.victim)
            d["victim_priority"] = self.victim_priority
        if self.kind == "blocked_on_mutex":
            d["kernel_owner"] = owner_check_counts(self.owner_waits.values())
        if self.children:
            d["children"] = [c.to_dict(model) for c in self.children]
        return d


def owner_check_counts(checks) -> dict:
    """``{"confirmed": n, ..., "waits": total}`` over ``(check, kernel_owner)`` pairs."""
    out = dict.fromkeys(OWNER_CHECKS, 0)
    for check, _ in checks:
        out[check] += 1
    out["waits"] = sum(out.values())
    return out


def mutex_owner_waits(root: BlameNode) -> dict:
    """All blocked_on_mutex waits in a blame tree: (waiter, start) -> (check, kernel owner)."""
    out: dict = {}
    for n, _ in root.walk():
        if n.kind == "blocked_on_mutex":
            out.update(n.owner_waits)
    return out


def owner_check_line(c: dict) -> str | None:
    """One line about the kernel's mutex-owner cross-check, or None without mutex waits."""
    if not c.get("waits"):
        return None
    if not (c["confirmed"] or c["differs"] or c["unresolved"]):
        return (f"mutex owner inferred from the thread that released the mutex in {c['waits']} "
                f"mutex wait(s): no SYNC_MUTEX_LOCK owner field for them (narrow-mode or synthetic "
                f"trace, a condvar wait re-acquiring its mutex, or a lock call before the snapshot)")
    s = (f"mutex owner confirmed by the kernel trace in {c['confirmed']} of {c['waits']} "
         f"mutex waits blamed (SYNC_MUTEX_LOCK owner field)")
    rest = [f"{c[k]} {k}" for k in ("differs", "unavailable", "unresolved") if c[k]]
    return s + (f"; {', '.join(rest)}" if rest else "")


@dataclass
class Culprit:
    thread: ThreadKey | None
    priority: int | None
    ns: int


@dataclass
class Finding:
    kind: str
    confidence: str
    blamed_ns: int
    pct: float
    explanation: str
    fix_hint: str
    culprits: list[Culprit] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    @property
    def blamed_us(self) -> float:
        return self.blamed_ns / 1000.0

    def to_dict(self, model: TraceModel) -> dict:
        return {
            "kind": self.kind,
            "confidence": self.confidence,
            "blamed_us": round(self.blamed_us, 3),
            "pct_of_elapsed": round(self.pct, 1),
            "explanation": self.explanation,
            "fix_hint": self.fix_hint,
            "culprits": [{"thread": model.label(c.thread), "priority": c.priority,
                          "us": round(c.ns / 1000.0, 3)} for c in self.culprits],
            "evidence": list(self.evidence),
        }


@dataclass
class JobAnalysis:
    job: Job
    deadline: Deadline
    thread: ThreadKey | None
    priority: int | None
    blame: BlameNode
    findings: list[Finding]
    chain: list[ThreadKey]
    breakdown: dict[str, int]
    is_trigger: bool = False

    @property
    def top(self) -> Finding | None:
        return self.findings[0] if self.findings else None

    def mutex_owner_check(self) -> dict:
        return owner_check_counts(mutex_owner_waits(self.blame).values())


@dataclass
class DeadlineStats:
    deadline: Deadline
    jobs: int = 0
    misses: int = 0
    max_us: float = 0.0
    mean_us: float = 0.0
    p99_us: float = 0.0


@dataclass
class Analysis:
    model: TraceModel
    ipc: IpcIndex
    deadlines: dict[int, Deadline]
    stats: list[DeadlineStats]
    jobs: list[Job]
    misses: list[JobAnalysis]
    primary: JobAnalysis | None
    snapshots: list[Event]
    sidecar: dict | None = None
    warnings: list[str] = field(default_factory=list)

    def mutex_owner_check(self) -> dict:
        """Kernel owner cross-check over every mutex wait blamed in the analyzed misses."""
        waits: dict = {}
        for ja in self.misses:
            waits.update(mutex_owner_waits(ja.blame))
        return owner_check_counts(waits.values())

    def to_dict(self) -> dict:
        m = self.model
        return {
            "tool": "ddoc",
            "trace": {
                "source": m.source,
                "synthetic": m.synthetic,
                "cpu_count": m.cpu_count,
                "cycles_per_sec": m.cycles_per_sec,
                "timestamp_bits": m.parsed.timestamp_bits,
                "span_us": round((m.end_ns - m.start_ns) / 1000.0, 3),
                "events": len(m.events),
                "threads": len(m.threads),
                "ipc_transactions": len(self.ipc.txns),
                "lines_unparsed": m.parsed.lines_unparsed,
            },
            "sidecar": self.sidecar,
            "deadlines": [{
                "id": s.deadline.id, "name": s.deadline.name, "budget_us": s.deadline.budget_us,
                "thread": m.label(s.deadline.thread) if s.deadline.thread else None,
                "jobs": s.jobs, "misses": s.misses, "max_us": round(s.max_us, 3),
                "mean_us": round(s.mean_us, 3), "p99_us": round(s.p99_us, 3),
            } for s in self.stats],
            "misses": [job_analysis_to_dict(ja, m) for ja in self.misses],
            "primary_miss": self.misses.index(self.primary) if self.primary else None,
            "verdict": verdict(self),
            "mutex_owner_check": self.mutex_owner_check(),
            "warnings": list(self.warnings),
        }


def job_analysis_to_dict(ja: JobAnalysis, m: TraceModel) -> dict:
    j = ja.job
    return {
        "deadline_id": j.deadline_id,
        "name": ja.deadline.name,
        "thread": m.label(ja.thread) if ja.thread else None,
        "priority": ja.priority,
        "t_begin_us": round(m.rel_us(j.t_begin), 3) if j.t_begin is not None else None,
        "t_end_us": round(m.rel_us(j.t_end), 3),
        "elapsed_us": round(j.elapsed_us, 3) if j.elapsed_us is not None else None,
        "reported_elapsed_us": j.reported_elapsed_us,
        "budget_us": j.budget_us,
        "is_trigger": ja.is_trigger,
        "findings": [f.to_dict(m) for f in ja.findings],
        "mutex_owner_check": ja.mutex_owner_check(),
        "breakdown_us": {k: round(v / 1000.0, 3) for k, v in ja.breakdown.items()},
        "blame": ja.blame.to_dict(m),
        "chain": [m.label(k) for k in ja.chain],
    }


# --------------------------------------------------------------------------- loading
def analyze_path(path: str | os.PathLike, sidecar: str | os.PathLike | None = None,
                 traceprinter: str | None = None) -> Analysis:
    """Load a ``.kev`` / traceprinter text file (plus optional sidecar) and analyze it."""
    from .snapshot import find_sidecar, load_sidecar
    parsed = load_parsed(path, traceprinter)
    side = None
    side_path = Path(sidecar) if sidecar else find_sidecar(Path(path))
    if side_path is not None:
        side = load_sidecar(side_path)
        if not parsed.cycles_per_sec_from_header and isinstance(side.get("cycles_per_sec"), int):
            parsed.rescale(side["cycles_per_sec"], "sidecar")
        if "TRACE_CPU_NUM" not in parsed.header and isinstance(side.get("cpus"), int):
            parsed.cpu_count = max(parsed.cpu_count, side["cpus"])
    return analyze(TraceModel(parsed), sidecar=side)


def analyze(model: TraceModel, sidecar: dict | None = None) -> Analysis:
    ipc = reconstruct(model)
    return Analyzer(model, ipc, sidecar).run()


# --------------------------------------------------------------------------- analyzer
class Analyzer:
    def __init__(self, model: TraceModel, ipc: IpcIndex, sidecar: dict | None = None) -> None:
        self.m = model
        self.ipc = ipc
        self.sidecar = sidecar
        self.warnings: list[str] = []

    # ---------------------------------------------------------------- jobs
    def _jobs(self) -> tuple[dict[int, Deadline], list[Job], list[Event]]:
        deadlines: dict[int, Deadline] = {}
        jobs: list[Job] = []
        snaps: list[Event] = []
        open_begin: dict[tuple, tuple[Event, int]] = {}   # -> (CYCLE_BEGIN event, job start ns)
        release_lag: dict[tuple, int] = {}                 # RELEASE (904) waiting for its 900
        prev_end: dict[tuple, int] = {}                    # last job end per (thread, id)

        def dl(i: int) -> Deadline:
            if i not in deadlines:
                deadlines[i] = Deadline(id=i)
            return deadlines[i]

        def register(rec: dict) -> None:
            """REGISTER record: from a 910 string event or the sidecar's deadlines[]."""
            rid = rec.get("id")
            if not isinstance(rid, int):
                return
            d = dl(rid & 0xFFFFFFFF)
            if isinstance(rec.get("name"), str) and rec["name"]:
                d.name = rec["name"]
            if isinstance(rec.get("budget_us"), int):
                d.budget_us = rec["budget_us"]
            # pid/tid always come from the record itself: ddocd re-emits REGISTER events
            # from its own thread, so the emitting thread is NOT the measured thread.
            if isinstance(rec.get("pid"), int) and isinstance(rec.get("tid"), int):
                d.thread = (rec["pid"], rec["tid"])

        for rec in (self.sidecar or {}).get("deadlines") or []:
            if isinstance(rec, dict):
                register(rec)

        for ev in self.m.user_events:
            code = ev.code
            d0, d1 = ev.args.get("d0"), ev.args.get("d1")
            # deadline ids are opaque uint32 (degraded-mode ids have bit 30 set)
            if isinstance(d0, int):
                d0 &= 0xFFFFFFFF
            if isinstance(d1, int) and code != EV_REGISTER:
                d1 &= 0xFFFFFFFF
            if code == EV_REGISTER:
                register(_parse_kv_string(str(ev.args.get("str", ""))))
            elif code == EV_RELEASE and isinstance(d0, int) and isinstance(d1, int):
                release_lag[(ev.thread, d0)] = d1 * 1000
            elif code == EV_CYCLE_BEGIN and isinstance(d0, int):
                d = dl(d0)
                if isinstance(d1, int) and d1 > 0:
                    d.budget_us = d1
                if d.thread is None and ev.thread:
                    d.thread = ev.thread
                # the job was released lag ns before it started running (libddoc 904)
                lag = release_lag.pop((ev.thread, d0), 0)
                # a job released while the previous one still ran (overrun backlog) is
                # legitimately charged from its release, so no clamping to the previous end
                open_begin[(ev.thread, d0)] = (ev, max(ev.t_ns - lag, self.m.start_ns))
            elif code in (EV_CYCLE_END, EV_MISS) and isinstance(d0, int):
                d = dl(d0)
                if d.thread is None and ev.thread:
                    d.thread = ev.thread
                b = open_begin.pop((ev.thread, d0), None)
                if b is None:  # emitter unknown on one side: fall back to id only
                    for k in list(open_begin):
                        if k[1] == d0:
                            b = open_begin.pop(k)
                            break
                elapsed = d1 if isinstance(d1, int) else None
                t_begin = b[1] if b is not None else None
                estimated = False
                if t_begin is None and elapsed is not None:
                    t_begin = ev.t_ns - elapsed * 1000
                    estimated = True
                    if t_begin < self.m.start_ns:
                        t_begin = self.m.start_ns
                budget = d.budget_us
                missed = code == EV_MISS or (
                    budget is not None and elapsed is not None and elapsed > budget)
                jobs.append(Job(d0, ev.thread or d.thread, t_begin, ev.t_ns, ev.cycles, budget,
                                elapsed, missed, estimated,
                                t_started=b[0].t_ns if b is not None else None,
                                t_prev_end=prev_end.get((ev.thread, d0))))
                prev_end[(ev.thread, d0)] = ev.t_ns
            elif code == EV_SNAPSHOT:
                snaps.append(ev)

        # sidecar may name a deadline that never appeared as a user event
        trig = (self.sidecar or {}).get("trigger") or {}
        if isinstance(trig.get("deadline_id"), int) and trig.get("kind", "miss") == "miss":
            d = dl(trig["deadline_id"])
            d.name = d.name or trig.get("name")
            d.budget_us = d.budget_us or trig.get("budget_us")
            if d.thread is None and isinstance(trig.get("pid"), int) and isinstance(trig.get("tid"), int):
                d.thread = (trig["pid"], trig["tid"])
        for d in deadlines.values():
            if d.name is None and d.thread is not None:
                d.name = self.m.short(d.thread)
        return deadlines, jobs, snaps

    def _pick_trigger(self, misses: list[Job], snaps: list[Event]) -> Job | None:
        if not misses:
            return None
        trig = (self.sidecar or {}).get("trigger") or {}
        if trig.get("kind") == "manual":
            return None  # manual snapshot: no miss caused it
        did = trig.get("deadline_id")
        cands = [j for j in misses if did is None or j.deadline_id == did] or misses
        end_cycles = trig.get("end_cycles")
        if isinstance(end_cycles, int):
            mask = (1 << 32) - 1 if self.m.parsed.timestamp_bits == 32 else (1 << 64) - 1

            def dist(j: Job) -> int:
                a, b = j.end_cycles & mask, end_cycles & mask
                d = abs(a - b)
                return min(d, mask + 1 - d)
            return min(cands, key=dist)
        if snaps and isinstance(snaps[0].args.get("d1"), int):
            sid = snaps[0].args["d1"] & 0xFFFFFFFF
            c2 = [j for j in cands if j.deadline_id == sid and j.t_end <= snaps[0].t_ns]
            if c2:
                return c2[0]
            if sid == 0 and not trig:
                return None  # marker names no deadline: manual snapshot
        return cands[0]

    # ---------------------------------------------------------------- blame
    def _leaf(self, kind: str, ns: int, depth: int, **kw) -> BlameNode:
        return BlameNode(kind=kind, ns=ns, depth=depth, **kw)

    def blame(self, th: ThreadKey, a: int, b: int, depth: int = 0,
              chain: tuple[ThreadKey, ...] = (), release: bool = False) -> list[BlameNode]:
        """Explain where ``th``'s time went in ``[a, b)``.

        ``release``: ``[a, b)`` is the slice between the job's nominal release (libddoc
        RELEASE, 904) and its CYCLE_BEGIN; time the thread is still blocked there is the
        wait for its own wake-up (timer pulse), i.e. release latency.
        """
        m, out = self.m, BlameNode("tmp")
        chain = chain + (th,)
        for s, e, iv in m.timeline(th).clipped(a, b):
            if iv is None:
                out.add(self._leaf("unknown", e - s, depth, thread=th))
                continue
            st = iv.state
            if release and st not in ("RUNNING", "READY"):
                out.add(self._leaf("release_latency", e - s, depth, thread=th, state=st))
                continue
            if st == "RUNNING":
                irq = m.interrupt_ns(iv.cpu, s, e)
                if irq:
                    out.add(self._leaf("interrupts", irq, depth, state=f"CPU{iv.cpu}"))
                out.add(self._leaf("self_execution" if depth == 0 else "server_execution",
                                   e - s - irq, depth, thread=th, priority=iv.priority))
            elif st == "READY" and len(cpus := m.cpus_used(th, s, e) | {iv.cpu}) > 1:
                # A thread that migrates between CPUs is kept off the CPU by the lowest-priority
                # thread running on any CPU it can use - the one the scheduler would displace.
                for rs, re_, seg, cpu in m.lowest_runner(cpus, s, e, exclude=th):
                    irq = m.interrupt_ns(cpu, rs, re_) if cpu is not None else 0
                    if irq:
                        out.add(self._leaf("interrupts", irq, depth, state=f"CPU{cpu}"))
                    rem = re_ - rs - irq
                    if rem <= 0:
                        continue
                    if seg is None:
                        out.add(self._leaf("unaccounted", rem, depth, thread=th))
                    else:
                        out.add(self._leaf("preempted_by", rem, depth, thread=seg.thread,
                                           priority=seg.priority, victim=th,
                                           victim_priority=iv.priority))
            elif st == "READY":
                for rs, re_, seg in m.running_on(iv.cpu, s, e):
                    irq = m.interrupt_ns(iv.cpu, rs, re_)
                    if irq:
                        out.add(self._leaf("interrupts", irq, depth, state=f"CPU{iv.cpu}"))
                    rem = re_ - rs - irq
                    if rem <= 0:
                        continue
                    if seg is None or seg.thread == th:
                        out.add(self._leaf("unaccounted", rem, depth, thread=th))
                    else:
                        out.add(self._leaf("preempted_by", rem, depth, thread=seg.thread,
                                           priority=seg.priority, victim=th,
                                           victim_priority=iv.priority))
            elif st in ("REPLY", "SEND"):
                x = self.ipc.for_client_at(th, s)
                server = x.server if x is not None else None
                if server is None:
                    out.add(self._leaf("other_wait", e - s, depth, state=st, thread=None))
                elif depth + 1 >= MAX_DEPTH or server in chain:
                    out.add(self._leaf("unresolved", e - s, depth, thread=server, state=st))
                elif st == "REPLY":
                    n = BlameNode("blocked_on_server", thread=server, depth=depth,
                                  priority=m.priority_at(server, s))
                    for c in self.blame(server, s, e, depth + 1, chain):
                        n.add(c)
                    out.add(n)
                else:  # SEND: server has not received our message yet
                    t = s
                    for bs, be, other in self.ipc.serving(server, s, e):
                        if other is x:
                            continue
                        bs = max(bs, t)
                        if be <= bs:
                            continue
                        if bs > t:
                            out.add(self._send_wait(server, t, bs, depth, chain))
                        n = BlameNode("queued_behind", thread=other.client, depth=depth,
                                      priority=m.priority_at(other.client, bs) if other.client else None)
                        for c in self.blame(server, bs, be, depth + 1, chain):
                            n.add(c)
                        out.add(n)
                        t = be
                    if t < e:
                        out.add(self._send_wait(server, t, e, depth, chain))
            elif st in SYNC_STATES:
                # Who unblocked us (the waker of the READY that ends this wait) is the mutex
                # owner / semaphore poster: recurse into it, like into a message server.
                # For a condvar the waker is the signaller: what the waiter waited for.
                owner = None
                if st in LOCK_STATES | CONDVAR_STATES | SEM_STATES:
                    owner = m.wakers.get((th, iv.end))
                    if owner is None:   # the wait may continue in another interval (migration)
                        owner = m.wakers.get((th, m.timeline(th).run_end(iv)))
                if (owner is None or owner in chain or m.thread(owner).is_idle
                        or m.thread(owner).interrupt_thread or depth + 1 >= MAX_DEPTH):
                    out.add(self._leaf("sync_wait", e - s, depth, thread=th, state=st))
                else:
                    kind = ("condvar_wait" if st in CONDVAR_STATES else "sem_wait" if st in SEM_STATES
                            else "blocked_on_mutex")
                    n = BlameNode(kind, thread=owner, depth=depth, state=st,
                                  priority=m.priority_at(owner, s))
                    if kind == "blocked_on_mutex":
                        w0 = m.timeline(th).run_start(iv)
                        n.owner_waits[(th, w0)] = self._owner_check(th, w0, owner)
                    for c in self.blame(owner, s, e, depth + 1, chain):
                        n.add(c)
                    out.add(n)
            else:
                out.add(self._leaf("other_wait", e - s, depth, thread=th, state=st))
        return out.children

    def _owner_check(self, th: ThreadKey, w0: int, waker: ThreadKey) -> tuple[str, ThreadKey | None]:
        """Cross-check the inferred owner (the waker) of ``th``'s mutex wait starting at
        ``w0`` against the owner word of its SYNC_MUTEX_LOCK call."""
        m = self.m
        if (th, w0) not in m.mutex_lock_owner:
            return "unavailable", None
        k = m.resolve_sync_owner(m.mutex_lock_owner[(th, w0)])
        if k is None:
            return "unresolved", None
        return ("confirmed" if k == waker else "differs"), k

    def _send_wait(self, server, a, b, depth, chain) -> BlameNode:
        n = BlameNode("send_wait", thread=server, depth=depth)
        for c in self.blame(server, a, b, depth + 1, chain):
            n.add(c)
        return n

    # ---------------------------------------------------------------- classification
    def classify(self, root: BlameNode, th: ThreadKey | None, prio: int | None,
                 job: Job) -> tuple[list[Finding], dict[str, int]]:
        m = self.m
        elapsed = job.elapsed_ns or 0
        budget_ns = (job.budget_us or 0) * 1000
        overrun = max(elapsed - budget_ns, 0)
        buckets: dict[str, dict[ThreadKey | None, list[int]]] = defaultdict(dict)
        evidence: dict[str, list[str]] = defaultdict(list)
        breakdown: dict[str, int] = defaultdict(int)
        low_prio_service: dict[ThreadKey, tuple[int, int | None]] = {}
        server_ns: dict[ThreadKey, int] = defaultdict(int)
        via_mutex: set[ThreadKey] = set()
        via_condvar: set[ThreadKey] = set()
        via_sem: set[ThreadKey] = set()
        sched_latency = [0]

        def credit(kind: str, who: ThreadKey | None, p: int | None, ns: int) -> None:
            slot = buckets[kind].setdefault(who, [0, p if p is not None else -1])
            slot[0] += ns
            if p is not None:
                slot[1] = max(slot[1], p)

        def visit(n: BlameNode, under_dep: BlameNode | None) -> None:
            if n.kind == "queued_behind":
                breakdown["queued_behind"] += n.ns
                credit(HEAD_OF_LINE_BLOCKING, n.thread, n.priority, n.ns)
                return
            if n.children:
                dep = n if n.kind in ("blocked_on_server", "send_wait", "blocked_on_mutex",
                                      "condvar_wait", "sem_wait") else under_dep
                for c in n.children:
                    visit(c, dep)
                return
            breakdown[n.kind] += n.ns
            if n.kind == "self_execution":
                credit(SELF_EXECUTION, n.thread, n.priority, n.ns)
            elif n.kind == "preempted_by" and n.thread is not None and \
                    m.thread(n.thread).interrupt_thread:
                # QNX 8.0: interrupt handling runs in interrupt threads, not as INT_ENTR/EXIT
                credit(INTERRUPT_LOAD, n.thread, n.priority, n.ns)
            elif n.kind == "preempted_by" and n.priority is not None and                     n.victim_priority is not None and n.priority < n.victim_priority:
                # A LOWER-priority thread ran while the victim was READY: no priority scheduler
                # would choose that, so it is platform latency (a VM's vCPU, a non-preemptible
                # kernel section), not interference by that thread.
                credit(RELEASE_LATENCY, None, None, n.ns)
                sched_latency[0] += n.ns
            elif n.kind == "preempted_by":
                if n.depth > 0 and prio is not None and n.priority is not None and n.priority < prio:
                    credit(PRIORITY_INVERSION, n.thread, n.priority, n.ns)
                    evidence[PRIORITY_INVERSION].append(
                        f"{m.short(n.thread)} (prio {n.priority}) ran for {n.ns/1000:.0f} us while "
                        f"{m.short(n.victim)} (prio {n.victim_priority}), which "
                        f"{m.short(th)} (prio {prio}) was waiting on, was READY")
                else:
                    credit(PREEMPTION, n.thread, n.priority, n.ns)
            elif n.kind == "interrupts":
                credit(INTERRUPT_LOAD, None, None, n.ns)
            elif n.kind == "release_latency":
                credit(RELEASE_LATENCY, None, None, n.ns)
            elif n.kind == "backlog" and n.state in FINDING_KINDS:
                credit(n.state, n.thread, n.priority, n.ns)
                evidence[n.state].append(
                    f"{n.ns/1000:.0f} us of this job's window went to finishing the previous job, "
                    f"which was itself late because of {n.state}"
                    + (f" ({m.short(n.thread)})" if n.thread is not None else ""))
            elif n.kind == "sync_wait":
                credit(SYNC_CONTENTION, n.thread, None, n.ns)
            elif n.kind == "server_execution" and n.thread is not None:
                server_ns[n.thread] += n.ns
                credit(SLOW_SERVER, n.thread, n.priority, n.ns)
                if prio is not None and n.priority is not None and n.priority < prio:
                    tot, p = low_prio_service.get(n.thread, (0, n.priority))
                    low_prio_service[n.thread] = (tot + n.ns, min(p, n.priority))
                    if under_dep is not None and under_dep.kind == "blocked_on_mutex":
                        via_mutex.add(n.thread)
                    elif under_dep is not None and under_dep.kind == "condvar_wait":
                        via_condvar.add(n.thread)
                    elif under_dep is not None and under_dep.kind == "sem_wait":
                        via_sem.add(n.thread)

        visit(root, None)
        if sched_latency[0]:
            evidence[RELEASE_LATENCY].append(
                f"{sched_latency[0]/1000:.0f} us of it: a READY thread on the chain did not get the CPU "
                f"while lower-priority threads ran - scheduling latency of the platform (VM vCPU or a "
                f"non-preemptible kernel section), not interference")

        for srv, (ns, p) in low_prio_service.items():
            if srv in via_sem:
                evidence[PRIORITY_INVERSION].append(
                    f"{m.short(th)} (prio {prio}) waited on a semaphore for {m.short(srv)}, which ran at "
                    f"priority {p} (< {prio}) for {ns/1000:.0f} us: a semaphore has no owner, so the "
                    f"kernel cannot boost the thread that will post it")
            elif srv in via_condvar:
                evidence[PRIORITY_INVERSION].append(
                    f"{m.short(th)} (prio {prio}) waited on a condition variable for {m.short(srv)}, "
                    f"which ran at priority {p} (< {prio}) for {ns/1000:.0f} us: a condition variable "
                    f"has no owner, so the kernel cannot boost the thread that will signal it")
            elif srv in via_mutex:
                evidence[PRIORITY_INVERSION].append(
                    f"{m.short(srv)} held the mutex {m.short(th)} was waiting for and ran at priority "
                    f"{p} (< {prio}) for {ns/1000:.0f} us: the mutex does not use priority "
                    f"inheritance (created with PTHREAD_PRIO_NONE?)")
                evidence[PRIORITY_INVERSION].extend(self._owner_evidence(root, srv))
            else:
                evidence[PRIORITY_INVERSION].append(
                    f"{m.short(srv)} served {m.short(th)}'s request at priority {p} (< {prio}) for "
                    f"{ns/1000:.0f} us: priority inheritance looks disabled "
                    f"(channel created with _NTO_CHF_FIXED_PRIORITY?)")

        # Execution-time comparisons with the rest of the trace: a request or job that
        # takes far longer than usual on the same code path points at CPU time lost
        # outside the OS's view (e.g. a hypervisor) or at an input-dependent slow path.
        for srv, ns in server_ns.items():
            med = self.ipc.median_service_ns(srv)
            if med:
                evidence[SLOW_SERVER].append(
                    f"{m.short(srv)} spent {ns/1000:.0f} us executing this job's request(s); "
                    f"its median service time in this trace is {med/1000:.0f} us "
                    f"({ns/med:.1f}x)")
        self_ns = sum(v[0] for v in buckets.get(SELF_EXECUTION, {}).values())
        med_self = self._median_self_ns(th)
        if self_ns and med_self:
            evidence[SELF_EXECUTION].append(
                f"{m.short(th)} ran {self_ns/1000:.0f} us in this job; its median RUNNING time "
                f"per on-time job in this trace is {med_self/1000:.0f} us ({self_ns/med_self:.1f}x)")

        threshold = max(elapsed * 0.02, 5_000)
        findings: list[Finding] = []
        for kind, per in buckets.items():
            total = sum(v[0] for v in per.values())
            if kind == SELF_EXECUTION and total <= budget_ns:
                continue
            if kind == SLOW_SERVER and total <= budget_ns / 2:
                continue  # a server using less than half the budget is normal service
            if total < threshold:
                continue
            culprits = sorted((Culprit(k, (v[1] if v[1] >= 0 else None), v[0]) for k, v in per.items()),
                              key=lambda c: -c.ns)
            conf = _confidence(total, overrun)
            if kind == PRIORITY_INVERSION and low_prio_service and conf == "medium":
                conf = "high"
            explanation = self._explain(kind, th, prio, culprits, total, root)
            hint = FIX_HINTS[kind]
            if kind == PRIORITY_INVERSION and "through a mutex" in explanation:
                hint = FIX_HINT_MUTEX_INVERSION
            elif kind == PRIORITY_INVERSION and "through a condition variable" in explanation:
                hint = FIX_HINT_CONDVAR_INVERSION
            elif kind == PRIORITY_INVERSION and "through a semaphore" in explanation:
                hint = FIX_HINT_SEM_INVERSION
            findings.append(Finding(
                kind=kind, confidence=conf, blamed_ns=total,
                pct=100.0 * total / elapsed if elapsed else 0.0,
                explanation=explanation,
                fix_hint=hint, culprits=culprits[:5],
                evidence=evidence.get(kind, [])[:6]))
        findings.sort(key=lambda f: -f.blamed_ns)
        if job.missed and not findings:
            findings.append(Finding(
                kind=UNCLASSIFIED, confidence="low", blamed_ns=overrun,
                pct=100.0 * overrun / elapsed if elapsed else 0.0,
                explanation=("This job started before the snapshot's first event, so only its end "
                             "is in the trace; see the other misses in this snapshot."
                             if job.begin_estimated else
                             "No single cause dominates the overrun, or the trace lacks the "
                             "state/COMM events needed to attribute it."),
                fix_hint=FIX_HINTS[UNCLASSIFIED]))
        return findings, dict(breakdown)

    def _owner_evidence(self, root: BlameNode, holder: ThreadKey) -> list[str]:
        """Evidence lines from the kernel's owner word for the mutex waits on ``holder``."""
        m = self.m
        waits = [v for n, _ in root.walk() if n.kind == "blocked_on_mutex" and n.thread == holder
                 for v in n.owner_waits.values()]
        c = owner_check_counts(waits)
        out = []
        if c["confirmed"]:
            out.append(f"mutex owner confirmed by the kernel trace: SYNC_MUTEX_LOCK owner field names "
                       f"{m.label(holder)} in {c['confirmed']} of {c['waits']} wait(s)")
        others = sorted({m.label(k) for chk, k in waits if chk == "differs"})
        if others:
            out.append(f"in {c['differs']} of {c['waits']} wait(s) the SYNC_MUTEX_LOCK owner field "
                       f"named {', '.join(others)} when the wait began, but {m.label(holder)} "
                       f"released the mutex: ownership changed hands during the wait")
        return out

    def _mutex_owner_sentence(self, root: BlameNode, holders: set[str]) -> str:
        c = owner_check_counts(v for n, _ in root.walk()
                               if n.kind == "blocked_on_mutex" and n.thread is not None
                               and self.m.short(n.thread) in holders
                               for v in n.owner_waits.values())
        if c["confirmed"] and not (c["differs"] or c["unresolved"]):
            return " Owner confirmed by the kernel trace: SYNC_MUTEX_LOCK owner field."
        return ""

    def _explain(self, kind: str, th, prio, culprits: list[Culprit], total: int,
                 root: BlameNode) -> str:
        m = self.m
        me = f"{m.short(th)} (prio {prio})" if prio is not None else m.short(th)
        top = culprits[0] if culprits else None
        who = (f"{m.short(top.thread)} (prio {top.priority})" if top and top.thread is not None
               else "")
        us = total / 1000.0
        if kind == PREEMPTION:
            return (f"{me} was runnable but did not get the CPU for {us:.0f} us: "
                    f"{who} ran instead" + _others(m, culprits) + ".")
        if kind == PRIORITY_INVERSION:
            # name the dependency under which the lower-priority preemption happened
            deps: dict[str, set[str]] = {"blocked_on_server": set(), "send_wait": set(),
                                         "blocked_on_mutex": set(), "condvar_wait": set(),
                                         "sem_wait": set()}
            for n, path in root.walk():
                if n.kind == "preempted_by" and n.depth > 0 and prio is not None                         and n.priority is not None and n.priority < prio:
                    dep = next((p for p in reversed(path) if p.kind in deps), None)
                    if dep is not None and dep.thread is not None:
                        deps[dep.kind].add(m.short(dep.thread))
            if deps["sem_wait"] and not (deps["blocked_on_server"] or deps["send_wait"]
                                         or deps["blocked_on_mutex"] or deps["condvar_wait"]):
                return (f"{me} waited on a semaphore for a post from "
                        f"{', '.join(sorted(deps['sem_wait']))}, and that thread was preempted for "
                        f"{us:.0f} us by {who} - a thread of LOWER priority than {m.short(th)}. A semaphore "
                        f"has no owner, so QNX cannot boost the thread that will post it: priority "
                        f"inversion through a semaphore.")
            if deps["condvar_wait"] and not (deps["blocked_on_server"] or deps["send_wait"]
                                             or deps["blocked_on_mutex"]):
                return (f"{me} waited on a condition variable for a signal from "
                        f"{', '.join(sorted(deps['condvar_wait']))}, and that thread was preempted for "
                        f"{us:.0f} us by {who} - a thread of LOWER priority than {m.short(th)}. A condvar "
                        f"has no owner, so QNX cannot boost the thread that will signal it: priority "
                        f"inversion through a condition variable.")
            if deps["blocked_on_mutex"] and not (deps["blocked_on_server"] or deps["send_wait"]):
                return (f"{me} was blocked on a mutex held by {', '.join(sorted(deps['blocked_on_mutex']))}, "
                        f"and the lock holder was preempted for {us:.0f} us by {who} - a thread of "
                        f"LOWER priority than {m.short(th)}. Priority inversion through a mutex."
                        + self._mutex_owner_sentence(root, deps["blocked_on_mutex"]))
            servers = sorted(deps["blocked_on_server"] | deps["send_wait"])
            if not servers and any(n.kind == "backlog" for n, _ in root.walk()):
                return (f"{me} was released while its previous job was still held up by a priority "
                        f"inversion ({who} preempting what it waited on); that backlog cost this job "
                        f"{us:.0f} us. See the previous miss for the chain.")
            via = f" while {', '.join(servers)} was serving it" if servers else ""
            return (f"{me} was blocked{via}, and the server was preempted for {us:.0f} us by "
                    f"{who} - a thread of LOWER priority than {m.short(th)}. "
                    f"Classic priority inversion.")
        if kind == HEAD_OF_LINE_BLOCKING:
            servers = sorted({m.short(n.thread) for n, _ in root.walk()
                              if n.kind in ("send_wait",) and n.thread is not None} |
                             {m.short(x.server) for x in self.ipc.txns
                              if x.client == th and x.server is not None})
            srv = ", ".join(servers) or "the server"
            return (f"{me} was SEND-blocked for {us:.0f} us because {srv} was busy serving "
                    f"{who}'s request" + _others(m, culprits) + " (head-of-line blocking).")
        if kind == SYNC_CONTENTION:
            states = sorted({n.state for n, _ in root.walk() if n.kind == "sync_wait" and n.state})
            if states == ["CONDVAR"]:
                return (f"{me} spent {us:.0f} us waiting on a condition variable, and the trace does "
                        f"not show who signalled it (a timeout, or a signal sent before the snapshot "
                        f"began).")
            return f"{me} spent {us:.0f} us blocked on {'/'.join(states) or 'synchronisation objects'}."
        if kind == INTERRUPT_LOAD:
            ists = [m.short(c.thread) for c in culprits if c.thread is not None]
            via = f" (interrupt threads: {', '.join(ists[:3])})" if ists else ""
            return (f"{us:.0f} us of the job window went to interrupt handling on the CPU(s) "
                    f"it needed{via}.")
        if kind == SELF_EXECUTION:
            return f"{me} itself executed for {us:.0f} us, which alone exceeds its budget."
        if kind == SLOW_SERVER:
            return (f"{me} waited {us:.0f} us while {who or 'its server'} did its own work for it "
                    f"(a server request, a critical section holding a lock it needed, or the work a "
                    f"condition variable waited for): more than half the job's budget.")
        if kind == RELEASE_LATENCY:
            rel = sum(n.ns for n, _ in root.walk() if n.kind == "release_latency")
            if rel < total * 0.5:
                return (f"{me} lost {us:.0f} us to platform latency: it (or a thread it waited on) was "
                        f"READY while only lower-priority threads ran"
                        + (f", and its release came {rel/1000:.0f} us late" if rel else "")
                        + ". No other thread is to blame; under QEMU this is the virtual CPU, on hardware "
                          "look for non-preemptible kernel sections or interrupt latency.")
            return (f"{me} was released {us:.0f} us before its wake-up (timer pulse) reached it: "
                    f"timer / interrupt latency of the platform. Under QEMU this is mostly the "
                    f"virtual timer; on hardware look at interrupt latency and timer resolution.")
        return ""

    # ---------------------------------------------------------------- run
    def run(self) -> Analysis:
        m = self.m
        deadlines, jobs, snaps = self._jobs()
        self._jobs_all = jobs
        stats: list[DeadlineStats] = []
        for d in sorted(deadlines.values(), key=lambda d: d.id):
            js = [j for j in jobs if j.deadline_id == d.id and j.elapsed_us is not None]
            el = sorted(j.elapsed_us for j in js)  # type: ignore[misc]
            s = DeadlineStats(d, jobs=len(js), misses=sum(1 for j in js if j.missed))
            if el:
                s.max_us = el[-1]
                s.mean_us = sum(el) / len(el)
                s.p99_us = el[min(len(el) - 1, int(round(0.99 * (len(el) - 1))))]
            stats.append(s)

        missed = [j for j in jobs if j.missed]
        trigger = self._pick_trigger(missed, snaps)
        to_analyze = missed[:MAX_ANALYZED_MISSES]
        if trigger is not None and trigger not in to_analyze:
            to_analyze.append(trigger)
        if len(missed) > MAX_ANALYZED_MISSES:
            self.warnings.append(f"{len(missed)} misses in trace; analyzed the first {MAX_ANALYZED_MISSES}")

        analyses: list[JobAnalysis] = []
        primary = None
        by_job: dict[int, JobAnalysis] = {}
        prev_job: dict[tuple, Job] = {}
        prev_of: dict[int, Job] = {}
        for j in jobs:                       # chronological: remember each job's predecessor
            key = (j.thread, j.deadline_id)
            if key in prev_job:
                prev_of[id(j)] = prev_job[key]
            prev_job[key] = j
        to_analyze.sort(key=lambda j: j.t_end)
        for j in to_analyze:
            pj = prev_of.get(id(j))
            ja = self.analyze_job(j, deadlines[j.deadline_id],
                                  by_job.get(id(pj)) if pj is not None else None)
            by_job[id(j)] = ja
            ja.is_trigger = j is trigger
            analyses.append(ja)
            if j is trigger:
                primary = ja
        if primary is None and analyses:
            primary = analyses[0]  # e.g. manual snapshot that happens to contain misses
        if not jobs and not m.user_events:
            self.warnings.append(
                "no Deadline Doctor user events (codes 900-910) in this trace; "
                "was the workload linked with libddoc?")
        return Analysis(model=m, ipc=self.ipc, deadlines=deadlines, stats=stats, jobs=jobs,
                        misses=analyses, primary=primary, snapshots=snaps, sidecar=self.sidecar,
                        warnings=m.warnings + self.warnings)

    def _median_self_ns(self, th: ThreadKey | None) -> int | None:
        """Median RUNNING time of ``th`` per on-time job (the job's usual cost)."""
        if th is None:
            return None
        cache = self.__dict__.setdefault("_self_cache", {})
        if th not in cache:
            vals = []
            for j in getattr(self, "_jobs_all", []):
                if j.thread == th and not j.missed and j.t_begin is not None:
                    vals.append(sum(e - s for s, e, iv in self.m.timeline(th).clipped(j.t_begin, j.t_end)
                                    if iv is not None and iv.state == "RUNNING"))
            vals.sort()
            cache[th] = vals[len(vals) // 2] if vals else None
        return cache[th]

    def analyze_job(self, job: Job, deadline: Deadline,
                    prev: "JobAnalysis | None" = None) -> JobAnalysis:
        th = job.thread or deadline.thread
        root = BlameNode("job", thread=th)
        prio = None
        if th is not None and job.t_begin is not None:
            prio = self.m.priority_at(th, job.t_begin)
            root.priority = prio
            t_run = job.t_started if job.t_started is not None else job.t_begin
            t_run = min(max(t_run, job.t_begin), job.t_end)
            # Released while the previous job of this deadline was still running (overrun
            # backlog): until that job ended, blame it normally - whatever delayed it is
            # also why this job started late.  After that, a blocked thread is waiting
            # for its own wake-up (release latency).
            t_rel = job.t_begin
            if job.t_prev_end is not None and job.t_prev_end > t_rel:
                t_rel = min(job.t_prev_end, t_run)
                if prev is not None and prev.top is not None and prev.top.kind != UNCLASSIFIED:
                    # charge the overlap to whatever made the previous job late
                    c0 = prev.top.culprits[0] if prev.top.culprits else None
                    root.add(BlameNode("backlog", ns=t_rel - job.t_begin, thread=c0.thread if c0 else None,
                                       priority=c0.priority if c0 else None, state=prev.top.kind))
                else:
                    for c in self.blame(th, job.t_begin, t_rel):
                        root.add(c)
            if t_run > t_rel:
                for c in self.blame(th, t_rel, t_run, release=True):
                    root.add(c)
            for c in self.blame(th, t_run, job.t_end):
                root.add(c)
        root.total()
        root.sort()
        findings, breakdown = self.classify(root, th, prio, job)
        chain: list[ThreadKey] = []
        for n, _ in root.walk():
            for k in (n.thread, n.victim):
                if k is not None and k not in chain:
                    chain.append(k)
        return JobAnalysis(job=job, deadline=deadline, thread=th, priority=prio, blame=root,
                           findings=findings, chain=chain[:10], breakdown=breakdown)


# --------------------------------------------------------------------------- helpers
FIX_HINTS: dict[str, str] = {
    PREEMPTION: ("Check whether the preempting thread really needs a priority above the "
                 "real-time task; lower it, bound its bursts, move it to another CPU with a "
                 "runmask (ThreadCtl _NTO_TCTL_RUNMASK), or cap it with an adaptive "
                 "partitioning (APS) budget."),
    PRIORITY_INVERSION: ("Let the server inherit its client's priority: do not create the channel "
                         "with _NTO_CHF_FIXED_PRIORITY, or run the server above every thread that "
                         "can preempt it. For mutexes keep priority inheritance enabled "
                         "(PTHREAD_PRIO_INHERIT)."),
    HEAD_OF_LINE_BLOCKING: ("The server is single-threaded and one long request delays everyone. "
                            "Give the real-time client its own channel/server thread, add a "
                            "thread pool (thread_pool_create / multiple MsgReceive threads), or "
                            "split long requests into bounded chunks."),
    SYNC_CONTENTION: ("Shorten the critical section, use priority-inheritance mutexes, and check "
                      "which thread owned the lock in the timeline."),
    INTERRUPT_LOAD: ("Move work out of ISRs into interrupt service threads "
                     "(InterruptAttachEvent), look for interrupt storms, or keep the real-time "
                     "thread off the CPU that takes the interrupt."),
    SELF_EXECUTION: ("The job's own code is too slow for its budget: profile it, cache work across "
                     "cycles, or revisit the budget."),
    SLOW_SERVER: ("The server's own work for this request was too long for the client's budget. "
                  "If its median service time is normal, the slow request hit a slow path or lost "
                  "CPU time outside QNX (hypervisor, SMI); otherwise make the request cheaper or "
                  "give the real-time client a budget that covers it."),
    RELEASE_LATENCY: ("Use a high-resolution timer (timer_settime with TIMER_TOLERANCE below the "
                      "tick size), keep interrupt latency low on the CPU that delivers the timer, "
                      "and include the platform's release jitter in the budget. Virtual machines "
                      "add large timer latency."),
    UNCLASSIFIED: ("Capture a longer window (post_ms) and make sure THREAD, COMM, KER_CALL and "
                   "INT classes are traced in wide mode."),
}


FIX_HINT_SEM_INVERSION = (
    "A semaphore has no owner, so no priority inheritance can help: post it from a thread at "
    "(or above) the waiter's priority, or protect the shared state with a mutex using "
    "PTHREAD_PRIO_INHERIT, or hand the work over with a QNX message (the server runs at the "
    "client's priority).")

FIX_HINT_CONDVAR_INVERSION = (
    "A condition variable has no owner, so no priority inheritance can help: run the thread "
    "that signals it at (or above) the waiter's priority, or hand the work over with a QNX "
    "message instead (MsgSend - the server runs at the client's priority). Lowering the "
    "medium-priority load only hides the problem.")

FIX_HINT_MUTEX_INVERSION = (
    "Give the mutex priority inheritance: pthread_mutexattr_setprotocol(PTHREAD_PRIO_INHERIT) "
    "(QNX's default - look for an explicit PTHREAD_PRIO_NONE), or PTHREAD_PRIO_PROTECT with a "
    "ceiling above every thread that takes it. Don't guard real-time data with a semaphore, "
    "which has no owner to boost; keep the critical section short.")


def _confidence(blamed: int, overrun: int) -> str:
    if overrun <= 0:
        return "low"
    if blamed >= overrun:
        return "high"
    if blamed >= 0.5 * overrun:
        return "medium"
    return "low"


def _others(m: TraceModel, culprits: list[Culprit]) -> str:
    rest = [c for c in culprits[1:] if c.thread is not None]
    if not rest:
        return ""
    return " (also " + ", ".join(f"{m.short(c.thread)} {c.ns/1000:.0f} us" for c in rest[:3]) + ")"


def _parse_kv_string(s: str) -> dict:
    out: dict = {}
    for tok in s.replace(",", " ").split():
        if "=" in tok:
            k, _, v = tok.partition("=")
            try:
                out[k] = int(v, 0)
            except ValueError:
                out[k] = v
    return out


def verdict(an: Analysis) -> str:
    """One-line summary of the analysis."""
    m = an.model
    if not an.jobs:
        return "No deadline jobs found in the trace."
    if not an.misses:
        n = len(an.jobs)
        worst = max((s.max_us for s in an.stats), default=0.0)
        return f"No deadline misses in {n} jobs (worst {worst:.0f} us)."
    ja = an.primary or an.misses[0]
    j = ja.job
    name = ja.deadline.name or m.short(ja.thread)
    el = j.elapsed_us or 0.0
    s = f"{name} missed its deadline: {el:.0f} us elapsed vs {j.budget_us} us budget"
    top = ja.top
    if top:
        s += f". Top cause: {top.kind} ({top.blamed_us:.0f} us, {top.pct:.0f}% of the job)"
    return s + "."
