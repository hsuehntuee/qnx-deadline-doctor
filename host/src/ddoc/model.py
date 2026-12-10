# SPDX-License-Identifier: MIT
"""Thread state model built from normalised events.

:class:`TraceModel` replays the events in time order and derives

* per-thread state intervals ``(start_ns, end_ns, state, cpu, priority)``;
* per-CPU "who is running" segments (used to answer *who preempted me?*);
* per-CPU interrupt intervals;
* process / thread names and priorities;
* the subject thread of context events (KER_CALL, COMM, user events...), i.e. the
  thread running on that CPU when the event was logged.
"""

from __future__ import annotations

import bisect
import os
from collections.abc import Iterator
from dataclasses import dataclass, field

from .events import Event, ParsedTrace, ThreadKey
from .semantics import Kind, int_arg, arg

IDLE_PID = 1  # procnto; its prio-0 threads are the per-CPU idle threads

#: Bit 31 of a QNX sync object's owner word: set while threads wait on it (seen at unlock).
SYNC_OWNER_WAITING = 0x80000000


def decode_sync_owner(value) -> tuple[int, int, bool] | None:
    """Decode the ``owner`` word of a QNX 8.0 sync object, as KER_CALL SYNC_MUTEX_LOCK /
    SYNC_MUTEX_UNLOCK print it in a wide-mode trace, into ``(pid & 0x7fff, tid, waiting)``.

    Layout (fits every owner value in the committed QNX 8.0 traces): bit 31 = waiters
    present, bits 16..30 = the low 15 bits of the owner's pid, bits 0..15 = its tid.
    traceprinter prints the word as a signed 32-bit int (``-1877475326`` = 0x90180002).
    None for no owner thread: 0 (free), the small negative markers the kernel stores in
    the word (-4 on semaphores, -5 on condvars, -1 on some uncontended SYNC_MUTEX_LOCK
    calls), and anything that is not a 32-bit integer (a damaged trace).
    """
    if not isinstance(value, int) or isinstance(value, bool) or not -(1 << 31) <= value < (1 << 32):
        return None
    u = value & 0xFFFFFFFF
    if u >= 0xFFFFFF00:          # small negative markers
        return None
    tid = u & 0xFFFF
    if tid == 0:                 # 0 = free; QNX thread ids start at 1
        return None
    return (u >> 16) & 0x7FFF, tid, bool(u & SYNC_OWNER_WAITING)


@dataclass(slots=True)
class Interval:
    start: int
    end: int
    state: str
    cpu: int
    priority: int | None
    inferred: bool = False  # state was implied (e.g. missing THREADY before another thread ran)

    @property
    def dur(self) -> int:
        return self.end - self.start


@dataclass(slots=True)
class RunSeg:
    start: int
    end: int
    thread: ThreadKey
    priority: int | None


@dataclass
class ThreadInfo:
    pid: int
    tid: int
    process: str | None = None
    name: str | None = None
    priorities: set[int] = field(default_factory=set)
    first_ns: int | None = None
    #: True if the thread was ever seen in the INTR state: a QNX 8.0 interrupt thread
    #: (procnto's clock_cpu_N or a driver IST); its running time is interrupt handling.
    interrupt_thread: bool = False

    @property
    def key(self) -> ThreadKey:
        return (self.pid, self.tid)

    @property
    def is_idle(self) -> bool:
        return self.pid == IDLE_PID and (not self.priorities or max(self.priorities) == 0)

    @property
    def short(self) -> str:
        """Human label without ids, e.g. ``sensor_srv`` or ``sensor_srv/worker``."""
        if self.is_idle:
            return "idle"
        proc = self.process or f"pid{self.pid}"
        if self.name and self.name != proc:
            return f"{proc}/{self.name}"
        return proc

    @property
    def label(self) -> str:
        """Label with ids, e.g. ``sensor_srv[1490984:1]``."""
        return f"{self.short}[{self.pid}:{self.tid}]"


