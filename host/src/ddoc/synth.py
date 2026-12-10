# SPDX-License-Identifier: MIT
"""Synthetic traceprinter text for the four demo scenarios.

A tiny discrete-event simulator of one CPU running the demo workload:

* strict priority-preemptive scheduling (preempted threads go to the head of their
  priority's ready queue, as on QNX);
* QNX native message passing: ``MsgSend`` / ``MsgReceive`` / ``MsgReply`` with
  SEND/REPLY/RECEIVE blocking, priority-ordered send queues and - unless the channel
  is created with ``_NTO_CHF_FIXED_PRIORITY`` - priority inheritance (the receiving
  server runs at the client's priority, and a server thread that is not waiting in
  MsgReceive is boosted to the priority of its highest send-blocked client);
* periodic timers that deliver pulses, nanosleep wake-ups, and a clock interrupt
  that steals a few microseconds of CPU at every timer expiry;
* the libddoc user events 900/901/902/903/910 and a ddocd-style snapshot that stops
  the trace ``post_ms`` after the first miss.

The output imitates traceprinter's text format closely enough to drive the whole
host pipeline.  It is clearly labelled as synthetic in the header
(``TRACE_SYNTHETIC::``) and every report says so.  It is *not* a substitute for a
real capture; it is the test fixture and the demo path when no QNX target is at hand.
"""

from __future__ import annotations

import heapq
import random
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .semantics import EV_CYCLE_BEGIN, EV_CYCLE_END, EV_MISS, EV_REGISTER, EV_SNAPSHOT

SCENARIOS = ("healthy", "inversion", "hol", "preempt")
SCENARIO_ALIASES = {"preemption": "preempt", "head-of-line": "hol", "priority-inversion": "inversion"}

SCENARIO_HELP = {
    "healthy": "sensor_srv with priority inheritance + ctrl_loop + hog(30): no misses",
    "inversion": "sensor_srv -F (fixed priority 10) + hog(30) preempts it while it serves ctrl_loop(60)",
    "hol": "bulk_client(10) sends 2000 us requests; ctrl_loop queues behind them",
    "preempt": "hog at priority 70 bursts 3 ms and preempts ctrl_loop(60)",
}

SCHED_RR = 2


# --------------------------------------------------------------------------- ops
@dataclass
class Compute:
    us: float


@dataclass
class Sleep:
    until_ns: int


@dataclass
class WaitPulse:
    timer: "PeriodicTimer"


@dataclass
class Send:
    chan: "Channel"
    work_us: float


@dataclass
class Receive:
    chan: "Channel"


@dataclass
class Reply:
    pass


@dataclass
class User:
    code: int
    d0: int = 0
    d1: int = 0


@dataclass
class UserStr:
    code: int
    text: str


Op = Compute | Sleep | WaitPulse | Send | Receive | Reply | User | UserStr


# --------------------------------------------------------------------------- sim objects
@dataclass
class Msg:
    client: "SimThread"
    work_us: float
    rcvid: int


@dataclass(eq=False)
class SimThread:
    pid: int
    tid: int
    proc: str
    base_prio: int
    prio: int = 0
    state: str = "READY"
    gen: Generator | None = None
    op: Op | None = None
    remaining_ns: int = 0
    resume: object = None
    msg: Msg | None = None          # server: message being served
    rcvid: int = 0                  # client: rcvid the kernel uses for this thread's sends
    coid: int = 0x40000000
    pending_rec: bool = False       # server: emit REC_MESSAGE when it next runs

    def __post_init__(self) -> None:
        self.prio = self.base_prio


@dataclass(eq=False)
class Channel:
    name: str
    pid: int
    chid: int
    fixed_priority: bool
    queue: list[Msg] = field(default_factory=list)
    receivers: list[SimThread] = field(default_factory=list)
    servers: list[SimThread] = field(default_factory=list)


@dataclass(eq=False)
class PeriodicTimer:
    period_ns: int
    pending: int = 0
    waiter: SimThread | None = None
    owner_pid: int = 0