class Timeline:
    """Sorted, non-overlapping intervals for one thread (or one CPU)."""

    def __init__(self, items: list) -> None:
        self.items = items
        self.starts = [i.start for i in items]

    def __len__(self) -> int:
        return len(self.items)

    def overlapping(self, a: int, b: int) -> Iterator:
        """Yield items overlapping ``[a, b)``."""
        if a >= b or not self.items:
            return
        i = max(0, bisect.bisect_right(self.starts, a) - 1)
        while i < len(self.items):
            it = self.items[i]
            if it.start >= b:
                break
            if it.end > a:
                yield it
            i += 1

    def clipped(self, a: int, b: int) -> Iterator[tuple[int, int, object | None]]:
        """Yield ``(s, e, item)`` covering ``[a, b)`` exactly; gaps yield ``item=None``."""
        t = a
        for it in self.overlapping(a, b):
            s, e = max(it.start, a), min(it.end, b)
            if s > t:
                yield t, s, None
            if e > s:
                yield s, e, it
            t = max(t, e)
        if t < b:
            yield t, b, None

    def run_end(self, item) -> int:
        """End of the run of back-to-back intervals in ``item``'s state that ``item`` starts.

        The trace can split one blocked wait into several intervals of the same state (a CPU
        migration, a priority change); the wake-up is recorded at the end of the last one.
        """
        i = bisect.bisect_right(self.starts, item.start) - 1
        end = item.end
        while i + 1 < len(self.items):
            nxt = self.items[i + 1]
            if nxt.start != end or nxt.state != item.state:
                break
            end = nxt.end
            i += 1
        return end

    def run_start(self, item) -> int:
        """Start of the run of back-to-back intervals in ``item``'s state that ends with
        ``item``: where a wait split by a migration or priority change began."""
        i = bisect.bisect_right(self.starts, item.start) - 1
        start = item.start
        while i > 0:
            prv = self.items[i - 1]
            if prv.end != start or prv.state != item.state:
                break
            start = prv.start
            i -= 1
        return start

    def at(self, t: int):
        i = bisect.bisect_right(self.starts, t) - 1
        if i >= 0 and self.items[i].end > t:
            return self.items[i]
        return None


class TraceModel:
    """Thread / CPU / interrupt model of one trace."""

    def __init__(self, parsed: ParsedTrace) -> None:
        self.parsed = parsed
        self.events = parsed.events
        self.cycles_per_sec = parsed.cycles_per_sec
        self.warnings: list[str] = list(parsed.warnings)
        self.threads: dict[ThreadKey, ThreadInfo] = {}
        self.process_names: dict[int, str] = {}
        self.timelines: dict[ThreadKey, Timeline] = {}
        self.cpu_runs: dict[int, Timeline] = {}
        self.interrupts: dict[int, Timeline] = {}
        self.user_events: list[Event] = []
        #: (thread, t_ns) of a blocked -> READY transition -> the thread that was running on
        #: that CPU when it happened, i.e. the thread that unblocked it (mutex unlock,
        #: sem_post, condvar signal, message reply, ...).  On QNX 8.0 the waiter's THREADY
        #: is logged inside the waker's kernel call (seen for SYNC_MUTEX_UNLOCK).
        self.wakers: dict[tuple[ThreadKey, int], ThreadKey] = {}
        #: (thread, t_ns) of the start of a MUTEX wait -> the raw ``owner`` word of the
        #: KER_CALL SYNC_MUTEX_LOCK that thread made just before blocking (wide-mode traces
        #: only): the kernel's own record of who held the mutex when the wait began.
        self.mutex_lock_owner: dict[tuple[ThreadKey, int], object] = {}
        self.start_ns = self.events[0].t_ns if self.events else 0
        self.end_ns = self.events[-1].t_ns if self.events else 0
        self._build()

    # ------------------------------------------------------------------ helpers
    @property
    def cpu_count(self) -> int:
        return self.parsed.cpu_count

    @property
    def source(self) -> str:
        return self.parsed.source

    @property
    def synthetic(self) -> str | None:
        return self.parsed.synthetic

    def thread(self, key: ThreadKey) -> ThreadInfo:
        th = self.threads.get(key)
        if th is None:
            th = ThreadInfo(pid=key[0], tid=key[1], process=self.process_names.get(key[0]))
            self.threads[key] = th
        return th

    def label(self, key: ThreadKey | None) -> str:
        if key is None:
            return "?"
        return self.thread(key).label

    def short(self, key: ThreadKey | None) -> str:
        if key is None:
            return "?"
        return self.thread(key).short

    def timeline(self, key: ThreadKey) -> Timeline:
        return self.timelines.get(key) or Timeline([])

    def state_at(self, key: ThreadKey, t: int) -> Interval | None:
        return self.timeline(key).at(t)

    def priority_at(self, key: ThreadKey, t: int) -> int | None:
        iv = self.state_at(key, t)
        if iv is not None and iv.priority is not None:
            return iv.priority
        prios = self.thread(key).priorities
        return max(prios) if prios else None

    def threads_of_pid(self, pid: int) -> list[ThreadKey]:
        return sorted(k for k in self.threads if k[0] == pid)

    def find_threads(self, query: str) -> list[ThreadKey]:
        """Resolve a user-supplied thread reference: ``pid:tid``, ``pid``, or a name."""
        q = query.strip()
        if ":" in q:
            a, _, b = q.partition(":")
            if a.isdigit() and b.isdigit():
                k = (int(a), int(b))
                return [k] if k in self.threads else []
        if q.isdigit():
            return self.threads_of_pid(int(q))
        ql = q.lower()
        exact = [k for k, t in self.threads.items() if t.short.lower() == ql or (t.process or "").lower() == ql]
        if exact:
            return sorted(exact)
        return sorted(k for k, t in self.threads.items() if ql in t.label.lower())

    def resolve_sync_owner(self, value) -> ThreadKey | None:
        """The thread a sync-object owner word names, or None when it names no thread or
        when 0 or several known threads match it (the word keeps only 15 bits of the pid)."""
        dec = decode_sync_owner(value)
        if dec is None:
            return None
        pid15, tid, _ = dec
        hits = [k for k in self.threads if k[1] == tid and (k[0] & 0x7FFF) == pid15]
        return hits[0] if len(hits) == 1 else None

    def rel_us(self, t_ns: int) -> float:
        return (t_ns - self.start_ns) / 1000.0

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        cur_state: dict[ThreadKey, tuple[int, str, int, int | None, bool]] = {}
        prio: dict[ThreadKey, int] = {}
        intervals: dict[ThreadKey, list[Interval]] = {}
        on_cpu: dict[int, ThreadKey | None] = {}
        int_stack: dict[int, list[tuple[int, int]]] = {}
        ints: dict[int, list[Interval]] = {}
        # thread -> its last kernel call since its last state change: (name, args)
        last_kcall: dict[ThreadKey, tuple[str, dict]] = {}

        def close(key: ThreadKey, t: int) -> None:
            st = cur_state.pop(key, None)
            if st is None:
                return
            s, state, cpu, p, inferred = st
            if t > s:
                intervals.setdefault(key, []).append(Interval(s, t, state, cpu, p, inferred))

        def enter(key: ThreadKey, t: int, state: str, cpu: int, inferred: bool = False) -> None:
            close(key, t)
            cur_state[key] = (t, state, cpu, prio.get(key), inferred)

        for ev in self.events:
            k = ev.kind
            sem = ev.sem
            if sem.subject_from_args:
                pid, tid = int_arg(ev.args, "pid"), int_arg(ev.args, "tid")
                ev.pid, ev.tid = pid, tid
            else:
                cur = on_cpu.get(ev.cpu)
                if cur is not None:
                    ev.pid, ev.tid = cur

            if k is Kind.THREAD_STATE and ev.thread is not None:
                key = ev.thread
                th = self.thread(key)
                if th.first_ns is None:
                    th.first_ns = ev.t_ns
                p = int_arg(ev.args, "priority")
                if p is not None:
                    prio[key] = p
                    th.priorities.add(p)
                state = sem.state or ev.name
                if state == "INTR":
                    th.interrupt_thread = True
                # A new MUTEX wait right after the thread's own SYNC_MUTEX_LOCK call: keep the
                # owner word the kernel logged with that call (same thread, so same CPU).
                kc = last_kcall.pop(key, None)
                if (state == "MUTEX" and kc is not None and kc[0] == "SYNC_MUTEX_LOCK"
                        and "owner" in kc[1] and cur_state.get(key, (0, ""))[1] != "MUTEX"):
                    self.mutex_lock_owner[(key, ev.t_ns)] = kc[1]["owner"]
                # The waker of a blocked thread: whoever runs on this CPU when it becomes READY
                # (mutex unlock, sem post, condvar signal ...), or - for a condvar wait - when it
                # moves on to re-acquire the mutex (CONDVAR -> MUTEX): the signaller.
                if key in cur_state and (
                        (state == "READY" and cur_state[key][1] not in ("RUNNING", "READY"))
                        or (state == "MUTEX" and cur_state[key][1] == "CONDVAR")):
                    waker = on_cpu.get(ev.cpu)
                    if waker is not None and waker != key:
                        self.wakers[(key, ev.t_ns)] = waker
                if state == "RUNNING":
                    prev = on_cpu.get(ev.cpu)
                    if prev is not None and prev != key and cur_state.get(prev, (0, ""))[1] == "RUNNING" \
                            and cur_state[prev][2] == ev.cpu:
                        # the previous thread was switched out without a state event
                        enter(prev, ev.t_ns, "READY", ev.cpu, inferred=True)
                    on_cpu[ev.cpu] = key
                    for c, kk in list(on_cpu.items()):  # migrated from another CPU
                        if kk == key and c != ev.cpu:
                            on_cpu[c] = None
                else:
                    for c, kk in list(on_cpu.items()):
                        if kk == key:
                            on_cpu[c] = None
                enter(key, ev.t_ns, state, ev.cpu)
            elif k is Kind.THREAD_CREATE and ev.thread is not None:
                th = self.thread(ev.thread)
                if th.first_ns is None:
                    th.first_ns = ev.t_ns
            elif k is Kind.THREAD_DESTROY and ev.thread is not None:
                enter(ev.thread, ev.t_ns, "DEAD", ev.cpu)
            elif k is Kind.PROCESS_NAME:
                pid = int_arg(ev.args, "pid")
                name = arg(ev.args, "name")
                if pid is not None and isinstance(name, str) and name:
                    base = os.path.basename(name.replace("\\", "/")) or name
                    self.process_names[pid] = base
                    for kk, th in self.threads.items():
                        if kk[0] == pid:
                            th.process = base
            elif k is Kind.THREAD_NAME:
                pid, tid = int_arg(ev.args, "pid"), int_arg(ev.args, "tid")
                name = arg(ev.args, "name")
                if pid is not None and tid is not None and isinstance(name, str):
                    self.thread((pid, tid)).name = name
            elif k is Kind.INT_ENTER:
                int_stack.setdefault(ev.cpu, []).append((ev.t_ns, int_arg(ev.args, "vector") or 0))
            elif k is Kind.INT_EXIT:
                stack = int_stack.get(ev.cpu)
                if stack:
                    s, vec = stack.pop()
                    if not stack and ev.t_ns > s:  # only count outermost nesting level
                        ints.setdefault(ev.cpu, []).append(Interval(s, ev.t_ns, f"INT{vec}", ev.cpu, None))
            elif k is Kind.USER:
                self.user_events.append(ev)
            if ev.cls == "KER_CALL" and ev.pid is not None and ev.tid is not None \
                    and not sem.subject_from_args:
                last_kcall[(ev.pid, ev.tid)] = (ev.name, ev.args)

        for key in list(cur_state):
            close(key, self.end_ns)
        for c, stack in int_stack.items():
            if stack:
                s, vec = stack[0]
                if self.end_ns > s:
                    ints.setdefault(c, []).append(Interval(s, self.end_ns, f"INT{vec}", c, None))

        for key, ivs in intervals.items():
            ivs.sort(key=lambda i: i.start)
            self.timelines[key] = Timeline(ivs)
            th = self.thread(key)
            if th.process is None:
                th.process = self.process_names.get(key[0])
        for key, th in self.threads.items():
            if th.process is None:
                th.process = self.process_names.get(key[0])
            if key[0] == IDLE_PID and th.process is None:
                th.process = "procnto"

        runs: dict[int, list[RunSeg]] = {}
        for key, tl in self.timelines.items():
            for iv in tl.items:
                if iv.state == "RUNNING":
                    runs.setdefault(iv.cpu, []).append(RunSeg(iv.start, iv.end, key, iv.priority))
        for c, segs in runs.items():
            segs.sort(key=lambda r: r.start)
            # enforce non-overlap (defensive against inconsistent input)
            fixed: list[RunSeg] = []
            for r in segs:
                if fixed and r.start < fixed[-1].end:
                    fixed[-1].end = r.start
                    if fixed[-1].end <= fixed[-1].start:
                        fixed.pop()
                fixed.append(r)
            self.cpu_runs[c] = Timeline(fixed)
        for c, ivs in ints.items():
            ivs.sort(key=lambda i: i.start)
            self.interrupts[c] = Timeline(ivs)

        if not any(e.kind is Kind.THREAD_STATE for e in self.events):
            self.warnings.append(
                "no THREAD state events found - was the THREAD class enabled when tracing?")

    # ------------------------------------------------------------------ queries
    def interrupt_ns(self, cpu: int, a: int, b: int) -> int:
        tl = self.interrupts.get(cpu)
        if tl is None:
            return 0
        return sum(min(i.end, b) - max(i.start, a) for i in tl.overlapping(a, b))

    def cpus_used(self, key: ThreadKey, a: int, b: int, margin: int = 100_000_000) -> set[int]:
        """CPUs ``key`` ran on within [a - margin, b + margin]: where it can run (its runmask
        is not in the trace).  A pinned thread gives one CPU; a migrating one several."""
        # Ignore the thread's first 50 ms: programs set their runmask (ThreadCtl
        # _NTO_TCTL_RUNMASK) at startup, after possibly running on another CPU.
        born = self.thread(key).first_ns
        settled = born + 50_000_000 if born is not None else 0
        ivs = [iv for iv in self.timeline(key).overlapping(a - margin, b + margin)
               if iv.state == "RUNNING"]
        late = {iv.cpu for iv in ivs if iv.end > settled}
        return late or {iv.cpu for iv in ivs}

    def lowest_runner(self, cpus: set[int], a: int, b: int, exclude: ThreadKey | None = None
                      ) -> Iterator[tuple[int, int, RunSeg | None, int | None]]:
        """Split [a, b) by what runs on ``cpus``; for each piece yield the LOWEST-priority
        running thread (the one the scheduler would displace for a waiting thread), with its
        CPU.  None = some CPU in the set was idle (no running thread recorded)."""
        cuts = {a, b}
        per: dict[int, list] = {}
        for c in cpus:
            segs = list(self.running_on(c, a, b))
            per[c] = segs
            for s, e, _ in segs:
                cuts.update((s, e))
        pts = sorted(t for t in cuts if a <= t <= b)
        for s, e in zip(pts, pts[1:]):
            best, best_cpu = None, None
            for c, segs in per.items():
                seg = next((g for gs, ge, g in segs if gs <= s < ge), None)
                if seg is None or seg.thread == exclude or self.thread(seg.thread).is_idle:
                    yield s, e, None, c        # a free CPU: not kept off by anyone
                    break
                if best is None or (seg.priority or 0) < (best.priority or 0):
                    best, best_cpu = seg, c
            else:
                yield s, e, best, best_cpu

    def running_on(self, cpu: int, a: int, b: int) -> Iterator[tuple[int, int, RunSeg | None]]:
        tl = self.cpu_runs.get(cpu) or Timeline([])
        yield from tl.clipped(a, b)