class Sim:
    """Single-CPU priority-preemptive scheduler that writes traceprinter-style lines."""

    def __init__(self, seed: int = 1, int_ns: int = 3_000) -> None:
        self.now = 0
        self.rng = random.Random(seed)
        self.int_ns = int_ns
        self.out: list[tuple[int, str, str]] = []  # (ns, class, text)
        self.timers: list[tuple[int, int, Callable[[], None]]] = []
        self._seq = 0
        self.ready: list[SimThread] = []
        self.threads: list[SimThread] = []
        self.idle = SimThread(1, 1, "procnto-smp-instr", 0)
        self.running: SimThread | None = None
        self.stopped = False
        self.on_miss: Callable[[dict], None] | None = None

    # ------------------------------------------------------------- emit
    def emit(self, cls: str, text: str) -> None:
        self.out.append((self.now, cls, text))

    def emit_state(self, th: SimThread, state: str) -> None:
        th.state = state
        self.emit("THREAD", f"{'TH' + state:<13} pid:{th.pid} tid:{th.tid} "
                            f"priority:{th.prio} policy:{SCHED_RR}")

    # ------------------------------------------------------------- setup
    def add_thread(self, th: SimThread, program: Callable[["Sim", SimThread], Generator]) -> SimThread:
        th.gen = program(self, th)
        th.rcvid = 0x00010000 | (len(self.threads) + 2)
        self.threads.append(th)
        return th

    def add_timer(self, at_ns: int, cb: Callable[[], None]) -> None:
        self._seq += 1
        heapq.heappush(self.timers, (at_ns, self._seq, cb))

    def jitter(self, us: float, pct: float = 0.04) -> float:
        return max(1.0, us * (1.0 + self.rng.uniform(-pct, pct)))

    # ------------------------------------------------------------- scheduling
    def make_ready(self, th: SimThread, head: bool = False) -> None:
        self.emit_state(th, "READY")
        if head:
            self.ready.insert(0, th)
        else:
            self.ready.append(th)

    def _best_ready(self) -> SimThread | None:
        best = None
        for th in self.ready:
            if best is None or th.prio > best.prio:
                best = th
        return best

    def dispatch(self) -> None:
        nxt = self._best_ready()
        if nxt is None:
            nxt = self.idle
        else:
            self.ready.remove(nxt)
        if self.running is self.idle and nxt is self.idle:
            return
        self.running = nxt
        self.emit_state(nxt, "RUNNING")
        if nxt.pending_rec and nxt.msg is not None:
            nxt.pending_rec = False
            self._emit_received(nxt, nxt.msg)

    def reschedule(self) -> None:
        if self.running is None:
            self.dispatch()
            return
        best = self._best_ready()
        if best is None:
            return
        if self.running is self.idle or best.prio > self.running.prio:
            cur = self.running
            if cur is self.idle:
                self.emit_state(cur, "READY")
            else:
                self.make_ready(cur, head=True)
            self.running = None
            self.dispatch()

    def block(self, th: SimThread, state: str) -> None:
        self.emit_state(th, state)
        self.running = None
        self.dispatch()

    def set_prio(self, th: SimThread, prio: int) -> None:
        if th.prio == prio:
            return
        th.prio = prio
        if th.state == "READY":  # re-queued at the new priority
            self.emit_state(th, "READY")

    # ------------------------------------------------------------- timers / interrupts
    def fire_timers(self) -> None:
        if not self.timers or self.timers[0][0] > self.now:
            return
        self.emit("INT_ENTR", "0x00000000 (0)       IP:0xffffff8060046a2b")
        self.now += self.int_ns
        self.emit("INT_EXIT", "0x00000000 (0)")
        while self.timers and self.timers[0][0] <= self.now:
            _, _, cb = heapq.heappop(self.timers)
            cb()
            if self.stopped:
                return

    def start_periodic(self, timer: PeriodicTimer, first_ns: int) -> None:
        def fire(t=first_ns) -> None:
            timer.pending += 1
            self.emit("COMM", f"{'SND_PULSE_EXE':<13} scoid:0x40000002 pid:{timer.owner_pid}")
            if timer.waiter is not None:
                th, timer.waiter = timer.waiter, None
                timer.pending -= 1
                self.make_ready(th)
            self.add_timer(t + timer.period_ns, lambda: fire(t + timer.period_ns))
        self.add_timer(first_ns, fire)

    # ------------------------------------------------------------- IPC
    def _emit_received(self, srv: SimThread, msg: Msg) -> None:
        self.emit("KER_EXIT", f"MSG_RECEIVEV/14 rcvid:0x{msg.rcvid:08x} rmsg:\"\" (0x00000010)")
        self.emit("COMM", f"{'REC_MESSAGE':<13} rcvid:0x{msg.rcvid:08x} pid:{msg.client.pid}")

    def _inherit(self, chan: Channel, srv: SimThread, client_prio: int) -> int:
        return srv.base_prio if chan.fixed_priority else client_prio

    def op_send(self, th: SimThread, op: Send) -> None:
        chan = op.chan
        msg = Msg(th, op.work_us, th.rcvid)
        self.emit("KER_CALL", f"MSG_SENDV/11 coid:0x{th.coid:08x} msg:\"\" (0x00000010)")
        self.emit("COMM", f"{'SND_MESSAGE':<13} rcvid:0x{msg.rcvid:08x} pid:{chan.pid}")
        if chan.receivers:
            srv = chan.receivers.pop(0)
            self.emit_state(th, "REPLY")
            srv.msg = msg
            srv.resume = msg
            srv.prio = self._inherit(chan, srv, th.prio)
            srv.pending_rec = True
            self.make_ready(srv)
            self.running = None
            self.dispatch()
        else:
            chan.queue.append(msg)
            chan.queue.sort(key=lambda m: -m.client.prio)  # stable: FIFO within a priority
            if not chan.fixed_priority:
                for srv in chan.servers:
                    # boost every server thread that is not waiting in MsgReceive (busy
                    # serving, or on its way back to MsgReceive) so it can get to us
                    if srv.state != "RECEIVE" and srv.prio < th.prio:
                        self.set_prio(srv, th.prio)
            self.block(th, "SEND")

    def op_receive(self, th: SimThread, op: Receive) -> bool:
        """Returns True if the thread continues running."""
        chan = op.chan
        self.emit("KER_CALL", f"MSG_RECEIVEV/14 chid:0x{chan.chid:08x} rparts:1")
        if chan.queue:
            msg = chan.queue.pop(0)
            self.emit_state(msg.client, "REPLY")
            th.msg = msg
            th.resume = msg
            th.prio = self._inherit(chan, th, msg.client.prio)
            self._emit_received(th, msg)
            return True
        th.prio = th.base_prio
        chan.receivers.append(th)
        self.block(th, "RECEIVE")
        return False

    def op_reply(self, th: SimThread, chan: Channel) -> None:
        msg = th.msg
        assert msg is not None, "reply without a message"
        self.emit("KER_CALL", f"MSG_REPLYV/15 rcvid:0x{msg.rcvid:08x} status:0x00000000 msg:\"\" (0x00000004)")
        self.emit("COMM", f"{'REPLY_MESSAGE':<13} tid:{msg.client.tid} pid:{msg.client.pid}")
        th.msg = None
        if chan.fixed_priority or not chan.queue:
            th.prio = th.base_prio
        else:
            th.prio = max(th.base_prio, max(m.client.prio for m in chan.queue))
        self.make_ready(msg.client)
        self.reschedule()

    # ------------------------------------------------------------- main loop
    def run(self, until_ns: int, channels: dict[SimThread, Channel]) -> None:
        self.running = self.idle  # the trace starts with the idle thread running
        for th in self.threads:
            self.emit("THREAD", f"{'THCREATE':<13} pid:{th.pid} tid:{th.tid}")
            self.make_ready(th)
        self.reschedule()
        while not self.stopped and self.now < until_ns:
            th = self.running
            if th is None:
                self.dispatch()
                continue
            if th is self.idle:
                if not self.timers or self.timers[0][0] > until_ns:
                    self.now = until_ns
                    break
                self.now = max(self.now, self.timers[0][0])
                self.fire_timers()
                self.reschedule()
                continue
            if th.op is None:
                try:
                    th.op = th.gen.send(th.resume)  # type: ignore[union-attr]
                except StopIteration:
                    th.op = None
                    self.block(th, "DEAD")
                    continue
                th.resume = None
                if isinstance(th.op, Compute):
                    th.remaining_ns = int(th.op.us * 1000)
            op = th.op
            if isinstance(op, Compute):
                nxt = self.timers[0][0] if self.timers else None
                finish = self.now + th.remaining_ns
                if nxt is not None and nxt < finish:
                    th.remaining_ns -= max(0, nxt - self.now)
                    self.now = max(self.now, nxt)
                    self.fire_timers()
                    self.reschedule()
                    continue
                self.now = finish
                th.op = None
                if self.timers and self.timers[0][0] <= self.now:
                    self.fire_timers()
                    self.reschedule()
                continue
            th.op = None
            if isinstance(op, Sleep):
                if op.until_ns > self.now:
                    self.add_timer(op.until_ns, lambda th=th: self.make_ready(th))
                    self.block(th, "NANOSLEEP")
            elif isinstance(op, WaitPulse):
                if op.timer.pending > 0:
                    op.timer.pending -= 1
                    self.emit("COMM", f"{'REC_PULSE':<13} scoid:0x40000002 pid:{th.pid}")
                else:
                    op.timer.waiter = th
                    self.block(th, "RECEIVE")
            elif isinstance(op, Send):
                self.op_send(th, op)
            elif isinstance(op, Receive):
                self.op_receive(th, op)
            elif isinstance(op, Reply):
                self.op_reply(th, channels[th])
            elif isinstance(op, User):
                self.emit("USREVENT", f"EVENT:{op.code}, d0:0x{op.d0 & 0xffffffff:08x} "
                                      f"d1:0x{op.d1 & 0xffffffff:08x}")
            elif isinstance(op, UserStr):
                self.emit("USREVENT", f"EVENT:{op.code} STR:\"{op.text}\"")


# --------------------------------------------------------------------------- programs
def ctrl_program(timer: PeriodicTimer, chan: Channel, budget_us: int, deadline_id: int = 1):
    def prog(sim: Sim, th: SimThread):
        yield UserStr(EV_REGISTER, f"id={deadline_id} name=ctrl_loop budget_us={budget_us} "
                                   f"pid={th.pid} tid={th.tid}")
        while True:
            yield WaitPulse(timer)
            t0 = sim.now
            yield User(EV_CYCLE_BEGIN, deadline_id, budget_us)
            yield Send(chan, sim.jitter(150))
            yield Compute(sim.jitter(100))
            elapsed = (sim.now - t0) // 1000
            if elapsed > budget_us:
                yield User(EV_MISS, deadline_id, elapsed)
                if sim.on_miss:
                    sim.on_miss({"deadline_id": deadline_id, "elapsed_us": elapsed,
                                 "budget_us": budget_us, "pid": th.pid, "tid": th.tid,
                                 "end_ns": sim.now})
            else:
                yield User(EV_CYCLE_END, deadline_id, elapsed)
    return prog


def server_program(chan: Channel):
    def prog(sim: Sim, th: SimThread):
        while True:
            msg = yield Receive(chan)
            yield Compute(sim.jitter(msg.work_us))
            yield Reply()
    return prog


def hog_program(burst_us: int, interval_us: int, phase_us: int):
    def prog(sim: Sim, th: SimThread):
        nxt = phase_us * 1000
        while True:
            yield Sleep(nxt)
            yield Compute(burst_us)
            nxt += interval_us * 1000
    return prog


def bulk_program(chan: Channel, work_us: int, start_us: int, gap_us: int):
    def prog(sim: Sim, th: SimThread):
        yield Sleep(start_us * 1000)
        while True:
            yield Send(chan, work_us)
            yield Compute(sim.jitter(150))
            yield Sleep(sim.now + gap_us * 1000)
    return prog


# --------------------------------------------------------------------------- scenarios
@dataclass
class SynthResult:
    text: str
    sidecar: dict
    scenario: str
    misses: int


PIDS = {"sensor_srv": 1490984, "ctrl_loop": 1515565, "hog": 1527853, "bulk_client": 1531951}


def normalize_scenario(name: str) -> str:
    n = name.strip().lower()
    n = SCENARIO_ALIASES.get(n, n)
    if n not in SCENARIOS:
        raise ValueError(f"unknown scenario {name!r}; choose one of: {', '.join(SCENARIOS)}")
    return n


def generate(scenario: str, seed: int = 1, duration_ms: float = 30.0, post_ms: float = 5.0,
             timestamp: str = "long", cycles_per_sec: int = 2_400_000_000,
             start_cycles: int = 0x0000_0002_5A3C_1F00, budget_us: int = 500) -> SynthResult:
    """Simulate a scenario and return traceprinter-style text (+ sidecar if a miss fired)."""
    scenario = normalize_scenario(scenario)
    if timestamp not in ("long", "short"):
        raise ValueError("timestamp must be 'long' (c:0x%016c) or 'short' (t:0x%08c)")
    sim = Sim(seed=seed)
    fixed = scenario == "inversion"

    sensor = SimThread(PIDS["sensor_srv"], 1, "sensor_srv", 10)
    chan = Channel("ddoc_sensor", sensor.pid, chid=1, fixed_priority=fixed, servers=[sensor])
    sim.add_thread(sensor, server_program(chan))

    ctrl = SimThread(PIDS["ctrl_loop"], 1, "ctrl_loop", 60)
    timer = PeriodicTimer(period_ns=1_000_000, owner_pid=ctrl.pid)
    sim.add_thread(ctrl, ctrl_program(timer, chan, budget_us))
    sim.start_periodic(timer, 1_000_000)

    procs = [sensor, ctrl]
    if scenario in ("healthy", "inversion"):
        hog = SimThread(PIDS["hog"], 1, "hog", 30)
        sim.add_thread(hog, hog_program(3000, 10_000, 10_050))
        procs.append(hog)
    elif scenario == "preempt":
        hog = SimThread(PIDS["hog"], 1, "hog", 70)
        sim.add_thread(hog, hog_program(3000, 10_000, 10_200))
        procs.append(hog)
    elif scenario == "hol":
        bulk = SimThread(PIDS["bulk_client"], 1, "bulk_client", 10)
        sim.add_thread(bulk, bulk_program(chan, 2000, 5_200, 3_000))
        procs.append(bulk)

    register_str = (f"id=1 name=ctrl_loop budget_us={budget_us} pid={ctrl.pid} tid={ctrl.tid}")

    def ddocd_marker(trigger_id: int) -> None:
        # ddocd re-emits every REGISTER right before the SNAPSHOT marker; it does so from
        # its own thread, so the emitting context is NOT the measured thread.
        sim.emit("USREVENT", f"EVENT:{EV_REGISTER} STR:\"{register_str}\"")
        sim.emit("USREVENT", f"EVENT:{EV_SNAPSHOT}, d0:0x{1:08x} d1:0x{trigger_id:08x}")

    trigger: dict = {}
    misses = 0

    def on_miss(info: dict) -> None:
        nonlocal misses
        misses += 1
        if trigger:
            return
        trigger.update(info)

        def snap() -> None:
            ddocd_marker(info["deadline_id"])
            sim.stopped = True
        sim.add_timer(sim.now + int(post_ms * 1_000_000), snap)

    sim.on_miss = on_miss
    channels = {sensor: chan}
    until = int(duration_ms * 1_000_000)
    sim.run(until, channels)
    if not sim.stopped:  # no miss: a manual snapshot at the end (echo snapshot > /dev/ddoc)
        ddocd_marker(0)

    def cyc(ns: int) -> int:
        return start_cycles + ns * cycles_per_sec // 1_000_000_000

    def ts(ns: int) -> str:
        c = cyc(ns)
        return f"t:0x{c & 0xffffffff:08x}" if timestamp == "short" else f"c:0x{c:016x}"

    lines = [
        "TRACEPRINTER version 2.00",
        "TRACEPARSER LIBRARY version 1.02",
        " -- HEADER FILE INFORMATION -- ",
        f"       TRACE_FILE_NAME:: synth-{scenario}.kev",
        "            TRACE_DATE:: (synthetic)",
        "       TRACE_VER_MAJOR:: 1",
        "       TRACE_VER_MINOR:: 01",
        "   TRACE_LITTLE_ENDIAN:: TRUE",
        "        TRACE_ENCODING:: 16 byte events",
        f"  TRACE_CYCLES_PER_SEC:: {cycles_per_sec}",
        "         TRACE_CPU_NUM:: 1",
        "         TRACE_SYSNAME:: QNX",
        "        TRACE_NODENAME:: synth",
        "     TRACE_SYS_RELEASE:: 8.0.0",
        "         TRACE_MACHINE:: x86_64",
        f"       TRACE_SYNTHETIC:: ddoc synth {scenario} seed={seed} (simulated workload, not a capture)",
        " -- KERNEL EVENTS -- ",
    ]
    t0 = ts(0)
    for th in [sim.idle] + procs:
        path = "procnto-smp-instr" if th is sim.idle else f"/tmp/ddoc-demo/{th.proc}"
        lines.append(f"{t0} CPU:00 PROCESS :PROCCREATE_NAME")
        lines.append("                      ppid:1")
        lines.append(f"                       pid:{th.pid}")
        lines.append(f"                      name:{path}")
    lines.append(f"{t0} CPU:00 THREAD  :THRUNNING     pid:1 tid:1 priority:0 policy:{SCHED_RR}")
    for ns, cls, text in sim.out:
        lines.append(f"{ts(ns)} CPU:00 {cls:<8}:{text}")

    # sidecar in ddocd's format (snap-<seq>.json)
    if trigger:
        trig = {"kind": "miss", "deadline_id": trigger["deadline_id"], "name": "ctrl_loop",
                "pid": trigger["pid"], "tid": trigger["tid"],
                "elapsed_us": trigger["elapsed_us"], "budget_us": trigger["budget_us"],
                "end_cycles": cyc(trigger["end_ns"])}
    else:
        trig = {"kind": "manual"}
    sidecar = {
        "seq": 1,
        "kev": "snap-1.kev",
        "trigger": trig,
        "time": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "post_ms": post_ms,
        "ring_kbytes": 8192,
        "cycles_per_sec": cycles_per_sec,
        "cpus": 1,
        "deadlines": [{"id": 1, "name": "ctrl_loop", "pid": ctrl.pid, "tid": ctrl.tid,
                       "budget_us": budget_us}],
        "synthetic": True,
    }
    return SynthResult("\n".join(lines) + "\n", sidecar, scenario, misses)
